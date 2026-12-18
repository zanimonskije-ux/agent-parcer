import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env", encoding="utf-8-sig")


def number(key, default, low, high):
    value = int(os.getenv(key) or default)
    if not low <= value <= high:
        raise ValueError(f"{key} вне диапазона {low}–{high}")
    return value


ZONE = ZoneInfo(os.getenv("TIMEZONE", "Europe/Moscow"))
DAILY = number("DAILY_LIMIT", 15, 1, 20)
PHONE = number("PHONE_LIMIT", 0, 0, 15)
MIN = number("PAUSE_MIN", 240, 240, 540)
MAX = number("PAUSE_MAX", 540, MIN, 540)
LIMIT = number("SEARCH_LIMIT", 15, 1, 100)
FEW = number("FEW_REVIEWS", 20, 1, 10000)
HEADLESS = os.getenv("HEADLESS", "false").lower() in {"true", "1", "yes"}
CHROME = os.getenv("CHROMIUM_PATH") or None
EXCLUDE = os.getenv("EXCLUDE", "").split(",")
ADMIN = int(os.getenv("ADMIN_ID") or os.getenv("ADMIN_TELEGRAM_ID") or 0)
TOKEN = os.getenv("BOT_TOKEN")
API_ID = int(os.getenv("TG_API_ID") or 0)
HASH = os.getenv("TG_API_HASH")
KEY = os.getenv("LLM_API_KEY")
URL = (os.getenv("LLM_BASE_URL") or "").rstrip("/")
MODEL = os.getenv("LLM_MODEL")


def validate():
    if not all([ADMIN > 0, TOKEN, API_ID, HASH, KEY, MODEL, URL]):
        raise SystemExit("Заполните обязательные поля .env по образцу .env.example")
    if URL not in {
        "https://api.groq.com/openai/v1",
        "https://generativelanguage.googleapis.com/v1beta/openai",
    }:
        raise SystemExit("Проверьте адрес LLM_BASE_URL")


def now():
    return datetime.now(ZONE)
