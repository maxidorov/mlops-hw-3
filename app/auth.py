import json
import os
from dataclasses import dataclass

from fastapi import Header, HTTPException

from app.config import settings


@dataclass(frozen=True)
class Identity:
    user_id: str
    tenant_id: str
    role: str


def load_tokens() -> dict[str, Identity]:
    state = json.loads((settings.data_dir / "service_state.json").read_text(encoding="utf-8"))
    tokens = {}
    for item in state["identities"]:
        token = os.environ.get(f"TOKEN_{item['user_id'].upper()}")
        if token:
            tokens[token] = Identity(**item)
    return tokens


def current_identity(authorization: str | None = Header(None)) -> Identity:
    token = (authorization or "").removeprefix("Bearer ").strip()
    identity = load_tokens().get(token) if token else None
    if identity is None:
        raise HTTPException(401, "invalid token")
    return identity
