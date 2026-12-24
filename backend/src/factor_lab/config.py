from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Settings:
    database_url: str
    calculator_url: str
    curves_url: str
    deals_source: str
    indicators_csv: str | None
    llm_provider: str  # openai | codex | template
    llm_model: str | None
    llm_base_url: str | None
    llm_api_key: str | None
    llm_language: str
    llm_ca_bundle: str | None
    llm_ssl_verify: bool
    llm_effort: str | None
    llm_timeout_s: float
    codex_home: str | None
    workers: int
    panel_sample: int
    migrations: Path
    datasets_dir: Path

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ.get
        provider = env("LLM_PROVIDER", "template").strip().lower()
        if provider not in ("openai", "codex", "template"):
            raise ValueError(f"LLM_PROVIDER={provider!r}: expected openai, codex or template")
        return cls(
            database_url=env("DATABASE_URL", "postgresql://app:app@localhost:5433/factor_lab"),
            calculator_url=env("CALCULATOR_URL", "http://localhost:8002"),
            curves_url=env("CURVES_URL", "http://localhost:8001"),
            deals_source=env("DEALS_SOURCE", str(ROOT.parent / "data" / "deals.csv")),
            indicators_csv=env("INDICATORS_CSV", str(ROOT.parent / "data" / "indicators.csv")) or None,
            llm_provider=provider,
            llm_model=env("LLM_MODEL") or None,
            llm_base_url=env("LLM_BASE_URL") or None,
            llm_api_key=env("LLM_API_KEY") or None,
            llm_language=env("LLM_LANGUAGE", "en").strip().lower(),
            llm_ca_bundle=env("LLM_CA_BUNDLE") or None,
            llm_ssl_verify=env("LLM_SSL_VERIFY", "true").strip().lower() not in ("0", "false", "no"),
            llm_effort=env("LLM_EFFORT") or None,
            llm_timeout_s=float(env("LLM_TIMEOUT_S", "180")),
            codex_home=env("CODEX_HOME") or None,
            workers=int(env("WORKERS", "2")),
            panel_sample=int(env("PANEL_SAMPLE", "5000")),
            migrations=Path(env("MIGRATIONS_DIR", str(ROOT / "migrations"))),
            datasets_dir=Path(env("DATASETS_DIR", str(ROOT.parent / "data" / "datasets"))),
        )
