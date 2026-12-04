import os
from dataclasses import dataclass
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))


@dataclass(frozen=True)
class Settings:
    telegram_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    openrouter_api_key: str = os.getenv("OPENROUTER_API_KEY", "").strip()
    admin_id: int = int(os.getenv("ADMIN_ID", "6675408667").strip())
    timezone_name: str = os.getenv("BOT_TIMEZONE", "Asia/Tashkent").strip()

    # Match collection constraints
    min_matches: int = 4
    max_matches: int = 10
    time_windows_minutes: tuple[int, ...] = (20, 50)

    # Strict odds constraints for coupon bets
    min_odds: float = 1.20
    max_odds: float = 1.80
    max_events_per_match: int = 6

    # OpenRouter endpoints & ordered fallback models
    openrouter_chat_url: str = "https://openrouter.ai/api/v1/chat/completions"
    openrouter_decisions_url: str = "https://openrouter.ai/api/alpha/decisions"
    ai_models: tuple[str, ...] = (
        "nvidia/nemotron-3.5-super-vl:free",
        "particle-ai/particle-1:free",
        "perplexity/pplx-decider-v1.3:free",
    )
    decisions_models: frozenset[str] = frozenset({"perplexity/pplx-decider-v1.3:free"})

    # Cooldown when a model hits rate/quota limits (seconds)
    rate_limit_cooldown_sec: int = 300
    cache_ttl_sec: int = 60


settings = Settings()
