"""Optional visible console tee for companion CLIs; preserves raw JSONL on stdout."""
from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import time
from pathlib import Path


def _stamp() -> str:
    return f"[{time.strftime('%H:%M:%S')}]"


def _clip(text: object, limit: int = 36) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def _parse_json_obj(value: object) -> dict | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    # Antigravity may append a trailing "[Resource offloaded to file:///...]" line.
    if "\n[Resource offloaded" in stripped:
        stripped = stripped.split("\n[Resource offloaded", 1)[0].strip()
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _format_agy_tool_active(tool_label: str, params: dict) -> str:
    args = _parse_json_obj(params.get("Arguments")) or _parse_json_obj(params) or {}
    if tool_label == "watch_live":
        after = args.get("after", 0)
        wait = args.get("wait_seconds", args.get("wait", 0))
        return f"\n{_stamp()} [拉取直播] watch_live(after={after}, wait={wait})\n"
    if tool_label == "reply_to_live":
        return f"\n{_stamp()} [准备回复] 「{_clip(args.get('text', ''), 60)}」\n"
    if tool_label == "gift_to_live":
        name = args.get("name", "")
        qty = args.get("quantity", "")
        unit = args.get("unit", "")
        return f"\n{_stamp()} [准备送礼] {name} × {qty} (单价 {unit})\n"
    if tool_label == "listen_live":
        return f"\n{_stamp()} [尝试听声] listen_live()\n"
    if tool_label in {"read_file", "view_file"}:
        target = params.get("Path") or params.get("path") or ""
        name = Path(str(target)).name if target else "frame"
        return f"\n{_stamp()} [查看画面] {name}\n"
    return f"\n{_stamp()} [工具调用] {tool_label}\n"


def _format_agy_tool_done(tool_label: str, su: dict, info: dict) -> str:
    if su.get("state") == "ERROR":
        err = info.get("error")
        msg = err.get("message") if isinstance(err, dict) else str(err or "未知错误")
        return f"{_stamp()} [工具报错] {tool_label}: {_clip(msg, 100)}\n"

    raw_output = str(info.get("output") or "")
    has_offload = "[Resource offloaded" in raw_output
    parsed = _parse_json_obj(raw_output)

    if tool_label == "watch_live":
        if parsed and "error" in parsed:
            return f"{_stamp()} [拉取失败] {_clip(parsed['error'], 80)}\n"
        if parsed and not parsed.get("updated"):
            return f"{_stamp()} [暂无新动态] v{parsed.get('version', '?')}\n"
        if parsed:
            parts = [f"v{parsed.get('version', '?')}"]
            lines = parsed.get("lines") if isinstance(parsed.get("lines"), list) else []
            speech = parsed.get("speech") if isinstance(parsed.get("speech"), list) else []
            if lines:
                parts.append(f"新弹幕 {len(lines)} 条")
            if parsed.get("frame_path") or parsed.get("jpeg") or has_offload:
                parts.append("含新画面")
            if speech:
                parts.append(f"语音 {len(speech)} 条")
            preview_bits: list[str] = []
            if speech:
                preview_bits.append(f"语音「{_clip(speech[-1])}」")
            if lines:
                preview_bits.append(f"弹幕「{_clip(lines[-1])}」")
            suffix = (" · " + " / ".join(preview_bits)) if preview_bits else ""
            return f"{_stamp()} [直播更新] {' · '.join(parts)}{suffix}\n"

    if tool_label == "reply_to_live":
        if parsed and "error" in parsed:
            return f"{_stamp()} [回复失败] {_clip(parsed['error'], 80)}\n"
        if parsed:
            if parsed.get("sent") is False:
                status_text = "仅本地展示"
            else:
                delivery = str(parsed.get("delivery") or "ok")
                status_text = {
                    "submitted": "已提交发送",
                    "limited": "触发限频，仅本地保留",
                    "blocked": "页面未能提交，仅本地保留",
                    "unknown": "状态未知",
                }.get(delivery, delivery)
            return f"{_stamp()} [回复结果] {status_text}\n"

    if tool_label == "gift_to_live":
        if parsed and "error" in parsed:
            return f"{_stamp()} [送礼失败] {_clip(parsed['error'], 80)}\n"
        if parsed:
            return f"{_stamp()} [送礼结果] {parsed.get('delivery', 'unknown')}\n"

    if tool_label == "listen_live":
        if parsed and "error" in parsed:
            return f"{_stamp()} [听声失败] {_clip(parsed['error'], 80)}\n"
        stripped = raw_output.strip()
        if not stripped or stripped == "tool call completed" or (parsed and parsed.get("audio") is None):
            return (
                f"{_stamp()} [听声结果] 返回空音频"
                "（当前 CLI 不支持 MCP 音频直传，建议在设置中改用「独立听声 API」）\n"
            )

    if tool_label in {"read_file", "view_file"}:
        params = info.get("parameters") or {}
        target = params.get("Path") or params.get("path") or ""
        name = Path(str(target)).name if target else "frame"
        return f"{_stamp()} [已读画面] {name}\n"

    return f"{_stamp()} [工具返回] {tool_label}\n"


