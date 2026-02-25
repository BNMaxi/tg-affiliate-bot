from __future__ import annotations
"""
Binance Affiliate Manager — Userbot 版本
优先级系统：
  最终优先级 = 客户等级 × 内容紧急度（见 config.PRIORITY_MATRIX）
  critical 🔴🔴 > urgent 🔴 > important 🟡 > general 🟢
"""
import asyncio
import logging
from datetime import datetime, date, timezone, timedelta

import aiohttp
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pyrogram import Client, filters, idle, raw
from pyrogram.enums import ChatType, ParseMode
from pyrogram.handlers import MessageHandler
from pyrogram.types import Message

import config
from analyzer import analyze_message, generate_daily_insight
from database import (
    ALL_PRIORITIES,
    add_vip_user,
    get_messages_by_date,
    get_today_stats,
    init_db,
    list_vip_users,
    load_vip_users,
    remove_vip_user,
    save_message,
)

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ── 运行时状态 ─────────────────────────────────────────────────────────────────
# 文件夹成员缓存：{"50%": {chat_id, ...}, "NEW": {...}, ...}
_folder_members: dict[str, set[int]] = {}

# ── 两个 Pyrogram 客户端 ───────────────────────────────────────────────────────
# Created inside main() to bind to the correct asyncio event loop (avoids "Future attached to different loop")
user_client: Client = None  # type: ignore
bot_client: Client  = None  # type: ignore

# ── 推送聚合：同一客户多条消息合并为一次推送 ──────────────────────────────────
_pending_alerts: dict[int, dict] = {}   # sender_id → alert_data
_ALERT_DEBOUNCE_SECS = 60               # 最后一条消息后等待 60 秒再推送
_PRIORITY_RANK = {"critical": 3, "urgent": 2, "important": 1, "general": 0}

# ── Priority display labels ────────────────────────────────────────────────────
PRIORITY_EMOJI = {
    "critical":  "🔴🔴",
    "urgent":    "🔴",
    "important": "🟡",
    "general":   "🟢",
}
PRIORITY_LABEL = {
    "critical":  "Critical — handle now",
    "urgent":    "Urgent — handle now",
    "important": "Important — today",
    "general":   "General — can wait",
}


# ══════════════════════════════════════════════════════════════════════════════
# 文件夹管理 & 优先级计算
# ══════════════════════════════════════════════════════════════════════════════

async def load_priority_folders() -> dict[str, set[int]]:
    """读取 Telegram 文件夹，返回 {folder_name: {chat_id, ...}}。"""
    if not config.FOLDER_TIERS:
        return {}

    target_names = set(config.FOLDER_TIERS.keys())

    try:
        result = await user_client.invoke(raw.functions.messages.GetDialogFilters())
    except Exception as e:
        logger.error(f"获取 Telegram 文件夹失败: {e}")
        return {}

    folders: dict[str, set[int]] = {}

    for f in result:
        if not hasattr(f, "title") or f.title not in target_names:
            continue

        peer_ids: set[int] = set()
        all_peers = list(getattr(f, "include_peers", [])) + list(getattr(f, "pinned_peers", []))

        for peer in all_peers:
            if isinstance(peer, raw.types.InputPeerUser):
                peer_ids.add(peer.user_id)
            elif isinstance(peer, raw.types.InputPeerChat):
                peer_ids.add(-peer.chat_id)
            elif isinstance(peer, raw.types.InputPeerChannel):
                peer_ids.add(int(f"-100{peer.channel_id}"))

        folders[f.title] = peer_ids
        tier = config.FOLDER_TIERS.get(f.title, "?")
        logger.info(f"📁 {f.title} ({tier}): {len(peer_ids)} chats")

    missing = target_names - set(folders.keys())
    if missing:
        logger.warning(f"Folders not found (names must match exactly): {missing}")

    return folders


def _get_chat_tier(chat_id: int, sender_id: int) -> str:
    """返回聊天所属的客户等级，未分类返回 'unknown'。"""
    for folder_name, members in _folder_members.items():
        if chat_id in members or sender_id in members:
            return config.FOLDER_TIERS.get(folder_name, "unknown")
    return "unknown"


def _get_chat_folder(chat_id: int, sender_id: int) -> str | None:
    """返回聊天所属的文件夹名称。"""
    for folder_name, members in _folder_members.items():
        if chat_id in members or sender_id in members:
            return folder_name
    return None


def _build_message_url(chat, message_id: int, pyrogram_link: str | None = None) -> str:
    """Build a working deep link to the message."""
    username = getattr(chat, "username", None)
    if username:
        return f"https://t.me/{username}/{message_id}"

    chat_type = getattr(chat, "type", None)

    if chat_type in (ChatType.SUPERGROUP, ChatType.CHANNEL):
        real_id = str(chat.id).replace("-100", "", 1)
        return f"tg://privatepost?channel={real_id}&post={message_id}"

    if chat_type == ChatType.PRIVATE:
        return f"tg://user?id={chat.id}"

    if pyrogram_link:
        return pyrogram_link

    return ""


def _compute_priority(tier: str, content_urgency: str) -> str:
    """用优先级矩阵计算最终优先级。"""
    return config.PRIORITY_MATRIX.get((tier, content_urgency), content_urgency)


