"""Read-only model discovery. No inference, writes, CLI prompts, or account changes."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from typing import Any

import httpx

from .watch_media import LLM_API_PROVIDERS, MediaSettings, credential_destination
from .watch_service_url import HttpsRequired, is_loopback_url, service_url

CATALOG_SECONDS = 8
MAX_MODELS = 160
_MAX_PAGES = 3
_MAX_WIRE_BYTES = 1_048_576
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}")
# RFC 2544 benchmark range widely used as virtual Fake-IP by desktop TUN proxies
# Never accept literals or mixed public/Fake-IP answers. The operator can opt
# into pure Fake-IP DNS answers for a TLS domain using saved media settings.
_PROXY_FAKE_IP_NET = ipaddress.IPv4Network("198.18.0.0/15")


def result(status: str, models: Iterable[dict[str, Any]] = (), *, truncated: bool = False) -> dict:
    return {"status": status, "models": list(models), "truncated": truncated}


class _Unsupported(ValueError):
    """Discovery cannot safely query this endpoint; manual model IDs remain available."""


def _settings_for_query(saved: MediaSettings, data: dict[str, Any]) -> MediaSettings:
    if (not isinstance(data, dict)
            or not {"provider", "base_url"} <= data.keys() <= {"provider", "base_url", "api_key", "clear_key"}
            or data["provider"] not in LLM_API_PROVIDERS
            or not isinstance(data.get("api_key", ""), str)
            or type(data.get("clear_key", False)) is not bool):
        raise ValueError("invalid catalog configuration")
    new_key = data.get("api_key", "").strip()
    if data.get("clear_key") and new_key:
        raise ValueError("conflicting credentials")
    # First validate the proposed URL and key WITHOUT applying or reusing anything.
    # Discovery must not consult the audio key or be blocked by an inactive legacy audio URL.
    draft = replace(saved, audio_api_key="", audio_api_base_url="", llm_api_provider=data["provider"],
                    llm_api_base_url=data["base_url"], llm_api_key=new_key).validate()
    if saved.llm_api_key and not new_key and not data.get("clear_key"):
        # A shared origin is not enough: two tenants can occupy different paths.
        try:
            previous = credential_destination(saved, "llm_api")
        except HttpsRequired:
            previous = None  # Never reuse the legacy key, including for a keyless local query.
        if previous is not None and credential_destination(draft, "llm_api") == previous:
            draft = replace(draft, llm_api_key=saved.llm_api_key)
    return draft


def _endpoint(settings: MediaSettings) -> httpx.URL:
    # Derive the listing from the same normalized wire target as inference rather
    # than silently changing a provider's API version or dropping a proxy prefix.
    provider, url = credential_destination(settings, "llm_api")
    suffix = {
        "openai_chat": b"/chat/completions",
        "anthropic_messages": b"/messages",
        "gemini_native": b"/models/:generateContent",
    }.get(provider)
    if not suffix or not url.raw_path.endswith(suffix):
        raise _Unsupported
    endpoint = service_url(str(url.copy_with(raw_path=url.raw_path[:-len(suffix)] + b"/models")))
    if (not endpoint.host or endpoint.userinfo or endpoint.query or endpoint.fragment
            or b"%" in endpoint.raw_host or b"%" in endpoint.raw_path.lower().replace(b"%20", b"")):
        # URL-encoded delimiters/controls can be interpreted differently by gateways.
        raise _Unsupported
    return endpoint


def _address_kind(addr: str) -> str:
    ip = ipaddress.ip_address(addr)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.scope_id or ip.teredo or ip.sixtofour:
            return "blocked"
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address) and ip in _PROXY_FAKE_IP_NET:
        return "fake"
    if ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified):
        return "public"
    return "blocked"


async def _resolve_destination(url: httpx.URL, *, allow_proxy_fake_ip: bool = False) -> str:
    """Resolve once. The request connects to the vetted IP, with original Host/TLS SNI."""
    url = service_url(str(url))
    host = url.raw_host.decode("ascii").lower()
    if is_loopback_url(url):
        return "127.0.0.1" if host == "localhost" else host
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Resolver-specific numeric IPv4 spellings (including a trailing dot)
        # are not domain names and cannot qualify for the Fake-IP exception.
        is_domain = not re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*\.?", host)
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, url.port or 443, type=socket.SOCK_STREAM
        )
        addresses = list(dict.fromkeys(info[4][0] for info in infos))
    else:
        is_domain = False
        addresses = [str(ip)]
    kinds = {_address_kind(addr) for addr in addresses}
    if kinds != {"public"} and not (allow_proxy_fake_ip is True and is_domain
                                   and url.scheme == "https" and kinds == {"fake"}):
        raise _Unsupported
    return next((addr for addr in addresses if ":" not in addr), addresses[0])


def _parse_page(payload: object, provider: str, secrets: tuple[str, ...]) -> tuple[list[dict], str, bool]:
    if not isinstance(payload, dict):
        raise ValueError("invalid remote catalogue")
    gemini = provider == "gemini_native"
    rows = payload.get("models" if gemini else "data")
    if not isinstance(rows, list):
        raise ValueError("invalid remote catalogue")
    models = []
    for item in rows:
        if not isinstance(item, dict):
            raise ValueError("invalid model entry")
        identifier = item.get("name" if gemini else "id")
        if not isinstance(identifier, str):
            raise ValueError("invalid model entry")
        if gemini:
            if not identifier.startswith("models/"):
                continue
            methods = item.get("supportedGenerationMethods")
            if not isinstance(methods, list) or "generateContent" not in methods:
                continue
            identifier = identifier[7:]
        if _ID.fullmatch(identifier) and not any(key and key in identifier for key in secrets):
            models.append({"id": identifier})
    more = payload.get("has_more", False)
    if not isinstance(more, bool):
        raise ValueError("invalid pagination")
    cursor = ""
    if gemini:
        cursor = payload.get("nextPageToken", "")
    elif provider == "anthropic_messages" and more:
        cursor = payload.get("last_id")
        if not cursor:
            raise ValueError("missing cursor")
    if not isinstance(cursor, str) or len(cursor) > 1024 or any(not c.isprintable() for c in cursor):
        raise ValueError("invalid pagination")
    # A cursor is always an opaque, encoded query value, never a URL to follow.
    return models, cursor, more and provider == "openai_chat"


async def _read_json(response: httpx.Response, remaining: int) -> tuple[object, int]:
    # Ask for identity and reject an unsolicited compressed stream before a decoder
    # could allocate unbounded memory. Ignore provider error bodies entirely.
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise ValueError("encoded catalogue")
    declared = response.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or len(declared) > 10 or int(declared) > remaining):
        raise ValueError("oversized catalogue")
    data = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=16384):
        if len(data) + len(chunk) > remaining:
            raise ValueError("oversized catalogue")
        data.extend(chunk)
    return json.loads(data), len(data)


async def api_catalog(saved: MediaSettings, data: dict[str, Any], *, client: httpx.AsyncClient | None = None,
                      resolver: Callable[[httpx.URL], Awaitable[str]] | None = None) -> dict:
    """Query one operator-specified origin, using fake injectable I/O in tests."""
    try:
        settings = _settings_for_query(saved, data)
        endpoint = _endpoint(settings)
        key = settings.llm_api_key.strip()
        if not key and not is_loopback_url(endpoint):
            return result("config_incomplete")
        if key and (not key.isascii() or not all(ch.isprintable() for ch in key)):
            return result("config_incomplete")
    except _Unsupported:
        return result("unsupported")
    except (TypeError, ValueError, httpx.InvalidURL):
        return result("config_incomplete")

    provider = settings.llm_api_provider
    headers = {"Host": endpoint.netloc.decode("ascii"), "Accept": "application/json",
               "Accept-Encoding": "identity"}
    if provider == "anthropic_messages":
        headers["anthropic-version"] = "2023-06-01"
    if key:
        field = {"openai_chat": "Authorization", "gemini_native": "x-goog-api-key",
                 "anthropic_messages": "x-api-key"}[provider]
        headers[field] = ("Bearer " if provider == "openai_chat" else "") + key
    forbidden = (key, saved.llm_api_key, saved.audio_api_key)
    models: list[dict] = []
    ids: set[str] = set()
    cursors: set[str] = set()
    budget = _MAX_WIRE_BYTES
    cursor = ""
    active = client or httpx.AsyncClient(timeout=CATALOG_SECONDS, trust_env=False, follow_redirects=False)
    try:
        async with asyncio.timeout(CATALOG_SECONDS):
            address = (await resolver(endpoint) if resolver is not None else
                       await _resolve_destination(endpoint, allow_proxy_fake_ip=settings.allow_proxy_fake_ip))
            pinned = endpoint.copy_with(host=address)
            for page in range(_MAX_PAGES):
                params = {}
                if provider == "gemini_native":
                    params["pageSize"] = "100"
                    if cursor:
                        params["pageToken"] = cursor
                elif provider == "anthropic_messages":
                    params["limit"] = "100"
                    if cursor:
                        params["after_id"] = cursor
                async with active.stream("GET", pinned, params=params, headers=headers,
                                         extensions={"sni_hostname": endpoint.raw_host.decode("ascii")},
                                         follow_redirects=False) as response:
                    if response.status_code in (401, 403):
                        return result("auth_error")
                    if response.status_code == 429:
                        return result("rate_limit")
                    if response.status_code in (404, 405, 501):
                        return result("unsupported")
                    if response.status_code != 200:
                        return result("unavailable")
                    payload, consumed = await _read_json(response, budget)
                    budget -= consumed
                found, cursor, incomplete = _parse_page(payload, provider, forbidden)
                for row in found:
                    if row["id"] in ids:
                        continue
                    if len(models) >= MAX_MODELS:
                        return result("ok", models, truncated=True)
                    ids.add(row["id"])
                    models.append(row)
                if not cursor or incomplete:
                    return result("ok" if models else "empty", models, truncated=incomplete)
                if cursor in cursors:
                    return result("invalid_response")
                cursors.add(cursor)
                if len(models) >= MAX_MODELS or page + 1 == _MAX_PAGES:
                    return result("ok" if models else "empty", models, truncated=True)
    except _Unsupported:
        return result("unsupported")
    except (TimeoutError, httpx.TimeoutException):
        return result("timeout")
    except (httpx.RequestError, OSError):
        return result("unavailable")
    except (ValueError, UnicodeError, RecursionError, httpx.StreamError):
        return result("invalid_response")
    finally:
        if client is None:
            await active.aclose()
    return result("invalid_response")
