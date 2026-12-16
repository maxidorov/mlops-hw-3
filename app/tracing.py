import hashlib
import json
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator

from app.config import settings

current_request: ContextVar[str | None] = ContextVar("current_request", default=None)
replacements: ContextVar[list] = ContextVar("replacements", default=[])

PATTERNS = [
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "<email>"),
    (re.compile(r"(?<!\w)(\+\d{1,3}|8)[ (-]*\d{3}[ )-]*\d{3}[ -]?\d{2}[ -]?\d{2}(?!\w)"), "<phone>"),
    (re.compile(r"(?i)bearer\s+\S+|\bsk-[\w-]{8,}"), "<secret>"),
]


class RequestIds(RandomIdGenerator):
    """Идентификатор трассы совпадает с request_id: по ответу клиента трасса находится сразу."""

    def generate_trace_id(self) -> int:
        request_id = current_request.get()
        return int(request_id, 16) if request_id else super().generate_trace_id()


provider = TracerProvider(
    id_generator=RequestIds(),
    resource=Resource({"service.name": "nimbus-agent", "openinference.project.name": "nimbus"}),
)
if settings.traces_url:
    # Отправка идёт в фоне: недоступный просмотрщик не задерживает и не ломает запросы.
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(f"{settings.traces_url}/v1/traces", timeout=5)))
tracer = provider.get_tracer("nimbus-agent")


def pseudonym(user_id: str) -> str:
    return f"user-{hashlib.sha256(user_id.encode()).hexdigest()[:8]}"


def begin(request_id: str, user_id: str) -> None:
    current_request.set(request_id)
    replacements.set([])
    hide(user_id, pseudonym(user_id))


def hide(value: str, placeholder: str) -> None:
    """Значение больше не попадёт в спаны этого запроса: вместо него будет записан placeholder."""
    for variant in {value, json.dumps(value, ensure_ascii=False)[1:-1]}:  # как есть и внутри JSON-строки
        replacements.get().append((re.compile(rf"(?<!\w){re.escape(variant)}(?!\w)"), placeholder))


def clean(value):
    """Безопасный снимок для трассы: без имён пользователей, значений памяти, адресов, телефонов и ключей."""
    if isinstance(value, dict):
        return {key: clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(item) for item in value]
    if isinstance(value, str):
        for pattern, placeholder in replacements.get() + PATTERNS:
            value = pattern.sub(placeholder, value)
    return value


def record(span, **attributes) -> None:
    """Имена атрибутов пишутся через двойное подчёркивание вместо точки: llm__model_name."""
    for name, value in attributes.items():
        if value is not None:
            value = clean(value)
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            span.set_attribute(name.replace("__", "."), value)


def fail(span, reason: str) -> None:
    span.set_status(trace.Status(trace.StatusCode.ERROR, clean(reason)))


def start(name: str, kind: str, context=None, **attributes):
    span = tracer.start_span(name, context=context, attributes={"openinference.span.kind": kind})
    record(span, **attributes)
    return span


@contextmanager
def span(name: str, kind: str, **attributes):
    """Вложенные спаны становятся дочерними. Текст исключения не пишется: в нём могут быть данные."""
    current = start(name, kind, **attributes)
    with trace.use_span(current, end_on_exit=True, record_exception=False, set_status_on_exception=False):
        try:
            yield current
        except Exception as error:
            fail(current, type(error).__name__)
            raise


def ms_since(moment: float) -> float:
    return round((time.perf_counter() - moment) * 1000, 1)