# ══════════════════════════════════════════════════════════════════════════════
# 摘要格式化 & 发送
# ══════════════════════════════════════════════════════════════════════════════

def _format_summary(
    messages: dict[str, list[dict]],
    target_date,
    insight: str = "",
) -> list[str]:
    """
    Merge multiple messages from the same client into one priority bucket:
    - merge by sender
    - final client priority = max(priority among all their messages)
    """
    # 1) flatten: attach original priority to each message
    flat_msgs: list[dict] = []
    for p in ALL_PRIORITIES:
        for m in messages.get(p, []):
            if not isinstance(m, dict):
                continue
            mm = dict(m)
            mm["priority"] = p
            flat_msgs.append(mm)

    # 2) merge by sender, track highest priority per client
    # Use sender_id as primary key, fallback to normalized sender_name
    sender_map: dict[str, dict] = {}
    for m in flat_msgs:
        # Normalize sender_name for consistent matching
        sender_name = (m.get("sender_name") or "").strip()
        sender_id = m.get("sender_id")
        chat_id = m.get("chat_id")
        
        # Use sender_id if available, otherwise use normalized name + chat_id for better matching
        if sender_id and sender_id != 0:
            key = f"sender_id_{sender_id}"
        elif sender_name:
            # Normalize: remove extra spaces, convert to lowercase for matching
            # Also include chat_id to handle cases where same name appears in different chats
            normalized_name = sender_name.lower().strip().replace(" ", "")
            if chat_id:
                key = f"sender_name_{normalized_name}_chat_{chat_id}"
            else:
                key = f"sender_name_{normalized_name}"
        else:
            key = "unknown"
            
        p = m.get("priority", "general")
        rank = _PRIORITY_RANK.get(p, 0)

        if key not in sender_map:
            sender_map[key] = {
                **m,
                "priority": p,
                "_summaries": [m.get("summary", "")] if m.get("summary") else [],
            }
        else:
            entry = sender_map[key]
            # take the highest priority
            exist_rank = _PRIORITY_RANK.get(entry.get("priority", "general"), 0)
            if rank > exist_rank:
                entry["priority"] = p
            s_val = m.get("summary", "")
            if s_val:
                entry.setdefault("_summaries", []).append(s_val)
            # keep latest timestamp & jump link
            ts_new = m.get("timestamp")
            ts_old = entry.get("timestamp")
            try:
                if ts_new and (not ts_old or ts_new > ts_old):
                    entry["timestamp"] = ts_new
                    if m.get("message_url"):
                        entry["message_url"] = m["message_url"]
            except Exception:
                pass

    # 3) build merged summary per client, regroup by final priority
    # Dedupe then merge similar intents into one short line
    def _normalize_for_dedup(t: str) -> str:
        if not t:
            return ""
        return " ".join(t.strip().lower().split())

    def _split_into_phrases(s: str) -> list[str]:
        """Split one summary into phrase-like segments (by space; each space-separated part can be a phrase)."""
        if not s or not s.strip():
            return []
        # Split by one or more spaces so "A B" -> ["A", "B"]; merge only very short fragments
        tokens = s.strip().split()
        if not tokens:
            return []
        phrases: list[str] = []
        cur: list[str] = []
        min_len = 6
        for t in tokens:
            cur.append(t)
            chunk = " ".join(cur)
            if len(chunk) >= min_len or t.endswith("。") or t.endswith(".") or t.endswith("，"):
                phrases.append(chunk)
                cur = []
        if cur:
            phrases.append(" ".join(cur))
        return phrases

    _GENERIC_TAIL = ("gratitude and thanks", "greetings.", "no specific request.", "no specific request")

    def _dedupe_within_string(s: str) -> str:
        """Remove duplicate/same-meaning phrases inside a single summary string."""
        phrases = _split_into_phrases(s)
        if len(phrases) <= 1:
            return s.strip()
        kept: list[str] = []
        for p in phrases:
            if not p or not p.strip():
                continue
            pl = p.strip().lower()
            # Skip generic English tail if we already have same meaning in Chinese
            if pl in _GENERIC_TAIL:
                if any(
                    "感谢" in x or "谢谢" in x or "thank" in x or "问候" in x or "无具体" in x or "无实际" in x
                    for x in kept
                ):
                    continue
            is_dup = False
            for existing in kept:
                if _norm_similar(p, existing):
                    is_dup = True
                    break
            if not is_dup:
                kept.append(p)
        return " ".join(kept) if kept else s.strip()

    def _long_common_substring_len(a: str, b: str, min_len: int = 6) -> int:
        """Length of longest common contiguous substring (for semantic overlap)."""
        na, nb = _normalize_for_dedup(a), _normalize_for_dedup(b)
        if len(na) < min_len or len(nb) < min_len:
            return 0
        best = 0
        for i in range(len(na) - min_len + 1):
            for j in range(len(nb) - min_len + 1):
                k = 0
                while i + k < len(na) and j + k < len(nb) and na[i + k] == nb[j + k]:
                    k += 1
                if k > best:
                    best = k
        return best

    def _norm_similar(a: str, b: str, threshold: float = 0.88) -> bool:
        """True if two strings are duplicate/same meaning: one contains the other, high overlap, or long common substring."""
        if not a or not b:
            return False
        na, nb = _normalize_for_dedup(a), _normalize_for_dedup(b)
        if na in nb or nb in na:
            return True
        short, long = (na, nb) if len(na) <= len(nb) else (nb, na)
        # Subsequence: how many chars of short appear in order in long
        i, j = 0, 0
        matches = 0
        while i < len(short) and j < len(long):
            if short[i] == long[j]:
                matches += 1
                i += 1
            j += 1
        if short and (matches / len(short)) >= threshold:
            return True
        # Same meaning but different wording: long common substring (e.g. "对Binance感到失望" in both)
        lcs = _long_common_substring_len(a, b, min_len=6)
        if lcs >= 6 and lcs >= 0.25 * min(len(na), len(nb)):
            return True
        # Same meaning, different order: both contain same key words (e.g. 健康关怀/健康关心+祝福)
        if abs(len(na) - len(nb)) <= 8:
            for pair in (("健康", "祝福"), ("关怀", "祝福"), ("关心", "祝福")):
                if all(p in na for p in pair) and all(p in nb for p in pair):
                    return True
        return False

    def _dedupe_summaries(summaries: list[str]) -> list[str]:
        seen_norm: set[str] = set()
        result: list[str] = []
        for s in summaries:
            if not s or not s.strip():
                continue
            norm = _normalize_for_dedup(s)
            if norm in seen_norm:
                continue
            is_dup = False
            for existing in result:
                en = _normalize_for_dedup(existing)
                if norm != en and (norm in en or en in norm):
                    is_dup = True
                    break
                if _norm_similar(s, existing):
                    is_dup = True
                    break
            if is_dup:
                continue
            seen_norm.add(norm)
            result.append(s.strip())
        return result

    # Group similar non-urgent intents into one phrase; keep specific/business items
    # Include Chinese keywords so we don't output both Chinese line + English phrase for same meaning
    _GRATITUDE = (
        "gratitude", "thank", "thanks", "appreciation", "affection", "like you", "love you", "blessing",
        "感谢", "谢谢", "感激", "爱心", "亲近", "客户表达感谢", "回复感谢", "表达感谢", "爱心表情", "亲近感",
    )
    _GREETINGS = (
        "greeting", "hello", "hi", "good morning", "evening", "new year", "daily", "simple greeting",
        "问候", "日常问候", "早上好", "晚上好", "发送问候",
    )
    _NO_REQUEST = (
        "without specific", "no specific", "no actual", "brief reply", "no problem", "np.", "np ",
        "无具体诉求", "无实际诉求", "无具体业务", "简短回复", "简单确认", "简短确认", "无具体", "无实际",
    )

    # If text clearly has business/specific content, keep as specific even if it also has thanks/greeting
    _SPECIFIC_HINTS = (
        "会议", "预约", "申诉", "折扣", "活动", "视频", "binance", "meeting", "discount", "complaint",
        "vip", "升级", "交易", "注册", "充值", "topic", "制作", "发布", "建议", "安排",
    )

    def _intent_group(text: str) -> str:
        t = _normalize_for_dedup(text)
        if any(h in t for h in _SPECIFIC_HINTS):
            return "specific"
        if any(k in t for k in _GRATITUDE):
            return "gratitude"
        if any(k in t for k in _GREETINGS):
            return "greetings"
        if any(k in t for k in _NO_REQUEST):
            return "no_request"
        if "concern" in t and ("health" in t or "doctor" in t or "rest" in t):
            return "concern_health"
        if "problem" in t and ("binance" in t or "other party" in t or "from the" in t):
            return "problem_other"
        if "heart" in t or "emoji" in t or "❤" in t:
            return "gratitude"
        if "closeness" in t or "client manager" in t or "big sister" in t:
            return "gratitude"
        return "specific"

    def _merge_to_one_line(summaries: list[str], total_msgs: int) -> str:
        if not summaries:
            return ""
        deduped = _dedupe_summaries(summaries)
        specific: list[str] = []
        has_gratitude = False
        has_greetings = False
        has_no_request = False
        has_concern = False
        has_problem = False
        for s in deduped:
            g = _intent_group(s)
            if g == "specific":
                specific.append(s)
            elif g == "gratitude":
                has_gratitude = True
            elif g == "greetings":
                has_greetings = True
            elif g == "no_request":
                has_no_request = True
            elif g == "concern_health":
                has_concern = True
            elif g == "problem_other":
                has_problem = True
        parts: list[str] = []
        if specific:
            # keep first 1–2 specific items; skip second if same meaning as first
            parts.append(specific[0])
            if len(specific) > 1:
                second = specific[1]
                if not _norm_similar(second, specific[0]):
                    if len(second) > 60:
                        second = second[:57] + "..."
                    parts.append(second)
        parts_joined = " ".join(parts)
        parts_lower = parts_joined.lower()
        if has_problem and "problem" not in parts_lower:
            parts.append("Mentions issue possibly from Binance or other party.")
        if has_concern and "concern" not in parts_lower:
            parts.append("Health concern and well-wishes.")
        if has_gratitude and "感谢" not in parts_joined and "thank" not in parts_lower:
            parts.append("Gratitude and thanks.")
        if has_greetings and "问候" not in parts_joined and "greeting" not in parts_lower:
            parts.append("Greetings.")
        if has_no_request and not specific and "无具体" not in parts_joined and "no specific" not in parts_lower:
            parts.append("No specific request.")
        if not parts:
            parts.append(deduped[0][:80] + ("..." if len(deduped[0]) > 80 else ""))
        one = " ".join(parts)
        one = _dedupe_within_string(one)  # remove any remaining same-meaning phrases in final line
        if total_msgs > 1:
            return f"[{total_msgs} msgs] {one}"
        return one

    merged: dict[str, list[dict]] = {p: [] for p in ALL_PRIORITIES}
    for entry in sender_map.values():
        raw = entry.get("_summaries", [])
        # Remove duplicate phrases inside each summary string (e.g. Claude returning two similar sentences)
        raw = [_dedupe_within_string(x) for x in raw if x and x.strip()]
        total_msgs = len(raw)
        entry["summary"] = _merge_to_one_line(raw, total_msgs)
        p = entry.get("priority", "general")
        merged.setdefault(p, []).append(entry)

    counts = {p: len(merged.get(p, [])) for p in ALL_PRIORITIES}
    total  = sum(counts.values())

    header = (
        f"📊 <b>Message Summary — {target_date}</b>\n"
        f"Total <b>{total}</b> clients  "
        f"🔴🔴{counts['critical']}  🔴{counts['urgent']}  "
        f"🟡{counts['important']}  🟢{counts['general']}"
    )

    if total == 0:
        return [header + "\n\nNo messages recorded today."]

    def _section(title: str, msgs: list[dict], limit: int = 10) -> str:
        if not msgs:
            return ""
        lines = [f"\n{title}", "─" * 22]
        for idx, m in enumerate(msgs[:limit]):
            ts = ""
            try:
                ts = datetime.fromisoformat(m["timestamp"]).strftime("%H:%M")
            except Exception:
                pass
            url      = m.get("message_url") or ""
            link     = f'<a href="{url}">Open</a>' if url else ""
            tier_tag = config.TIER_LABELS.get(m.get("tier", "unknown"), "")
            lines.append(
                f"• <b>{m['sender_name']}</b> <i>{tier_tag}</i> ⏰{ts} {link}\n"
                f"  {m.get('summary','')}"
            )
            # blank line between clients for readability
            if idx != min(len(msgs), limit) - 1:
                lines.append("")
        if len(msgs) > limit:
            lines.append(f"  … {len(msgs) - limit} more clients")
        return "\n".join(lines)

    parts = [
        header,
        _section("🔴🔴 <b>Critical — handle now</b>",   merged.get("critical", []),  limit=10),
        _section("🔴 <b>Urgent — handle now</b>",       merged.get("urgent", []),    limit=10),
        _section("🟡 <b>Important — today</b>",         merged.get("important", []), limit=10),
        _section("🟢 <b>General — can wait</b>",        merged.get("general", []),   limit=5),
    ]
    # Only show insight if there are urgent/important/critical messages
    has_urgent = (counts.get("critical", 0) + counts.get("urgent", 0) + counts.get("important", 0)) > 0
    if insight and has_urgent:
        parts.append(f"\n💡 <b>Today's suggestions</b>\n{insight}")

    full = "\n".join(p for p in parts if p)

    chunks, buf, buf_len = [], [], 0
    for line in full.split("\n"):
        if buf_len + len(line) + 1 > 4000 and buf:
            chunks.append("\n".join(buf))
            buf, buf_len = [], 0
        buf.append(line)
        buf_len += len(line) + 1
    if buf:
        chunks.append("\n".join(buf))
    return chunks or [header]


