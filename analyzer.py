from __future__ import annotations
"""
Claude (Anthropic) AI 消息分析模块。
"""
import json
import logging
import anthropic
from config import ANTHROPIC_API_KEY, CLAUDE_MODEL, TIER_LABELS

logger = logging.getLogger(__name__)

_client = anthropic.AsyncAnthropic(api_key=ANTHROPIC_API_KEY)

_CLASSIFY_SYSTEM = """你是 Binance Affiliate Manager 的消息分析助手。

你的任务是判断消息的**内容紧急度**（不是最终优先级，最终优先级由系统结合客户等级自动计算）。

🔴 urgent（内容紧急）：
- new KOL refer / KOL application / Buid（建设项目相关）
- approve affiliate / pending approval（待审批）
- urgent / crisis / complaint / 投诉 / 求助
- how to join affiliate（新客户咨询加入）
- can't log in / account locked / login issue（账号问题）

🟡 important（内容重要）：
- downgraded / commission was down（佣金降级）
- campaign / promotion / event（活动）
- partnership / collaboration / deal / followup（合作跟进）
- commission / rebate / payment issue / payback（佣金结算）

🟢 general（一般内容）：
- thank you / thanks / gratitude / appreciation / 感谢 / 谢谢
- greetings / hello / hi / good morning / good evening / 问候
- how to / guide / tutorial（教程类）
- feature / function / product question（产品问题）
- why didn't receive / allocation / airdrop（资产类FAQ）
- 已有标准答案的常规问题

输出规则：只返回合法 JSON，不要任何其他文字或 markdown。
JSON 格式：
{"priority": "urgent|important|general", "category": "类别（4-8字中文）", "summary": "核心诉求（30字内）", "key_points": ["要点1", "要点2"]}"""


async def analyze_message(
    text: str,
    sender_name: str,
    chat_title: str,
    tier: str = "unknown",
) -> dict:
    tier_label = TIER_LABELS.get(tier, "未分类客户")
    user_content = (
        f"客户等级：{tier_label}\n"
        f"来源：{chat_title}\n"
        f"发信人：{sender_name}\n\n"
        f"消息内容：\n{text[:800]}"
    )

    try:
        response = await _client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=300,
            system=_CLASSIFY_SYSTEM,
            messages=[{"role": "user", "content": user_content}],
        )
        result_text = response.content[0].text or ""
        return _parse_json(result_text)

    except Exception as e:
        logger.warning(f"Claude analysis failed, fallback to keyword matching: {e}")
        return _keyword_fallback(text)


_INSIGHT_SYSTEM = """You are an assistant for a Binance Affiliate Manager. Your job is to review incoming messages and generate structured, actionable responses for each contact or task.

The manager's responsibilities include:
- Onboarding new KOLs, brokers, institutions, and affiliate networks onto the Binance Affiliate Program
- Helping affiliates grow by optimizing commission structures and incentivizing them to invite new traders
- Handling commission complaints and disputes
- Maintaining KOL relationships and answering product-related questions
- Reviewing and processing affiliate applications

For each message, output EXACTLY this format:

**[Contact Name]**
- 📋 Summary: (1 sentence on what they want)
- ✅ Action Items:
  1. [Action] — e.g., Check with internal team / Check with product team / Check the data / Check the application / Reply directly
- 💬 Suggested Reply:
[A professional, friendly reply the manager can copy-paste and send directly]

Common action types:
- "Check with internal team" – approval, policy, or escalation issues
- "Check with product team" – platform bugs, feature questions, or tool issues
- "Check the data" – commission discrepancies, missing payouts, or performance queries
- "Check the application" – new affiliate/KOL onboarding requests
- "Reply directly" – when the answer is straightforward

Rules:
- Always output in English
- Be specific, not generic
- Only include urgent/important contacts (skip general greetings)
- Prioritize by urgency (critical first, then urgent, then important)"""


async def generate_daily_insight(messages_by_priority: dict) -> str:
    # Only generate insights for critical and urgent messages, skip purely non-urgent ones
    priority_order = ["critical", "urgent"]
    emoji_map = {"critical": "🔴🔴", "urgent": "🔴"}

    seen_senders: set = set()
    lines = []
    for priority in priority_order:
        for m in messages_by_priority.get(priority, [])[:5]:
            sender = m.get("sender_name", "Unknown")
            if sender in seen_senders:
                continue
            seen_senders.add(sender)
            emoji = emoji_map[priority]
            lines.append(
                f"{emoji} Contact: {sender} | Category: {m.get('category', '')} | "
                f"Message summary: {m.get('summary', '')}"
            )

    if not lines:
        return ""

    user_content = (
        f"Here are today's pending messages from affiliate contacts:\n\n"
        + "\n".join(lines)
        + "\n\nPlease provide structured action items for each contact."
    )

    try:
        response = await _client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=1500,
            system=_INSIGHT_SYSTEM,
            messages=[{"role": "user", "content": user_content}],
        )
        return response.content[0].text or ""
    except Exception as e:
        logger.warning(f"Insight generation failed: {e}")
        return ""


def _parse_json(text: str) -> dict:
    start = text.find("{")
    end   = text.rfind("}") + 1
    if start != -1 and end > start:
        return json.loads(text[start:end])
    raise ValueError(f"No JSON in: {text[:100]}")


def _keyword_fallback(text: str) -> dict:
    t = text.lower()
    
    # Check for thank you / greetings first - always general
    thank_you_kw = ["thank you", "thanks", "gratitude", "appreciation", "感谢", "谢谢", 
                    "like you", "love you", "greetings", "hello", "hi", "good morning", "good evening"]
    if any(k in t for k in thank_you_kw):
        return {"priority": "general", "category": "Gratitude", "summary": text[:40], "key_points": []}
    
    urgent_kw    = ["urgent", "crisis", "complaint", "投诉", "kol", "refer",
                    "approve", "pending", "login issue", "account locked", "can't log in"]
    important_kw = ["commission", "rebate", "payment", "campaign", "promotion",
                    "partnership", "collaboration", "deal", "followup", "downgraded", "佣金"]

    if any(k in t for k in urgent_kw):
        return {"priority": "urgent",    "category": "紧急事项", "summary": text[:40], "key_points": []}
    elif any(k in t for k in important_kw):
        return {"priority": "important", "category": "业务咨询", "summary": text[:40], "key_points": []}
    else:
        return {"priority": "general",   "category": "一般咨询", "summary": text[:40], "key_points": []}
