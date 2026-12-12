"""Configuration and timezone helpers for the financial AI team."""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"
REPORTS_DIR = PROJECT_ROOT / "reports"
STATE_DIR = PROJECT_ROOT / "state"
CACHE_DIR = PROJECT_ROOT / "cache"
DEFAULT_PIPELINE_DEADLINE_SECONDS = 450.0
DEFAULT_PIPELINE_FALLBACK_RESERVE_SECONDS = 60.0

logger = logging.getLogger(__name__)


class PipelineDeadlineExceeded(TimeoutError):
    """The remote work must stop to leave time for the deterministic report."""


def now_taipei() -> datetime:
    """Return current timezone-aware datetime in Asia/Taipei."""
    return datetime.now(TAIPEI_TZ)


def get_http_trust_env() -> bool:
    """Return whether httpx should inherit HTTP(S)_PROXY env vars (default True)."""
    raw = os.getenv("HTTP_TRUST_ENV", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def load_yaml(filename: str) -> dict[str, Any]:
    """Load a YAML configuration file from config/."""
    path = CONFIG_DIR / filename
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data


@dataclass(frozen=True)
class AppSettings:
    """Runtime settings loaded from environment variables and config files."""

    gemini_api_key: str
    fred_api_key: str
    discord_webhook_url: str
    telegram_bot_token: str
    telegram_chat_id: str
    github_repo_url: str
    flash_model: str
    pro_model: str
    watchlist: dict[str, Any]
    rss_sources: dict[str, Any]
    thresholds: dict[str, Any]
    budget_tiers: dict[str, Any]
    pipeline_total_deadline_seconds: float = DEFAULT_PIPELINE_DEADLINE_SECONDS
    pipeline_fallback_reserve_seconds: float = DEFAULT_PIPELINE_FALLBACK_RESERVE_SECONDS


def _seconds_from_env(name: str, default: float) -> float:
    seconds = float(os.getenv(name) or default)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return seconds


def load_settings() -> AppSettings:
    """Load environment variables (.env) and all YAML configurations."""
    load_dotenv(PROJECT_ROOT / ".env")
    total_deadline = _seconds_from_env("PIPELINE_TOTAL_DEADLINE_SECONDS", DEFAULT_PIPELINE_DEADLINE_SECONDS)
    fallback_reserve = _seconds_from_env("PIPELINE_FALLBACK_RESERVE_SECONDS", DEFAULT_PIPELINE_FALLBACK_RESERVE_SECONDS)
    if fallback_reserve >= total_deadline:
        adjusted_reserve = min(DEFAULT_PIPELINE_FALLBACK_RESERVE_SECONDS, total_deadline / 2)
        logger.warning(
            "PIPELINE_FALLBACK_RESERVE_SECONDS (%g s) must be less than PIPELINE_TOTAL_DEADLINE_SECONDS (%g s). "
            "Using %g s for the fallback reserve.",
            fallback_reserve, total_deadline, adjusted_reserve,
        )
        fallback_reserve = adjusted_reserve
    vertex_key = os.getenv("VERTEX_API_KEY", "").strip()
    gemini_key = (
        vertex_key
        or os.getenv("GEMINI_API_KEY", "").strip()
        or os.getenv("GOOGLE_API_KEY", "").strip()
    )
    # 仅在显式提供 VERTEX_API_KEY（或手动开启 GOOGLE_GENAI_USE_VERTEXAI）时走 Vertex AI；
    # Google AI Studio 新版 API Key 同样以 AQ. 开头，填在 GEMINI_API_KEY 时应走 Gemini Developer API。
    use_vertex = bool(vertex_key) or os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").strip().upper() == "TRUE"
    if use_vertex and gemini_key:
        os.environ["GOOGLE_GENAI_USE_VERTEXAI"] = "TRUE"
        os.environ["GOOGLE_API_KEY"] = gemini_key
    elif gemini_key:
        os.environ["GOOGLE_GENAI_USE_VERTEXAI"] = "FALSE"
        os.environ["GOOGLE_API_KEY"] = gemini_key

    return AppSettings(
        gemini_api_key=gemini_key,
        fred_api_key=os.getenv("FRED_API_KEY", "").strip(),
        discord_webhook_url=os.getenv("DISCORD_WEBHOOK_URL", "").strip(),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        github_repo_url=os.getenv("GITHUB_REPO_URL", "").strip().rstrip("/"),
        flash_model=os.getenv("GEMINI_FLASH_MODEL", "gemini-3.5-flash-lite"),
        pro_model=os.getenv("GEMINI_PRO_MODEL", "gemini-3.6-flash"),
        watchlist=load_yaml("watchlist.yaml"),
        rss_sources=load_yaml("rss_sources.yaml"),
        thresholds=load_yaml("thresholds.yaml"),
        budget_tiers=load_yaml("budget_tiers.yaml"),
        pipeline_total_deadline_seconds=total_deadline,
        pipeline_fallback_reserve_seconds=fallback_reserve,
    )
