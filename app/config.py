"""Runtime configuration, read once from the environment (.env is loaded in dev)."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{ROOT / 'twiggy.db'}")
# Render/Heroku style URLs use postgres://; SQLAlchemy + psycopg3 wants postgresql+psycopg://
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql+psycopg://" + DATABASE_URL[len("postgres://"):]
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = "postgresql+psycopg://" + DATABASE_URL[len("postgresql://"):]

DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data"))

# LLM (Groq, OpenAI-compatible API)
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_BASE_URL = os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
# Tried in order when the primary model is rate-limited (429).
GROQ_FALLBACK_MODELS = [m.strip() for m in os.getenv("GROQ_FALLBACK_MODELS", "qwen/qwen3.8-27b,openai/gpt-oss-20b").split(",") if m.strip()]
# USD per 1M tokens, used for the cost column of the evals. Override for other models.
LLM_PRICE_IN = _float("LLM_PRICE_IN_PER_M", 0.15)
LLM_PRICE_OUT = _float("LLM_PRICE_OUT_PER_M", 0.60)

# Commerce rules
CONFIRMATION_TTL_SECONDS = int(_float("CONFIRMATION_TTL_SECONDS", 600))
HIGH_VALUE_THRESHOLD = int(_float("HIGH_VALUE_THRESHOLD", 2000))
MAX_QTY_PER_ITEM = 20
MAX_RESTAURANTS_PER_CART = int(_float("MAX_RESTAURANTS_PER_CART", 3))
# Order simulator: seconds spent in each status before advancing (demo speed).
SIM_STAGE_SECONDS = _float("SIM_STAGE_SECONDS", 20)

# Rider model for travel time: haversine distance x road factor at an average city speed.
ROAD_FACTOR = 1.3
RIDER_SPEED_KMPH = 20.0
PICKUP_BUFFER_MIN = 5

# Allows POST /api/eval/token (the graders' contract). On by default.
ENABLE_EVAL_TOKEN = os.getenv("ENABLE_EVAL_TOKEN", "1") == "1"
TOKEN_TTL_DAYS = int(_float("TOKEN_TTL_DAYS", 30))
# "Sign in with Google": the OAuth web client id (public, not a secret). Empty hides the button.
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()

# Group orders: shared links friends use to add to the host's cart
GROUP_TTL_HOURS = _float("GROUP_TTL_HOURS", 3)
GROUP_MAX_GUEST_ITEMS = int(_float("GROUP_MAX_GUEST_ITEMS", 30))
# Base URL used in share links. Render sets RENDER_EXTERNAL_URL automatically.
PUBLIC_BASE_URL = (os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "http://localhost:8000").rstrip("/")