def _format_console_line(raw: bytes) -> str | None:
    text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
    if not text:
        return None
    if not text.lstrip().startswith("{"):
        return f"{_stamp()} {text}\n"
    try:
        obj = json.loads(text)
    except ValueError:
        return f"{_stamp()} {text}\n"
    if not isinstance(obj, dict):
        return f"{_stamp()} {text}\n"

    # Codex exec --json events
    etype = obj.get("type")
    if etype == "thread.started":
        return f"{_stamp()} [Codex 会话] {obj.get('thread_id', '')}\n"
    if etype == "item.completed" and isinstance(obj.get("item"), dict):
        item = obj["item"]
        itype = item.get("type")
        if itype == "agent_message" and item.get("text"):
            return f"{_stamp()} [AI] {item['text']}\n"
        if itype == "mcp_tool_call":
            tool_name = str(item.get("tool") or "")
            server = str(item.get("server") or "")
            status = str(item.get("status") or "")
            label = f"{server}/{tool_name}" if server else tool_name
            args = _parse_json_obj(item.get("arguments")) or {}
            extra = ""
            if tool_name == "reply_to_live" and args.get("text"):
                extra = f" 「{_clip(args['text'], 60)}」"
            elif tool_name == "gift_to_live" and args.get("name"):
                extra = f" {args.get('name')}×{args.get('quantity', '')}"
            err = item.get("error")
            err_text = f" ({_clip(err, 80)})" if err else ""
            return f"{_stamp()} [工具完成] {label}{extra} -> {status}{err_text}\n"
    if etype in {"error", "turn.failed"}:
        msg = obj.get("message") or (obj.get("error") or {}).get("message") or str(obj)
        return f"{_stamp()} [Codex 错误] {_clip(msg, 120)}\n"
    if etype == "turn.completed":
        return f"{_stamp()} [Codex 本轮结束]\n"

    # Antigravity --output-format stream-json events
    ev = obj.get("event")
    if ev == "init":
        return f"{_stamp()} [反重力会话] {obj.get('conversation_id', '')}\n"
    if ev == "step_update" and isinstance(obj.get("step_update"), dict):
        su = obj["step_update"]
        if "text_delta" in su:
            return str(su["text_delta"])
        if su.get("step_type") == "tool":
            info = su.get("tool_info") or {}
            params = info.get("parameters") or {}
            tool_label = str(params.get("ToolName") or su.get("tool_name") or "tool")
            state = su.get("state")
            if state == "ACTIVE":
                return _format_agy_tool_active(tool_label, params)
            if state in {"DONE", "ERROR"}:
                return _format_agy_tool_done(tool_label, su, info)
        return None
    if ev == "result" and isinstance(obj.get("result"), dict):
        res = obj["result"]
        status = res.get("status", "")
        turns = res.get("num_turns")
        err = res.get("error")
        turns_text = f" (turns={turns})" if turns is not None else ""
        err_text = f" · {_clip(err, 100)}" if err else ""
        return f"\n{_stamp()} [反重力结果] {status}{turns_text}{err_text}\n"
    return None


def main(argv: list[str]) -> int:
    if not argv:
        return 2
    if argv[0] == "--":
        argv = argv[1:]
    if not argv:
        return 2

    if sys.platform == "win32":
        with contextlib.suppress(Exception):
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleTitleW("live-ai-viewer CLI")

    con = None
    with contextlib.suppress(OSError):
        con = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
        con.write(f"{_stamp()} 已启动陪看 CLI，正在等待模型连接与首轮观察…\n")
        con.flush()

    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    assert proc.stdout is not None
    try:
        while raw := proc.stdout.readline():
            sys.stdout.buffer.write(raw)
            sys.stdout.buffer.flush()
            if con is not None:
                pretty = _format_console_line(raw)
                if pretty:
                    with contextlib.suppress(OSError):
                        con.write(pretty)
                        con.flush()
        return int(proc.wait())
    finally:
        if con is not None:
            with contextlib.suppress(OSError):
                con.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))