async def _send_summary(target_date: date | None = None) -> None:
    if target_date is None:
        target_date = date.today()
    msgs    = await get_messages_by_date(target_date)
    insight = await generate_daily_insight(msgs)
    for chunk in _format_summary(msgs, target_date, insight):
        await bot_client.send_message(
            config.ADMIN_USER_ID, chunk,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


# ══════════════════════════════════════════════════════════════════════════════
# 用户客户端 — 消息监控
# ══════════════════════════════════════════════════════════════════════════════



def _safe_message_text(msg) -> str:
    """Get message text as str, avoiding encoding errors from Telegram."""
    try:
        t = getattr(msg, "text", None)
        if t is None:
            return ""
        if isinstance(t, str):
            return t
        if isinstance(t, bytes):
            return t.decode("utf-8", errors="replace")
        return str(t)
    except Exception:
        return ""


async def scan_recent_messages(hours: int = 48) -> int:
    """Scan recent unread messages in folder contacts and store into DB."""
    cutoff = datetime.utcnow() - timedelta(hours=hours)
    total  = 0
    all_folder_ids = {cid for members in _folder_members.values() for cid in members}
    if not all_folder_ids:
        return 0

    logger.info(f"🔍 Scanning folder contacts with unread messages in the past {hours} hours...")
    async for dialog in user_client.get_dialogs():
        chat   = dialog.chat
        unread = getattr(dialog, 'unread_messages_count', 0)
        # 只处理文件夹内且有未读消息的对话
        if chat.id not in all_folder_ids:
            continue
        if not unread:
            continue
        chat_label = getattr(chat, "title", None) or getattr(chat, "id", "?")
        try:
            limit = min(unread + 5, 50)
            async for msg in user_client.get_chat_history(chat.id, limit=limit):
                text = _safe_message_text(msg)
                if not text.strip():
                    continue
                if msg.from_user and msg.from_user.id == config.ADMIN_USER_ID:
                    continue
                msg_date = msg.date.replace(tzinfo=None) if msg.date and msg.date.tzinfo else msg.date
                if msg_date and msg_date < cutoff:
                    break
                sender_id   = msg.from_user.id if msg.from_user else 0
                sender_name = (getattr(msg.from_user, "full_name", None) or getattr(msg.from_user, "first_name", None) or "Unknown") if msg.from_user else "Unknown"
                chat_title  = getattr(chat, "title", None) or sender_name
                tier        = _get_chat_tier(chat.id, sender_id)
                analysis    = await analyze_message(text=text, sender_name=sender_name, chat_title=chat_title, tier=tier)
                final_priority = _compute_priority(tier, analysis.get("priority", "general"))
                await save_message(
                    message_id=msg.id, chat_id=chat.id, chat_title=chat_title,
                    chat_username=getattr(chat, "username", None),
                    sender_id=sender_id, sender_name=sender_name, text=text,
                    priority=final_priority, category=analysis.get("category", ""),
                    summary=analysis.get("summary", text[:40]),
                    key_points=analysis.get("key_points", []),
                    tier=tier, content_urgency=analysis.get("priority", "general"),
                    is_vip=False, message_url=_build_message_url(chat, msg.id, msg.link),
                    timestamp=msg.date or datetime.now(tz=timezone.utc),
                )
                total += 1
                await asyncio.sleep(0.3)
        except Exception as e:
            logger.warning(f"Failed to scan {chat_label}: {e}")

    logger.info(f"🔍 Scan finished, processed {total} messages")
    return total


async def process_unread_messages() -> int:
    """On startup, scan all unread messages (last 48h), analyze and store into DB."""
    cutoff = datetime.utcnow() - timedelta(hours=48)  # naive UTC
    total  = 0

    logger.info("📬 Scanning unread messages...")
    try:
        async for dialog in user_client.get_dialogs():
            unread = getattr(dialog, 'unread_messages_count', 0)
            if not unread:
                continue
            chat = dialog.chat
            if config.MONITORED_CHATS and chat.id not in config.MONITORED_CHATS:
                continue
            # 只扫描已配置文件夹中的对话（私聊/群组 ID 直接匹配）
            if _folder_members:
                all_folder_ids = {cid for members in _folder_members.values() for cid in members}
                if chat.id not in all_folder_ids:
                    continue
            limit = min(unread, 50)
            chat_label = getattr(chat, "title", None) or getattr(chat, "id", "?")
            try:
                async for msg in user_client.get_chat_history(chat.id, limit=limit):
                    text = _safe_message_text(msg)
                    if not text.strip():
                        continue
                    if msg.from_user and msg.from_user.id == config.ADMIN_USER_ID:
                        continue
                    msg_date = msg.date.replace(tzinfo=None) if msg.date and msg.date.tzinfo else msg.date
                    if msg_date and msg_date < cutoff:
                        break
                    sender_id   = msg.from_user.id if msg.from_user else 0
                    sender_name = (getattr(msg.from_user, "full_name", None) or getattr(msg.from_user, "first_name", None) or "Unknown") if msg.from_user else "Unknown"
                    chat_title  = chat.title or sender_name
                    tier        = _get_chat_tier(chat.id, sender_id)
                    analysis    = await analyze_message(
                        text=text, sender_name=sender_name,
                        chat_title=chat_title, tier=tier)
                    content_urgency = analysis.get("priority", "general")
                    final_priority  = _compute_priority(tier, content_urgency)
                    await save_message(
                        message_id=msg.id, chat_id=chat.id,
                        chat_title=chat_title,
                        chat_username=getattr(chat, "username", None),
                        sender_id=sender_id, sender_name=sender_name,
                        text=text, priority=final_priority,
                        category=analysis.get("category", ""),
                        summary=analysis.get("summary", text[:40]),
                        key_points=analysis.get("key_points", []),
                        tier=tier, content_urgency=content_urgency,
                        is_vip=False, message_url=_build_message_url(chat, msg.id, msg.link),
                        timestamp=msg.date or datetime.now(tz=timezone.utc),
                    )
                    total += 1
                    logger.info(
                        f"  [unread] {chat_title} | {sender_name}: {final_priority}"
                    )
                    await asyncio.sleep(0.3)
            except Exception as e:
                logger.warning(f"Failed to fetch unread messages for {chat_label}: {e}")
    except Exception as e:
        logger.warning(f"Failed to scan unread messages: {e}")

    logger.info(f"📬 Unread messages scan finished, processed {total} messages")
    return total

async def on_user_message(client: Client, message: Message) -> None:
    chat   = message.chat
    sender = message.from_user
    text   = (message.text or "").strip()

    if not text:
        return
    if config.MONITORED_CHATS and chat.id not in config.MONITORED_CHATS:
        return
    # 只处理已配置文件夹中的对话（私聊/群组 ID 直接匹配）
    if _folder_members:
        all_folder_ids = {cid for members in _folder_members.values() for cid in members}
        if chat.id not in all_folder_ids:
            return
    if sender and sender.id == config.ADMIN_USER_ID:
        return

    sender_id   = sender.id if sender else 0
    sender_name = (getattr(sender, "full_name", None) or getattr(sender, "first_name", None) or "Unknown") if sender else "Unknown"
    chat_title  = chat.title or sender_name
    message_url = _build_message_url(chat, message.id, message.link)
    timestamp   = message.date or datetime.now(tz=timezone.utc)

    # ── Tier detection ─────────────────────────────────────────────────────────
    tier        = _get_chat_tier(chat.id, sender_id)
    folder_name = _get_chat_folder(chat.id, sender_id)
    tier_label  = config.TIER_LABELS.get(tier, "Unclassified")

    logger.info(f"[{tier_label}] {chat_title} | {sender_name}: {text[:60]}")

    # ── Claude analyzes content urgency ───────────────────────────────────────
    analysis       = await analyze_message(text=text, sender_name=sender_name,
                                           chat_title=chat_title, tier=tier)
    content_urgency = analysis.get("priority", "general")
    category        = analysis.get("category", "")
    summary         = analysis.get("summary", text[:40])
    key_pts         = analysis.get("key_points", [])

    # ── Compute final priority via matrix ─────────────────────────────────────
    final_priority = _compute_priority(tier, content_urgency)

    logger.info(
        f"  → 等级:{tier_label} × 内容:{content_urgency} = 最终:{final_priority}"
    )

    # ── Save to database ──────────────────────────────────────────────────────
    await save_message(
        message_id=message.id,
        chat_id=chat.id,
        chat_title=chat_title,
        chat_username=getattr(chat, "username", None),
        sender_id=sender_id,
        sender_name=sender_name,
        text=text,
        priority=final_priority,
        category=category,
        summary=summary,
        key_points=key_pts,
        tier=tier,
        content_urgency=content_urgency,
        message_url=message_url,
        timestamp=timestamp,
    )

    # ── Aggregate alerts for critical / urgent messages (merge by client) ────
    if final_priority in ("critical", "urgent"):
        ts_str = timestamp.strftime("%H:%M") if hasattr(timestamp, "strftime") else ""
        msg_entry = {"category": category, "summary": summary, "ts": ts_str, "url": message_url}

        if sender_id in _pending_alerts:
            # 取消旧定时器，更新优先级（取最高），追加消息
            _pending_alerts[sender_id]["task"].cancel()
            existing = _pending_alerts[sender_id]
            if _PRIORITY_RANK.get(final_priority, 0) > _PRIORITY_RANK.get(existing["priority"], 0):
                existing["priority"] = final_priority
            existing["messages"].append(msg_entry)
        else:
            _pending_alerts[sender_id] = {
                "sender_name": sender_name, "tier_label": tier_label,
                "folder_name": folder_name, "chat_title": chat_title,
                "priority": final_priority, "messages": [msg_entry],
            }

        async def _flush(sid: int) -> None:
            await asyncio.sleep(_ALERT_DEBOUNCE_SECS)
            data = _pending_alerts.pop(sid, None)
            if not data:
                return
            p       = data["priority"]
            msgs    = data["messages"]
            ts_vals = [m["ts"] for m in msgs if m.get("ts")]
            ts_line = (
                f"⏰ {ts_vals[-1]}–{ts_vals[0]}"
                if len(ts_vals) > 1
                else f"⏰ {ts_vals[0]}" if ts_vals else ""
            )
            count   = f" (total {len(msgs)} messages)" if len(msgs) > 1 else ""
            folder_line = f"📁 {data['folder_name']}\n" if data.get("folder_name") else ""
            body = "\n\n".join(
                f"• [{m.get('category','')}] {m.get('summary','')}"
                + (f' <a href="{m["url"]}">Open</a>' if m.get("url") else "")
                for m in msgs
            )
            alert = (
                f"{PRIORITY_EMOJI[p]} <b>{PRIORITY_LABEL[p]}</b>{count}\n\n"
                f"👤 <b>{data['sender_name']}</b>  <i>{data['tier_label']}</i>\n"
                f"💬 {data['chat_title']}\n"
                f"{folder_line}"
                f"{ts_line}\n\n"
                f"{body}"
            )
            try:
                await bot_client.send_message(
                    config.ADMIN_USER_ID, alert,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            except Exception as e:
                logger.error(f"聚合推送失败: {e}")

        task = asyncio.create_task(_flush(sender_id))
        _pending_alerts[sender_id]["task"] = task


# ══════════════════════════════════════════════════════════════════════════════
# Bot 客户端 — HTTP API 轮询命令处理
# ══════════════════════════════════════════════════════════════════════════════

_BOT_API = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}"


async def _bot_reply(chat_id: int, text: str) -> None:
    async with aiohttp.ClientSession() as session:
        await session.post(f"{_BOT_API}/sendMessage", json={
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        })


async def _handle_command(chat_id: int, from_id: int, text: str) -> None:
    global _folder_members
    if from_id != config.ADMIN_USER_ID:
        return

    cmd = text.split()[0].lstrip("/").split("@")[0].lower()
    args = text.split()[1:] if len(text.split()) > 1 else []

    if cmd == "summary":
        await _bot_reply(chat_id, "⏳ Scanning messages in the last 48 hours, please wait…")
        await scan_recent_messages(hours=48)
        msgs_today = await get_messages_by_date(date.today())
        msgs_yest  = await get_messages_by_date(date.today() - timedelta(days=1))
        merged = {p: msgs_today.get(p, []) + msgs_yest.get(p, []) for p in ALL_PRIORITIES}
        target_label = f"{date.today() - timedelta(days=1)} ~ {date.today()}"
        insight = await generate_daily_insight(merged)
        for chunk in _format_summary(merged, target_label, insight):
            await _bot_reply(chat_id, chunk)

    elif cmd == "stats":
        s = await get_today_stats()
        await _bot_reply(
            chat_id,
            f"📈 <b>Today's Stats</b>\n\n"
            f"Total messages: <b>{s.get('total', 0)}</b>\n"
            f"🔴🔴 Critical: {s.get('critical', 0)}\n"
            f"🔴 Urgent: {s.get('urgent', 0)}\n"
            f"🟡 Important: {s.get('important', 0)}\n"
            f"🟢 General: {s.get('general', 0)}\n\n"
            f"Monitored chats: {s.get('chats', 0)}\n"
            f"Active senders: {s.get('senders', 0)}"
        )

    elif cmd == "folders":
        if not _folder_members:
            await _bot_reply(chat_id, "📁 No folder data yet, send /reloadfolders to load.")
            return
        lines = ["📁 <b>Folders → Client tiers</b>\n"]
        for folder_name, tier in config.FOLDER_TIERS.items():
            members = _folder_members.get(folder_name, set())
            tier_label = config.TIER_LABELS.get(tier, tier)
            status = f"{len(members)} chats" if members else "⚠️ Not found"
            lines.append(f"• <b>{folder_name}</b> → {tier_label}: {status}")
        lines += [
            "\n<b>Priority Matrix</b>",
            "50% VIP × urgent = 🔴🔴  |  50% × important = 🔴",
            "NEW × urgent = 🔴  |  40% × urgent = 🟡",
            "30%/KOL × urgent = 🟡  |  others = 🟢",
        ]
        await _bot_reply(chat_id, "\n".join(lines))

    elif cmd == "reloadfolders":
        await _bot_reply(chat_id, "⏳ Reloading folders…")
        _folder_members = await load_priority_folders()
        lines = ["✅ <b>Folders reloaded</b>\n"]
        for folder_name, tier in config.FOLDER_TIERS.items():
            members = _folder_members.get(folder_name, set())
            tier_label = config.TIER_LABELS.get(tier, tier)
            status = f"{len(members)} chats" if members else "⚠️ Not found"
            lines.append(f"• <b>{folder_name}</b> → {tier_label}: {status}")
        await _bot_reply(chat_id, "\n".join(lines))

    elif cmd == "run":
        await _bot_reply(
            chat_id,
            "📌 <b>Run Bot (new terminal)</b>\n\n"
            "Start:\n"
            '<code>cd "/Users/maximax/Vibe coding/tg-affiliate-bot" &amp;&amp; source venv/bin/activate &amp;&amp; unset http_proxy https_proxy ALL_PROXY &amp;&amp; python3 bot.py</code>\n\n'
            "Stop: press <b>Ctrl+C</b> in the terminal running the bot"
        )

    elif cmd == "help":
        await _bot_reply(
            chat_id,
            "🤖 <b>Affiliate Manager Bot</b>\n\n"
            "<b>Message commands</b>\n"
            "/summary — summary for the last 48h\n"
            "/summary yesterday — summary for yesterday only\n"
            "/stats — today's stats\n\n"
            "<b>Folder commands</b>\n"
            "/folders — show folder mapping &amp; priority matrix\n"
            "/reloadfolders — reload folder members\n\n"
            "<b>Priority levels</b>\n"
            "🔴🔴 Critical — 50% VIP × urgent content\n"
            "🔴 Urgent — 50% × important / NEW × urgent\n"
            "🟡 Important — 40% × urgent / 30%·KOL × urgent\n"
            "🟢 General — all other cases\n\n"
            "发送 <b>/run</b> 查看启动与停止指令"
        )


async def poll_bot_commands() -> None:
    """Long-poll Bot commands via HTTP API, bypassing MTProto issues in bot_client."""
    offset = 0
    logger.info("🔄 Bot command polling started (HTTP API)")
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                async with session.get(
                    f"{_BOT_API}/getUpdates",
                    params={"offset": offset, "timeout": 30, "allowed_updates": ["message"]},
                    timeout=aiohttp.ClientTimeout(total=40),
                ) as resp:
                    data = await resp.json()
                    for update in data.get("result", []):
                        offset = update["update_id"] + 1
                        msg = update.get("message", {})
                        text = msg.get("text", "")
                        if text.startswith("/"):
                            chat_id = msg["chat"]["id"]
                            from_id = msg.get("from", {}).get("id", 0)
                            logger.info(f"[command] {text} from {from_id}")
                            asyncio.create_task(_handle_command(chat_id, from_id, text))
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"Command polling error: {e}")
                await asyncio.sleep(5)


