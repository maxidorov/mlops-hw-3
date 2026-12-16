import hashlib
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic_settings import BaseSettings

ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    database_url: str = "postgresql://nimbus:nimbus@db:5432/nimbus"
    domain_url: str = "http://domain:8001"
    traces_url: str = "http://phoenix:6006"
    agent_url: str = "http://localhost:8000"
    data_dir: Path = ROOT / "data"
    agent_config: str = "baseline"
    llm_base_url: str = "https://openrouter.ai/api/v1"
    llm_api_key: str = ""
    llm_model: str = ""
    faults_enabled: bool = False


settings = Settings()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:10]


@lru_cache
def load_config(name: str) -> dict:
    raw = (ROOT / "conf" / f"{name}.yaml").read_bytes()
    config = yaml.safe_load(raw)
    prompt = (ROOT / "conf" / config["prompts"]["system"]).read_bytes()
    config["prompt_version"] = f"{Path(config['prompts']['system']).stem}-{digest(prompt)}"
    config["version"] = f"{config['name']}-{digest(raw + prompt)}"
    return config
