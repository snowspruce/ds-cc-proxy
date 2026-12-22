# ds-cc-proxy / proxy — core proxy logic
#
# Environment variables:
#   PROXY_UPSTREAM         DeepSeek API base URL (default https://api.deepseek.com/anthropic)
#   PROXY_FLASH_UPSTREAM   Sub-agent Flash upstream URL (default same as PROXY_UPSTREAM)
#   PROXY_FLASH_MODEL      Sub-agent model override, e.g. deepseek-v4-flash (default empty)
#   PROXY_HOST             Listen address (default 127.0.0.1)
#   PROXY_PORT             Listen port (default 16889)
#   PROXY_LOG_LEVEL        Log level (default warning)
#   PROXY_LOG_FILE         Log file path (default empty = stdout only)
#   PROXY_LOG_MAX_BYTES    Max log file size (default 10MB)
#   PROXY_LOG_BACKUP_COUNT Rotation backup count (default 3)
#   PROXY_MAX_BODY_BYTES   Max request body size (default 10MB)
#   PROXY_DUMP_DIR         Traffic capture dir (default empty = off, ⚠ contains secrets)
#
# Reference: https://api-docs.deepseek.com/guides/thinking_mode

from __future__ import annotations

import asyncio
import json
import logging
import logging.handlers
import os
import random as _random
import socket
import sys
import time as _time
from collections import deque
from contextlib import asynccontextmanager

import httpx

from ds_cc_proxy._version import VERSION

# ---- Configuration ----

DEEPSEEK_BASE = os.getenv("PROXY_UPSTREAM", "https://api.deepseek.com/anthropic")
DEEPSEEK_FLASH = os.getenv("PROXY_FLASH_UPSTREAM", DEEPSEEK_BASE)
FLASH_MODEL = os.getenv("PROXY_FLASH_MODEL", "")  # sub-agent model override, e.g. deepseek-v4-flash
HOST = os.getenv("PROXY_HOST", "127.0.0.1")
try:
    PORT = int(os.getenv("PROXY_PORT", "16889"))
except (TypeError, ValueError):
    print("Error: PROXY_PORT must be an integer", file=sys.stderr)
    sys.exit(1)
LOG_LEVEL = os.getenv("PROXY_LOG_LEVEL", "warning")
DUMP_DIR = os.getenv("PROXY_DUMP_DIR", "")


