"""Character limits shared by direct API replies and their trial previews."""

SANDBOX_CHAT_LIMIT = 20
DEFAULT_CHAT_LIMIT = 40
LOCAL_CHAT_MAX_LIMIT = 160
CHAT_TRUNCATED = "弹幕超过 {limit} 字，已按 {limit} 字上限截断。"


def effective_chat_limit(room_limit: int, auto_chat: bool) -> int:
    """Cap local replies at 160 chars and real sends at 40 chars."""
    if room_limit <= 0:
        return DEFAULT_CHAT_LIMIT
    cap = DEFAULT_CHAT_LIMIT if auto_chat else LOCAL_CHAT_MAX_LIMIT
    return min(cap, room_limit)


def limit_chat_text(text: str, room_limit: int, auto_chat: bool) -> tuple[str, str]:
    """Clip a checked reply; the warning always names its effective limit."""
    limit = effective_chat_limit(room_limit, auto_chat)
    warning = CHAT_TRUNCATED.format(limit=limit) if len(text) > limit else ""
    return text[:limit].strip(), warning
