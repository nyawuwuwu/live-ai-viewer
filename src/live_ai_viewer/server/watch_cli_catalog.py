"""Read-only model discovery; never start an agent, authenticate, or run a prompt."""
from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import suppress
from pathlib import Path

from .companion import installed_cli
from .watch_media import _valid_cli_model
from .watch_model_catalog import result

_MAX_BYTES = 1_048_576
_MAX_LINE = 256 * 1024
_MAX_LINES = 512
_MAX_STDERR = 16 * 1024
_MAX_MODELS = 128
_MAX_PAGES = 8
_PAGE_SIZE = 32
_EFFORT = re.compile(r"[a-z][a-z0-9_-]{0,31}")
# agy documents a padded two-column table, not a machine-readable format.
# https://antigravity.google/docs/cli/headless/#select-a-model-effort-or-agent
# A slug-shaped first column alone is not evidence of a model. Accept only
# recognizable ID/display-name pairs; unknown models can still be entered manually.
_AGY_ROW = re.compile(r"([a-z0-9][a-z0-9.-]{1,127})( +|\t)([^ \t][^\t]{0,159})")
_AGY_DOC_COLUMN = 30  # Zero-based offset of the display column in the official example.
_AGY_HEADER = re.compile(
    r"(?:(?:available )?models:?|model +id|(?:model +)?id[ \t]+(?:display +)?name)", re.I
)
_AGY_EMPTY = re.compile(r"no models(?: available| found)?[.]?", re.I)
_AGY_EFFORT = "low|medium|high|xhigh|max"
_GEMINI_NICKNAMES = ("neon", "carbon", "helium", "hydrogen", "argon")
_AGY_GEMINI = re.compile(
    rf"gemini-(?:(?P<version>[0-9]{{1,2}}(?:\.[0-9]{{1,2}})?)-)?"
    rf"(?P<family>{'|'.join(_GEMINI_NICKNAMES)}|pro|flash(?:-lite)?)(?P<preview>-preview)?"
    rf"(?:-(?P<effort>{_AGY_EFFORT}))?"
)
_AGY_CLAUDE = re.compile(
    rf"claude-(?P<family>sonnet|opus|haiku)-(?P<version>[0-9]{{1,2}}(?:-[0-9]{{1,2}})?)"
    rf"(?:-(?P<effort>{_AGY_EFFORT}|thinking))?"
)
_AGY_GPT_OSS = re.compile(rf"gpt-oss-(?P<size>[0-9]{{2,3}}b)(?:-(?P<effort>{_AGY_EFFORT}))?")
_AGY_ORCHESTRATOR = re.compile(r"gemini-pro-orchestrator(?:-(argon|carbon|neon))?")
_SECRET_LIKE = re.compile(
    r"(?:^|[/.:_-])(?:sk-|sk_(?:live|test)_|github_pat_|gh[pousr]_|ya29\.|AIza|xox[baprs]-)",
    re.I,
)
_SGR = re.compile(r"\x1b\[[0-9;]{0,32}m")


class _CatalogError(Exception):
    def __init__(self, status: str = "invalid_response"):
        self.status = status


class _Ended(Exception):
    """The CLI exited before producing a usable result; status may be on stderr."""


def _diagnosis(message: str) -> str | None:
    # Return a fixed status only, never the CLI diagnostic, argv, env, or raw JSON.
    text = message.lower()
    if any(s in text for s in ("login required", "authentication required", "not authenticated",
                               "unauthorized", "not logged in", "not signed in", "please log in")):
        return "auth_error"
    if any(s in text for s in ("rate limit", "rate_limit", "too many requests")):
        return "rate_limit"
    if any(s in text for s in ("method not found", "unknown command", "unknown subcommand",
                               "unrecognized subcommand", "unexpected argument 'models'")):
        return "unsupported"
    return None


