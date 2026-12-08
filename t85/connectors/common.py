from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import yaml

from t85.normalize import norm_text

CONFIG = Path(__file__).resolve().parents[2] / "config"
PILOT_REGIONS = {"FVG", "VEN", "LOM"}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def raw_hash(obj) -> str:
    data = obj if isinstance(obj, str) else json.dumps(obj, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


@lru_cache
def load_yaml(rel: str) -> dict:
    return yaml.safe_load((CONFIG / rel).read_text(encoding="utf-8"))


@lru_cache
def cpv_label_map() -> dict[str, str]:
    """Descrizione CPV normalizzata -> codice, dai codici configurati."""
    cfg = load_yaml("search/cpv.yaml")
    return {norm_text(e["label"]): e["code"] for e in cfg["primary"] + cfg["secondary"]}


def cpv_code_for(label_or_code: str | None) -> str | None:
    if not label_or_code:
        return None
    s = label_or_code.strip()
    if s[:8].isdigit():
        return s[:8]
    return cpv_label_map().get(norm_text(s))
