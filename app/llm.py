import asyncio
import json
import time

import httpx

from app import tracing
from app.config import settings


class EmptyAnswer(httpx.RemoteProtocolError):
    """Провайдер штатно завершил поток без текста и без вызова инструмента."""


def headers() -> dict:
    return {"Authorization": f"Bearer {settings.llm_api_key}"}


def is_transient(error: httpx.HTTPError) -> bool:
    """Повторять есть смысл при 429, 5xx, таймауте и обрыве соединения."""
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code == 429 or error.response.status_code >= 500
    return isinstance(error, httpx.TransportError)


async def wait_before_retry(error: httpx.HTTPError, attempt: int) -> None:
    delay = 0.5 * 2**attempt
    if isinstance(error, httpx.HTTPStatusError):
        retry_after = error.response.headers.get("retry-after", "")
        delay = max(delay, min(int(retry_after), 10)) if retry_after.isdigit() else delay
    await asyncio.sleep(delay)


async def embed(http: httpx.AsyncClient, config: dict, texts: list[str]) -> list[list[float]]:
    for attempt in range(config["budgets"]["llm_retries"] + 1):
        try:
            response = await http.post(
                f"{settings.llm_base_url}/embeddings",
                headers=headers(),
                json={"model": config["embeddings"]["name"], "input": texts},
                timeout=config["timeouts"]["llm_seconds"],
            )
            response.raise_for_status()
            break
        except httpx.HTTPError as error:
            if attempt == config["budgets"]["llm_retries"] or not is_transient(error):
                raise
            await wait_before_retry(error, attempt)
    return [item["embedding"] for item in sorted(response.json()["data"], key=lambda item: item["index"])]


def describe(error: httpx.HTTPError) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    return type(error).__name__


async def stream_chat(http: httpx.AsyncClient, config: dict, messages: list[dict], tools: list[dict]):
    """Вызов модели с повторами: ("delta", текст), ("message", реплика) и ("call", измерения) после каждой попытки.
    Повтор возможен, только пока не выдан текст: начало одной генерации не склеивается с продолжением другой."""
    retries = config["budgets"]["llm_retries"]
    for attempt in range(retries + 1):
        call = {"attempt": attempt + 1, "ttft_ms": None, "error": None, "usage": {}}
        error, has_text, output, began = None, False, None, time.perf_counter()
        span = tracing.start(
            "llm", "LLM",
            llm__model_name=settings.llm_model or config["model"]["name"],
            llm__invocation_parameters={key: value for key, value in config["model"].items() if key != "name"},
            llm__prompt_template__version=config["prompt_version"],
            llm__attempt=attempt + 1,
            input__value=[{key: value for key, value in m.items() if key != "reasoning_details"} for m in messages],
            input__mime_type="application/json",
        )
        try:
            async for kind, value in stream_once(http, config, messages, tools):
                if kind == "first":
                    call["ttft_ms"] = tracing.ms_since(began)
                elif kind == "usage":
                    call["usage"] = value
                else:
                    has_text = has_text or (kind == "delta" and bool(value.strip()))
                    output = value if kind == "message" else output
                    yield kind, value
        except httpx.HTTPError as caught:
            error, call["error"] = caught, describe(caught)
        except asyncio.CancelledError:
            call["error"] = "cancelled"
            raise
        finally:
            call["duration_ms"] = tracing.ms_since(began)
            tracing.record(
                span,
                llm__ttft_ms=call["ttft_ms"],
                llm__token_count__prompt=call["usage"].get("prompt_tokens"),
                llm__token_count__completion=call["usage"].get("completion_tokens"),
                llm__token_count__total=call["usage"].get("total_tokens"),
                llm__cost__total=call["usage"].get("cost"),
                llm__cost__status="reported by provider" if call["usage"].get("cost") is not None else "unknown",
                output__value={key: output[key] for key in ("content", "tool_calls") if output.get(key)} if output else None,
            )
            if call["error"]:
                tracing.fail(span, call["error"])
            span.end()
        retry = error is not None and not has_text and attempt < retries and is_transient(error)
        yield "call", {**call, "retry": retry}
        if error is None:
            return
        if not retry:
            raise error
        await wait_before_retry(error, attempt)


async def stream_once(http: httpx.AsyncClient, config: dict, messages: list[dict], tools: list[dict]):
    """Один потоковый вызов: ("first", None) на первом фрагменте текста или вызова инструмента, ("delta", текст),
    ("usage", токены и стоимость), ("message", реплика)."""
    body = {
        "model": settings.llm_model or config["model"]["name"],
        "messages": messages,
        "tools": tools,
        "temperature": config["model"]["temperature"],
        "max_tokens": config["model"]["max_output_tokens"],
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    url = f"{settings.llm_base_url}/chat/completions"
    content, calls, reasoning, finish_reason, usage = "", {}, [], None, {}
    waiting = True
    async with http.stream(
        "POST", url, headers=headers(), json=body, timeout=config["timeouts"]["llm_seconds"]
    ) as response:
        if response.status_code != 200:
            await response.aread()
            response.raise_for_status()
        async for line in response.aiter_lines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            chunk = json.loads(line[6:])
            if "error" in chunk:
                raise httpx.RemoteProtocolError(f"provider error: {chunk['error'].get('message')}")
            usage = chunk.get("usage") or usage
            if not chunk.get("choices"):
                continue
            finish_reason = chunk["choices"][0].get("finish_reason") or finish_reason
            delta = chunk["choices"][0]["delta"]
            if waiting and (delta.get("content") or delta.get("tool_calls")):
                waiting = False
                yield "first", None
            if delta.get("content"):
                content += delta["content"]
                yield "delta", delta["content"]
            for call in delta.get("tool_calls") or []:
                slot = calls.setdefault(call["index"], {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                slot["id"] = call.get("id") or slot["id"]
                slot["function"]["name"] += call.get("function", {}).get("name") or ""
                slot["function"]["arguments"] += call.get("function", {}).get("arguments") or ""
            # Gemini требует вернуть эти записи вместе с вызовом инструмента на следующем шаге.
            reasoning += delta.get("reasoning_details") or []
    if finish_reason is None:
        raise httpx.RemoteProtocolError("provider stream ended before the answer was finished")
    yield "usage", usage
    if not content.strip() and not calls and finish_reason != "length":
        raise EmptyAnswer("provider returned an empty answer")
    message = {"role": "assistant", "content": content, "finish_reason": finish_reason}
    if calls:
        message["tool_calls"] = [calls[index] for index in sorted(calls)]
    if reasoning:
        message["reasoning_details"] = reasoning
    yield "message", message


async def check_llm(http: httpx.AsyncClient, config: dict) -> dict:
    model = settings.llm_model or config["model"]["name"]
    if not settings.llm_api_key:
        return {"ok": False, "model": model, "detail": "LLM_API_KEY is not set"}
    try:
        response = await http.post(
            f"{settings.llm_base_url}/chat/completions",
            headers=headers(),
            json={"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 16},
            timeout=15,
        )
    except httpx.HTTPError as error:
        return {"ok": False, "model": model, "detail": type(error).__name__}
    if response.status_code != 200:
        return {"ok": False, "model": model, "detail": f"HTTP {response.status_code}"}
    return {"ok": True, "model": model, "detail": "answered"}
