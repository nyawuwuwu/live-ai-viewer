"""Envelope bounds including base64 and fixed metadata, shared across both RPC edges."""


def agent_output_limit(tool_name: str) -> int:
    if tool_name == "get_latest_audio_clip":
        return 3_000_000
    if tool_name == "get_latest_frame":
        return 720_000
    return 65_536
