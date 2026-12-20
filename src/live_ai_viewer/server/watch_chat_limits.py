"""Character limits shared by direct API replies and their trial previews."""

SANDBOX_CHAT_LIMIT = 20
DEFAULT_CHAT_LIMIT = 40
CHAT_TRUNCATED = "弹幕超过 {limit} 字，已按 {limit} 字上限截断。"


def effective_chat_limit(room_limit: int, auto_chat: bool) -> int:
    """Keep the verified room limit for local replies and cap real sends at 40."""
    if room_limit <= 0:
        return DEFAULT_CHAT_LIMIT
    return min(DEFAULT_CHAT_LIMIT, room_limit) if auto_chat else room_limit


def limit_chat_text(text: str, room_limit: int, auto_chat: bool) -> tuple[str, str]:
    """Clip a checked reply; the warning always names its effective limit."""
    limit = effective_chat_limit(room_limit, auto_chat)
    warning = CHAT_TRUNCATED.format(limit=limit) if len(text) > limit else ""
    return text[:limit].strip(), warning