async def _diagnostics(reader) -> str | None:
    buf = bytearray()
    while chunk := await reader.read(4096):
        if len(buf) + len(chunk) > _MAX_STDERR:
            raise _CatalogError()
        buf.extend(chunk)
    return _diagnosis(buf.decode("utf-8", errors="replace"))


async def _lines(reader, *, line_limit: int):
    total = count = 0
    while raw := await reader.readline():
        total += len(raw)
        count += 1
        if total > _MAX_BYTES or count > _MAX_LINES or len(raw) > line_limit:
            raise _CatalogError()
        yield raw.decode("utf-8").rstrip("\r\n")


def _model_id(value) -> str:
    model = _valid_cli_model(value)
    if (not model or model != value or "://" in model or ":/" in model or "//" in model
            or _SECRET_LIKE.search(model)
            or any(part in (".", "..") for part in model.split("/"))):
        raise _CatalogError()
    return model


def _agy_label_matches(ident: str, label: str) -> bool:
    label = label.lower()
    if match := _AGY_ORCHESTRATOR.fullmatch(ident):
        family = match[1]
        return label == f"orchestrator ({family or 'carbon'})" or (
            family is None and label == "orchestrator"
        )
    if match := _AGY_GEMINI.fullmatch(ident):
        family, version = match["family"], match["version"]
        names = {f"gemini {family.replace('-', ' ')}"}
        if version:
            qualified = {f"gemini {version} {family.replace('-', ' ')}"}
            # First-party output omits numeric generations for these nicknames.
            names = names | qualified if family in _GEMINI_NICKNAMES else qualified
        if match["preview"]:
            names |= {f"{name} preview" for name in names}
    elif match := _AGY_CLAUDE.fullmatch(ident):
        names = {f"claude {match['family']} {match['version'].replace('-', '.')}"}
    elif match := _AGY_GPT_OSS.fullmatch(ident):
        names = {f"gpt-oss {match['size']}", f"gpt oss {match['size']}"}
    else:
        return False
    if effort := match["effort"]:
        return label in {f"{name} ({effort})" for name in names}
    return label in names


def _codex_row(item) -> dict | None:
    if not isinstance(item, dict):
        raise _CatalogError()
    if item.get("hidden") is True:
        return None
    # id identifies the picker row; model is the identifier accepted by --model.
    # Some older responses have only id. Never substitute id for a malformed model.
    row = {"id": _model_id(item.get("model", item.get("id")))}
    options = item.get("supportedReasoningEfforts", [])
    if not isinstance(options, list) or len(options) > 32:
        raise _CatalogError()
    efforts = []
    for option in options:
        effort = option.get("reasoningEffort") if isinstance(option, dict) else None
        if (isinstance(effort, str) and _EFFORT.fullmatch(effort)
                and not _SECRET_LIKE.search(effort) and effort not in efforts):
            efforts.append(effort)
    row["efforts"] = efforts
    default = item.get("defaultReasoningEffort")
    if default in efforts:
        row["default_effort"] = default
    return row


async def _send(proc, message: dict) -> None:
    proc.stdin.write(json.dumps(message, ensure_ascii=True).encode("ascii") + b"\n")
    await proc.stdin.drain()


async def _reply(lines, ident: int) -> dict:
    async for line in lines:
        msg = json.loads(line)
        if not isinstance(msg, dict):
            raise _CatalogError()
        if isinstance(msg.get("method"), str) and "id" not in msg:
            continue  # Notifications are not requests. Never invoke tools or send replies.
        if "method" in msg or type(msg.get("id")) is not int or msg["id"] != ident:
            raise _CatalogError()
        if "error" in msg:
            err = msg["error"]
            if not isinstance(err, dict):
                raise _CatalogError()
            code = err.get("code")
            status = {-32601: "unsupported", 401: "auth_error", 403: "auth_error", 429: "rate_limit"}
            hint = _diagnosis(err["message"][:1024]) if isinstance(err.get("message"), str) else None
            raise _CatalogError((status.get(code) if type(code) is int else None)
                                or hint or "unavailable")
        if not isinstance(msg.get("result"), dict):
            raise _CatalogError()
        return msg["result"]
    raise _Ended()


