from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class SourceConfig:
    site_id: str
    home_url: str
    allowed_hosts: list[str] = field(default_factory=list)
    navigation_priority: str = "official_first"
    parser_version: str = "v0.2"


@dataclass
class Config:
    version: str
    storage: dict[str, Any]
    models: dict[str, Any]
    sources: list[SourceConfig]
    policies: dict[str, Any]
    monitoring: dict[str, Any]
    raw: dict[str, Any] = field(default_factory=dict)

    def source(self, site_id: str) -> SourceConfig:
        for s in self.sources:
            if s.site_id == site_id:
                return s
        raise KeyError(f"unknown source: {site_id}")

    def db_path(self, base_dir: Path | None = None) -> Path:
        uri = self.storage["db"]
        if uri.startswith("sqlite:///"):
            p = Path(uri.removeprefix("sqlite:///"))
            return (base_dir / p) if base_dir and not p.is_absolute() else p
        raise ValueError("only sqlite:/// local path is supported in v0.3")

    def api_credentials(self) -> tuple[str | None, str | None]:
        models = self.models
        return (
            os.environ.get(models.get("api_base_env", "OPENAI_BASE_URL")),
            os.environ.get(models.get("api_key_env", "OPENAI_API_KEY")),
        )

    def frozen_snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(self.raw)


def load_config(path: str | Path) -> Config:
    p = Path(path)
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    sources = [SourceConfig(**s) for s in raw.get("sources", [])]
    return Config(
        version=raw.get("version", "0.2"),
        storage=raw.get("storage", {}),
        models=raw.get("models", {}),
        sources=sources,
        policies=raw.get("policies", {}),
        monitoring=raw.get("monitoring", {}),
        raw=raw,
    )