# ══════════════════════════════════════════════════════════════════════════════
# 主程序
# ══════════════════════════════════════════════════════════════════════════════

async def main() -> None:
    config.validate()

    global _folder_members, user_client, bot_client

    # Create clients inside main() so they bind to this event loop (prevents "Future attached to different loop")
    user_client = Client("user_session", api_id=config.API_ID, api_hash=config.API_HASH)
    bot_client  = Client("bot_session",  api_id=config.API_ID, api_hash=config.API_HASH,
                         bot_token=config.TELEGRAM_BOT_TOKEN)

    # Register message handler programmatically (replaces @decorator which would bind to wrong loop)
    user_client.add_handler(MessageHandler(
        on_user_message,
        (filters.private | filters.group | filters.channel) & filters.text & ~filters.service,
    ))

    await init_db()
    logger.info("Database initialized")

    token = (config.TELEGRAM_BOT_TOKEN or "").strip()
    if len(token) < 40:
        logger.error(
            f"TELEGRAM_BOT_TOKEN looks wrong (length={len(token)}). "
            "Check .env in the project folder: /Users/maximax/tg-affiliate-bot/.env"
        )
        raise ValueError("Invalid TELEGRAM_BOT_TOKEN")
    logger.info("Bot token loaded (length %d), starting clients…", len(token))

    logger.info("Scheduled summaries are disabled, use /summary to trigger manually")

    await user_client.start()
    await bot_client.start()

    # Load folders
    _folder_members = await load_priority_folders()

    # Backfill unread messages before startup
    unread_count = await process_unread_messages()

    # Startup notification
    monitor_info = (
        f"Monitored chats: {config.MONITORED_CHATS}" if config.MONITORED_CHATS
        else "Monitoring: all groups + private chats"
    )
    gmt8 = [(h + 8) % 24 for h in config.SUMMARY_HOURS]
    folder_lines = []
    for folder_name, tier in config.FOLDER_TIERS.items():
        count      = len(_folder_members.get(folder_name, set()))
        tier_label = config.TIER_LABELS.get(tier, tier)
        status     = f"{count} chats" if count else "⚠️ Not found"
        folder_lines.append(f"  {folder_name} ({tier_label}): {status}")

    try:
        await bot_client.send_message(
            config.ADMIN_USER_ID,
            f"✅ <b>Userbot started</b>\n\n"
            f"{monitor_info}\n\n"
            f"📁 <b>Folder configuration</b>\n"
            + "\n".join(folder_lines)
            + f"\n\n⏰ Summaries (GMT+8): {gmt8}\n"
            f"Send /help to see command list",
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        logger.warning(f"Failed to send startup notification: {e}")

    logger.info("🚀 Userbot is running, press Ctrl+C to stop")
    poll_task = asyncio.create_task(poll_bot_commands())
    try:
        await idle()
    finally:
        poll_task.cancel()

    await user_client.stop()
    await bot_client.stop()


if __name__ == "__main__":
    import sys
    import time
    import sqlite3
    while True:
        try:
            asyncio.run(main())
            break  # clean exit (Ctrl+C or idle() returned normally)
        except (KeyboardInterrupt, SystemExit):
            logger.info("Bot stopped by user.")
            break
        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower():
                logger.error(
                    "Database is locked. Another bot process is running. "
                    "Stop it first: run 'lsof *.session*' then 'kill -9 <PID>'."
                )
                sys.exit(1)
            logger.exception(f"Bot crashed: {e}")
            logger.info("Restarting in 10 seconds…")
            time.sleep(10)
        except Exception as e:
            err_msg = str(e).upper()
            if "USER_DEACTIVATED" in err_msg or "401" in err_msg:
                logger.error(
                    "Telegram says: account or bot was deleted/deactivated. "
                    "Fix: Get a new bot token from @BotFather and update TELEGRAM_BOT_TOKEN in .env"
                )
                sys.exit(1)
            if "ACCESS_TOKEN_EXPIRED" in err_msg or "TOKEN" in err_msg and "EXPIRED" in err_msg:
                import os as _os
                _dir = _os.path.dirname(_os.path.abspath(__file__))
                for f in ("bot_session.session", "bot_session.session-journal"):
                    path = _os.path.join(_dir, f)
                    try:
                        _os.remove(path)
                        logger.info(f"Removed old session file: {f}")
                    except FileNotFoundError:
                        pass
                    except Exception:
                        pass
                logger.error(
                    "Bot token has expired. Old bot session files were removed. "
                    "Put the NEW token in .env as TELEGRAM_BOT_TOKEN and run again."
                )
                sys.exit(1)
            logger.exception(f"Bot crashed: {e}")
            logger.info("Restarting in 10 seconds…")
            time.sleep(10)