async def _codex(proc) -> dict:
    lines = _lines(proc.stdout, line_limit=_MAX_LINE)
    await _send(proc, {"id": 0, "method": "initialize", "params": {
        "clientInfo": {"name": "live_ai_viewer_catalog", "version": "0.1.0"},
        "capabilities": {"explicitGatewayOauth": True},
    }})
    await _reply(lines, 0)
    await _send(proc, {"method": "initialized", "params": {}})
    # Explicit mode forbids automatic browser OAuth. The server requires this
    # read-only readiness check on each connection before authenticated requests.
    # Fail closed on a legacy server without it; manual model IDs still work.
    await _send(proc, {"id": 1, "method": "account/gatewayOAuth/read", "params": {}})
    gateway = await _reply(lines, 1)
    if type(gateway.get("required")) is not bool:
        raise _CatalogError()
    if gateway["required"] and gateway.get("status") != "succeeded":
        raise _CatalogError("auth_error")
    del gateway  # display no provider, account, redirect, or diagnostic details
    cursor = None
    cursors = set()
    rows: dict[str, dict] = {}
    for page_index in range(_MAX_PAGES):
        ident = 2 + page_index
        params = {"limit": _PAGE_SIZE, "includeHidden": False}
        if cursor is not None:
            params["cursor"] = cursor
        await _send(proc, {"id": ident, "method": "model/list", "params": params})
        page = await _reply(lines, ident)
        data = page.get("data")
        if not isinstance(data, list):
            raise _CatalogError()
        cursor = page.get("nextCursor")
        if cursor is not None:
            if (not isinstance(cursor, str) or not 0 < len(cursor) <= 2048
                    or not cursor.isprintable() or cursor in cursors):
                raise _CatalogError()
            cursors.add(cursor)
        # Also cap the work for CLIs which ignore the requested page size.
        for item in data[:_MAX_MODELS + 1]:
            row = _codex_row(item)
            if row is not None and row["id"] not in rows:
                if len(rows) == _MAX_MODELS:
                    return result("ok", list(rows.values()), truncated=True)
                rows[row["id"]] = row
        capped = len(data) > _MAX_MODELS + 1 or (
            cursor is not None and (page_index + 1 == _MAX_PAGES or len(rows) == _MAX_MODELS))
        if capped or cursor is None:
            return result("ok" if rows else "empty", list(rows.values()), truncated=capped)
    raise AssertionError("pagination bound")


async def _agy(proc) -> dict:
    ids: dict[str, None] = {}
    truncated = unexpected = False
    header = explicit_empty = saw_padding = False
    column: str | int | None = None
    hint = None
    async for raw in _lines(proc.stdout, line_limit=2048):
        line = _SGR.sub("", raw).rstrip(" ")
        if not line.strip(" \t"):
            continue
        if column is None and not explicit_empty:
            if not header and _AGY_HEADER.fullmatch(line):
                header = True
                continue
            if _AGY_EMPTY.fullmatch(line):
                explicit_empty = True
                continue
        if not explicit_empty and (match := _AGY_ROW.fullmatch(line)):
            candidate, separator, label = match.groups()
            align = "\t" if separator == "\t" else match.start(3)
            if (column is None or align == column) and _agy_label_matches(candidate, label):
                column = align
                # The longest slug may have just one space before the display
                # name. Require evidence of a table, not an ordinary sentence
                # using a single interword space on its only line.
                saw_padding = saw_padding or separator != " " or align == _AGY_DOC_COLUMN
                if candidate not in ids:
                    if len(ids) < _MAX_MODELS:
                        ids[candidate] = None
                    else:
                        truncated = True
                continue
        # A recognizable row elsewhere cannot rescue a mixed transcript. Keep
        # inspecting to classify an auth error without ever returning its text.
        unexpected = True
        hint = hint or _diagnosis(line)
    code = await proc.wait()
    if code != 0:
        raise _Ended(hint)
    if unexpected or (ids and not saw_padding):
        return result(hint or "invalid_response")
    return result("ok" if ids else "empty", [{"id": ident} for ident in ids], truncated=truncated)


