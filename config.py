from __future__ import annotations
import os
from dotenv import load_dotenv

# Load .env from the directory where this file lives (project root), not from cwd
_env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
load_dotenv(_env_path)


def _parse_int_list(env_var: str) -> list[int]:
    raw = os.getenv(env_var, "")
    return [int(x.strip()) for x in raw.split(",") if x.strip().lstrip("-").isdigit()]


def _parse_folder_tiers(env_var: str) -> dict[str, str]:
    """解析 "50%:50pct,NEW:new" 格式 → {"50%": "50pct", "NEW": "new"}"""
    raw = os.getenv(env_var, "")
    result = {}
    for item in raw.split(","):
        item = item.strip()
        if ":" in item:
            name, tier = item.split(":", 1)
            result[name.strip()] = tier.strip()
    return result


# ── 必填 ──────────────────────────────────────────────────────────────────────
TELEGRAM_BOT_TOKEN: str = (os.getenv("TELEGRAM_BOT_TOKEN", "") or "").strip()
API_ID: int             = int(os.getenv("API_ID", "0"))
API_HASH: str           = os.getenv("API_HASH", "")
ANTHROPIC_API_KEY: str  = os.getenv("ANTHROPIC_API_KEY", "")
KIMI_API_KEY: str       = os.getenv("KIMI_API_KEY", "")
ADMIN_USER_ID: int      = int(os.getenv("ADMIN_USER_ID", "0"))

# ── 监控配置 ───────────────────────────────────────────────────────────────────
MONITORED_CHATS: list[int] = _parse_int_list("MONITORED_CHATS")

# ── 文件夹 → 客户等级 ──────────────────────────────────────────────────────────
# 等级：50pct > new > 40pct > 30pct / kol > unknown
FOLDER_TIERS: dict[str, str] = _parse_folder_tiers("FOLDER_TIERS")

# ── 优先级矩阵：(客户等级, 内容紧急度) → 最终优先级 ────────────────────────────
# critical = 🔴🔴最高，urgent = 🔴高，important = 🟡中，general = 🟢低
PRIORITY_MATRIX: dict[tuple, str] = {
    # 50% VIP 客户
    ("50pct", "urgent"):    "critical",
    ("50pct", "important"): "urgent",
    ("50pct", "general"):   "important",
    # NEW 新客户
    ("new",   "urgent"):    "urgent",
    ("new",   "important"): "important",
    ("new",   "general"):   "general",
    # 40% 普通客户
    ("40pct", "urgent"):    "important",
    ("40pct", "important"): "important",
    ("40pct", "general"):   "general",
    # 30% 低优先客户
    ("30pct", "urgent"):    "important",
    ("30pct", "important"): "general",
    ("30pct", "general"):   "general",
    # KOL 客户
    ("kol",   "urgent"):    "important",
    ("kol",   "important"): "general",
    ("kol",   "general"):   "general",
    # 未分类（默认 40% 等级处理）
    ("unknown", "urgent"):    "important",
    ("unknown", "important"): "important",
    ("unknown", "general"):   "general",
}

# Tier display labels
TIER_LABELS: dict[str, str] = {
    "50pct":   "50% VIP",
    "new":     "NEW",
    "40pct":   "40%",
    "30pct":   "30%",
    "kol":     "KOL",
    "unknown": "Unclassified",
}

# ── 模型 & 数据库 ──────────────────────────────────────────────────────────────
CLAUDE_MODEL: str = os.getenv("CLAUDE_MODEL", "claude-opus-4-6")
DB_PATH: str      = os.getenv("DB_PATH", "messages.db")

# ── 定时摘要（UTC 时区） ────────────────────────────────────────────────────────
SUMMARY_HOURS: list[int] = [
    int(h.strip()) for h in os.getenv("SUMMARY_HOURS", "").split(",")
    if h.strip().isdigit()
]


def validate() -> None:
    errors = []
    if not TELEGRAM_BOT_TOKEN:
        errors.append("TELEGRAM_BOT_TOKEN is not set")
    if not API_ID:
        errors.append("API_ID is not set")
    if not API_HASH:
        errors.append("API_HASH is not set")
    if not KIMI_API_KEY:
        errors.append("KIMI_API_KEY is not set")
    if not ADMIN_USER_ID:
        errors.append("ADMIN_USER_ID is not set")
    if errors:
        raise ValueError("Config error:\n" + "\n".join(f"  • {e}" for e in errors))
