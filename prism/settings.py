"""Process-level settings, read once from environment variables.

Everything that changes between environments (ports, file paths, secrets)
lives here. Everything that describes *what the gateway routes to* lives in
config/gateway.json and is loaded by ``prism.catalog``.

A ``.env`` file in the working directory is loaded first if present, so local
development needs no exported variables. Real environment variables win over
``.env`` values.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ADMIN_TOKEN = "prism-admin-dev-token"

log = logging.getLogger(__name__)


def load_dotenv(path: Path) -> None:
    """Minimal .env loader: KEY=VALUE lines, # comments, optional quotes.

    Kept dependency-free on purpose. Existing environment variables are never
    overwritten.
    """
    if not path.is_file():
        return
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value) if value else default


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    log_level: str
    database_path: Path
    gateway_config_path: Path
    pricing_paths: tuple[Path, ...]
    seed_keys_path: Path
    admin_token: str
    # Smart-router strategy: "heuristic" (offline, default) or "hybrid" (LLM judge
    # for borderline prompts, heuristic fallback; needs a real provider such as OpenRouter).
    router_strategy: str
    router_llm_model: str
    # Embedder for the semantic cache: "local" (offline lexical-concept
    # embedder, default) or "remote" (any OpenAI-compatible /embeddings API).
    embedder: str
    embeddings_base_url: str
    embeddings_api_key: str
    embeddings_model: str

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(Path.cwd() / ".env")
        data_dir = _env_path("PRISM_DATA_DIR", PROJECT_ROOT / "data")
        config_dir = _env_path("PRISM_CONFIG_DIR", PROJECT_ROOT / "config")

        admin_token = os.environ.get("PRISM_ADMIN_TOKEN", DEFAULT_ADMIN_TOKEN)
        if admin_token == DEFAULT_ADMIN_TOKEN:
            log.warning("PRISM_ADMIN_TOKEN not set; using the development default. Set it in production.")

        return cls(
            host=os.environ.get("PRISM_HOST", "0.0.0.0"),
            port=int(os.environ.get("PRISM_PORT", "8080")),
            log_level=os.environ.get("PRISM_LOG_LEVEL", "INFO").upper(),
            database_path=_env_path("PRISM_DB_PATH", PROJECT_ROOT / "var" / "prism.db"),
            gateway_config_path=_env_path("PRISM_GATEWAY_CONFIG", config_dir / "gateway.json"),
            pricing_paths=(data_dir / "model_pricing.json", config_dir / "model_pricing.real.json"),
            seed_keys_path=data_dir / "seed_keys.json",
            admin_token=admin_token,
            router_strategy=os.environ.get("PRISM_ROUTER_STRATEGY", "heuristic").lower(),
            router_llm_model=os.environ.get("PRISM_ROUTER_LLM_MODEL", "openai/gpt-4o-mini"),
            embedder=os.environ.get("PRISM_EMBEDDER", "local").lower(),
            embeddings_base_url=os.environ.get("PRISM_EMBEDDINGS_BASE_URL", "https://openrouter.ai/api/v1"),
            embeddings_api_key=os.environ.get("PRISM_EMBEDDINGS_API_KEY", os.environ.get("OPENROUTER_API_KEY", "")),
            embeddings_model=os.environ.get("PRISM_EMBEDDINGS_MODEL", "openai/text-embedding-3-small"),
        )