async def _inspect(proc, kind: str) -> dict:
    # Read both pipes concurrently. Only complete, correlated catalog records go
    # to the caller; stderr is used solely to classify an otherwise opaque exit.
    diag = asyncio.create_task(_diagnostics(proc.stderr))
    work = asyncio.create_task(_codex(proc) if kind == "codex" else _agy(proc))
    try:
        done, _ = await asyncio.wait((work, diag), return_when=asyncio.FIRST_COMPLETED)
        if diag in done:
            diag.result()  # including the diagnostic byte cap
        try:
            response = await work
        except (_Ended, BrokenPipeError, ConnectionResetError) as exc:
            if proc.stdin:
                proc.stdin.close()
            code = await proc.wait()
            hint = exc.args[0] if isinstance(exc, _Ended) and exc.args else None
            return result(await diag or hint or ("unavailable" if code else "invalid_response"))
        if kind == "agy":
            # agy has exited and both streams are bounded. A known error on
            # stderr can invalidate seemingly good stdout even on exit 0.
            if hint := await diag:
                return result(hint)
        return response
    finally:
        for task in (work, diag):
            task.cancel()
        await asyncio.gather(work, diag, return_exceptions=True)


async def _discard(reader) -> None:
    # Once collection stops, paused/full asyncio pipes can otherwise prevent
    # Process.wait() from completing even after kill. Bound memory and time.
    while await reader.read(32768):
        pass


async def _stop(proc) -> None:
    if proc.stdin is not None:
        with suppress(OSError):
            proc.stdin.close()
    drains = [asyncio.create_task(_discard(pipe)) for pipe in (proc.stdout, proc.stderr)]
    try:
        if proc.returncode is None:
            # Closing stdio lets app-server shut down its helpers normally. A wedged
            # process must not outlive the request, including on task cancellation.
            try:
                await asyncio.wait_for(proc.wait(), 0.25)
                return
            except TimeoutError:
                with suppress(ProcessLookupError):
                    proc.kill()
        with suppress(OSError, TimeoutError):
            await asyncio.wait_for(proc.wait(), 1.0)
    finally:
        for task in drains:
            task.cancel()
        await asyncio.gather(*drains, return_exceptions=True)


async def cli_catalog(kind: str, *, cwd: Path | None = None, resolve=None, spawn=None,
                      timeout: float = 8.0) -> dict:
    """Query the installed CLI as the current operator, only on an explicit refresh."""
    if kind not in ("codex", "agy"):
        return result("unsupported")
    proc = None
    try:
        exe = (resolve or installed_cli)(kind)
        if not exe:
            return result("unavailable")
        env = {k: v for k, v in os.environ.items()
               if not k.upper().startswith(("LIVE_AI_VIEWER_", "BILIBILI_"))}
        async with asyncio.timeout(timeout):
            proc = await (spawn or asyncio.create_subprocess_exec)(
                exe, "app-server" if kind == "codex" else "models", cwd=cwd, env=env,
                stdin=asyncio.subprocess.PIPE if kind == "codex" else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=_MAX_LINE,
                creationflags=0x08000000 if os.name == "nt" else 0,
            )
            return await _inspect(proc, kind)
    except _CatalogError as exc:
        return result(exc.status)
    except TimeoutError:
        return result("timeout")
    except (ValueError, RecursionError):
        return result("invalid_response")
    except (KeyError, OSError, NotImplementedError):
        return result("unavailable")
    finally:
        if proc is not None:
            await _stop(proc)