def _parse_env_int(name: str, default: int, min_val: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        print(f"Error: {name}={raw!r} must be an integer, using default {default}", file=sys.stderr)
        return default
    if min_val is not None and val < min_val:
        print(f"Error: {name}={val} must be >= {min_val}, using default {default}", file=sys.stderr)
        return default
    return val


def _parse_env_float(name: str, default: float, min_val: float | None = None) -> float:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        print(f"Error: {name}={raw!r} must be a number, using default {default}", file=sys.stderr)
        return default
    if min_val is not None and val < min_val:
        print(f"Error: {name}={val} must be >= {min_val}, using default {default}", file=sys.stderr)
        return default
    return val


PROXY_POOL_MAX_CONNECTIONS = _parse_env_int("PROXY_POOL_MAX_CONNECTIONS", 50, min_val=1)
PROXY_POOL_MAX_KEEPALIVE = _parse_env_int("PROXY_POOL_MAX_KEEPALIVE", 20, min_val=0)
if PROXY_POOL_MAX_KEEPALIVE > PROXY_POOL_MAX_CONNECTIONS:
    PROXY_POOL_MAX_KEEPALIVE = PROXY_POOL_MAX_CONNECTIONS
PROXY_POOL_TIMEOUT = _parse_env_float("PROXY_POOL_TIMEOUT", 120.0, min_val=1.0)
PROXY_UPSTREAM_TIMEOUT = _parse_env_float("PROXY_UPSTREAM_TIMEOUT", 600.0, min_val=1.0)
PROXY_CONNECT_TIMEOUT = _parse_env_float("PROXY_CONNECT_TIMEOUT", 10.0, min_val=1.0)
MAX_BODY_BYTES = _parse_env_int("PROXY_MAX_BODY_BYTES", 10 * 1024 * 1024, min_val=1024)
RETRY_MAX = _parse_env_int("PROXY_RETRY_MAX", 3, min_val=0)
RETRY_BACKOFF = _parse_env_float("PROXY_RETRY_BACKOFF", 1.0, min_val=0.1)
CB_THRESHOLD = _parse_env_int("PROXY_CB_THRESHOLD", 8, min_val=1)
CB_WINDOW = _parse_env_float("PROXY_CB_WINDOW", 60.0, min_val=10.0)
CB_TIMEOUT_BASE = _parse_env_float("PROXY_CB_TIMEOUT_BASE", 30.0, min_val=5.0)
CB_TIMEOUT_MAX = _parse_env_float("PROXY_CB_TIMEOUT_MAX", 300.0, min_val=30.0)
CB_BACKOFF_RESET = _parse_env_float("PROXY_CB_BACKOFF_RESET", 600.0, min_val=60.0)
CB_HEALTH_INTERVAL = _parse_env_float("PROXY_CB_HEALTH_INTERVAL", 15.0, min_val=5.0)
CLIENT_MAX_AGE = _parse_env_float("PROXY_CLIENT_MAX_AGE", 300.0, min_val=30.0)

# Dangerous hop-by-hop headers to strip from inbound requests
_REQUEST_STRIP_HEADERS = {
    "host",
    "transfer-encoding",
    "connection",
    "upgrade",
    "proxy-authorization",
    "proxy-connection",
    "proxy-authenticate",
    "te",
    "trailer",
    "keep-alive",
    "content-length",
}

# SSE stream processing limits
MAX_EVENT_TYPES = 50
MAX_FILTERED_LINES = 200
DUMP_PREVIEW_LINES = 30
DUMP_MAX_BYTES = 500000
LOG_EVENT_PREVIEW = 15
LOG_FILE = os.getenv("PROXY_LOG_FILE", "")
LOG_MAX_BYTES = _parse_env_int("PROXY_LOG_MAX_BYTES", 10 * 1024 * 1024, min_val=1024)
LOG_BACKUP_COUNT = _parse_env_int("PROXY_LOG_BACKUP_COUNT", 3, min_val=0)

log_format = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
log_level = getattr(logging, LOG_LEVEL.upper(), logging.WARNING)

_stream_handler = logging.StreamHandler(sys.stdout)
_stream_handler.setFormatter(log_format)

_app_logger = logging.getLogger("deepseek-proxy")
_app_logger.setLevel(log_level)
_app_logger.handlers.clear()
_app_logger.addHandler(_stream_handler)

if LOG_FILE:
    _file_handler = logging.handlers.RotatingFileHandler(
        LOG_FILE, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
    )
    _file_handler.setFormatter(log_format)
    _app_logger.addHandler(_file_handler)

logger = _app_logger

_shared_client: httpx.AsyncClient | None = None

# ---- Usage tracking ----

_usage = {"requests": 0, "input_tokens": 0, "output_tokens": 0, "cache_read": 0}
_usage_primary = {"requests": 0, "input_tokens": 0, "output_tokens": 0, "cache_read": 0}
_usage_subagent = {"requests": 0, "input_tokens": 0, "output_tokens": 0, "cache_read": 0}

# DeepSeek V4 pricing effective 2026-08-17 (peak/off-peak, RMB per MTok).
# Peak windows (Beijing time): 09:00-12:00, 14:00-18:00.
#   V4-Pro:   cache-hit ¥0.30(peak)/¥0.15(off)  miss ¥9.0/¥4.5  out ¥27.0/¥13.5
#   V4-Flash: cache-hit ¥0.10(peak)/¥0.05(off)  miss ¥3.0/¥1.5  out ¥9.0/¥4.5
# Source: https://platform.deepseek.com/api-docs/pricing
PRICES_RMB = {
    "pro": {
        "peak": {"hit": 0.30, "miss": 9.0, "out": 27.0},
        "off": {"hit": 0.15, "miss": 4.5, "out": 13.5},
    },
    "flash": {
        "peak": {"hit": 0.10, "miss": 3.0, "out": 9.0},
        "off": {"hit": 0.05, "miss": 1.5, "out": 4.5},
    },
}
RMB_PER_USD = 7.2
PEAK_WINDOWS = ((9, 12), (14, 18))  # Beijing time, [start, end) hours


def _is_peak(now=None) -> bool:
    """Whether the given time (or now) falls in a peak billing window (local tz)."""
    hour = now.tm_hour if now is not None else _time.localtime().tm_hour
    return any(start <= hour < end for start, end in PEAK_WINDOWS)


def _empty_billing() -> dict:
    """Zeroed peak/off-peak token counters per model family."""
    return {
        "pro": {
            "peak": {"input": 0, "cache_read": 0, "output": 0},
            "off": {"input": 0, "cache_read": 0, "output": 0},
        },
        "flash": {
            "peak": {"input": 0, "cache_read": 0, "output": 0},
            "off": {"input": 0, "cache_read": 0, "output": 0},
        },
    }


_billing = _empty_billing()
_billing_subagent = _empty_billing()


def _billing_cost_rmb(billing: dict) -> float:
    """Cost in RMB for a billing dict under the current pricing table."""
    total = 0.0
    for family, windows in PRICES_RMB.items():
        for win, prices in windows.items():
            b = billing[family][win]
            total += b["input"] / 1e6 * prices["miss"]
            total += b["cache_read"] / 1e6 * prices["hit"]
            total += b["output"] / 1e6 * prices["out"]
    return total


def _track_usage(role: str, usage: dict, model: str = ""):
    global _usage, _usage_primary, _usage_subagent, _billing, _billing_subagent
    inp = usage.get("input_tokens", 0)
    out = usage.get("output_tokens", 0)
    cr = usage.get("cache_read_input_tokens", 0)

    _usage["requests"] += 1
    _usage["input_tokens"] += inp
    _usage["output_tokens"] += out
    _usage["cache_read"] += cr

    bucket = _usage_subagent if role == "subagent" else _usage_primary
    bucket["requests"] += 1
    bucket["input_tokens"] += inp
    bucket["output_tokens"] += out
    # .get() 兜底: 旧版字典无 cache_read 键时也能自愈, 而不是 KeyError 掐断响应流
    bucket["cache_read"] = bucket.get("cache_read", 0) + cr

    # Billing buckets: model family × peak/off-peak window (request completion time)
    family = "flash" if "flash" in (model or "") else "pro"
    win = "peak" if _is_peak() else "off"
    b = _billing[family][win]
    b["input"] += inp
    b["cache_read"] += cr
    b["output"] += out
    if role == "subagent":
        sb = _billing_subagent[family][win]
        sb["input"] += inp
        sb["cache_read"] += cr
        sb["output"] += out


def _log_and_track_usage(role: str, model: str, response_usage: dict):
    """Log a [COST] line and accumulate counters — shared by every response path.

    Previously only the strip-filtered SSE path tracked usage, so the bulk of
    traffic (thinking-enabled streaming + non-streaming) was invisible to
    /usage and to the cache-hit detection. Call this from every response path.

    Metrics must never break the response: any tracking failure is logged and
    swallowed (a bug here once killed the stream mid-response).
    """
    try:
        _log_and_track_usage_inner(role, model, response_usage)
    except Exception:
        logger.exception("[COST] usage tracking failed (response unaffected)")


def _log_and_track_usage_inner(role: str, model: str, response_usage: dict):
    if not response_usage:
        logger.info("[COST] role=%s model=%s — no usage fields in response", role, model)
        return
    cache_read = response_usage.get("cache_read_input_tokens", 0)
    cache_create = response_usage.get("cache_creation_input_tokens", 0)
    total_input = response_usage.get("input_tokens", 0)
    cacheable = total_input + cache_read + cache_create
    hit_pct = (cache_read * 100 // cacheable) if cacheable > 0 else 0
    logger.info(
        "[COST] role=%s model=%s input=%s output=%s cache_read=%s cache_hit=%s%%",
        role,
        model,
        total_input,
        response_usage.get("output_tokens", 0),
        cache_read,
        hit_pct,
    )
    _track_usage(role, response_usage, model)


async def usage_endpoint(request):
    n = _usage["requests"]
    inp = _usage["input_tokens"]
    out = _usage["output_tokens"]
    cache = _usage["cache_read"]
    cacheable = inp + cache
    hit_pct = (cache * 100 // cacheable) if cacheable > 0 else 0

    # Cost under the 2026-08-17 peak/off-peak pricing (includes cache-hit reads).
    est_rmb = _billing_cost_rmb(_billing)

    # Savings: sub-agent traffic normally runs on Flash instead of Pro — price its
    # tokens at Pro rates minus the rates actually paid (per model family/peak window).
    sub_saved_rmb = 0.0
    for family, windows in _billing_subagent.items():
        for win, b in windows.items():
            pp = PRICES_RMB["pro"][win]
            fp = PRICES_RMB[family][win]
            sub_saved_rmb += (
                b["input"] / 1e6 * (pp["miss"] - fp["miss"])
                + b["cache_read"] / 1e6 * (pp["hit"] - fp["hit"])
                + b["output"] / 1e6 * (pp["out"] - fp["out"])
            )

    p = _usage_primary
    s = _usage_subagent

    models = {
        fam: {
            "input": sum(w["input"] for w in wins.values()),
            "cache_read": sum(w["cache_read"] for w in wins.values()),
            "output": sum(w["output"] for w in wins.values()),
        }
        for fam, wins in _billing.items()
    }

    return JSONResponse(
        {
            "requests": n,
            "input_tokens": inp,
            "output_tokens": out,
            "cache_hit_pct": hit_pct,
            "estimated_cost_rmb": round(est_rmb, 3),
            "estimated_cost_usd": round(est_rmb / RMB_PER_USD, 3),
            "models": models,
            "primary": None if not p["requests"] else dict(p),
            "subagent": dict(s),
            "subagent_saved_thinking_tokens": s["output_tokens"],
            "estimated_saved_rmb": round(sub_saved_rmb, 3),
            "estimated_saved_usd": round(sub_saved_rmb / RMB_PER_USD, 3),
            "pricing": {
                "effective": "2026-08-17",
                "currency": "rmb_per_mtok",
                "peak_windows": list(PEAK_WINDOWS),
                "pro_peak": PRICES_RMB["pro"]["peak"],
                "pro_off": PRICES_RMB["pro"]["off"],
                "flash_peak": PRICES_RMB["flash"]["peak"],
                "flash_off": PRICES_RMB["flash"]["off"],
            },
            "is_peak_now": _is_peak(),
        }
    )


# ---- Circuit breaker (sliding-window + progressive backoff + error grading) ----

_circuit_state = "closed"  # closed | open | half_open
_circuit_failure_times: deque[float] = deque()  # sliding window timestamps
_circuit_failure_weight = 0.0  # accumulated severity in current window
_circuit_opened_at = 0.0
_circuit_backoff_level = 0  # 0=base, 1=2x, 2=4x, ...
_circuit_last_close_at = 0.0  # when circuit last returned to closed
_circuit_health_task: asyncio.Task | None = None  # background health checker

_RETRYABLE_EXCEPTIONS = (
    httpx.TimeoutException,
    httpx.ConnectError,
    httpx.RemoteProtocolError,
)

# Error severity: ConnectError/Timeout → network-level (full weight),
# RemoteProtocolError → server hiccup (half weight)
_ERROR_SEVERITY: dict[type, float] = {
    httpx.ConnectError: 1.0,
    httpx.TimeoutException: 1.0,
    httpx.RemoteProtocolError: 0.5,
}

# DNS resolution failures get a low non-zero weight: a single transient blip (e.g. VPN
# fake-ip resolver hiccup) shouldn't trip the circuit, but a sustained DNS outage still
# accumulates to the threshold so the circuit opens instead of timing out every request.
_DNS_ERROR_SEVERITY = 0.25


def _dns_error_severity(exc: Exception) -> float | None:
    """Return the circuit severity for a DNS resolution failure, else None.

    httpx wraps socket errors as httpx.ConnectError, chaining the original error via
    ``__cause__`` (httpx.ConnectError → httpcore.ConnectError → socket.gaierror). DNS
    failures are environmental (e.g. VPN fake-ip resolver blips), not upstream overload.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, socket.gaierror):
            return _DNS_ERROR_SEVERITY
        current = current.__cause__ or current.__context__
    return None


def _circuit_prune_window(now: float) -> None:
    """Remove failure entries older than CB_WINDOW seconds and update weight."""
    global _circuit_failure_weight
    cutoff = now - CB_WINDOW
    removed = 0
    removed_weight = 0.0
    while _circuit_failure_times:
        ts, weight = _circuit_failure_times[0]
        if ts < cutoff:
            _circuit_failure_times.popleft()
            removed += 1
            removed_weight += weight
        else:
            break
    if removed:
        _circuit_failure_weight = max(0.0, _circuit_failure_weight - removed_weight)


def _circuit_backoff_timeout() -> float:
    """Progressive backoff: base, 2x base, 4x base, ... up to max."""
    delay = CB_TIMEOUT_BASE * (2**_circuit_backoff_level)
    return min(delay, CB_TIMEOUT_MAX)


def _circuit_allow() -> bool:
    """Return True if the circuit allows a request through."""
    global _circuit_state, _circuit_opened_at
    now = _time.monotonic()
    _circuit_prune_window(now)

    if _circuit_state == "closed":
        return True
    if _circuit_state == "open":
        timeout = _circuit_backoff_timeout()
        if now - _circuit_opened_at >= timeout:
            _circuit_state = "half_open"
            logger.warning(
                "[CB] circuit half-open — allowing trial request (backoff level=%d, timeout=%.0fs)",
                _circuit_backoff_level,
                timeout,
            )
            return True
        return False
    # half_open — allow one trial
    return True


def _circuit_success():
    global _circuit_state, _circuit_failure_times, _circuit_failure_weight
    global _circuit_backoff_level, _circuit_last_close_at
    now = _time.monotonic()
    _circuit_prune_window(now)
    if _circuit_state == "half_open":
        _circuit_state = "closed"
        _circuit_failure_times.clear()
        _circuit_failure_weight = 0.0
        _circuit_last_close_at = now
        logger.info("[CB] circuit closed — upstream recovered (level=%d)", _circuit_backoff_level)
        # Reset backoff level after a grace period
    elif _circuit_state == "closed":
        _circuit_failure_times.clear()
        _circuit_failure_weight = 0.0
        _circuit_last_close_at = now


def _circuit_failure(exc: Exception):
    global _circuit_state, _circuit_opened_at, _circuit_backoff_level, _circuit_failure_weight
    global _shared_client, _client_created_at
    now = _time.monotonic()
    _circuit_prune_window(now)

    # Reset backoff if enough time has passed since last close
    if _circuit_last_close_at > 0 and (now - _circuit_last_close_at) > CB_BACKOFF_RESET:
        _circuit_backoff_level = 0

    # Grade severity by exception type. DNS resolution failures get low weight so a
    # transient resolver blip doesn't trip the circuit, but a sustained outage still
    # accumulates to the threshold.
    severity = _dns_error_severity(exc)
    if severity is None:
        severity = _ERROR_SEVERITY.get(type(exc), 1.0)
    _circuit_failure_times.append((now, severity))
    _circuit_failure_weight += severity

    weighted_count = _circuit_failure_weight

    if _circuit_state == "half_open" or (
        _circuit_state == "closed" and weighted_count >= CB_THRESHOLD
    ):
        _circuit_state = "open"
        _circuit_opened_at = now
        _circuit_backoff_level = min(_circuit_backoff_level + 1, 10)
        timeout = _circuit_backoff_timeout()
        logger.warning(
            "[CB] circuit open — weighted=%.1f/%d failures, blocking for %.0fs (level=%d)",
            weighted_count,
            CB_THRESHOLD,
            timeout,
            _circuit_backoff_level,
        )
        # Dispose stale connection pool — circuit trip indicates upstream issues
        if _shared_client and not _shared_client.is_closed:
            logger.warning("[CLIENT] circuit open, discarding connection pool")
        _shared_client = None
        _client_created_at = 0.0


async def _circuit_health_check():
    """Background task: probe upstream when circuit is open to auto-recover."""
    global _circuit_state, _circuit_failure_times, _circuit_failure_weight
    global _circuit_backoff_level, _circuit_last_close_at
    logger.info("[CB-HEALTH] health checker started")
    probe_url = f"{DEEPSEEK_BASE}/v1/models"
    while not _shutting_down:
        if _circuit_state == "open":
            try:
                client = _get_client()
                resp = await client.get(probe_url, timeout=httpx.Timeout(5.0, connect=5.0))
                if resp.status_code < 500:
                    logger.info(
                        "[CB-HEALTH] upstream probe OK (status=%d), resetting circuit",
                        resp.status_code,
                    )
                    _circuit_state = "closed"
                    _circuit_failure_times.clear()
                    _circuit_failure_weight = 0.0
                    _circuit_backoff_level = 0
                    _circuit_last_close_at = _time.monotonic()
                else:
                    logger.debug("[CB-HEALTH] upstream returned %d", resp.status_code)
            except Exception:
                logger.debug("[CB-HEALTH] upstream not reachable")
        await asyncio.sleep(CB_HEALTH_INTERVAL)
    logger.info("[CB-HEALTH] health checker stopped")


def _start_health_check():
    global _circuit_health_task
    if _circuit_health_task is None or _circuit_health_task.done():
        _circuit_health_task = asyncio.create_task(_circuit_health_check())


def _stop_health_check():
    global _circuit_health_task
    if _circuit_health_task and not _circuit_health_task.done():
        _circuit_health_task.cancel()


# ---- httpx client ----

_client_created_at = 0.0


def _get_client() -> httpx.AsyncClient:
    global _shared_client, _client_created_at
    now = _time.monotonic()
    if (
        _shared_client is not None
        and not _shared_client.is_closed
        and _client_created_at > 0
        and (now - _client_created_at) > CLIENT_MAX_AGE
    ):
        logger.info(
            "[CLIENT] max age reached (%.0fs), forcing recreate",
            now - _client_created_at,
        )
        _shared_client = None
    if _shared_client is None or _shared_client.is_closed:
        _shared_client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                PROXY_UPSTREAM_TIMEOUT,
                connect=PROXY_CONNECT_TIMEOUT,
                pool=PROXY_POOL_TIMEOUT,
            ),
            limits=httpx.Limits(
                max_keepalive_connections=PROXY_POOL_MAX_KEEPALIVE,
                max_connections=PROXY_POOL_MAX_CONNECTIONS,
            ),
        )
        _client_created_at = now
        logger.info("[CLIENT] created new httpx client")
    return _shared_client


# ---- Health check ----


async def health(request):
    return JSONResponse(
        {
            "status": "ok",
            "version": VERSION,
            "upstream": DEEPSEEK_BASE,
            "circuit": _circuit_state,
        }
    )


async def admin_reset_circuit(request):
    """Manual circuit breaker reset (127.0.0.1 only, no external exposure)."""
    global _circuit_state, _circuit_failure_times, _circuit_failure_weight
    global _circuit_backoff_level, _circuit_last_close_at
    prev = _circuit_state
    _circuit_state = "closed"
    _circuit_failure_times.clear()
    _circuit_failure_weight = 0.0
    _circuit_backoff_level = 0
    _circuit_last_close_at = _time.monotonic()
    logger.info("[CB] manual reset — %s → closed", prev)
    return JSONResponse({"circuit": "reset", "state": "closed", "previous": prev})


# ---- Fix 1: request-side thinking injection ----


def _has_tool_use(content: list) -> bool:
    return any(isinstance(b, dict) and b.get("type") == "tool_use" for b in content)


def _has_thinking(content: list) -> bool:
    return any(
        isinstance(b, dict) and b.get("type") in ("thinking", "redacted_thinking") for b in content
    )


def _inject_thinking_blocks(data: dict) -> bool:
    thinking_cfg = data.get("thinking", {})
    if not isinstance(thinking_cfg, dict):
        return False
    if thinking_cfg.get("type") != "enabled":
        return False

    model = data.get("model", "")
    if not isinstance(model, str) or not model.startswith("deepseek-v4"):
        return False

    modified = False
    for msg in data.get("messages", []):
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content", [])
        if not isinstance(content, list):
            continue
        if _has_tool_use(content) and not _has_thinking(content):
            for i, block in enumerate(content):
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    content.insert(i, {"type": "thinking", "thinking": ""})
                    modified = True
                    break
    return modified


# ---- Fix 2: thinking mode normalization ----


def _normalize_thinking(data: dict) -> bool:
    if "thinking" not in data:
        return False
    thinking_cfg = data["thinking"]
    if not isinstance(thinking_cfg, dict):
        return False

    thinking_type = thinking_cfg.get("type", "")

    # adaptive — primary session optimal path, passthrough unchanged
    if thinking_type == "adaptive":
        # Keep output_config (effort=high); DeepSeek V4 natively supports adaptive
        return False

    # enabled — valid, passthrough
    if thinking_type == "enabled":
        return False

    # disabled — sub-agent hardcoded value, rejected by DeepSeek V4 on some requests
    # Convert to enabled + minimal budget (sub-agents don't need deep thinking,
    # but a small budget ensures sufficient reasoning quality)
    if thinking_type == "disabled":
        data["thinking"] = {"type": "enabled", "budget_tokens": 2048}

        for key in ("reasoning_effort", "output_config"):
            val = data.pop(key, None)
            if val is not None:
                logger.info("[THINKING] removed %s=%s", key, val)

        stripped = 0
        for msg in data.get("messages", []):
            if msg.get("role") != "assistant":
                continue
            content = msg.get("content", [])
            if not isinstance(content, list):
                continue
            new_content = [
                b
                for b in content
                if not (isinstance(b, dict) and b.get("type") in ("thinking", "redacted_thinking"))
            ]
            if len(new_content) != len(content):
                stripped += len(content) - len(new_content)
                msg["content"] = new_content

        logger.info(
            "[THINKING] converted disabled → enabled, stripped %d thinking blocks",
            stripped,
        )
        return True

    # unknown type — leave unchanged
    return False


# ---- Fix 2.5: Claude Code 2.1.286+ tool protocol & schema compatibility ----


def adapt_tool_definitions(request_body: dict) -> dict:
    """Downgrade Claude Code ``tool_definition`` blocks to DeepSeek-compatible ``tool_reference``.

    Only inspects ``messages[].content[]`` blocks where ``type == "tool_addition"`` and
    ``tool.type == "tool_definition"``. Malformed structures are skipped safely.
    """
    if not isinstance(request_body, dict):
        return request_body

    messages = request_body.get("messages")
    if not isinstance(messages, list):
        return request_body

    for message in messages:
        if not isinstance(message, dict):
            continue

        content = message.get("content")
        if not isinstance(content, list):
            continue

        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_addition":
                continue

            tool = block.get("tool")
            if not isinstance(tool, dict) or tool.get("type") != "tool_definition":
                continue

            definition = tool.get("definition")
            if not isinstance(definition, dict):
                continue

            tool_name = definition.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                continue

            block["tool"] = {
                "type": "tool_reference",
                "name": tool_name,
            }
            logger.info("[ADAPT] tool_definition -> tool_reference: %s", tool_name)

    return request_body


def _has_tool_definition_blocks(request_body: dict) -> bool:
    if not isinstance(request_body, dict):
        return False
    messages = request_body.get("messages")
    if not isinstance(messages, list):
        return False
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_addition":
                continue
            tool = block.get("tool")
            if not isinstance(tool, dict) or tool.get("type") != "tool_definition":
                continue
            definition = tool.get("definition")
            if not isinstance(definition, dict):
                continue
            tool_name = definition.get("name")
            if isinstance(tool_name, str) and tool_name:
                return True
    return False


def adapt_tool_removals(request_body: dict) -> bool:
    """Strip Claude Code ``tool_removal`` content blocks unsupported by DeepSeek's endpoint.

    Preserves sibling blocks, migrates trailing ``cache_control`` onto the last remaining
    non-thinking block when needed, drops empty ``system`` turns, and preserves turn
    alternation on non-``system`` turns.
    """
    if not isinstance(request_body, dict):
        return False

    messages = request_body.get("messages")
    if not isinstance(messages, list):
        return False

    modified = False
    new_messages = []
    total_msgs = len(messages)

    for message in messages:
        if not isinstance(message, dict):
            new_messages.append(message)
            continue

        content = message.get("content")
        if not isinstance(content, list):
            new_messages.append(message)
            continue

        has_removal = any(
            isinstance(b, dict) and b.get("type") == "tool_removal" for b in content
        )
        if not has_removal:
            new_messages.append(message)
            continue

        modified = True
        kept_blocks = []
        removed_cache_control = None

        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_removal":
                tool = block.get("tool")
                tool_name = "?"
                if isinstance(tool, dict):
                    if isinstance(tool.get("name"), str) and tool["name"]:
                        tool_name = tool["name"]
                    elif isinstance(tool.get("definition"), dict):
                        dfn_name = tool["definition"].get("name")
                        if isinstance(dfn_name, str) and dfn_name:
                            tool_name = dfn_name
                if "cache_control" in block and block["cache_control"] is not None:
                    removed_cache_control = block["cache_control"]
                logger.info("[ADAPT] stripped tool_removal: %s", tool_name)
                continue
            kept_blocks.append(block)

        if kept_blocks:
            if removed_cache_control is not None:
                last_block = kept_blocks[-1]
                if (
                    isinstance(last_block, dict)
                    and "cache_control" not in last_block
                    and last_block.get("type") not in ("thinking", "redacted_thinking")
                ):
                    last_block["cache_control"] = removed_cache_control
            message["content"] = kept_blocks
            new_messages.append(message)
        else:
            if message.get("role") == "system" and total_msgs > 1:
                logger.info("[ADAPT] dropped empty system message after stripping tool_removal")
                continue
            fallback_block: dict = {"type": "text", "text": " "}
            if removed_cache_control is not None:
                fallback_block["cache_control"] = removed_cache_control
            message["content"] = [fallback_block]
            new_messages.append(message)

    if modified:
        if new_messages:
            request_body["messages"] = new_messages
        else:
            fallback_msg = dict(messages[-1])
            fallback_msg["content"] = [{"type": "text", "text": " "}]
            request_body["messages"] = [fallback_msg]

    return modified


_SCHEMA_MAP_KEYS = (
    "properties",
    "patternProperties",
    "$defs",
    "definitions",
    "dependentSchemas",
)
_SCHEMA_SINGLE_KEYS = (
    "additionalProperties",
    "additionalItems",
    "not",
    "if",
    "then",
    "else",
    "contains",
    "propertyNames",
    "unevaluatedItems",
    "unevaluatedProperties",
    "contentSchema",
)
_SCHEMA_LIST_KEYS = (
    "anyOf",
    "oneOf",
    "allOf",
    "prefixItems",
)


def _is_incompatible_rust_regex(pattern: str) -> bool:
    """Detect JS/PCRE regex constructs rejected by DeepSeek's upstream Rust regex validator."""
    i = 0
    n = len(pattern)
    in_char_class = False

    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= n:
                return True
            nxt = pattern[i + 1]
            # Rust regex rejects \0..\9 (NUL/octal/backrefs), \k named backrefs, \c control escapes
            if ("0" <= nxt <= "9") or nxt in ("k", "c"):
                return True
            i += 2
            continue

        if in_char_class:
            if ch == "]":
                in_char_class = False
            i += 1
            continue

        if ch == "[":
            in_char_class = True
            i += 1
            if i < n and pattern[i] == "^":
                i += 1
            if i < n and pattern[i] == "]":
                i += 1
            continue

        # Rust regex rejects lookaround assertions (?=...), (?!...), (?<=...), (?<!...)
        if ch == "(" and i + 2 < n and pattern[i + 1] == "?":
            look = pattern[i + 2]
            if look in ("=", "!"):
                return True
            if look == "<" and i + 3 < n and pattern[i + 3] in ("=", "!"):
                return True

        i += 1

    return False


def _sanitize_schema_node(node: dict, tool_name: str) -> bool:
    if not isinstance(node, dict):
        return False

    modified = False
    pat = node.get("pattern")
    if isinstance(pat, str) and _is_incompatible_rust_regex(pat):
        node.pop("pattern", None)
        logger.info("[ADAPT] stripped incompatible regex pattern on tool %s: %s", tool_name, pat)
        modified = True

    for key in _SCHEMA_MAP_KEYS:
        mapping = node.get(key)
        if isinstance(mapping, dict):
            for sub in mapping.values():
                if isinstance(sub, dict) and _sanitize_schema_node(sub, tool_name):
                    modified = True

    items = node.get("items")
    if isinstance(items, dict):
        if _sanitize_schema_node(items, tool_name):
            modified = True
    elif isinstance(items, list):
        for sub in items:
            if isinstance(sub, dict) and _sanitize_schema_node(sub, tool_name):
                modified = True

    for key in _SCHEMA_SINGLE_KEYS:
        sub = node.get(key)
        if isinstance(sub, dict) and _sanitize_schema_node(sub, tool_name):
            modified = True

    for key in _SCHEMA_LIST_KEYS:
        arr = node.get(key)
        if isinstance(arr, list):
            for sub in arr:
                if isinstance(sub, dict) and _sanitize_schema_node(sub, tool_name):
                    modified = True

    return modified


def sanitize_tool_schemas(request_body: dict) -> bool:
    """Strip Rust-incompatible ``pattern`` regexes from ``tools[].input_schema``."""
    if not isinstance(request_body, dict):
        return False

    tools = request_body.get("tools")
    if not isinstance(tools, list):
        return False

    modified = False
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        schema = tool.get("input_schema")
        if not isinstance(schema, dict):
            continue
        tool_name = tool.get("name") if isinstance(tool.get("name"), str) else "?"
        if _sanitize_schema_node(schema, tool_name):
            modified = True

    return modified


# ---- Fix 3: response-side thinking stripping ----


def _extract_usage(data: dict, response_usage: dict) -> None:
    """Copy usage fields from a parsed SSE/JSON event into response_usage."""
    if data.get("type") not in ("message_stop", "message_delta"):
        return
    u = data.get("usage")
    if isinstance(u, dict):
        response_usage.update(u)


def _scan_sse_usage(line: str, response_usage: dict) -> None:
    """Extract usage from a raw SSE ``data:`` line (passthrough paths)."""
    if not line.startswith("data: "):
        return
    try:
        data = json.loads(line[6:])
    except json.JSONDecodeError:
        return
    if not isinstance(data, dict):
        return
    _extract_usage(data, response_usage)


def _thinking_requested(data: dict) -> bool:
    thinking_cfg = data.get("thinking", {})
    return isinstance(thinking_cfg, dict) and thinking_cfg.get("type") in ("enabled", "adaptive")


def _process_sse_data_line(
    line: str, thinking_indices: set, event_types: list, response_usage: dict
) -> tuple:
    """Parse and process a ``data:`` SSE line — track event types and filter thinking blocks.

    Parses JSON once, then performs both event-type tracking and thinking-index management.
    Returns ``(filtered_line_or_None, thinking_indices)``.
    """
    if not line.startswith("data: "):
        return line, thinking_indices

    try:
        data = json.loads(line[6:])
    except json.JSONDecodeError:
        return line, thinking_indices

    if not isinstance(data, dict):
        return line, thinking_indices

    t = data.get("type", "")

    # Event type tracking
    if len(event_types) < MAX_EVENT_TYPES:
        event_types.append(t if t else "?")
    _extract_usage(data, response_usage)

    # Thinking block filtering
    if t == "content_block_start":
        cb = data.get("content_block", {})
        if cb.get("type") == "thinking":
            idx = data.get("index")
            if idx is not None:
                thinking_indices.add(idx)
            return None, thinking_indices

    elif t in ("content_block_delta", "content_block_stop"):
        idx = data.get("index")
        if idx in thinking_indices:
            if t == "content_block_stop":
                thinking_indices.discard(idx)
            return None, thinking_indices

    return line, thinking_indices


# ---- Traffic capture ----


if DUMP_DIR:
    os.makedirs(DUMP_DIR, exist_ok=True)
    logger.warning(
        "⚠ PROXY_DUMP_DIR enabled — data saved to %s. "
        "Request/response bodies may contain API keys, tokens, and other secrets. "
        "Use only for debugging and delete contents when done.",
        DUMP_DIR,
    )


def _dump_json(filename: str, data):
    if not DUMP_DIR:
        return
    try:
        path = os.path.join(DUMP_DIR, filename)
        s = json.dumps(data, ensure_ascii=False, indent=2, default=str)
        if len(s) > DUMP_MAX_BYTES:
            s = s[:DUMP_MAX_BYTES] + f"\n\n... [TRUNCATED at {DUMP_MAX_BYTES // 1000}KB]"
        with open(path, "w") as f:
            f.write(s)
        logger.info("[DUMP] %s (%d bytes)", filename, len(s))
    except OSError as e:
        logger.warning("[DUMP] failed to write %s: %s", filename, e)


def _summarize_request(data: dict) -> dict:
    msgs = data.get("messages", [])
    tools = data.get("tools", [])
    system = data.get("system", "")
    if isinstance(system, list):
        system = " ".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in system[:2])
    return {
        "model": data.get("model", "?"),
        "stream": data.get("stream", False),
        "max_tokens": data.get("max_tokens", "?"),
        "thinking": data.get("thinking", "not set"),
        "messages": len(msgs),
        "tools": len(tools) if isinstance(tools, list) else 0,
        "tool_names": [
            t.get("name", "?") if isinstance(t, dict) else "?"
            for t in (tools[:10] if isinstance(tools, list) else [])
        ],
        "system_len": len(system),
    }


# ---- Request handling ----


def _build_response_headers(upstream_resp, is_sse: bool) -> dict:
    # 响应体统一经 httpx 的 aiter_bytes() 读取（gzip/deflate 已被透明解码，SSE 过滤分支
    # 还会按 UTF-8 重编码），不能再透传上游的 content-encoding / content-length，
    # 否则客户端会对明文或已损坏的字节再解压一次。
    strip_keys = {"transfer-encoding", "content-encoding", "content-length"}
    return {k: v for k, v in upstream_resp.headers.items() if k.lower() not in strip_keys}


def _extract_error_detail(raw: bytes) -> str:
    """Extract a short, secret-free ``type: message`` summary from an upstream error payload."""
    if not raw:
        return ""
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        text = raw.decode("utf-8", errors="replace").strip().replace("\n", " ")
        return text[:200]
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            err_type = err.get("type", "")
            err_msg = str(err.get("message", "")).replace("\n", " ")
            summary = f"{err_type}: {err_msg}" if err_type else err_msg
            return summary[:240]
        if "detail" in payload:
            return str(payload["detail"]).replace("\n", " ")[:200]
    return ""


async def proxy(request):
    # S0: reject new requests during shutdown
    if _shutting_down:
        return JSONResponse(
            {"error": {"message": "server shutting down", "type": "shutting_down"}},
            status_code=503,
            headers={"Retry-After": "10"},
        )

    method = request.method
    raw_path = request.url.path

    # S1: prevent path traversal
    if ".." in raw_path:
        logger.warning("[SEC] path traversal attempt: %s", raw_path)
        return JSONResponse(
            {"error": {"message": "bad request", "type": "invalid_path"}},
            status_code=400,
        )

    path = "/" + raw_path.lstrip("/")
    upstream_url = f"{DEEPSEEK_BASE}{path}"

    # S2: strip dangerous request headers (content-length is set from actual body bytes below)
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in _REQUEST_STRIP_HEADERS and k.lower() != "accept-encoding"
    }
    # 向上游声明不接受压缩：Claude Code (Bun) 会带 `Accept-Encoding: gzip, deflate, br, zstd`，
    # DeepSeek/CloudFront 会连 SSE 一起用 Brotli 压缩。httpx 未装 brotli 解码器时原样透传
    # 压缩字节，而 SSE 过滤/usage 统计按 UTF-8 解码会将其破坏，客户端解压时报
    # `Decompression error: BrotliDecompressionError`。要求明文响应即可根除。
    headers["accept-encoding"] = "identity"

    is_messages = method == "POST" and path.rstrip("/").endswith("/messages")
    is_count_tokens = method == "POST" and path.rstrip("/").endswith("/messages/count_tokens")

    # S9: limit request body size
    if method == "POST":
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > MAX_BODY_BYTES:
                    logger.warning("[SEC] request body too large: %s bytes", content_length)
                    return JSONResponse(
                        {
                            "error": {
                                "message": "request body too large",
                                "type": "payload_too_large",
                            }
                        },
                        status_code=413,
                    )
            except (TypeError, ValueError):
                pass

    try:
        body = await request.body() if method == "POST" else b""
    except _ClientDisconnectError:
        logger.debug("[REQ] client disconnected while reading body: %s", path)
        return JSONResponse(
            {"error": {"message": "client disconnected", "type": "client_disconnect"}},
            status_code=499,
        )

    # S9: double-check actual body size after read
    if method == "POST" and len(body) > MAX_BODY_BYTES:
        logger.warning("[SEC] request body exceeds limit after read: %d bytes", len(body))
        return JSONResponse(
            {
                "error": {
                    "message": "request body too large",
                    "type": "payload_too_large",
                }
            },
            status_code=413,
        )

    modified_body = body
    strip_thinking = False
    is_subagent = False
    model_name = "?"

    if is_messages:
        strip_thinking = True
        try:
            data = json.loads(body)
            model_name = data.get("model", "?")
            logger.info("[REQ] %s", json.dumps(_summarize_request(data), ensure_ascii=False))
            _dump_json("last_request.json", data)

            # Capture original thinking type before _normalize_thinking mutates in-place
            thinking_cfg = data.get("thinking", {})
            is_subagent = "flash" in model_name or (
                isinstance(thinking_cfg, dict) and thinking_cfg.get("type") == "disabled"
            )

            original_thinking_enabled = _thinking_requested(data)

            thinking_normalized = _normalize_thinking(data)

            if _inject_thinking_blocks(data):
                logger.info("[INJECT] added empty thinking block")
                thinking_normalized = True

            if adapt_tool_removals(data):
                thinking_normalized = True
            if _has_tool_definition_blocks(data):
                thinking_normalized = True
            data = adapt_tool_definitions(data)
            if sanitize_tool_schemas(data):
                thinking_normalized = True

            if original_thinking_enabled:
                strip_thinking = False
            else:
                logger.info("[STRIP] response filter enabled")

            if is_subagent:
                # Sub-agent routing: switch to Flash upstream + override model name
                upstream_url = f"{DEEPSEEK_FLASH}{path}"
                if FLASH_MODEL:
                    data["model"] = FLASH_MODEL
                    logger.info("[FLASH] routing to %s model=%s", DEEPSEEK_FLASH, FLASH_MODEL)
                else:
                    logger.info("[FLASH] routing to %s (model unchanged)", DEEPSEEK_FLASH)
                thinking_normalized = True

            if thinking_normalized:
                modified_body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                _dump_json("last_request_modified.json", data)

        except (json.JSONDecodeError, UnicodeDecodeError):
            logger.warning("[REQ] invalid JSON body, forwarding as-is")
        except (KeyError, TypeError):
            logger.exception("[REQ] unexpected body structure, forwarding as-is")

    elif is_count_tokens and body and not request.headers.get("content-encoding"):
        try:
            data = json.loads(body)
            changed = adapt_tool_removals(data)
            if _has_tool_definition_blocks(data):
                data = adapt_tool_definitions(data)
                changed = True
            if sanitize_tool_schemas(data):
                changed = True
            if changed:
                modified_body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        except (json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError):
            logger.debug("[REQ] count_tokens body not adaptable JSON, forwarding as-is")

    if method == "POST":
        headers["content-length"] = str(len(modified_body))

    role = "subagent" if is_subagent else "primary"

    client = _get_client()

    # Retry loop with circuit breaker
    last_exc = None
    upstream_resp = None
    for attempt in range(RETRY_MAX + 1):
        if not _circuit_allow():
            logger.warning("[CB] circuit open — rejecting request")
            return JSONResponse(
                {"error": {"message": "upstream temporarily unavailable", "type": "circuit_open"}},
                status_code=503,
                headers={"Retry-After": str(int(_circuit_backoff_timeout()))},
            )

        try:
            req = client.build_request(
                method=method,
                url=upstream_url,
                headers=headers,
                content=modified_body,
            )
            upstream_resp = await client.send(req, stream=True)
            _circuit_success()
            break
        except _RETRYABLE_EXCEPTIONS as exc:
            last_exc = exc
            _circuit_failure(exc)
            if attempt < RETRY_MAX:
                delay = RETRY_BACKOFF * (2**attempt) + _random.uniform(0, 0.5)
                logger.warning(
                    "[RETRY] attempt %d/%d, retrying in %.1fs: %s",
                    attempt + 1,
                    RETRY_MAX,
                    delay,
                    exc,
                )
                await asyncio.sleep(delay)
        except httpx.PoolTimeout:
            logger.warning("upstream pool exhausted, returning 503")
            return JSONResponse(
                {"error": {"message": "upstream busy, retry later", "type": "pool_exhausted"}},
                status_code=503,
                headers={"Retry-After": "10"},
            )
        except Exception as exc:
            _circuit_failure(exc)
            logger.exception("upstream request failed: %s %s", method, upstream_url)
            return JSONResponse(
                {"error": {"message": "upstream unavailable", "type": "proxy_error"}},
                status_code=502,
            )
    else:
        logger.error("[RETRY] all %d attempts exhausted: %s", RETRY_MAX, last_exc)
        return JSONResponse(
            {
                "error": {
                    "message": "upstream unavailable after retries",
                    "type": "upstream_timeout",
                }
            },
            status_code=502,
        )

    content_type = upstream_resp.headers.get("content-type", "")
    is_sse = "text/event-stream" in content_type
    logger.info("[RESP] status=%s sse=%s", upstream_resp.status_code, is_sse)

    # If upstream returned an error, passthrough raw response regardless of content-type
    if upstream_resp.status_code >= 400:
        logger.warning(
            "[RESP] upstream error %s (%s %s), passthrough",
            upstream_resp.status_code,
            method,
            path,
        )

        async def error_passthrough():
            err_buf = bytearray()
            try:
                async for chunk in upstream_resp.aiter_bytes():
                    if len(err_buf) < 2048:
                        err_buf.extend(chunk[: 2048 - len(err_buf)])
                    yield chunk
                detail = _extract_error_detail(bytes(err_buf))
                if detail:
                    logger.warning(
                        "[RESP] upstream %s detail (%s): %s",
                        upstream_resp.status_code,
                        path,
                        detail,
                    )
            except Exception:
                logger.exception("upstream error stream read error")
            finally:
                try:
                    await upstream_resp.aclose()
                except Exception:
                    logger.debug("upstream_resp aclose error")

        return StreamingResponse(
            error_passthrough(),
            status_code=upstream_resp.status_code,
            headers=_build_response_headers(upstream_resp, False),
        )

    if not strip_thinking or not is_sse:
        if is_sse:
            # Streaming + thinking enabled (primary adaptive traffic): forward
            # untouched, but scan the SSE stream for usage so /usage and the
            # cache-hit detection see this traffic too.
            async def passthrough():
                buffer = ""
                response_usage = {}
                try:
                    async for chunk in upstream_resp.aiter_bytes():
                        yield chunk
                        buffer += chunk.decode("utf-8", errors="replace")
                        while "\n" in buffer:
                            line, buffer = buffer.split("\n", 1)
                            _scan_sse_usage(line.rstrip("\r"), response_usage)
                except Exception:
                    logger.exception("upstream stream read error")
                finally:
                    if is_messages:
                        _log_and_track_usage(role, model_name, response_usage)
                    try:
                        await upstream_resp.aclose()
                    except Exception:
                        logger.debug("upstream_resp aclose error (may already be closed)")

            return StreamingResponse(
                passthrough(),
                status_code=upstream_resp.status_code,
                headers=_build_response_headers(upstream_resp, True),
            )

        # Non-streaming (JSON) response: buffer body and read usage from the JSON.
        async def passthrough():
            body = b""
            response_usage = {}
            try:
                async for chunk in upstream_resp.aiter_bytes():
                    body += chunk
                if is_messages and body:
                    try:
                        payload = json.loads(body)
                    except json.JSONDecodeError:
                        payload = None
                    if isinstance(payload, dict):
                        u = payload.get("usage")
                        if isinstance(u, dict):
                            response_usage.update(u)
                yield body
            except Exception:
                logger.exception("upstream stream read error")
            finally:
                if is_messages:
                    _log_and_track_usage(role, model_name, response_usage)
                try:
                    await upstream_resp.aclose()
                except Exception:
                    logger.debug("upstream_resp aclose error (may already be closed)")

        return StreamingResponse(
            passthrough(),
            status_code=upstream_resp.status_code,
            headers=_build_response_headers(upstream_resp, False),
        )

    logger.info("[FILTER] stripping thinking from SSE stream")

    async def filtered_stream():
        thinking_indices = set()
        event_types = []
        all_filtered = []
        buffer = ""
        max_buffer_bytes = 1024 * 1024  # 1MB
        response_usage = {}

        try:
            async for chunk in upstream_resp.aiter_bytes():
                text = chunk.decode("utf-8", errors="replace")
                buffer += text
                if len(buffer) > max_buffer_bytes:
                    logger.warning("[FILTER] SSE buffer overflow, truncating")
                    yield buffer.encode("utf-8")
                    buffer = ""
                    continue

                out_lines = []
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    line = line.rstrip("\r")  # C1: handle SSE \r\n per spec

                    filtered, thinking_indices = _process_sse_data_line(
                        line, thinking_indices, event_types, response_usage
                    )
                    if filtered is not None:
                        if len(all_filtered) < MAX_FILTERED_LINES:
                            all_filtered.append(filtered)
                        out_lines.append(filtered + "\n")
                if out_lines:
                    yield "".join(out_lines).encode("utf-8")

            # C1: handle trailing buffer (rstrip \r as above)
            buffer = buffer.rstrip("\r")
            if buffer.strip():
                filtered, thinking_indices = _process_sse_data_line(
                    buffer, thinking_indices, event_types, response_usage
                )
                if filtered is not None:
                    yield (filtered + "\n").encode("utf-8")

        except Exception:
            logger.exception("upstream stream read error")
        finally:
            logger.info("[RESP-EVENTS] raw=%s", event_types[:LOG_EVENT_PREVIEW])
            logger.info("[RESP-FILTERED] lines=%d", len(all_filtered))
            _log_and_track_usage(role, model_name, response_usage)
            _dump_json(
                "last_response_events.json",
                {
                    "raw_events": event_types,
                    "filtered_count": len(all_filtered),
                    "first_filtered": all_filtered[:DUMP_PREVIEW_LINES],
                    "usage": response_usage,
                },
            )
            try:
                await upstream_resp.aclose()
            except Exception:
                logger.debug("upstream_resp aclose error")

    return StreamingResponse(
        filtered_stream(),
        status_code=upstream_resp.status_code,
        headers=_build_response_headers(upstream_resp, is_sse=True),
    )


# ---- Minimal ASGI shim (replaces Starlette routing + Response) ----


class _Headers:
    """Case-insensitive request headers shim (subset of Starlette API)."""

    def __init__(self, raw: list[tuple[bytes, bytes]]):
        self._raw = raw

    def items(self) -> list[tuple[str, str]]:
        return [(k.decode("latin-1"), v.decode("latin-1")) for k, v in self._raw]

    def get(self, key: str, default: str | None = None) -> str | None:
        key_l = key.lower()
        for k, v in self._raw:
            if k.decode("latin-1").lower() == key_l:
                return v.decode("latin-1")
        return default


class _URL:
    def __init__(self, path: str):
        self.path = path


class _ClientDisconnectError(Exception):
    """Raised when the ASGI client disconnects before finishing request body upload."""


class Request:
    """Request shim exposing the subset of Starlette's Request used by handlers."""

    def __init__(self, scope: dict, receive):
        self.method = scope.get("method", "")
        self.url = _URL(scope.get("path", ""))
        self.headers = _Headers(scope.get("headers", []))
        self._scope = scope
        self._receive = receive
        self._body = b""

    async def body(self) -> bytes:
        if not self._body:
            while True:
                message = await self._receive()
                msg_type = message.get("type")
                if msg_type == "http.request":
                    self._body += message.get("body", b"")
                    if not message.get("more_body", False):
                        break
                elif msg_type == "http.disconnect":
                    raise _ClientDisconnectError()
        return self._body


class JSONResponse:
    """JSON response exposing a `.body` bytes attribute (Starlette-compatible)."""

    def __init__(self, content, status_code: int = 200, headers=None):
        self.body = json.dumps(content, ensure_ascii=False).encode("utf-8")
        self.status_code = status_code
        self.headers = headers or {}
        self.raw_headers = [(b"content-type", b"application/json")]
        for k, v in self.headers.items():
            self.raw_headers.append((k.lower().encode("latin-1"), str(v).encode("latin-1")))


class StreamingResponse:
    """Streaming response wrapping an async iterator of byte chunks."""

    def __init__(self, content, status_code: int = 200, headers=None):
        self.body_iterator = content
        self.status_code = status_code
        self.headers = headers or {}


def _to_ascii_headers(headers: list[tuple[str, str]]) -> list[tuple[bytes, bytes]]:
    return [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers]


async def _send_response(send, response) -> None:
    """Send a JSONResponse or StreamingResponse over the ASGI `send` callable."""
    if isinstance(response, StreamingResponse):
        await send(
            {
                "type": "http.response.start",
                "status": response.status_code,
                "headers": _to_ascii_headers(list(response.headers.items())),
            }
        )
        async for chunk in response.body_iterator:
            await send(
                {"type": "http.response.body", "body": chunk, "more_body": True}
            )
        await send({"type": "http.response.body", "body": b"", "more_body": False})
    else:
        await send(
            {
                "type": "http.response.start",
                "status": response.status_code,
                "headers": response.raw_headers,
            }
        )
        await send(
            {"type": "http.response.body", "body": response.body, "more_body": False}
        )


def _route(scope: dict):
    """Resolve (handler, is_match) for the given ASGI http scope."""
    path = scope.get("path", "")
    method = scope.get("method", "")
    if path == "/health" and method == "GET":
        return health, True
    if path == "/usage" and method == "GET":
        return usage_endpoint, True
    if path == "/admin/circuit/reset" and method == "POST":
        return admin_reset_circuit, True
    if method == "POST":
        return proxy, True
    return None, False


# ---- Application factory ----

_shutting_down = False


@asynccontextmanager
async def lifespan(app):
    global _shutting_down
    logger.info("started v%s (upstream=%s)", VERSION, DEEPSEEK_BASE)
    _start_health_check()
    yield
    logger.info("shutting down — draining active connections")
    _shutting_down = True
    _stop_health_check()
    # Allow a grace period for in-flight requests to complete
    try:
        await asyncio.sleep(5)
    except asyncio.CancelledError:
        pass
    if _shared_client and not _shared_client.is_closed:
        await _shared_client.aclose()
    logger.info("shutdown complete")


def create_app():
    """Return a hand-written ASGI callable (replaces Starlette)."""

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            cm = None
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    cm = lifespan(None)
                    await cm.__aenter__()
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    if cm is not None:
                        await cm.__aexit__(None, None, None)
                    await send({"type": "lifespan.shutdown.complete"})
                    return
            return

        if scope["type"] != "http":
            raise RuntimeError(f"unsupported scope type: {scope['type']}")

        handler, matched = _route(scope)
        if not matched:
            response = JSONResponse({"detail": "Not Found"}, status_code=404)
        else:
            request = Request(scope, receive)
            response = await handler(request)
        await _send_response(send, response)

    return app
