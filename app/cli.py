import json
import os
import sys
import uuid

import httpx

from app.config import settings


def line(name: str, check: dict) -> str:
    return f"  {'ok  ' if check['ok'] else 'FAIL'} {name}: {check['detail']}"


def health() -> int:
    try:
        result = httpx.get(f"{settings.agent_url}/health", params={"full": True}, timeout=30).json()
    except httpx.HTTPError as error:
        print(f"agent: FAIL ({type(error).__name__})")
        return 1
    print(f"agent config: {result['config_version']}")
    print("required:")
    for name, check in result["required"].items():
        print(line(name, check))
    print("reported separately:")
    print(line(f"llm ({result['llm']['model']})", result["llm"]))
    print(line("trace_viewer", result["trace_viewer"]))
    print(f"status: {result['status']}")
    return 0 if result["status"] == "ok" else 1


def chat(user: str, dialog_id: str) -> int:
    auth = {"Authorization": f"Bearer {os.environ.get(f'TOKEN_{user.upper()}', '')}"}
    proposal_id = None
    print(f"dialog {dialog_id}. Команды: /confirm [proposal_id], /remember <ключ> <значение>, /forget <ключ>; Ctrl-D — выход")
    while True:
        try:
            text = input("\n> ").strip()
        except EOFError:
            return 0
        if not text:
            continue
        if text.startswith("/"):
            match text.split(maxsplit=2):
                case ["/confirm", *target]:
                    request = ("POST", f"/proposals/{target[0] if target else proposal_id}/confirm", None)
                case ["/remember", key, value]:
                    request = ("PUT", f"/memories/{key}", {"value": value})
                case ["/forget", key]:
                    request = ("DELETE", f"/memories/{key}", None)
                case _:
                    print("неизвестная команда")
                    continue
            method, path, body = request
            response = httpx.request(method, f"{settings.agent_url}{path}", headers=auth, json=body, timeout=30)
            print(f"HTTP {response.status_code}: {response.text}")
            continue
        body = {"message": text, "dialog_id": dialog_id}
        with httpx.stream("POST", f"{settings.agent_url}/chat", headers=auth, json=body, timeout=120) as response:
            if response.status_code != 200:
                print(f"HTTP {response.status_code}: {response.read().decode()}")
                continue
            for line in response.iter_lines():
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    data = json.loads(line[6:])
                    if event == "delta":
                        print(data["text"], end="", flush=True)
                    elif event == "tool":
                        print(f"[tool {data['name']} {data['arguments']}: {'ok' if data['ok'] else data['error']}]")
                    elif event == "proposal":
                        proposal_id = data["proposal_id"]
                        print(f"[proposal {proposal_id}: {data['priority']} {data['service_id']} | {data['subject']} | {data['description']}]")
                    elif event == "done":
                        sources = ", ".join(f"{s['document_id']} v{s['version']}" for s in data["sources"]) or "none"
                        print(f"\n[{data['state']}{': ' + data['detail'] if data['detail'] else ''}; sources: {sources}]")


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["health"]:
            sys.exit(health())
        case ["chat", user]:
            sys.exit(chat(user, uuid.uuid4().hex[:12]))
        case ["chat", user, dialog_id]:
            sys.exit(chat(user, dialog_id))
    sys.exit("usage: python -m app.cli health | chat <user> [dialog_id]")
