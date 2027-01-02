"""
Tool Compass Gateway - MCP Proxy Server
A semantic routing gateway that aggregates multiple MCP servers.

Architecture (based on 2026 best practices):
- Semantic search via HNSW + nomic-embed-text (MCP-Zero pattern)
- Progressive disclosure: compass() -> describe() -> execute()
- Configurable backend connections (stdio subprocess)
- 98% token reduction vs loading all tool schemas

Usage:
    python gateway.py              # Start gateway server
    python gateway.py --sync       # Sync tools from backends and rebuild index
    python gateway.py --test       # Run test queries
    python gateway.py --config     # Show current configuration

HTTP mode (PORT env var set) exposes three operational endpoints:

    GET /health   — Liveness probe. Always 200 while the process is up.
                    Returns ``{status, server, version}``.
    GET /ready    — Deep readiness probe (GW-FT-003). 200 only when the index
                    is loaded, Ollama is reachable (or the circuit breaker is
                    closed), and at least one configured backend is connected.
                    Otherwise 503 with per-check detail. Result is cached for
                    30s so load-balancer polling cannot DoS Ollama.
    GET /metrics  — Prometheus text format (GW-FT-003). Exposes counters and
                    gauges for search volume, Ollama availability, per-backend
                    health, embedder p95 latency / failures, and index age /
                    orphaned-vector counts. No ``prometheus_client`` dep — the
                    text is emitted manually.
"""

import asyncio
import argparse
import hmac
import inspect
import logging
import json
import math
import os
import re
import sqlite3
import time
import uuid
from collections import defaultdict
from typing import Optional, List, Dict, Any

from _version import __version__

# MCP imports
# mcp 2.x renamed FastMCP -> MCPServer (mcp.server.mcpserver); the 1.x import
# path (mcp.server.fastmcp) was removed. Our dependency floor spans both
# (mcp>=1.0.0,<3.0.0), so try the 2.x name first and fall back to the 1.x name,
# then alias to a single local name (FastMCP) so the rest of this module is
# version-agnostic. The server object's surface used here — .tool(), .run(),
# .settings.log_level, .streamable_http_app(), ._custom_starlette_routes,
# .run_streamable_http_async — is present under both names; the host/port/
# transport_security plumbing that *did* move is handled in build_http_app()
# and _run_http() below.
try:
    from mcp.server.mcpserver import MCPServer as FastMCP, Context
except ImportError:
    try:
        from mcp.server.fastmcp import FastMCP, Context
    except ImportError:
        import sys as _sys

        # BE-A-016: diagnostics belong on stderr, not stdout — MCP stdio mode
        # treats stdout as JSON-RPC framing, so a print() here corrupts the
        # protocol envelope.
        print(
            "MCP server class not installed. Install with: pip install mcp",
            file=_sys.stderr,
        )
        raise

# ToolAnnotations lives in mcp.types under BOTH the 1.x and 2.x SDKs (it is
# independent of the FastMCP -> MCPServer rename handled above), so a single
# import path is version-agnostic across our mcp>=1.0.0,<3.0.0 floor. Every
# @mcp.tool() below declares all four explicit boolean behavior hints
# (readOnlyHint / destructiveHint / idempotentHint / openWorldHint) via this
# type; .tool(annotations=...) serializes them with their camelCase JSON
# aliases into tools/list. See the "TOOL BEHAVIOR ANNOTATIONS" note below for
# the per-hint audit rationale.
import mcp.types as _mcp_types
from mcp.types import (
    AudioContent,
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    TextContent,
    TextResourceContents,
    ToolAnnotations,
)

from indexer import (
    CompassIndex,
    SearchResult,
    resolve_runtime_hnsw_path,
    resolve_runtime_tools_db_path,
)
from tool_manifest import ToolDefinition
from config import (
    load_config,
    CompassConfig,
    CONFIG_PATH,
    redact_url_credentials,
    _redact_structural,
)

# Use simple backend client to avoid anyio conflicts when nested inside another MCP server
from backend_client_simple import (
    SimpleBackendManager as BackendManager,
    TOOL_CALL_TIMEOUT,
)
from analytics import CompassAnalytics, get_analytics
from sync_manager import SyncManager, get_sync_manager
from chain_indexer import ChainIndexer, get_chain_indexer

_ResourceLink = getattr(_mcp_types, "ResourceLink", None)


def _tool_annotations(
    *,
    read_only_hint: bool,
    destructive_hint: bool,
    idempotent_hint: bool,
    open_world_hint: bool,
) -> ToolAnnotations:
    """Construct ToolAnnotations compatible across both mcp 1.x and mcp 2.x."""
    fields = getattr(ToolAnnotations, "model_fields", {}) or {}
    if "readOnlyHint" in fields and "read_only_hint" not in fields:
        return ToolAnnotations(
            readOnlyHint=read_only_hint,
            destructiveHint=destructive_hint,
            idempotentHint=idempotent_hint,
            openWorldHint=open_world_hint,
            read_only_hint=read_only_hint,
            destructive_hint=destructive_hint,
            idempotent_hint=idempotent_hint,
            open_world_hint=open_world_hint,
        )
    return ToolAnnotations(
        read_only_hint=read_only_hint,
        destructive_hint=destructive_hint,
        idempotent_hint=idempotent_hint,
        open_world_hint=open_world_hint,
    )


# Configure logging
# CFGDOC-01: honor the LOG_LEVEL env var that .env.example advertises and
# docker-compose's dev profile sets to DEBUG. Previously hardcoded to INFO,
# making the documented dev-debug workflow a silent no-op. Unknown values fall
# back to INFO via getattr's default.
logging.basicConfig(
    level=getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Initialize MCP server
mcp = FastMCP("tool-compass-gateway")

# ---------------------------------------------------------------------------
# Runtime assumptions (single-process MCP server):
# - The gateway runs as a single process (FastMCP over stdio).
# - Module-level singletons are initialized lazily with asyncio.Lock
#   (double-checked locking) to handle concurrent coroutine access.
# - NOT thread-safe by design — MCP servers are single-threaded async.
# - For the Gradio UI (multi-threaded), see ui.py which uses threading.Lock.
# ---------------------------------------------------------------------------
_compass_index: Optional[CompassIndex] = None
_backend_manager: Optional[BackendManager] = None
_config: Optional[CompassConfig] = None
_analytics: Optional[CompassAnalytics] = None
_sync_manager: Optional[SyncManager] = None
_chain_indexer: Optional[ChainIndexer] = None
_startup_sync_done: bool = False

# GW-B-001 / GW-B-009: runtime health state surfaced via compass_status().
# The gateway degrades gracefully when a dependency is down — compass() falls
# back to lexical search, describe() falls back to the backend path — and
# every response envelope tells the user *why* results look different.
_health_state: Dict[str, Any] = {
    "ollama_available": True,
    "last_ollama_check": 0.0,
    "last_ollama_error": None,
    "index_available": True,
    "last_index_error": None,
}


# BE-B-011: registered by build_http_app() so health-state changes invalidate
# the /ready cache immediately. Module-level so tests don't import HTTP code.
_ready_cache_invalidators: List[Any] = []


def _invalidate_ready_cache() -> None:
    """Call every registered ready-cache invalidator (BE-B-011)."""
    for fn in _ready_cache_invalidators:
        try:
            fn()
        except Exception as e:
            logger.debug(f"ready cache invalidator failed: {e}")


def _mark_ollama_down(err: BaseException) -> None:
    """Record an Ollama failure so status + hints can surface it."""
    _health_state["ollama_available"] = False
    _health_state["last_ollama_check"] = time.time()
    _health_state["last_ollama_error"] = f"{type(err).__name__}: {err}"
    _invalidate_ready_cache()


def _mark_ollama_up() -> None:
    _health_state["ollama_available"] = True
    _health_state["last_ollama_check"] = time.time()
    _health_state["last_ollama_error"] = None
    _invalidate_ready_cache()


# ---------------------------------------------------------------------------
# BE-B-001: structured error envelope.
#
# All @mcp.tool() entry points that previously returned a bare
# `{error: "..."}` string now route through _error_envelope(). The shape mirrors
# RFC 9457 (Problem Details), MCP `isError`, and Stripe's 3-level taxonomy:
#
#   {type, title, code, category, detail, retryable, instance: trace_id,
#    retry_after_seconds?, suggestions?, nearest_tools?}
#
# LLM consumers can switch strategies on `code` (e.g. "tool_not_found" ->
# present nearest_tools), `category` ("validation" vs "service_unavailable"),
# and `retryable` (bool — don't re-issue the same call on validation errors).
# ---------------------------------------------------------------------------

# Closed enum of error categories. Keep this list small — LLM consumers
# pattern-match on it.
_ERROR_CATEGORIES = {
    "validation",
    "not_found",
    "backend_error",
    "service_unavailable",
    "configuration",
    # FEAT-06: policy-forbidden tool call (allow/deny glob at the execute
    # boundary). Distinct from validation/not_found so an LLM consumer knows
    # NOT to retry with a different argument — the tool is administratively
    # blocked.
    "forbidden",
}

# Closed enum of error codes (extend deliberately, not opportunistically).
_ERROR_CODES = {
    "tool_not_found",
    "backend_unreachable",
    "backend_timeout",
    "backend_connect_failed",
    "ollama_unavailable",
    "index_unhealthy",
    "invalid_argument",
    "invalid_action",
    "sync_disabled",
    "analytics_disabled",
    "chain_indexing_disabled",
    "analytics_unavailable",
    "chain_indexer_unavailable",
    "sync_manager_unavailable",
    "execute_unhandled_exception",
    # FEAT-06: tool blocked by the resolving backend's allow/deny policy.
    "tool_denied",
    "chain_not_found",
    "resource_not_found",
    "prompt_not_found",
}


def _error_envelope(
    code: str,
    title: str,
    detail: str,
    *,
    category: str = "backend_error",
    retryable: bool = False,
    trace_id: Optional[str] = None,
    retry_after_seconds: Optional[float] = None,
    nearest_tools: Optional[List[Dict[str, Any]]] = None,
    suggestions: Optional[List[str]] = None,
    **extras: Any,
) -> Dict[str, Any]:
    """Build a structured error envelope (BE-B-001).

    Args:
        code: Short machine-readable code from _ERROR_CODES. Unknown codes log
            a warning but pass through — never raise from an error helper.
        title: One-line human-readable summary (Nielsen #9: name the failure
            mode discretely).
        detail: Longer human-readable explanation. Safe to interpolate
            user-supplied values; never include secrets.
        category: One of _ERROR_CATEGORIES.
        retryable: True iff the caller may retry the same call and reasonably
            expect a different outcome (e.g. transient network error). False
            for validation / not-found.
        trace_id: Correlation id (used as the `instance` field per RFC 9457).
        retry_after_seconds: Hint for transient failures.
        nearest_tools: For tool_not_found, an array of {tool, score, server,
            category} entries the user might have meant. Critical LLM-recovery
            signal — let the agent retry against the suggested name without
            hallucinating.
        suggestions: Generic free-form next-action hints (legacy "hint" field
            ports cleanly into this).

    Returns:
        Dict with stable keys. Always carries `error: True` for fast detection
        AND `error: <legacy string>` shape compatibility via the "error" key
        being a dict with `code`, etc. Existing callers checking
        ``if "error" in resp`` keep working; new callers can branch on
        ``resp["error"]["code"]``.
    """
    if code not in _ERROR_CODES:
        logger.warning(f"_error_envelope: unknown code {code!r}")
    if category not in _ERROR_CATEGORIES:
        logger.warning(f"_error_envelope: unknown category {category!r}")

    payload: Dict[str, Any] = {
        "type": f"compass.error.{code}",
        "title": title,
        "code": code,
        "category": category,
        "detail": detail,
        "retryable": bool(retryable),
    }
    if trace_id is not None:
        payload["instance"] = trace_id
    if retry_after_seconds is not None:
        try:
            payload["retry_after_seconds"] = float(retry_after_seconds)
        except (TypeError, ValueError):
            payload["retry_after_seconds"] = 5.0
    if nearest_tools:
        payload["nearest_tools"] = nearest_tools
    if suggestions:
        payload["suggestions"] = suggestions
    for k, v in extras.items():
        payload[k] = v

    return {
        # Legacy callers (and tests) check `"error" in resp` — keep that True
        # by surfacing the string form here in addition to the structured
        # envelope. The structured form is canonical for LLM consumers.
        "error": detail,
        "error_envelope": payload,
        "trace_id": trace_id,
    }


def _augment_with_health(response: Dict[str, Any]) -> Dict[str, Any]:
    """Stamp `degraded` + `degraded_reasons` onto a response (BE-B-003).

    Idempotent — re-applying never doubles up reasons. Safe to call on
    error envelopes (they're dicts).

    Hystrix / Nygard pattern: every response that was served from a fallback
    path (or whose surrounding subsystem is in degraded state) MUST carry a
    structured boolean, not just a human-readable warning. LLM agents skip
    prose warnings but act on structured flags.
    """
    if not isinstance(response, dict):
        return response

    reasons: List[str] = []
    if not _health_state.get("ollama_available", True):
        reasons.append("ollama_unavailable")
    if not _health_state.get("index_available", True):
        reasons.append("index_unhealthy")

    # If the response itself already declared degraded=True, preserve that.
    already_degraded = bool(response.get("degraded"))
    is_degraded = already_degraded or bool(reasons)
    response["degraded"] = is_degraded
    if reasons:
        existing = response.get("degraded_reasons") or []
        merged: List[str] = []
        for r in list(existing) + reasons:
            if r not in merged:
                merged.append(r)
        response["degraded_reasons"] = merged
    elif "degraded_reasons" not in response and is_degraded:
        response["degraded_reasons"] = []
    return response


def _cold_start_envelope(
    error: BaseException, *, trace_id: Optional[str] = None
) -> Dict[str, Any]:
    """Structured envelope for the get_index() cold-start RuntimeError.

    GW-A-001: get_index() raises a RuntimeError when there is no baked index
    on disk AND Ollama is unreachable — it cannot build the index without
    embeddings. The handlers that call get_index() at the top of their body
    (compass / describe / compass_categories) must surface that as the same
    structured `service_unavailable` envelope that compass_status /
    compass_audit already degrade into, never as a raw stack to the caller.

    The code distinguishes the two halves of the precondition: if the
    embedding service is known-down we report `ollama_unavailable` (stable
    code; title/suggestions follow embedding_provider); otherwise the index
    itself is the blocker (`index_unhealthy`). Both are retryable.
    """
    cfg = None
    try:
        cfg = get_config()
    except Exception:
        cfg = None
    ollama_down = not _health_state.get("ollama_available", True)
    code = "ollama_unavailable" if ollama_down else "index_unhealthy"
    if ollama_down:
        title = (
            "Ollama unavailable"
            if _is_ollama_embedding_provider(cfg)
            else "Embedding service unavailable"
        )
    else:
        title = "Index unhealthy"
    return _augment_with_health(
        _error_envelope(
            code=code,
            title=title,
            detail=f"Tool index unavailable on cold start: {error}",
            category="service_unavailable",
            retryable=True,
            trace_id=trace_id,
            suggestions=_embedding_recovery_suggestions(cfg, include_sync=True),
        )
    )


# Process-wide counters for /metrics (BE-B-002).
# Kept here so all four signals live in one place. Locks unnecessary in MCP
# stdio mode (single async event loop); in HTTP mode the GIL + atomic int
# increments are sufficient for the precision Prometheus expects.
_metric_counters: Dict[str, Any] = {
    "lexical_fallback_total": 0,
    "degraded_responses_total": defaultdict(int),  # keyed by reason
    "circuit_breaker_transitions_total": defaultdict(int),  # keyed by from->to
    "fallback_invocations_total": defaultdict(int),  # keyed by type
}


def _record_lexical_fallback() -> None:
    _metric_counters["lexical_fallback_total"] = (
        _metric_counters["lexical_fallback_total"] + 1
    )
    _metric_counters["fallback_invocations_total"]["lexical"] += 1


def _record_degraded_response(reason: str) -> None:
    _metric_counters["degraded_responses_total"][reason] += 1


def _record_breaker_transition(from_state: str, to_state: str) -> None:
    key = f"{from_state}->{to_state}"
    _metric_counters["circuit_breaker_transitions_total"][key] += 1


# SC-001 sibling: per-event-loop singleton-init locks. A module-global
# asyncio.Lock binds its internal waiter Future to the first loop that awaits
# it under contention, then raises "bound to a different event loop" when the
# CLI (fresh asyncio.run per subcommand) or the Gradio UI (worker-thread
# asyncio.run) awaits the same lock from another loop. Key locks on the running
# loop id instead — mirrors embedder._get_global_embed_semaphore.
_loop_init_locks: Dict[int, Dict[str, "asyncio.Lock"]] = {}


def _loop_lock(name: str) -> "asyncio.Lock":
    """Return the named singleton-init lock for the running event loop."""
    loop = asyncio.get_running_loop()
    locks = _loop_init_locks.get(id(loop))
    if locks is None:
        locks = {}
        _loop_init_locks[id(loop)] = locks
    lock = locks.get(name)
    if lock is None:
        lock = asyncio.Lock()
        locks[name] = lock
    return lock


def get_config() -> CompassConfig:
    """Get or load configuration."""
    global _config
    if _config is None:
        _config = load_config()
    return _config


# F-92e4758b: recovery copy must follow embedding_provider. Ollama-only
# strings ("ollama serve", interpolating ollama_url) send openai /
# openai-compatible operators to the wrong daemon.
_OLLAMA_EMBEDDING_PROVIDERS = frozenset({"ollama", ""})


def _embedding_provider_name(cfg: Optional[CompassConfig] = None) -> str:
    """Normalized ``embedding_provider`` (default ``ollama``)."""
    if cfg is None:
        try:
            cfg = get_config()
        except Exception:
            return "ollama"
    name = getattr(cfg, "embedding_provider", None)
    if not isinstance(name, str) or not name.strip():
        return "ollama"
    return name.strip().lower()


def _is_ollama_embedding_provider(cfg: Optional[CompassConfig] = None) -> bool:
    return _embedding_provider_name(cfg) in _OLLAMA_EMBEDDING_PROVIDERS


def _embedding_endpoint_display(cfg: Optional[CompassConfig] = None) -> str:
    """Redacted active embed endpoint for user-facing copy.

    Non-ollama providers must not interpolate ``ollama_url`` when
    ``embedding_base_url`` is unset (F-92e4758b).
    """
    if cfg is None:
        try:
            cfg = get_config()
        except Exception:
            return ""
    explicit = getattr(cfg, "embedding_base_url", None)
    if isinstance(explicit, str) and explicit.strip():
        return redact_url_credentials(explicit.strip())
    if _is_ollama_embedding_provider(cfg):
        return redact_url_credentials(getattr(cfg, "ollama_url", "") or "")
    return "(embedding_base_url unset)"


def _embedding_recovery_suggestions(
    cfg: Optional[CompassConfig] = None,
    *,
    include_sync: bool = False,
    include_retry: bool = False,
) -> List[str]:
    """Provider-aware next-action hints for embedder outages."""
    if cfg is None:
        try:
            cfg = get_config()
        except Exception:
            cfg = None
    model = getattr(cfg, "embedding_model", None) or "nomic-embed-text"
    suggestions: List[str] = []
    if _is_ollama_embedding_provider(cfg):
        suggestions.append("Start Ollama: ollama serve")
        suggestions.append(f"Pull the embedding model: ollama pull {model}")
    else:
        provider = _embedding_provider_name(cfg)
        endpoint = _embedding_endpoint_display(cfg)
        suggestions.append(
            f"Check embedding_base_url ({endpoint}) is reachable for "
            f"provider {provider!r}"
        )
        suggestions.append(
            f"Confirm embedding_model={model!r} is served by the provider"
        )
        suggestions.append("Set embedding_api_key or TOOL_COMPASS_EMBEDDING_API_KEY")
    if include_sync:
        suggestions.append("Run python gateway.py --sync to build the index")
    if include_retry:
        if _is_ollama_embedding_provider(cfg):
            suggestions.append("Retry once Ollama is reachable.")
        else:
            suggestions.append("Retry once the embedding service is reachable.")
    return suggestions


def _semantic_unavailable_warning(cfg: Optional[CompassConfig] = None) -> str:
    """Lexical-fallback warning for compass() (F-92e4758b)."""
    endpoint = _embedding_endpoint_display(cfg)
    if _is_ollama_embedding_provider(cfg):
        return (
            "Semantic search unavailable: Ollama is unreachable at "
            f"{endpoint}. Try: ollama serve. "
            "Showing keyword-based results instead."
        )
    provider = _embedding_provider_name(cfg)
    return (
        f"Semantic search unavailable: embedding provider {provider!r} is "
        f"unreachable at {endpoint}. Check embedding_base_url, "
        "embedding_model, and TOOL_COMPASS_EMBEDDING_API_KEY. "
        "Showing keyword-based results instead."
    )


def _embedder_unavailable_index_error(index_path: Any, cfg: CompassConfig) -> str:
    """RuntimeError detail when get_index() cannot build without embeddings."""
    model = getattr(cfg, "embedding_model", None) or "nomic-embed-text"
    if _is_ollama_embedding_provider(cfg):
        return (
            "Ollama not available and no cached index found at "
            f"{index_path}. Start Ollama (ollama serve) and run: "
            f"ollama pull {model}"
        )
    provider = _embedding_provider_name(cfg)
    endpoint = _embedding_endpoint_display(cfg)
    return (
        f"Embedding provider {provider!r} not available at {endpoint} and no "
        f"cached index found at {index_path}. Check embedding_base_url, "
        f"embedding_model={model!r}, and embedding_api_key / "
        "TOOL_COMPASS_EMBEDDING_API_KEY."
    )


def _embedder_from_config(cfg: CompassConfig) -> Any:
    """Build the configured Embedder (provider + resolved endpoint)."""
    from embedder import Embedder

    return Embedder(
        base_url=cfg.resolved_embedding_base_url(),
        model=cfg.embedding_model,
        provider=cfg.embedding_provider,
        api_key=getattr(cfg, "embedding_api_key", None),
        query_prefix=getattr(cfg, "embedding_query_prefix", None),
        document_prefix=getattr(cfg, "embedding_document_prefix", None),
        breaker_failure_threshold=cfg.ollama_breaker_failure_threshold,
        breaker_open_seconds=cfg.ollama_breaker_open_seconds,
        retry_attempts=cfg.ollama_retry_attempts,
        retry_backoffs=tuple(cfg.ollama_retry_backoffs),
        on_breaker_transition=_record_breaker_transition,
    )


async def get_index() -> CompassIndex:
    """Get or initialize the compass index.

    Uses double-checked locking pattern with asyncio.Lock to prevent
    race conditions when multiple coroutines call this concurrently.

    GW-B-001: If Ollama is unreachable, we still return a usable CompassIndex
    provided a prior ``db/compass.hnsw`` + ``db/tools.db`` exist on disk. The
    index won't be able to service semantic ``search()`` calls, but callers
    (compass(), describe()) can fall back to a lexical LIKE query against
    ``index.db`` and keep serving users instead of raising opaquely.
    """
    global _compass_index

    # Fast path: already initialized
    if _compass_index is not None:
        return _compass_index

    # Slow path: acquire lock and check again
    async with _loop_lock("index"):
        # Double-check after acquiring lock (another coroutine may have initialized)
        if _compass_index is not None:
            return _compass_index

        # BE-B-014 + BE-B-008: pass tunables from CompassConfig so operators
        # can re-shape the index + breaker without code edits. BE-B-002:
        # on_breaker_transition fires the breaker_transitions_total counter.
        cfg = get_config()
        embedder = _embedder_from_config(cfg)
        index = CompassIndex(
            index_path=resolve_runtime_hnsw_path(cfg=cfg),
            db_path=resolve_runtime_tools_db_path(cfg=cfg),
            embedder=embedder,
            hnsw_m=cfg.hnsw_m,
            hnsw_ef_construction=cfg.hnsw_ef_construction,
            hnsw_ef_search=cfg.hnsw_ef_search,
        )

        # Try to load existing index
        if index.load_index():
            _compass_index = index
            return _compass_index

        has_backends = bool(getattr(cfg, "backends", None))
        if has_backends:
            logger.info(
                "No existing index found; initializing empty index for configured backends."
            )
        else:
            logger.warning(
                "No existing index found. Building from static demo manifest..."
            )

        # Building / syncing needs embeddings, so this is non-negotiable here.
        try:
            ollama_ok = await index.embedder.health_check()
        except Exception as e:
            _mark_ollama_down(e)
            raise RuntimeError(
                _embedder_unavailable_index_error(index.index_path, cfg)
            ) from e

        if not ollama_ok:
            _mark_ollama_down(RuntimeError("health_check returned False"))
            raise RuntimeError(_embedder_unavailable_index_error(index.index_path, cfg))

        _mark_ollama_up()

        if has_backends:
            # Never seed 78 static bridge:* demo tools when real backends are
            # configured — initialize an empty DB/index so SyncManager builds
            # strictly from configured backends.
            index.init_empty()
        else:
            # Zero-backend demo mode: build index from static manifest.
            await index.build_index()

        _compass_index = index

    return _compass_index


async def get_backends() -> BackendManager:
    """Get or initialize the backend manager.

    Uses double-checked locking pattern with asyncio.Lock.
    """
    global _backend_manager

    # Fast path
    if _backend_manager is not None:
        return _backend_manager

    # Slow path with lock
    async with _loop_lock("backend"):
        if _backend_manager is not None:
            return _backend_manager

        _backend_manager = BackendManager(get_config())

    return _backend_manager


async def get_analytics_instance() -> Optional[CompassAnalytics]:
    """Get or initialize the analytics engine.

    Uses double-checked locking pattern with asyncio.Lock.
    Returns None if analytics is disabled in config.
    """
    global _analytics
    config = get_config()

    if not config.analytics_enabled:
        return None

    # Fast path
    if _analytics is not None:
        return _analytics

    # Slow path with lock
    async with _loop_lock("analytics"):
        if _analytics is not None:
            return _analytics

        # Do not latch the singleton until load succeeds. A corrupt analytics
        # sqlite on first load must not pin a half-initialized instance (or
        # skip retries) for the process lifetime — sibling of F-1dcb1182.
        analytics = get_analytics(config=config)
        await analytics.load_hot_cache_from_db()
        _analytics = analytics

    return _analytics


async def get_sync_manager_instance() -> Optional[SyncManager]:
    """Get or initialize the sync manager.

    Uses double-checked locking pattern with asyncio.Lock.
    Returns None if auto_sync is disabled in config.
    """
    global _sync_manager
    config = get_config()

    if not config.auto_sync:
        return None

    # Fast path
    if _sync_manager is not None:
        return _sync_manager

    # Slow path with lock
    async with _loop_lock("sync_manager"):
        if _sync_manager is not None:
            return _sync_manager

        # GW-A-001 sibling: get_index() raises RuntimeError on cold start (no
        # baked index + Ollama down). Returning None here ("sync features
        # unavailable until an index exists") keeps that from escaping callers
        # like compass()'s maybe_startup_sync() as a raw stack.
        try:
            index = await get_index()
        except RuntimeError as e:
            logger.warning(f"sync manager unavailable on cold start: {e}")
            return None
        backends = await get_backends()
        _sync_manager = get_sync_manager(config, index, backends)

    return _sync_manager


async def get_chain_indexer_instance() -> Optional[ChainIndexer]:
    """Get or initialize the chain indexer.

    Uses double-checked locking pattern with asyncio.Lock.
    Returns None if chain_indexing is disabled in config.
    """
    global _chain_indexer
    config = get_config()

    if not config.chain_indexing_enabled:
        return None

    # Fast path
    if _chain_indexer is not None:
        return _chain_indexer

    # Slow path with lock
    async with _loop_lock("chain_indexer"):
        if _chain_indexer is not None:
            return _chain_indexer

        # GW-A-001 sibling: same cold-start guard as get_sync_manager_instance.
        try:
            index = await get_index()
        except RuntimeError as e:
            logger.warning(f"chain indexer unavailable on cold start: {e}")
            return None
        try:
            analytics = await get_analytics_instance()
        except Exception as e:
            # Analytics is optional for chain indexing; a corrupt metrics
            # store must not block seed/build (F-d829270e sibling).
            logger.warning(f"chain indexer: analytics unavailable: {e}")
            analytics = None
        chain_indexer = get_chain_indexer(index.embedder, analytics, config=config)

        # Load existing chain index or build it
        if not await chain_indexer.load_chain_index():
            # Seed default chains and build index
            await chain_indexer.seed_default_chains()
            await chain_indexer.build_chain_index()

        _chain_indexer = chain_indexer

    return _chain_indexer


async def maybe_startup_sync():
    """Run startup sync if enabled and not yet done.

    Uses double-checked locking pattern with asyncio.Lock to ensure
    sync only runs once even with concurrent requests.
    """
    global _startup_sync_done
    config = get_config()

    if not config.sync_check_on_startup:
        return

    # Fast path: sync already succeeded (or is disabled). Still retry
    # polling/prune — those must not permanently skip on a failed first try.
    if _startup_sync_done:
        await _retry_startup_sidecars()
        return

    # Slow path with lock
    async with _loop_lock("startup_sync"):
        # Double-check after acquiring lock
        if _startup_sync_done:
            await _retry_startup_sidecars()
            return

        # GW-A-001 sibling / F-1dcb1182: do NOT latch _startup_sync_done
        # before the work succeeds. get_sync_manager_instance() returns None
        # on cold start (index not ready); leave the flag unset there so the
        # next call retries once the index/Ollama is available. Only latch
        # once a sync actually ran (or sync is disabled), so a cold-start
        # deferral or a transient Ollama/sqlite/backend blip is not permanent.
        try:
            sync_manager = await get_sync_manager_instance()
        except Exception as e:
            logger.warning(f"Startup sync manager unavailable: {e}")
            return
        if sync_manager is None:
            if not get_config().auto_sync:
                _startup_sync_done = True  # sync disabled: nothing to do, ever
            # else cold start — leave unset to retry on a later call
            return
        try:
            await sync_manager.sync_if_needed()
        except Exception as e:
            logger.warning(f"Startup sync failed: {e}")
            # Leave unset so a later request retries. Do not start polling
            # until the first sync actually succeeded.
            return

        _startup_sync_done = True

        # auto-refresh: now that a sync_manager exists and the first sync ran,
        # start background polling (guarded on interval > 0) and opportunistically
        # prune old analytics rows once. Both are best-effort — a failure here
        # must never break the sync path, and a failed first attempt must not
        # permanently skip retries (see _retry_startup_sidecars).
        await _maybe_start_background_polling(sync_manager)
        await _maybe_prune_analytics_once()


async def _maybe_start_background_polling(sync_manager) -> bool:
    """auto-refresh: start the sync manager's background polling loop, once,
    iff ``config.sync_polling_interval > 0`` and a manager exists.

    Returns True iff a polling task was (or already is) intended to run for the
    configured interval — i.e. the interval>0 decision was taken. Returns False
    when polling is disabled (interval<=0) or no manager is available. The
    actual task-start is delegated to ``sync_manager.start_background_polling``,
    which is itself idempotent (it no-ops if a task is already live), so calling
    this more than once is safe.

    The interval is read from config and clamped there (>= 0; 0 disables), so a
    hand-edited negative value can never spin a hot loop here.
    """
    if sync_manager is None:
        return False
    interval = int(get_config().sync_polling_interval)
    if interval <= 0:
        logger.debug(
            "auto-refresh: sync_polling_interval<=0; background polling disabled."
        )
        return False
    try:
        await sync_manager.start_background_polling(interval_seconds=interval)
    except Exception as e:
        logger.warning(f"auto-refresh: failed to start background polling: {e}")
        # Decision to poll was taken (return True) but do not treat the start
        # as done — maybe_startup_sync retries via _retry_startup_sidecars.
        return True
    return True


# auto-refresh / FEAT-04: prune only once per process startup so a busy first
# minute doesn't issue a DELETE on every early compass() call.
_analytics_pruned_once = False


async def _maybe_prune_analytics_once() -> bool:
    """FEAT-04 wiring: opportunistically prune analytics rows older than
    ``config.analytics_retention_days`` exactly once per startup.

    Fully defensive (sibling B4 provides prune_old_records): guarded in
    try/except and skipped when analytics is disabled/unavailable or the method
    doesn't exist. Returns True iff a prune call was actually issued.
    """
    global _analytics_pruned_once
    if _analytics_pruned_once:
        return False
    retention = int(get_config().analytics_retention_days)
    try:
        analytics = await get_analytics_instance()
    except Exception as e:
        logger.debug(f"auto-refresh: analytics unavailable for prune: {e}")
        return False
    if analytics is None:
        if not get_config().analytics_enabled:
            _analytics_pruned_once = True  # disabled: nothing to prune, ever
        return False
    prune = getattr(analytics, "prune_old_records", None)
    if prune is None or not callable(prune):
        logger.debug("auto-refresh: prune_old_records not available; skipping.")
        return False
    try:
        removed = await prune(retention)
        _analytics_pruned_once = True
        logger.info(
            f"auto-refresh: pruned analytics rows older than {retention}d "
            f"(removed={removed})."
        )
        return True
    except Exception as e:
        logger.warning(f"auto-refresh: analytics prune failed: {e}")
        # Don't latch on failure — a later startup attempt may succeed.
        return False


async def _retry_startup_sidecars() -> None:
    """Retry polling/prune after startup sync has latched.

    `_startup_sync_done` must not make a failed first poll start or prune a
    process-lifetime skip (sibling of F-1dcb1182). start_background_polling
    is itself idempotent when a task is already live.
    """
    if int(get_config().sync_polling_interval) > 0:
        try:
            sync_manager = await get_sync_manager_instance()
        except Exception as e:
            logger.debug(f"auto-refresh: polling retry skipped: {e}")
        else:
            if sync_manager is not None:
                await _maybe_start_background_polling(sync_manager)
    if not _analytics_pruned_once:
        await _maybe_prune_analytics_once()


# =============================================================================
# GW-B-001: lexical fallback for when semantic search is unavailable.
# Simple LIKE query against the tools table — matches the same metadata fields
# the semantic index covers (name, description, category, server). No FTS5
# setup required.
# =============================================================================


# BE-B-007: cap user-supplied query length at the boundary so semantic and
# lexical paths don't waste cycles on accidental 10MB pastes. 512 chars is
# generous for natural-language intent.
_MAX_QUERY_LEN = 512


def _clamp_query(query: Optional[str]) -> str:
    """Strip + length-clamp a user-supplied query (BE-B-007)."""
    if not query:
        return ""
    q = query.strip()
    if len(q) > _MAX_QUERY_LEN:
        logger.warning(f"query length {len(q)} exceeds {_MAX_QUERY_LEN}; truncating")
        q = q[:_MAX_QUERY_LEN]
    return q


def _stamp_query_truncation(
    response: Dict[str, Any],
    *,
    was_truncated: bool,
    original_length: int,
) -> Dict[str, Any]:
    """Surface a 512-char clamp on the compass() envelope (F-761394e3).

    Keep the cap; never hide it. LLM callers that pasted a long spec must
    see ``truncated=true``, ``original_length``, a warnings[] entry, and a
    hint so they can retry with a shorter intent.
    """
    if not was_truncated or not isinstance(response, dict):
        return response
    note = (
        f"Query truncated from {original_length} to {_MAX_QUERY_LEN} "
        "characters; search used the clipped intent. Retry with a shorter "
        "intent."
    )
    response["truncated"] = True
    response["original_length"] = original_length
    existing = response.get("warnings")
    if not isinstance(existing, list):
        existing = []
    if note not in existing:
        existing.append(note)
    response["warnings"] = existing
    hint = response.get("hint")
    if isinstance(hint, str) and hint.strip():
        if "truncated" not in hint.lower():
            response["hint"] = f"{hint} {note}"
    else:
        response["hint"] = note
    return response


def _escape_like(s: str) -> str:
    """Escape SQL LIKE wildcards in user input (BE-A-007).

    SQLite LIKE treats % and _ as wildcards. The query is bound via a
    parameter so there's no SQL injection risk, but a user query containing
    'foo%bar' would otherwise match 'foobar', 'fooXbar', etc. We escape
    with a backslash and pair the LIKE clause with ``ESCAPE '\\'``.
    """
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_LEXICAL_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "check",
        "create",
        "do",
        "for",
        "from",
        "get",
        "give",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "list",
        "look",
        "make",
        "me",
        "my",
        "no",
        "not",
        "of",
        "on",
        "or",
        "our",
        "out",
        "over",
        "run",
        "set",
        "show",
        "so",
        "the",
        "their",
        "that",
        "this",
        "to",
        "turn",
        "up",
        "use",
        "using",
        "we",
        "what",
        "when",
        "which",
        "with",
        "without",
        "you",
        "your",
    }
)


_RELAY_SPLIT_RE = re.compile(
    r"\b(?:before passing|before sending|via sidecar|pair with|"
    r"pass(?:es|ing)? validated|relay(?:ed|ing)? to|forwarded to|"
    r"does not synthesize)\b",
    re.IGNORECASE,
)

_META_TOOL_TOKENS = frozenset(
    {"status", "health", "list", "info", "schema", "debug", "doctor", "version"}
)
_META_QUERY_TOKENS = frozenset(
    {
        "status",
        "health",
        "healthy",
        "list",
        "info",
        "schema",
        "debug",
        "doctor",
        "version",
        "available",
        "ready",
        "capabilities",
        "supported",
        "browse",
        "catalog",
        "show",
        "inspect",
        "enumerate",
    }
)


def _norm_stem(token: str) -> str:
    """Lightweight zero-dependency English suffix normalizer for BM25F & RRF."""
    t = (token or "").lower().strip()
    if t.startswith("repositor") or t == "repos":
        return "repo"
    if t in ("aloud", "loudness", "loudly"):
        return "loud"
    if t == "healthy":
        return "health"
    if len(t) <= 3:
        return t
    if len(t) > 5 and t.endswith("ies"):
        t = t[:-3] + "y"
    elif len(t) > 5 and t.endswith("ing"):
        t = t[:-3]
    elif len(t) > 4 and t.endswith("ed"):
        t = t[:-2]
    elif len(t) > 3 and t.endswith("s") and not t.endswith(("ss", "us")):
        t = t[:-1]
    if len(t) > 3 and t.endswith("e"):
        t = t[:-1]
    return t


def _extract_schema_tokens(
    raw_schema_val: Any, params_val: Any, examples_val: Any
) -> str:
    """Extract property names, enum values, and parameter text for BM25F Zone 4."""
    chunks: List[str] = [str(params_val or ""), str(examples_val or "")]
    if raw_schema_val:
        parsed = raw_schema_val
        if isinstance(raw_schema_val, str):
            try:
                parsed = json.loads(raw_schema_val)
            except Exception:
                parsed = None
        if isinstance(parsed, dict):
            props = parsed.get("properties")
            if isinstance(props, dict):
                for pk, pv in props.items():
                    chunks.append(str(pk))
                    if isinstance(pv, dict):
                        pdesc = pv.get("description")
                        if isinstance(pdesc, str) and pdesc:
                            chunks.append(pdesc)
                        enums = pv.get("enum")
                        if isinstance(enums, list):
                            chunks.extend(
                                str(e)
                                for e in enums
                                if isinstance(e, (str, int, float))
                            )
    return " ".join(chunks)


def _tokenize_search_terms(text: str) -> List[str]:
    """Split text on whitespace and snake/kebab/colon delimiters (>=2 alnum chars)."""
    if not text:
        return []
    out: List[str] = []
    seen = set()
    for part in re.split(r"[\s_:/.,;()\[\]-]+", text.lower()):
        tok = part.strip()
        if len(tok) >= 2 and any(ch.isalnum() for ch in tok) and tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def _ordered_query_stems(text: str) -> List[str]:
    """Extract normalized stems preserving exact order and duplicates."""
    if not text:
        return []
    out: List[str] = []
    for part in re.split(r"[\s_:/.,;()\[\]-]+", text.lower()):
        tok = part.strip()
        if len(tok) >= 2 and any(ch.isalnum() for ch in tok):
            out.append(_norm_stem(tok))
    return out


def _ordered_z1_coverage(
    z1_raw: List[str],
    z1_ordered: List[str],
    ordered_query_stems: List[str],
) -> tuple[bool, bool]:
    """Return ``(all_in_order, leading_verb_match)`` for multi-token bare tool names.

    Requires ``len(z1_ordered) >= 2`` and at least one non-stopword identifier token
    so stopword-only names cannot falsely hijack unrelated queries.
    """
    if len(z1_ordered) < 2 or not ordered_query_stems:
        return False, False
    if not any(t not in _LEXICAL_STOPWORDS for t in z1_raw):
        return False, False
    pos = 0
    for zst in z1_ordered:
        try:
            found = ordered_query_stems.index(zst, pos)
            pos = found + 1
        except ValueError:
            return False, False
    return True, (ordered_query_stems[0] == z1_ordered[0])


def _backend_meta_for_server(
    config: Optional[CompassConfig], server_name: str
) -> tuple[str, List[str], str]:
    """Return (description, keywords, category) configured for ``server_name``."""
    if config is None or not server_name:
        return "", [], ""
    backends = getattr(config, "backends", None) or {}
    backend = backends.get(server_name)
    if backend is None:
        return "", [], ""
    desc = getattr(backend, "description", "") or ""
    cat = getattr(backend, "category", "") or ""
    kws = getattr(backend, "keywords", None) or []
    return (
        str(desc).strip(),
        [str(k).strip() for k in kws if str(k).strip()],
        str(cat).strip().lower(),
    )


def _get_lightweight_catalog_snapshot(
    index: Optional[CompassIndex],
) -> Optional[Dict[str, Any]]:
    """Build or reuse a lightweight, pre-tokenized catalog snapshot on ``index``.

    Avoids repeated full-table SQLite scans, repeated ``raw_schema`` JSON blob
    reads, and duplicate Python tokenization across ``_lexical_search_fallback``,
    ``_rank_servers_for_query``, and ``_exact_name_boost_lookup``.

    Automatically invalidates on any ``CompassIndex`` write mutation, direct
    same-connection SQLite write (``total_changes``), or cross-connection write
    (``PRAGMA data_version``). Returns ``None`` for non-real/mock DB handles so
    callers fall back to their existing SQL paths.
    """
    if index is None or not isinstance(getattr(index, "db", None), sqlite3.Connection):
        return None
    version_key_fn = getattr(index, "_search_cache_version_key", None)
    if not callable(version_key_fn):
        return None
    version_key = version_key_fn()
    if version_key is None:
        return None

    cached_key = getattr(index, "_catalog_cache_key", None)
    cached_snapshot = getattr(index, "_catalog_cache", None)
    if cached_snapshot is not None and cached_key == version_key:
        return cached_snapshot

    lock = getattr(index, "_db_write_lock", None)
    try:
        if lock is not None:
            lock.acquire()
        try:
            try:
                db_rows = index.db.execute(
                    "SELECT name, description, category, server, is_core, "
                    "parameters, examples, raw_schema FROM tools"
                ).fetchall()
            except sqlite3.OperationalError:
                try:
                    db_rows = index.db.execute(
                        "SELECT name, description, category, server, is_core, "
                        "parameters, examples FROM tools"
                    ).fetchall()
                except sqlite3.OperationalError:
                    db_rows = index.db.execute(
                        "SELECT name, description, category, server FROM tools"
                    ).fetchall()
        finally:
            if lock is not None:
                lock.release()
    except sqlite3.Error as e:
        logger.debug(f"[catalog_snapshot] sqlite read failed: {e}")
        return None

    rows: List[Dict[str, Any]] = []
    rows_by_server: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    full_name_map: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    bare_name_map: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    for row in db_rows:
        row_keys = set(row.keys()) if hasattr(row, "keys") else set()
        name_val = row["name"] or ""
        desc_val = row["description"] or ""
        srv_val = row["server"] or ""
        cat_val = row["category"] or ""
        is_core = bool(row["is_core"]) if "is_core" in row_keys else False
        params_val = (row["parameters"] or "") if "parameters" in row_keys else ""
        examples_val = (row["examples"] or "") if "examples" in row_keys else ""
        # Read raw_schema once only to extract compact Zone 4 tokens; never
        # retain the large JSON blob on the cached entry.
        raw_schema_val = row["raw_schema"] if "raw_schema" in row_keys else None

        bare_name = name_val.split(":", 1)[-1]
        z1_raw = _tokenize_search_terms(bare_name)
        z1_ordered = [_norm_stem(t) for t in z1_raw if t]
        z1_stems = set(z1_ordered)

        relay_parts = _RELAY_SPLIT_RE.split(desc_val, maxsplit=1)
        primary_desc = relay_parts[0]
        relay_desc = relay_parts[1] if len(relay_parts) > 1 else ""
        z2_tokens = _tokenize_search_terms(primary_desc)
        z2_stems = {_norm_stem(t) for t in z2_tokens}
        z3_stems = {
            _norm_stem(t) for t in _tokenize_search_terms(f"{srv_val} {cat_val}")
        }
        schema_txt = _extract_schema_tokens(raw_schema_val, params_val, examples_val)
        z4_tokens = _tokenize_search_terms(schema_txt)
        z4_stems = {_norm_stem(t) for t in z4_tokens}
        z5_stems = {_norm_stem(t) for t in _tokenize_search_terms(relay_desc)}
        all_tool_stems = z1_stems | z2_stems | z3_stems | z4_stems | z5_stems

        name_lower = name_val.lower()
        bare_lower = bare_name.lower()
        desc_lower = desc_val.lower()
        srv_lower = srv_val.lower()
        cat_lower = cat_val.lower()
        params_lower = str(params_val).lower()
        examples_lower = str(examples_val).lower()

        t_blob = " ".join(
            [name_lower, desc_lower, cat_lower, params_lower, examples_lower]
        )
        t_tokens_set = set(_tokenize_search_terms(t_blob))
        t_stems_set = {_norm_stem(tok) for tok in t_tokens_set}

        entry: Dict[str, Any] = {
            "name_val": name_val,
            "name_lower": name_lower,
            "name_tokens": set(_tokenize_search_terms(name_val)),
            "bare_name_raw_set": set(z1_raw),
            "bare_lower": bare_lower,
            "z1_raw": z1_raw,
            "z1_ordered": z1_ordered,
            "desc_val": desc_val,
            "desc_lower": desc_lower,
            "srv_val": srv_val,
            "srv_lower": srv_lower,
            "cat_val": cat_val,
            "cat_lower": cat_lower,
            "is_core": is_core,
            "params_val": params_val,
            "params_lower": params_lower,
            "examples_val": examples_val,
            "examples_lower": examples_lower,
            "schema_txt": schema_txt,
            "z1": z1_stems,
            "z2": z2_stems,
            "z2_len": max(1, len(z2_tokens)),
            "z3": z3_stems,
            "z4": z4_stems,
            "z4_len": max(1, len(z4_tokens)),
            "z5": z5_stems,
            "all_stems": all_tool_stems,
            "t_tokens_set": t_tokens_set,
            "t_stems_set": t_stems_set,
        }
        rows.append(entry)
        rows_by_server[srv_val or "unknown"].append(entry)
        if name_lower:
            full_name_map[name_lower].append(entry)
        if bare_lower:
            bare_name_map[bare_lower].append(entry)

    snapshot: Dict[str, Any] = {
        "rows": rows,
        "rows_by_server": dict(rows_by_server),
        "full_name_map": dict(full_name_map),
        "bare_name_map": dict(bare_name_map),
    }
    index._catalog_cache_key = version_key
    index._catalog_cache = snapshot
    return snapshot


def _lexical_search_fallback(
    index: CompassIndex,
    query: str,
    top_k: int,
    category: Optional[str],
    server: Optional[str],
    *,
    include_bm25f: bool = False,
) -> List[Dict[str, Any]]:
    """Return up to ``top_k`` tool matches via a case-insensitive multi-field scan.

    Searches across ``name``, ``description``, ``server``, ``category``,
    ``parameters``, ``examples``, and configured backend ``description`` /
    ``keywords``. Preserves the confidence contract:
      - 0.6: whole-query substring in tool name
      - 0.55: all multi-word tokens present in tool name (e.g. 'read file' -> 'read_file')
      - 0.5: exact server name or configured server keyword match
      - 0.4: whole-query substring in tool or server description
      - 0.35: whole-query substring in category, parameters, or examples
      - 0.3: partial per-token match (ordered internally by matched-token count)
    """
    if not index or not getattr(index, "db", None):
        return []

    q = _clamp_query(query)
    if not q:
        return []

    # Preserve raw whitespace tokens (so punctuation-only queries like '%' stay
    # literal and escaped) while also adding snake/kebab sub-tokens.
    raw_tokens = [t for t in q.split() if t]
    if not raw_tokens:
        raw_tokens = [q]
    sub_tokens = _tokenize_search_terms(q)
    content_sub_tokens = [
        st for st in sub_tokens if len(st) >= 3 and st.lower() not in _LEXICAL_STOPWORDS
    ]
    effective_sub_tokens = content_sub_tokens if content_sub_tokens else sub_tokens

    tokens: List[str] = []
    seen_toks = set()
    seed_tokens = (
        content_sub_tokens if content_sub_tokens else [*raw_tokens, *sub_tokens]
    )
    for tok in seed_tokens:
        low = tok.lower()
        if low not in seen_toks:
            seen_toks.add(low)
            tokens.append(tok)

    cfg = _config if _config is not None else get_config()
    matching_meta_servers: List[str] = []
    if cfg is not None and getattr(cfg, "backends", None):
        q_low = q.lower()
        for srv_name in cfg.backends.keys():
            s_desc, s_kws, s_cat = _backend_meta_for_server(cfg, srv_name)
            s_kw_tokens = set(
                _tokenize_search_terms(" ".join([srv_name, s_cat, *s_kws]))
            )
            s_desc_tokens = set(_tokenize_search_terms(s_desc))
            meta_tokens = s_kw_tokens | s_desc_tokens
            meta_blob = " ".join([srv_name, s_desc, s_cat, *s_kws]).lower()
            if q_low in meta_blob or (
                effective_sub_tokens
                and any(st.lower() in meta_tokens for st in effective_sub_tokens)
            ):
                matching_meta_servers.append(srv_name)

    def _run_query(extended_cols: bool):
        where: List[str] = []
        params: List[Any] = []

        # When content_sub_tokens is non-empty, fetch the filtered catalog rows
        # (up to 2000) so stemmed tokens (e.g. 'improvising' -> 'improvis') and
        # corpus-wide IDF are scored accurately across every server without SQL
        # LIKE missing morphological variants. Punctuation / short queries still
        # run exact escaped LIKE clauses.
        if not content_sub_tokens:
            token_clauses: List[str] = []
            for tok in tokens:
                needle = f"%{_escape_like(tok)}%"
                if extended_cols:
                    token_clauses.append(
                        "lower(name) LIKE lower(?) ESCAPE '\\' "
                        "OR lower(description) LIKE lower(?) ESCAPE '\\' "
                        "OR lower(server) LIKE lower(?) ESCAPE '\\' "
                        "OR lower(category) LIKE lower(?) ESCAPE '\\' "
                        "OR lower(COALESCE(parameters, '')) LIKE lower(?) ESCAPE '\\' "
                        "OR lower(COALESCE(examples, '')) LIKE lower(?) ESCAPE '\\'"
                    )
                    params.extend([needle, needle, needle, needle, needle, needle])
                else:
                    token_clauses.append(
                        "lower(name) LIKE lower(?) ESCAPE '\\' "
                        "OR lower(description) LIKE lower(?) ESCAPE '\\' "
                        "OR lower(server) LIKE lower(?) ESCAPE '\\' "
                        "OR lower(category) LIKE lower(?) ESCAPE '\\'"
                    )
                    params.extend([needle, needle, needle, needle])

            if matching_meta_servers:
                placeholders = ",".join("?" for _ in matching_meta_servers)
                token_clauses.append(f"server IN ({placeholders})")
                params.extend(matching_meta_servers)

            where.append("(" + " OR ".join(token_clauses) + ")")

        if category:
            where.append("category = ?")
            params.append(category)
        if server:
            where.append("server = ?")
            params.append(server)

        cols = (
            "name, description, category, server, parameters, examples, raw_schema"
            if extended_cols
            else "name, description, category, server"
        )
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        sql = f"SELECT {cols} FROM tools{where_sql} LIMIT ?"
        params.append(max(2000, top_k * 20))
        return index.db.execute(sql, params).fetchall()

    q_lower = q.lower()
    q_raw_token_set = {t.lower() for t in sub_tokens}
    wants_meta = bool(q_raw_token_set & _META_QUERY_TOKENS)
    eval_tokens = effective_sub_tokens or raw_tokens
    eval_stems = list(dict.fromkeys(_norm_stem(st) for st in eval_tokens if st))
    ordered_q_stems = _ordered_query_stems(q)
    # Primary query clause before any relay preposition ("before sending to...",
    # "via sidecar...") so server-keyword tie-breaks reflect primary intent.
    q_primary_clause = _RELAY_SPLIT_RE.split(q, maxsplit=1)[0].strip() or q
    q_primary_sub = _tokenize_search_terms(q_primary_clause)
    primary_eval_stems = (
        list(
            dict.fromkeys(
                _norm_stem(st)
                for st in q_primary_sub
                if len(st) >= 3 and st.lower() not in _LEXICAL_STOPWORDS
            )
        )
        or eval_stems
    )

    snapshot = _get_lightweight_catalog_snapshot(index) if content_sub_tokens else None

    if snapshot is not None:
        filtered_entries = [
            pr
            for pr in snapshot["rows"]
            if (not category or pr["cat_val"] == category)
            and (not server or pr["srv_val"] == server)
        ]
        # Respect the historical cap of max(2000, top_k * 20).
        parsed_rows = filtered_entries[: max(2000, top_k * 20)]
        df_counts: Dict[str, int] = defaultdict(int)
        eval_stem_set = set(eval_stems)
        for pr in parsed_rows:
            all_st = pr["all_stems"]
            for st in eval_stem_set:
                if st in all_st:
                    df_counts[st] += 1
    else:
        try:
            rows = _run_query(extended_cols=True)
        except sqlite3.OperationalError:
            # Older schema without raw_schema or parameters/examples
            try:

                def _run_mid():
                    where_m: List[str] = []
                    params_m: List[Any] = []
                    if not content_sub_tokens:
                        t_clauses: List[str] = []
                        for tok in tokens:
                            needle = f"%{_escape_like(tok)}%"
                            t_clauses.append(
                                "lower(name) LIKE lower(?) ESCAPE '\\' "
                                "OR lower(description) LIKE lower(?) ESCAPE '\\' "
                                "OR lower(server) LIKE lower(?) ESCAPE '\\' "
                                "OR lower(category) LIKE lower(?) ESCAPE '\\' "
                                "OR lower(COALESCE(parameters, '')) LIKE lower(?) ESCAPE '\\' "
                                "OR lower(COALESCE(examples, '')) LIKE lower(?) ESCAPE '\\'"
                            )
                            params_m.extend(
                                [needle, needle, needle, needle, needle, needle]
                            )
                        if matching_meta_servers:
                            ph = ",".join("?" for _ in matching_meta_servers)
                            t_clauses.append(f"server IN ({ph})")
                            params_m.extend(matching_meta_servers)
                        where_m.append("(" + " OR ".join(t_clauses) + ")")
                    if category:
                        where_m.append("category = ?")
                        params_m.append(category)
                    if server:
                        where_m.append("server = ?")
                        params_m.append(server)
                    w_sql = (" WHERE " + " AND ".join(where_m)) if where_m else ""
                    params_m.append(max(2000, top_k * 20))
                    return index.db.execute(
                        f"SELECT name, description, category, server, parameters, examples FROM tools{w_sql} LIMIT ?",
                        params_m,
                    ).fetchall()

                rows = _run_mid()
            except sqlite3.OperationalError:
                rows = _run_query(extended_cols=False)

        # Pre-extract 5 structural BM25F-lite zones per row and compute corpus IDF
        # across the candidate rows so rare domain nouns ('lufs', 'screenplay',
        # 'godot', 'stack', 'japanese') outweigh common words ('tool', 'json').
        parsed_rows = []
        df_counts = defaultdict(int)
        for row in rows:
            row_keys = set(row.keys()) if hasattr(row, "keys") else set()
            name_val = row["name"] or ""
            desc_val = row["description"] or ""
            srv_val = row["server"] or ""
            cat_val = row["category"] or ""
            params_val = (row["parameters"] or "") if "parameters" in row_keys else ""
            examples_val = (row["examples"] or "") if "examples" in row_keys else ""
            raw_schema_val = row["raw_schema"] if "raw_schema" in row_keys else None

            bare_name = name_val.split(":", 1)[-1]
            z1_raw = _tokenize_search_terms(bare_name)
            z1_ordered = [_norm_stem(t) for t in z1_raw if t]
            z1_stems = set(z1_ordered)

            relay_parts = _RELAY_SPLIT_RE.split(desc_val, maxsplit=1)
            primary_desc = relay_parts[0]
            relay_desc = relay_parts[1] if len(relay_parts) > 1 else ""
            z2_tokens = _tokenize_search_terms(primary_desc)
            z2_stems = {_norm_stem(t) for t in z2_tokens}
            z3_stems = {
                _norm_stem(t) for t in _tokenize_search_terms(f"{srv_val} {cat_val}")
            }
            schema_txt = _extract_schema_tokens(
                raw_schema_val, params_val, examples_val
            )
            z4_tokens = _tokenize_search_terms(schema_txt)
            z4_stems = {_norm_stem(t) for t in z4_tokens}
            z5_stems = {_norm_stem(t) for t in _tokenize_search_terms(relay_desc)}

            all_tool_stems = z1_stems | z2_stems | z3_stems | z4_stems | z5_stems
            for st in set(eval_stems):
                if st in all_tool_stems:
                    df_counts[st] += 1

            parsed_rows.append(
                {
                    "name_val": name_val,
                    "name_lower": name_val.lower(),
                    "name_tokens": set(_tokenize_search_terms(name_val)),
                    "bare_name_raw_set": set(z1_raw),
                    "z1_raw": z1_raw,
                    "z1_ordered": z1_ordered,
                    "desc_val": desc_val,
                    "desc_lower": desc_val.lower(),
                    "srv_val": srv_val,
                    "srv_lower": srv_val.lower(),
                    "cat_val": cat_val,
                    "cat_lower": cat_val.lower(),
                    "params_val": params_val,
                    "params_lower": str(params_val).lower(),
                    "examples_val": examples_val,
                    "examples_lower": str(examples_val).lower(),
                    "schema_txt": schema_txt,
                    "z1": z1_stems,
                    "z2": z2_stems,
                    "z2_len": max(1, len(z2_tokens)),
                    "z3": z3_stems,
                    "z4": z4_stems,
                    "z4_len": max(1, len(z4_tokens)),
                    "z5": z5_stems,
                    "all_stems": all_tool_stems,
                }
            )

    n_docs = max(1, len(parsed_rows))
    avg_z2_len = max(8.0, sum(pr["z2_len"] for pr in parsed_rows) / float(n_docs))
    avg_z4_len = max(8.0, sum(pr["z4_len"] for pr in parsed_rows) / float(n_docs))
    idf_map: Dict[str, float] = {
        st: math.log((n_docs + 1.0) / (df_counts.get(st, 0) + 0.5)) + 1.0
        for st in set(eval_stems)
    }
    query_idf_sum = sum(idf_map.get(st, 1.0) for st in eval_stems)

    # d3aa2b53: precompute lowercased query tokens and per-server metadata tokens
    # once per search instead of retokenizing server metadata and joining 9 fields
    # on every tool row.
    eval_tokens_lower = tuple(tok.lower() for tok in eval_tokens)
    srv_meta_cache: Dict[str, tuple] = {}

    def _get_srv_meta_scored(srv_key: str, srv_low: str) -> tuple:
        cached = srv_meta_cache.get(srv_key)
        if cached is not None:
            return cached
        s_desc, s_kws, s_cat = _backend_meta_for_server(cfg, srv_key)
        s_desc_lower = s_desc.lower()
        s_kws_lower = [k.lower() for k in s_kws]
        s_kw_stems = {
            _norm_stem(t)
            for t in _tokenize_search_terms(" ".join([srv_low, s_cat, *s_kws_lower]))
        }
        s_desc_stems = {_norm_stem(t) for t in _tokenize_search_terms(s_desc_lower)}
        s_kw_matched = {st for st in primary_eval_stems if st in s_kw_stems}
        s_desc_only = {
            st
            for st in primary_eval_stems
            if st in s_desc_stems and st not in s_kw_stems
        }
        s_meta_hits = len(s_kw_matched) + len(s_desc_only)
        s_blob = " ".join([srv_low, s_desc_lower, s_cat, *s_kws_lower])
        entry = (
            s_desc_lower,
            s_kws_lower,
            s_cat,
            s_kw_matched,
            s_desc_only,
            s_meta_hits,
            s_blob,
        )
        srv_meta_cache[srv_key] = entry
        return entry

    scored: List[tuple[float, float, int, str, Dict[str, Any]]] = []
    for pr in parsed_rows:
        name_val = pr["name_val"]
        desc_val = pr["desc_val"]
        srv_val = pr["srv_val"]
        cat_val = pr["cat_val"]
        params_val = pr["params_val"]
        examples_val = pr["examples_val"]

        name_lower = pr.get("name_lower") if "name_lower" in pr else name_val.lower()
        desc_lower = pr.get("desc_lower") if "desc_lower" in pr else desc_val.lower()
        srv_lower = pr.get("srv_lower") if "srv_lower" in pr else srv_val.lower()
        cat_lower = pr.get("cat_lower") if "cat_lower" in pr else cat_val.lower()
        params_lower = (
            pr.get("params_lower") if "params_lower" in pr else str(params_val).lower()
        )
        examples_lower = (
            pr.get("examples_lower")
            if "examples_lower" in pr
            else str(examples_val).lower()
        )

        (
            srv_desc_lower,
            srv_kws_lower,
            srv_cat,
            srv_kw_stems_matched,
            srv_desc_only_matched,
            srv_meta_hits,
            srv_blob,
        ) = _get_srv_meta_scored(srv_val, srv_lower)
        name_tokens = (
            pr.get("name_tokens")
            if "name_tokens" in pr
            else set(_tokenize_search_terms(name_val))
        )

        # 5-Zone BM25F-lite score with Okapi per-zone length normalization
        # (b=0.65 on description & schema zones, clamped [0.8, 3.5]) so verbose
        # 120-word contract boilerplate cannot drown concise capability tools.
        z2_norm = min(3.5, max(0.8, 0.35 + 0.65 * (pr["z2_len"] / avg_z2_len)))
        z4_norm = min(3.5, max(0.8, 0.35 + 0.65 * (pr["z4_len"] / avg_z4_len)))
        bm25f = 0.0
        tool_stem_hits = 0
        matched_tool_stems = set()
        for st in eval_stems:
            idf = idf_map.get(st, 1.0)
            z_w = 0.0
            if st in pr["z1"]:
                z_w = max(z_w, 3.8)
            if st in pr["z2"]:
                z_w = max(z_w, 2.2 / z2_norm)
            if st in pr["z3"]:
                z_w = max(z_w, 1.8)
            if st in pr["z4"]:
                z_w = max(z_w, 1.4 / z4_norm)
            if st in pr["z5"]:
                z_w = max(z_w, 0.45 / z2_norm)
            if z_w > 0.0:
                bm25f += idf * z_w
                tool_stem_hits += 1
                matched_tool_stems.add(st)

        # Only credit server domain terms not already counted inside tool zones so
        # a single repeated word ('character' in both tool desc and server keywords)
        # is never double-counted over multi-concept coverage.
        novel_srv_kw_hits = len(srv_kw_stems_matched - matched_tool_stems)
        novel_srv_desc_hits = len(srv_desc_only_matched - matched_tool_stems)
        distinct_covered = len(
            matched_tool_stems | srv_kw_stems_matched | srv_desc_only_matched
        )

        substr_hits = sum(
            1
            for tok in eval_tokens_lower
            if (
                tok in name_lower
                or tok in desc_lower
                or tok in srv_blob
                or tok in cat_lower
                or tok in params_lower
                or tok in examples_lower
            )
        )
        matched_count = max(tool_stem_hits + srv_meta_hits, substr_hits)

        is_passive_meta = bool(pr["bare_name_raw_set"] & _META_TOOL_TOKENS)
        z1_ordered_match, z1_leading_verb = (
            _ordered_z1_coverage(pr["z1_raw"], pr["z1_ordered"], ordered_q_stems)
            if not (is_passive_meta and not wants_meta)
            else (False, False)
        )

        # When scanning the full catalog (content_sub_tokens path), drop rows
        # that matched neither any tool zone, nor server metadata, nor substring.
        if (
            content_sub_tokens
            and bm25f == 0.0
            and srv_meta_hits == 0
            and substr_hits == 0
            and not z1_ordered_match
        ):
            continue

        # Passive inspection guard: gently discount `*_status` / `*_info` / `*_list`
        # within a server when the query expresses an action rather than diagnostics.
        if not wants_meta and is_passive_meta:
            bm25f *= 0.72

        if q_lower in name_lower:
            confidence = 0.6
        elif len(sub_tokens) >= 2 and all(
            st in name_tokens or st in name_lower or _norm_stem(st) in pr["z1"]
            for st in sub_tokens
        ):
            confidence = 0.55
        elif (
            q_lower == srv_lower
            or q_lower in srv_kws_lower
            or srv_meta_hits >= 2
            or (srv_meta_hits >= 1 and tool_stem_hits >= 1)
        ):
            confidence = 0.5
        elif q_lower in desc_lower or (srv_desc_lower and q_lower in srv_desc_lower):
            confidence = 0.4
        elif (
            q_lower in cat_lower
            or (params_lower and q_lower in params_lower)
            or (examples_lower and q_lower in examples_lower)
        ):
            confidence = 0.35
        else:
            confidence = 0.3

        # Add an intra-server-neutral domain tie-break on non-meta action tools
        # (discounted on passive inspection tools when !wants_meta) so servers
        # whose domain keywords/descriptions match primary intent (e.g.
        # 'table-reads' + 'loudness' -> voice) outrank incidental generic verb
        # matches ('read' -> artifact_read) without distorting intra-server
        # competition between action tools. When a capability tool matches BOTH
        # its own tool zones and 2+ server-domain concepts, grant a compound
        # domain+capability synergy bonus.
        if is_passive_meta and not wants_meta:
            srv_kw_w = 0.35
            srv_desc_w = 0.35
            coord_bonus = 0.0
        else:
            srv_kw_w = 2.5
            srv_desc_w = 1.8
            coord_bonus = (
                4.2 * max(0, distinct_covered - 1)
                if (tool_stem_hits >= 1 and srv_meta_hits >= 1)
                else 0.0
            )
        # Ordered Zone-1 Identifier-Stem Coverage bonus: when 100% of a
        # multi-token bare tool identifier (e.g. list_songs -> ['list', 'song'])
        # appears in order in the query (even separated by adjectives), reward
        # it strongly above Zone 2/4 boilerplate mentions, with an extra boost
        # when the leading query verb matches the tool's verb prefix.
        z1_order_bonus = 0.0
        if z1_ordered_match:
            z1_order_bonus += max(12.0, 1.35 * query_idf_sum) + (
                4.0 * len(pr["z1_ordered"])
            )
            if z1_leading_verb:
                z1_order_bonus += max(16.0, 1.55 * query_idf_sum)
        rank_score = (
            bm25f
            + (srv_kw_w * novel_srv_kw_hits)
            + (srv_desc_w * novel_srv_desc_hits)
            + coord_bonus
            + z1_order_bonus
        )

        # Exact tool-name queries (0.6 / 0.55) stay pinned above general matches;
        # all general matches (<= 0.5) rank directly by 5-zone BM25F + mild server
        # keyword tie-break so a 6-term primary capability match (e.g. comic_timing)
        # is never leapfrogged by a 1-word server-keyword mention in a relay clause.
        name_pin = confidence if confidence >= 0.55 else 0.0
        entry_dict: Dict[str, Any] = {
            "tool": name_val,
            "description": desc_val,
            "server": srv_val,
            "category": cat_val,
            "confidence": confidence,
            "degraded": True,
        }
        if include_bm25f:
            entry_dict["_bm25f"] = round(rank_score, 6)
            entry_dict["_z1_ordered"] = z1_ordered_match
            entry_dict["_z1_leading"] = z1_leading_verb
        scored.append(
            (
                name_pin,
                round(rank_score, 6),
                confidence,
                matched_count,
                name_val,
                entry_dict,
            )
        )

    scored.sort(key=lambda item: (-item[0], -item[1], -item[2], -item[3], item[4]))
    return [item[5] for item in scored[:top_k]]


def _rank_servers_for_query(
    index: Optional[CompassIndex],
    config: Optional[CompassConfig],
    manager: Optional[Any],
    query: Optional[str] = None,
    category: Optional[str] = None,
    semantic_matches: Optional[List[Dict[str, Any]]] = None,
    include_sample_tools: bool = True,
) -> List[Dict[str, Any]]:
    """DISC-03: Rank and summarize MCP servers by intent, keyword, or category.

    Pure in-memory + SQLite read (zero subprocesses, zero network calls).
    Combines indexed tool rows with configured backend metadata (`description`,
    `keywords`, `category`), auto-synthesizing concise descriptions and keywords
    for backends that omitted explicit metadata.
    """
    rows_by_server: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    snapshot = _get_lightweight_catalog_snapshot(index)
    if snapshot is not None:
        for srv_key, srv_entries in snapshot["rows_by_server"].items():
            for pr in srv_entries:
                rows_by_server[srv_key].append(
                    {
                        "name": pr["name_val"],
                        "name_lower": pr["name_lower"],
                        "description": pr["desc_val"],
                        "desc_lower": pr["desc_lower"],
                        "category": pr["cat_val"] or "other",
                        "is_core": pr["is_core"],
                        "parameters": pr["params_val"],
                        "examples": pr["examples_val"],
                        "t_tokens_set": pr["t_tokens_set"],
                        "t_stems_set": pr["t_stems_set"],
                    }
                )
    elif index is not None and getattr(index, "db", None) is not None:
        try:
            try:
                db_rows = index.db.execute(
                    "SELECT name, description, category, server, is_core, "
                    "parameters, examples FROM tools"
                ).fetchall()
            except sqlite3.OperationalError:
                db_rows = index.db.execute(
                    "SELECT name, description, category, server FROM tools"
                ).fetchall()
            for r in db_rows:
                r_keys = set(r.keys()) if hasattr(r, "keys") else set()
                rows_by_server[r["server"] or "unknown"].append(
                    {
                        "name": r["name"] or "",
                        "description": r["description"] or "",
                        "category": r["category"] or "other",
                        "is_core": bool(r["is_core"]) if "is_core" in r_keys else False,
                        "parameters": (r["parameters"] or "")
                        if "parameters" in r_keys
                        else "",
                        "examples": (r["examples"] or "")
                        if "examples" in r_keys
                        else "",
                    }
                )
        except sqlite3.Error as e:
            logger.warning(f"[compass_servers] sqlite read failed: {e}")

    configured_names = (
        list(config.backends.keys())
        if config is not None and getattr(config, "backends", None)
        else []
    )
    all_servers = sorted(set(rows_by_server.keys()) | set(configured_names))

    q = _clamp_query(query or "").strip()
    q_lower = q.lower()
    q_tokens = _tokenize_search_terms(q)
    q_content_tokens = [
        qt for qt in q_tokens if len(qt) >= 3 and qt.lower() not in _LEXICAL_STOPWORDS
    ] or q_tokens
    q_content_stems = list(dict.fromkeys(_norm_stem(qt) for qt in q_content_tokens))

    sem_by_server: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    if semantic_matches:
        for m in semantic_matches:
            srv = m.get("server")
            if srv:
                sem_by_server[srv].append(m)

    ranked: List[Dict[str, Any]] = []
    for srv in all_servers:
        srv_tools = rows_by_server.get(srv, [])
        cfg_desc, cfg_kws, cfg_cat = _backend_meta_for_server(config, srv)

        cat_counts: Dict[str, int] = defaultdict(int)
        for t in srv_tools:
            cat_counts[t["category"]] += 1
        if not cat_counts and cfg_cat:
            cat_counts[cfg_cat] = 0

        if category and category not in cat_counts and cfg_cat != category:
            continue

        # Synthesize keywords from configured keywords + server name + top categories + frequent tool stems.
        kw_list: List[str] = []
        seen_kw = set()
        for candidate_kw in [
            *cfg_kws,
            *_tokenize_search_terms(srv),
            *sorted(cat_counts.keys(), key=lambda c: -cat_counts[c]),
        ]:
            low = candidate_kw.lower()
            if low and low != "other" and low not in seen_kw:
                seen_kw.add(low)
                kw_list.append(candidate_kw)

        if len(kw_list) < 10 and srv_tools:
            stem_freq: Dict[str, int] = defaultdict(int)
            stop = {
                "get",
                "set",
                "list",
                "run",
                "create",
                "update",
                "delete",
                "add",
                "tool",
                "the",
                "for",
                "with",
                "and",
                "from",
            }
            for t in srv_tools:
                bare = t["name"].split(":", 1)[-1]
                for tok in _tokenize_search_terms(bare):
                    if tok not in stop and len(tok) >= 3:
                        stem_freq[tok] += 1
            for stem, _cnt in sorted(stem_freq.items(), key=lambda kv: (-kv[1], kv[0])):
                if stem not in seen_kw:
                    seen_kw.add(stem)
                    kw_list.append(stem)
                if len(kw_list) >= 12:
                    break

        if cfg_desc:
            synthesized_desc = cfg_desc
        elif srv_tools:
            top_cats = [
                c
                for c, _ in sorted(cat_counts.items(), key=lambda kv: -kv[1])
                if c != "other"
            ][:3]
            core_or_first = sorted(
                srv_tools, key=lambda t: (not t["is_core"], t["name"])
            )[:3]
            sample_bares = [t["name"].split(":", 1)[-1] for t in core_or_first]
            cat_phrase = f" ({', '.join(top_cats)})" if top_cats else ""
            synthesized_desc = (
                f"MCP server '{srv}'{cat_phrase} with {len(srv_tools)} tools "
                f"(e.g. {', '.join(sample_bares)})"
            )
        else:
            synthesized_desc = f"Configured MCP server '{srv}' (not yet synced)"

        connected = False
        if manager is not None and hasattr(manager, "is_backend_connected"):
            try:
                connected = bool(manager.is_backend_connected(srv))
            except Exception:
                connected = False

        # Score against query if provided.
        matched_tools: List[tuple[float, Dict[str, Any]]] = []
        if not q:
            score = 1.0
            matched_tool_count = len(srv_tools)
            ordered_samples = sorted(
                srv_tools, key=lambda t: (not t["is_core"], t["name"])
            )[:5]
        else:
            srv_low = srv.lower()
            srv_tokens = set(_tokenize_search_terms(srv))
            kw_low_set = {k.lower() for k in kw_list}
            desc_low = synthesized_desc.lower()

            meta_score = 0.0
            if q_lower == srv_low:
                meta_score = 0.98
            elif q_lower in srv_low or (
                q_tokens and all(qt in srv_tokens for qt in q_tokens)
            ):
                meta_score = 0.9
            elif q_lower in kw_low_set:
                meta_score = 0.88
            elif q_lower in desc_low:
                meta_score = 0.75
            elif q_content_stems:
                kw_blob = " ".join([srv_low, desc_low, *kw_low_set])
                kw_stems_set = {_norm_stem(t) for t in _tokenize_search_terms(kw_blob)}
                kw_tokens_set = set(_tokenize_search_terms(kw_blob))
                kw_hits = sum(
                    1
                    for qt, qst in zip(
                        q_content_tokens, [_norm_stem(t) for t in q_content_tokens]
                    )
                    if qst in kw_stems_set or qt in kw_tokens_set
                )
                if kw_hits:
                    meta_score = min(
                        0.82,
                        0.35
                        + 0.22 * (kw_hits / len(q_content_tokens))
                        + 0.1 * min(kw_hits, 3),
                    )

            for t in srv_tools:
                if category and t["category"] != category and cfg_cat != category:
                    continue
                t_name_low = (
                    t.get("name_lower") if "name_lower" in t else t["name"].lower()
                )
                t_desc_low = (
                    t.get("desc_lower")
                    if "desc_lower" in t
                    else t["description"].lower()
                )
                t_score = 0.0
                if q_lower in t_name_low:
                    t_score = 0.9
                elif q_lower in t_desc_low:
                    t_score = 0.72
                elif q_content_tokens:
                    if "t_tokens_set" in t and "t_stems_set" in t:
                        t_tokens_set = t["t_tokens_set"]
                        t_stems_set = t["t_stems_set"]
                    else:
                        t_blob = " ".join(
                            [
                                t_name_low,
                                t_desc_low,
                                t["category"].lower(),
                                str(t["parameters"]).lower(),
                                str(t["examples"]).lower(),
                            ]
                        )
                        t_tokens_set = set(_tokenize_search_terms(t_blob))
                        t_stems_set = {_norm_stem(tok) for tok in t_tokens_set}
                    thits = sum(
                        1
                        for qt in q_content_tokens
                        if _norm_stem(qt) in t_stems_set or qt in t_tokens_set
                    )
                    if thits:
                        t_score = 0.3 + 0.45 * (thits / len(q_content_tokens))
                if t_score > 0:
                    matched_tools.append((t_score, t))

            sem_hits = sem_by_server.get(srv, [])
            sem_score = 0.0
            if sem_hits:
                best_sem = max(float(m.get("confidence", 0.0)) for m in sem_hits)
                sem_score = min(0.95, best_sem + min(0.1, 0.02 * (len(sem_hits) - 1)))
                seen_matched = {mt[1]["name"] for mt in matched_tools}
                for sm in sem_hits:
                    sm_name = sm.get("tool", "")
                    if sm_name and sm_name not in seen_matched:
                        matched_tools.append(
                            (
                                float(sm.get("confidence", 0.5)),
                                {
                                    "name": sm_name,
                                    "description": sm.get("description", ""),
                                    "category": sm.get("category", "other"),
                                    "is_core": False,
                                },
                            )
                        )
                        seen_matched.add(sm_name)

            tool_signal = 0.0
            if matched_tools:
                matched_tools.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
                top_t = matched_tools[0][0]
                density_bonus = min(0.15, 0.03 * len(matched_tools))
                tool_signal = min(0.92, top_t + density_bonus)

            score = max(meta_score, sem_score, tool_signal)
            if meta_score > 0 and (tool_signal > 0 or sem_score > 0):
                score = min(0.99, score + 0.06)

            if score <= 0.0:
                continue

            matched_tool_count = len(matched_tools)
            if matched_tools:
                ordered_samples = [pair[1] for pair in matched_tools[:5]]
            else:
                ordered_samples = sorted(
                    srv_tools, key=lambda t: (not t["is_core"], t["name"])
                )[:5]

        entry: Dict[str, Any] = {
            "server": srv,
            "description": synthesized_desc,
            "keywords": kw_list[:12],
            "tool_count": len(srv_tools),
            "matched_tool_count": matched_tool_count,
            "categories": dict(
                sorted(cat_counts.items(), key=lambda kv: (-kv[1], kv[0]))
            ),
            "connected": connected,
            "score": float(round(score, 3)),
        }
        if include_sample_tools:
            entry["sample_tools"] = [
                {
                    "tool": t["name"],
                    "description": t["description"],
                    "category": t["category"],
                }
                for t in ordered_samples
            ]
        elif ordered_samples:
            entry["top_tool"] = ordered_samples[0]["name"]

        ranked.append(entry)

    ranked.sort(
        key=lambda e: (
            -e["score"],
            -e["matched_tool_count"],
            -e["tool_count"],
            e["server"],
        )
    )
    return ranked


# =============================================================================
# DISC-01 / DISC-02: hybrid search (RRF fusion) + exact-name boost.
#
# These operate purely on the compass() success path (over the semantic
# `results`), NOT inside indexer.search — search() stays pure-semantic so its
# 8+ callers and the golden benchmark are untouched. Both are gated on config
# and default to preserving today's ordering when disabled.
# =============================================================================

# RRF fusion constant. k=60 is the canonical Reciprocal Rank Fusion smoothing
# term (Cormack, Clarke & Buettcher, SIGIR 2009) — it damps the contribution
# of any single list's top ranks so a lexically-obvious hit that a semantic
# list buried mid-rank still surfaces, without letting either list dominate.
_RRF_K = 60
_RRF_SRV_K = 12.0
_RRF_SRV_W = 0.28
_RRF_META_PENALTY = 0.0015
_RRF_Z1_ORDERED_BONUS = 0.0040
_RRF_Z1_LEADING_BONUS = 0.0035


def _hierarchical_rrf_fuse(
    index: Optional["CompassIndex"],
    config: Optional[CompassConfig],
    intent: str,
    semantic: List[Dict[str, Any]],
    lexical: List[Dict[str, Any]],
    top_k: int,
    min_confidence: float = 0.0,
    category: Optional[str] = None,
    server: Optional[str] = None,
    ranked_servers_out: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """3-List Intra-Server-Neutral Server-Prior RRF + Non-Meta Guard.

    Fuses:
      1. Dense semantic rank: ``w_vec / (60 + vec_rank)`` (``w_vec = 1.0`` for
         neural embedders; ``0.15`` for offline deterministic ``hash`` so random
         SHA-256 cosine noise does not outvote BM25F + Server-Prior).
      2. 5-zone BM25F-lite lexical rank: ``1.0 / (60 + lex_rank)``.
      3. Intra-server-neutral server domain prior: ``0.45 / (20 + srv_rank[srv])``
         (computed from ``_rank_servers_for_query`` + stemmed server-keyword
         overlap; identical for every tool within ``srv`` so short ``*_status``
         tools receive zero intra-server inflation).
      4. Non-meta guard: ``-0.0015`` on passive inspection tool names
         (``status``, ``health``, ``list``, ``info``, ``schema``, ``debug``)
         when the query contains no diagnostic intent tokens.

    When fewer than 2 servers exist in ``config.backends`` (single-server or
    synthetic unit-test indices), delegates directly to ``_rrf_fuse`` to
    preserve GW-DISC-003 single-catalog behavior verbatim.
    """
    configured_backends = getattr(config, "backends", None) or {}
    if (
        len(configured_backends) < 2
        and getattr(config, "embedding_provider", "ollama") != "hash"
    ):
        return _rrf_fuse(semantic, lexical, top_k)

    q_sub = _tokenize_search_terms(intent or "")
    q_raw_set = {t.lower() for t in q_sub}
    wants_meta = bool(q_raw_set & _META_QUERY_TOKENS)
    ordered_q_stems = _ordered_query_stems(intent or "")
    q_stems = list(
        dict.fromkeys(
            _norm_stem(t)
            for t in q_sub
            if len(t) >= 3 and t.lower() not in _LEXICAL_STOPWORDS
        )
    )
    if not q_stems:
        q_stems = list(dict.fromkeys(_norm_stem(t) for t in q_sub))

    is_hash = getattr(config, "embedding_provider", "ollama") == "hash"
    # HashEmbeddingProvider emits deterministic pseudo-random vectors with zero
    # semantic meaning; keep only a microscopic tie-break weight (0.01) so
    # random SHA-256 rank-0 collisions cannot overturn BM25F + Server-Prior.
    w_vec = 0.01 if is_hash else 1.0

    # Split query at relay clauses ("before sending to...", "via sidecar...") so
    # trailing downstream target mentions do not hijack the primary action server.
    q_relay_parts = _RELAY_SPLIT_RE.split(intent or "", maxsplit=1)
    primary_intent = q_relay_parts[0].strip() or (intent or "")
    q_primary_sub = _tokenize_search_terms(primary_intent)
    q_primary_stems = (
        list(
            dict.fromkeys(
                _norm_stem(t)
                for t in q_primary_sub
                if len(t) >= 3 and t.lower() not in _LEXICAL_STOPWORDS
            )
        )
        or q_stems
    )

    # Rank servers using primary intent + configured server descriptions & keywords
    ranked_srvs = _rank_servers_for_query(
        index=index,
        config=config,
        manager=_backend_manager,
        query=primary_intent,
        category=category,
        semantic_matches=None if is_hash else semantic,
        include_sample_tools=False,
    )
    if ranked_servers_out is not None:
        ranked_servers_out["ranked_srvs"] = ranked_srvs
        ranked_servers_out["query"] = primary_intent
        ranked_servers_out["is_hash"] = is_hash
    srv_score_map: Dict[str, float] = {}
    for entry in ranked_srvs:
        sname = entry["server"]
        base_sc = float(entry.get("score", 0.0))
        c_desc, c_kws, c_cat = _backend_meta_for_server(config, sname)
        kw_stems = {
            _norm_stem(t)
            for t in _tokenize_search_terms(" ".join([sname, c_cat, *c_kws]))
        }
        desc_stems = {_norm_stem(t) for t in _tokenize_search_terms(c_desc)}
        kw_bonus = sum(0.12 for st in q_primary_stems if st in kw_stems) + sum(
            0.10 for st in q_primary_stems if st in desc_stems and st not in kw_stems
        )
        srv_score_map[sname] = base_sc + kw_bonus

    ordered_srvs = sorted(srv_score_map.keys(), key=lambda s: (-srv_score_map[s], s))
    srv_rank: Dict[str, int] = {s: r for r, s in enumerate(ordered_srvs)}

    # Build candidate pool: semantic candidates + eligible lexical candidates
    candidates_by_name: Dict[str, Dict[str, Any]] = {}
    semantic_rank: Dict[str, int] = {}
    lexical_rank: Dict[str, int] = {}

    for rank, m in enumerate(semantic):
        name = m["tool"]
        candidates_by_name[name] = m
        semantic_rank.setdefault(name, rank)

    rescue_floor = max(min_confidence, 0.3 if is_hash else 0.5)
    bm25f_by_name: Dict[str, float] = {}
    max_bm25f = 0.0
    for rank, lm in enumerate(lexical):
        name = lm["tool"]
        bm_val = float(lm.pop("_bm25f", 0.0) or 0.0)
        z1_ord_flag = bool(lm.pop("_z1_ordered", False))
        lm.pop("_z1_leading", None)
        bm25f_by_name[name] = bm_val
        if bm_val > max_bm25f:
            max_bm25f = bm_val
        lexical_rank.setdefault(name, rank)
        if name not in candidates_by_name and (
            lm.get("confidence", 0.0) >= rescue_floor
            or (z1_ord_flag and min_confidence <= 0.55)
        ):
            candidates_by_name[name] = lm

    scores: Dict[str, float] = defaultdict(float)
    for name, cand in candidates_by_name.items():
        sc = 0.0
        if name in semantic_rank:
            sc += w_vec / (_RRF_K + semantic_rank[name])
        if name in lexical_rank:
            sc += 1.0 / (_RRF_K + lexical_rank[name])
            if max_bm25f > 0.0:
                # Preserve intra-lexical BM25F magnitude separation so a 6-term
                # primary tool match always outweighs a 1-step server-prior gap.
                sc += 0.0070 * (bm25f_by_name.get(name, 0.0) / max_bm25f)
        srv_name = cand.get("server") or (name.split(":", 1)[0] if ":" in name else "")
        if srv_name in srv_rank:
            sc += _RRF_SRV_W / (_RRF_SRV_K + srv_rank[srv_name] + 1.0)
        bare_raw = _tokenize_search_terms(name.split(":", 1)[-1])
        bare_tokens = set(bare_raw)
        is_passive_meta = bool(bare_tokens & _META_TOOL_TOKENS)
        if not wants_meta and is_passive_meta:
            sc -= _RRF_META_PENALTY
        else:
            bare_ordered = [_norm_stem(t) for t in bare_raw if t]
            z1_ord_hit, z1_lead_hit = _ordered_z1_coverage(
                bare_raw, bare_ordered, ordered_q_stems
            )
            if z1_ord_hit:
                sc += _RRF_Z1_ORDERED_BONUS
                if z1_lead_hit:
                    sc += _RRF_Z1_LEADING_BONUS
        scores[name] = sc

    ordered = sorted(
        candidates_by_name.values(),
        key=lambda m: (
            -scores[m["tool"]],
            semantic_rank.get(
                m["tool"], len(semantic) + lexical_rank.get(m["tool"], 999)
            ),
            m["tool"],
        ),
    )
    top_matches = ordered[:top_k]
    if not top_matches:
        return []

    # Compute smooth, monotonically-ordered 3-decimal fused confidence for
    # lexically-rescued matches (not in semantic_rank) or offline hash
    # embeddings (where SHA-256 cosine scores are meaningless noise), while
    # preserving real neural semantic confidence when present.
    max_possible_rrf = (
        (w_vec / _RRF_K)
        + (1.0 / _RRF_K)
        + (0.0070 if max_bm25f > 0.0 else 0.0)
        + ((_RRF_SRV_W / (_RRF_SRV_K + 1.0)) if srv_rank else 0.0)
        + _RRF_Z1_ORDERED_BONUS
        + _RRF_Z1_LEADING_BONUS
    )
    top_rrf = max(scores[m["tool"]] for m in top_matches)
    denom = max(max_possible_rrf, top_rrf, 1e-9)
    floor_conf = min(0.95, max(float(min_confidence), 0.30))
    ceil_conf = 0.95
    span = max(0.0, ceil_conf - floor_conf)

    result: List[Dict[str, Any]] = []
    for m in top_matches:
        name = m["tool"]
        if is_hash or name not in semantic_rank:
            entry = dict(m)
            ratio = max(0.0, min(1.0, scores[name] / denom))
            entry["confidence"] = float(round(floor_conf + span * ratio, 3))
            result.append(entry)
        else:
            result.append(m)
    return result


def _exact_name_boost_lookup(
    index: "CompassIndex",
    intent: str,
    category: Optional[str] = None,
    server: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """DISC-02: probe the tools table for a row whose name exactly matches the
    intent (case-insensitively), matching either the full ``server:tool``
    qualified name OR a bare tool name against the ``server:tool`` suffix.

    GW-DISC-002: the ACTIVE category/server filters are applied to this probe
    exactly as index.search() applies them (indexer.py:816-819) — each clause
    is added only when that filter is set. Without this, a boosted exact-name
    hit that the category/server filter would have excluded gets resurrected at
    rank #1, silently bypassing the filter the caller asked for. A tool that
    fails the active filters must NEVER be a boost candidate.

    Single indexed lookup via ``idx_tools_name``. Returns a response-shaped
    match dict (``tool``/``description``/``server``/``category``) WITHOUT a
    confidence — the caller stamps ``exact_match_confidence`` — or None on no
    hit / unusable index. Never raises: a sqlite error degrades to "no boost".
    """
    if not index or not getattr(index, "db", None):
        return None
    probe = (intent or "").strip()
    if not probe:
        return None

    snapshot = _get_lightweight_catalog_snapshot(index)
    if snapshot is not None:
        probe_low = probe.lower()
        for bucket in (
            snapshot["full_name_map"].get(probe_low, ()),
            snapshot["bare_name_map"].get(probe_low, ()),
        ):
            for entry in bucket:
                if category and entry["cat_val"] != category:
                    continue
                if server and entry["srv_val"] != server:
                    continue
                return {
                    "tool": entry["name_val"],
                    "description": entry["desc_val"],
                    "server": entry["srv_val"],
                    "category": entry["cat_val"],
                }
        return None

    # Fallback for mock DB doubles: use indexable COLLATE NOCASE predicate first
    # (backed by idx_tools_name_nocase) instead of LOWER(name) expression scans.
    filter_where: List[str] = []
    filter_params: List[Any] = []
    if category:
        filter_where.append("category = ?")
        filter_params.append(category)
    if server:
        filter_where.append("server = ?")
        filter_params.append(server)
    extra_sql = (" AND " + " AND ".join(filter_where)) if filter_where else ""
    try:
        row = index.db.execute(
            "SELECT name, description, category, server FROM tools "
            "WHERE name = ? COLLATE NOCASE" + extra_sql + " LIMIT 1",
            [probe, *filter_params],
        ).fetchone()
        if not row and ":" not in probe:
            row = index.db.execute(
                "SELECT name, description, category, server FROM tools "
                "WHERE name LIKE ? ESCAPE '\\'" + extra_sql + " LIMIT 5",
                [f"%:{_escape_like(probe)}", *filter_params],
            ).fetchone()
    except sqlite3.Error as e:
        logger.warning(
            f"[compass] exact-name boost probe failed "
            f"({type(e).__name__}: {e}); skipping boost"
        )
        return None
    if not row:
        return None
    return {
        "tool": row["name"],
        "description": row["description"],
        "server": row["server"],
        "category": row["category"],
    }


def _rrf_fuse(
    semantic: List[Dict[str, Any]],
    lexical: List[Dict[str, Any]],
    top_k: int,
) -> List[Dict[str, Any]]:
    """DISC-01: RE-RANK the semantic candidates via Reciprocal Rank Fusion,
    returning up to ``top_k`` match dicts re-sorted by fused score.

    Both inputs are lists of match dicts keyed on ``tool``. The fused score for
    a tool is ``sum(1 / (_RRF_K + rank_i))`` over every list it appears in
    (0-based rank). Crucially, only the SEMANTIC dicts are ever EMITTED — the
    lexical list contributes rank signal but never introduces a new tool into
    the results. This preserves BOTH contracts the compass envelope guarantees:

      - min_confidence: every emitted match is a semantic match that already
        passed the ``score >= min_confidence`` filter; a coarse-confidence
        lexical-only hit can never sneak past the gate.
      - envelope shape: emitted dicts keep their semantic fields (including
        ``parameters``/``examples`` when progressive disclosure is off).

    The lexical list's job is to LIFT a lexically-obvious tool that semantics
    buried mid-rank — which by definition is still in the semantic candidate
    set. Ties break on the original semantic rank.

    GW-DISC-003: a NON-EMPTY lexical list CAN reorder the semantic top — this
    is standard RRF-by-rank behavior, not a bug. A lexical hit on a
    lower-ranked semantic candidate raises that candidate's fused score, and if
    that lift exceeds the semantic #1's score the lists disagree at the top and
    the lower candidate is promoted above the semantic #1. The pure-semantic
    ordering is therefore preserved ONLY when the lexical list is EMPTY (no rank
    signal to add at all) — NOT merely when its top happens to differ from the
    semantic top. Callers that need the semantic ordering untouched must pass an
    empty lexical list (or leave hybrid_search off).
    """
    scores: Dict[str, float] = defaultdict(float)
    semantic_rank: Dict[str, int] = {}

    for rank, m in enumerate(semantic):
        name = m["tool"]
        scores[name] += 1.0 / (_RRF_K + rank)
        semantic_rank.setdefault(name, rank)
    for rank, m in enumerate(lexical):
        name = m["tool"]
        # Only contribute rank signal for tools that are ALSO semantic
        # candidates — never adopt a lexical-only tool into the output.
        if name in semantic_rank:
            scores[name] += 1.0 / (_RRF_K + rank)

    # Sort the SEMANTIC dicts by fused score desc, tie-break by original
    # semantic rank asc (stable) then name for determinism.
    ordered = sorted(
        semantic,
        key=lambda m: (
            -scores[m["tool"]],
            semantic_rank.get(m["tool"], len(semantic)),
            m["tool"],
        ),
    )
    return ordered[:top_k]


def _load_raw_schema(
    index: "CompassIndex", tool_name: str, trace_id: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """FEAT-01: return the full input schema for ``tool_name`` from the index's
    ``raw_schema`` column, or None to signal "fall back to collapsed params".

    Defensive on THREE axes so describe() keeps working before sibling B3 adds
    the column:

    1. ``raw_schema`` column absent -> the SELECT raises sqlite3.OperationalError
       ("no such column"); caught and treated as "no full schema" (returns
       None). We deliberately do NOT flip the index-unhealthy health flag for
       this — a not-yet-migrated schema is expected, not a fault.
    2. Value NULL / empty -> returns None (fall back to collapsed params).
    3. Value present but malformed JSON -> logged, returns None (fall back).

    Only a dict/JSON-object schema is surfaced; a non-object json (e.g. a bare
    string) is treated as absent so the response `schema` field is always a
    structured object when present.
    """
    if not index or not getattr(index, "db", None):
        return None
    try:
        row = index.db.execute(
            "SELECT raw_schema FROM tools WHERE name = ?", (tool_name,)
        ).fetchone()
    except sqlite3.OperationalError as e:
        # Almost certainly "no such column: raw_schema" pre-B3 migration.
        # Expected, not a fault — degrade silently to collapsed params.
        logger.debug(
            f"[describe] [{trace_id}] raw_schema unavailable "
            f"({type(e).__name__}: {e}); using collapsed parameters"
        )
        return None
    except sqlite3.Error as e:
        logger.warning(
            f"[describe] [{trace_id}] raw_schema probe failed "
            f"({type(e).__name__}: {e}); using collapsed parameters"
        )
        return None

    if not row:
        return None
    raw = row["raw_schema"]
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as e:
        logger.warning(
            f"[describe] [{trace_id}] malformed raw_schema for {tool_name!r}: "
            f"{type(e).__name__}: {e}; using collapsed parameters"
        )
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def _tool_denied_by_policy(backend: Any, bare_tool_name: str) -> bool:
    """FEAT-06: True iff ``bare_tool_name`` is blocked by the backend's
    allow/deny glob policy. Delegates to config.is_tool_denied_by_policy so
    gateway, manager, CLI, and UI share a single source of truth.
    """
    from config import is_tool_denied_by_policy

    return is_tool_denied_by_policy(backend, bare_tool_name)


async def _report_progress(
    ctx: Optional["Context"],
    progress: float,
    total: float = 100.0,
    message: Optional[str] = None,
) -> None:
    """F-2084dd0f: best-effort FastMCP progress. Degrades if ctx is absent."""
    if ctx is None:
        return
    reporter = getattr(ctx, "report_progress", None)
    if reporter is None:
        return
    try:
        await reporter(progress, total, message)
    except Exception as e:
        logger.debug(f"report_progress failed: {e}")


_JSON_TYPE_MAP = {
    "string": str,
    "number": (int, float),
    "integer": int,
    "boolean": bool,
    "object": dict,
    "array": list,
    "null": type(None),
}


def _json_type_matches(value: Any, expected: Any) -> bool:
    if isinstance(expected, list):
        return any(_json_type_matches(value, t) for t in expected)
    if not isinstance(expected, str):
        return True
    py = _JSON_TYPE_MAP.get(expected)
    if py is None:
        return True
    if expected == "number" and isinstance(value, bool):
        return False
    if expected == "integer" and isinstance(value, bool):
        return False
    return isinstance(value, py)


def _validate_arguments_against_schema(
    arguments: Dict[str, Any], schema: Optional[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Small required/type/enum checker. jsonschema is not a dependency."""
    errors: List[Dict[str, Any]] = []
    if not isinstance(schema, dict) or not arguments and schema is None:
        return errors
    if not isinstance(schema, dict):
        return errors
    required = schema.get("required") or []
    if not isinstance(required, list):
        required = []
    properties = schema.get("properties") or {}
    if not isinstance(properties, dict):
        properties = {}
    args = arguments if isinstance(arguments, dict) else {}
    for key in required:
        if not isinstance(key, str):
            continue
        if key not in args:
            errors.append({"path": key, "error": "required"})
    additional = schema.get("additionalProperties", True)
    for key, value in args.items():
        prop = properties.get(key)
        if not isinstance(prop, dict):
            if additional is False:
                errors.append({"path": key, "error": "unexpected"})
            continue
        expected_type = prop.get("type")
        if expected_type is not None and not _json_type_matches(value, expected_type):
            errors.append(
                {
                    "path": key,
                    "error": "type",
                    "expected": expected_type,
                    "actual": type(value).__name__,
                }
            )
        enum = prop.get("enum")
        if isinstance(enum, list) and value not in enum:
            errors.append({"path": key, "error": "enum", "expected": enum})
    return errors


def _lookup_tool_schema(
    tool_name: str,
    index: Optional[Any] = None,
    manager: Optional[Any] = None,
    trace_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Load input schema from the index (preferred) or a live backend cache.

    Does NOT connect a backend — execute() validates before connect.
    """
    if index is not None:
        full = _load_raw_schema(index, tool_name, trace_id)
        if isinstance(full, dict) and full:
            return full
        if getattr(index, "db", None):
            try:
                row = index.db.execute(
                    "SELECT parameters FROM tools WHERE name = ?",
                    (tool_name,),
                ).fetchone()
            except sqlite3.Error:
                row = None
            if row and row["parameters"]:
                try:
                    params = json.loads(row["parameters"])
                except (json.JSONDecodeError, TypeError):
                    params = None
                if isinstance(params, dict) and params:
                    if (
                        "type" in params
                        or "properties" in params
                        or "required" in params
                    ):
                        return params
                    return {"type": "object", "properties": params}
    if manager is not None:
        try:
            info = manager.get_tool_schema(tool_name)
        except Exception:
            info = None
        if isinstance(info, dict):
            schema = (
                info.get("input_schema")
                or info.get("schema")
                or info.get("inputSchema")
            )
            if isinstance(schema, dict) and schema:
                return schema
    return None


def _resolve_json_pointer(doc: Any, pointer: str) -> Any:
    """RFC 6901 JSON Pointer plus dotted-path convenience."""
    if pointer in ("", "/", "."):
        return doc
    if pointer.startswith("/"):
        parts = [
            p.replace("~1", "/").replace("~0", "~") for p in pointer.split("/")[1:]
        ]
    else:
        parts = [p for p in pointer.lstrip(".").split(".") if p]
    cur = doc
    for part in parts:
        if isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return cur


def _resolve_chain_ref(expr: Any, prev: Any, steps: List[Dict[str, Any]]) -> Any:
    """Resolve $prev / $steps[n] (optional JSON Pointer) in chain arg_map."""
    if not isinstance(expr, str):
        if isinstance(expr, dict):
            return {k: _resolve_chain_ref(v, prev, steps) for k, v in expr.items()}
        if isinstance(expr, list):
            return [_resolve_chain_ref(v, prev, steps) for v in expr]
        return expr
    if expr == "$prev":
        return prev
    if expr.startswith("$prev"):
        rest = expr[5:]
        return _resolve_json_pointer(prev, rest)
    if expr.startswith("$steps["):
        close = expr.find("]")
        if close == -1:
            return expr
        try:
            idx = int(expr[7:close])
        except ValueError:
            return expr
        if idx < 0 or idx >= len(steps):
            return None
        rest = expr[close + 1 :]
        return _resolve_json_pointer(steps[idx], rest)
    return expr


def _hop_arguments(
    hop_index: int,
    arguments: Optional[Dict[str, Any]],
    arg_map: Optional[Any],
    prev: Any,
    steps: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Best-effort argument plumbing for compass_chains(action='run')."""
    template: Any = None
    if isinstance(arg_map, list) and hop_index < len(arg_map):
        template = arg_map[hop_index]
    elif isinstance(arg_map, dict) and hop_index == 0:
        template = arg_map
    elif hop_index == 0:
        template = arguments
    if template is None:
        return dict(arguments or {}) if hop_index == 0 else {}
    resolved = _resolve_chain_ref(template, prev, steps)
    if isinstance(resolved, dict):
        return resolved
    return {"value": resolved}


# =============================================================================
# MCP TOOLS - The Gateway Interface
# =============================================================================


# =============================================================================
# TOOL BEHAVIOR ANNOTATIONS (MCP ToolAnnotations)
# =============================================================================
# Every @mcp.tool() below declares ALL FOUR explicit boolean hints so
# tools/list emits a complete, behavior-accurate annotation on 100% of tools.
# The values were audited against each handler's real side effects
# (subprocess, SQLite/FAISS/index writes, Ollama embed calls, backend
# passthrough). Summary (readOnly / destructive / idempotent / openWorld):
#
#   compass            F / F / F / T  records analytics (sqlite INSERT) every
#                                      call + cold-start sync/prune; embeds the
#                                      query via Ollama (external) on search.
#   describe           T / F / T / F  local index SELECT + in-memory schema;
#                                      no writes, no network.
#   execute            F / T / F / T  proxies an ARBITRARY backend tool (may be
#                                      destructive / non-idempotent); analytics.
#   compass_categories T / F / T / F  local index stats only.
#   compass_servers    T / F / T / F  local index + config server discovery;
#                                      no writes, no subprocess, no network.
#   compass_status     T / F / T / T  local subsystem reads; optional active
#                                      liveness probe reaches backends.
#   compass_analytics  T / F / T / F  local analytics DB read only.
#   compass_chains     F / T / F / T  create/detect embed+write chains; run
#                                      executes an arbitrary tool chain.
#   compass_sync       F / T / T / T  rebuilds the index from backends
#                                      (destructive: can drop stale tools;
#                                      idempotent: converges to backend state).
#   compass_resources  F / F / T / T  passthrough list/read of backend
#                                      resources (read, but forwards externally).
#   compass_prompts    F / F / T / T  passthrough list/get of backend prompts.
#   read_resource      F / F / T / T  passthrough read of one backend resource.
#   compass_audit      T / F / T / F  local index/analytics/chain/sync reads.
#
# readOnlyHint=True is reserved for strictly pure-read handlers that touch only
# local state with zero index/file writes and zero subprocess/passthrough;
# indexing, chain-execution, passthrough and analytics-writing tools are False.
@mcp.tool(
    # Search handler, but NOT read-only: records search analytics (sqlite
    # INSERT) on every call and triggers cold-start sync + analytics prune;
    # embeds the query through Ollama (open world). Writes are additive
    # (destructive=False); accumulating analytics rows means non-idempotent.
    annotations=_tool_annotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def compass(
    intent: str,
    top_k: int = 5,
    category: Optional[str] = None,
    server: Optional[str] = None,
    min_confidence: float = 0.3,
    include_chains: bool = True,
    include_schemas: bool = False,
    ctx: Optional[Context] = None,
) -> Dict[str, Any]:
    """
    Find tools and MCP servers by describing what you want to accomplish.

    This is your starting point for tool and server discovery. Describe your task
    or domain keywords in natural language, and compass will return the most
    relevant tools, matching MCP servers, and workflows using hybrid semantic +
    keyword search.

    WORKFLOW:
    - 3-hop (token-minimal): compass("your task") -> describe("server:tool") -> execute("server:tool", {...})
    - 2-hop (fast-path):     compass("your task", include_schemas=True) -> execute("server:tool", {...})

    Args:
        intent: Natural language intent, domain keywords, or server/tool name.
                Examples: "play midi chords on piano", "voice prosody tts", "read a file"
        top_k: Maximum number of tools to return (1-10, default 5)
        category: Filter by category (file, git, database, ai, audio, creative, search, analysis, etc.)
        server: Filter by server ID (e.g., jam, voice, bridge, doc, comfy)
        min_confidence: Minimum similarity score (0-1, default 0.3)
        include_chains: Also search for matching tool chains/workflows (default True)
        include_schemas: Attach full input schemas inline on matches to skip describe() (default False)

    Returns:
        Tool matches, matched MCP servers summary, and matching chains (workflows).
    """
    start_time = time.time()
    trace_id = uuid.uuid4().hex[:8]
    config = get_config()
    top_k = max(1, min(10, top_k))
    min_confidence = max(0.0, min(1.0, min_confidence))

    # BE-B-007: clamp the user-supplied intent at the boundary so a 10MB
    # paste doesn't become a 10MB embed call or a 10MB LIKE parameter.
    # F-761394e3: remember the clip so the envelope can stamp truncated=true.
    raw_intent = (intent or "").strip()
    original_length = len(raw_intent)
    was_truncated = original_length > _MAX_QUERY_LEN
    intent = _clamp_query(intent)

    warnings: List[str] = []
    degraded = False

    logger.info(
        f"[compass] [{trace_id}] intent={intent!r} top_k={top_k} "
        f"category={category} server={server} min_conf={min_confidence}"
    )

    # Check for sync on first call
    await _report_progress(ctx, 5, 100, "startup sync")
    await maybe_startup_sync()
    await _report_progress(ctx, 20, 100, "searching")

    # GW-A-001: get_index() raises RuntimeError on cold start (no baked index
    # AND Ollama unreachable). Surface that as the structured
    # service_unavailable envelope instead of letting it bubble as a raw
    # stack — mirrors compass_status / compass_audit.
    try:
        index = await get_index()
    except RuntimeError as e:
        logger.error(f"[compass] [{trace_id}] index unavailable on cold start: {e}")
        return _stamp_query_truncation(
            _cold_start_envelope(e, trace_id=trace_id),
            was_truncated=was_truncated,
            original_length=original_length,
        )

    # Search tools — on embedder/Ollama failure fall back to lexical LIKE
    # over the existing tools table so users keep getting results.
    results: List[SearchResult] = []
    fallback_matches: List[Dict[str, Any]] = []
    try:
        search_k = (
            max(top_k * 4, 40) if getattr(config, "hybrid_search", False) else top_k
        )
        results = await index.search(
            query=intent, top_k=search_k, category_filter=category, server_filter=server
        )
        _mark_ollama_up()
        # Filter by confidence
        results = [r for r in results if r.score >= min_confidence]
    except Exception as e:
        _mark_ollama_down(e)
        degraded = True
        # BE-B-002: count the fallback invocation so /metrics can alert on
        # "served 100 lexical responses in 60s" before users notice.
        _record_lexical_fallback()
        logger.warning(
            f"[compass] [{trace_id}] semantic search failed ({type(e).__name__}: {e}); "
            "falling back to lexical search"
        )
        warnings.append(_semantic_unavailable_warning(config))
        fallback_matches = _lexical_search_fallback(
            index, intent, top_k, category, server
        )
        # BE-A-004: honour the user-supplied min_confidence on the fallback
        # path. Lexical matches assign coarse heuristic confidences
        # (0.6/0.4/0.3); without this filter, a caller passing
        # min_confidence=0.9 would still receive 0.3-tier results when
        # Ollama is down, violating the documented contract.
        fallback_matches = [
            m for m in fallback_matches if m["confidence"] >= min_confidence
        ]

    # Search chains if enabled — chain search also relies on embeddings,
    # so a semantic outage will usually take this path down too. Don't let
    # that kill the whole response. get_chain_indexer_instance() (seed/
    # build) is inside the try so an embed failure degrades to no chains
    # rather than aborting a good semantic result (F-d829270e).
    chain_matches = []
    if include_chains and config.chain_indexing_enabled and not degraded:
        try:
            chain_indexer = await get_chain_indexer_instance()
            if chain_indexer:
                # d6e97090: reuse query embedding computed during index.search()
                # when both indexes share the same embedder, avoiding a second
                # identical embedding round-trip.
                recent_vecs = getattr(index, "_recent_query_embeddings", None)
                cached_vec = (
                    recent_vecs.get(intent)
                    if isinstance(recent_vecs, dict)
                    and getattr(chain_indexer, "embedder", None)
                    is getattr(index, "embedder", None)
                    else None
                )
                if cached_vec is not None:
                    try:
                        chain_results = await chain_indexer.search_chains(
                            intent,
                            top_k=3,
                            min_confidence=min_confidence,
                            query_embedding=cached_vec,
                        )
                    except TypeError:
                        chain_results = await chain_indexer.search_chains(
                            intent, top_k=3, min_confidence=min_confidence
                        )
                else:
                    chain_results = await chain_indexer.search_chains(
                        intent, top_k=3, min_confidence=min_confidence
                    )
                for cr in chain_results:
                    chain_matches.append(
                        {
                            "name": cr.chain.name,
                            "tools": cr.chain.tools,
                            "description": cr.chain.description,
                            "confidence": float(round(cr.score, 3)),
                            "use_count": cr.chain.use_count,
                        }
                    )
        except Exception as e:
            logger.warning(
                f"[compass] [{trace_id}] chain search failed "
                f"({type(e).__name__}: {e}); skipping chain matches"
            )
            warnings.append("Chain search skipped: embedding service unavailable.")

    # Build response - progressive disclosure means we only return summaries
    matches: List[Dict[str, Any]] = []
    if fallback_matches:
        # Lexical fallback path — fallback_matches is already shaped correctly.
        matches = fallback_matches
    elif not degraded:
        # Healthy semantic path. Shape the semantic ranked list into match
        # dicts (same fields as today), then optionally hybrid-fuse (DISC-01)
        # and pin an exact-name hit at #1 (DISC-02). With both knobs disabled
        # the output is byte-for-byte today's pure-semantic ordering.
        #
        # Gated on `not degraded` so the DISC-01/02 logic NEVER runs on the
        # Ollama-down path — even when the min_confidence filter emptied
        # fallback_matches. On that degraded-but-empty path we leave matches=[]
        # exactly as the pre-DISC code did (results is [] there anyway), rather
        # than fabricating a boosted/lexical hit that would mislabel a degraded
        # response as a confident match.
        semantic_matches: List[Dict[str, Any]] = []
        for r in results:
            match_data = {
                "tool": r.tool.name,
                "description": r.tool.description,
                "server": r.tool.server,
                "category": r.tool.category,
                "confidence": float(round(r.score, 3)),
            }

            # Only include full schema if progressive disclosure is disabled
            if not config.progressive_disclosure:
                match_data["parameters"] = r.tool.parameters
                match_data["examples"] = r.tool.examples

            semantic_matches.append(match_data)

        matches = semantic_matches[:top_k]

        # DISC-01: hybrid search — fuse semantic + lexical ranked lists via
        # RRF so a lexically-obvious tool the semantic list buried mid-rank
        # still surfaces. We reuse _lexical_search_fallback on the HEALTHY path
        # (Ollama is fine here); it stamps degraded:True per match, so strip
        # that key before fusing — these responses are NOT degraded.
        _server_rank_cache: Dict[str, Any] = {}
        if config.hybrid_search:
            try:
                lexical = _lexical_search_fallback(
                    index,
                    intent,
                    max(top_k * 4, 20),
                    category,
                    server,
                    include_bm25f=True,
                )
                for lm in lexical:
                    lm.pop("degraded", None)
                if lexical or len(getattr(config, "backends", None) or {}) >= 2:
                    matches = _hierarchical_rrf_fuse(
                        index=index,
                        config=config,
                        intent=intent,
                        semantic=semantic_matches,
                        lexical=lexical,
                        top_k=top_k,
                        min_confidence=min_confidence,
                        category=category,
                        server=server,
                        ranked_servers_out=_server_rank_cache,
                    )
            except Exception as e:
                # Fusion is best-effort polish; never let it break the healthy
                # response. Fall back to the pure-semantic ordering.
                logger.warning(
                    f"[compass] [{trace_id}] hybrid fusion failed "
                    f"({type(e).__name__}: {e}); using semantic ordering"
                )
                matches = semantic_matches[:top_k]

        # DISC-02: exact-name boost — if the intent exactly matches a tool
        # name, force it to rank #1 at exact_match_confidence, deduped out of
        # the rest, and counted as one of top_k. Applied AFTER fusion so the
        # exact hit always stays pinned regardless of RRF ordering.
        if config.exact_name_boost:
            # GW-DISC-002: pass the active filters so the boost respects the
            # same category/server gate index.search() already applied — a tool
            # outside the filter must never be resurrected at rank #1.
            exact = _exact_name_boost_lookup(index, intent, category, server)
            if exact is not None:
                exact_name = exact["tool"]
                boosted = dict(exact)
                boosted["confidence"] = float(config.exact_match_confidence)
                # Preserve schema fields on the boosted entry when progressive
                # disclosure is off, matching the rest of the match shape.
                if not config.progressive_disclosure:
                    prior = next((m for m in matches if m["tool"] == exact_name), None)
                    if prior is not None:
                        if "parameters" in prior:
                            boosted["parameters"] = prior["parameters"]
                        if "examples" in prior:
                            boosted["examples"] = prior["examples"]
                rest = [m for m in matches if m["tool"] != exact_name]
                matches = [boosted] + rest
                matches = matches[:top_k]

    # FAST-01: attach inline schemas on top matches when include_schemas=True,
    # progressive_disclosure=False, or config.compass_inline_schemas_top_n > 0.
    inline_n = (
        len(matches)
        if (include_schemas or not config.progressive_disclosure)
        else max(0, int(getattr(config, "compass_inline_schemas_top_n", 0) or 0))
    )
    want_raw_schema = bool(
        include_schemas
        or int(getattr(config, "compass_inline_schemas_top_n", 0) or 0) > 0
    )
    if inline_n > 0 and matches and getattr(index, "db", None) is not None:
        for m in matches[:inline_n]:
            t_name = m.get("tool")
            if not t_name:
                continue
            if "parameters" not in m or (
                not config.progressive_disclosure and "examples" not in m
            ):
                try:
                    p_row = index.db.execute(
                        "SELECT parameters, examples FROM tools WHERE name = ?",
                        (t_name,),
                    ).fetchone()
                    if "parameters" not in m:
                        m["parameters"] = (
                            json.loads(p_row["parameters"])
                            if p_row and p_row["parameters"]
                            else {}
                        )
                    if not config.progressive_disclosure and "examples" not in m:
                        m["examples"] = (
                            json.loads(p_row["examples"])
                            if p_row and p_row["examples"]
                            else []
                        )
                except Exception:
                    m.setdefault("parameters", {})
                    if not config.progressive_disclosure:
                        m.setdefault("examples", [])
            if want_raw_schema:
                full_s = _load_raw_schema(index, t_name, trace_id)
                if full_s is not None:
                    m["schema"] = full_s

    # DISC-03: rank matching MCP servers for this intent/keyword query.
    # Reuse the ranking already computed inside _hierarchical_rrf_fuse when
    # the query matches verbatim and semantic matches are neural, eliminating
    # the duplicate full-catalog server ranking pass per search.
    matched_servers: List[Dict[str, Any]] = []
    try:
        reused_srvs = None
        if (
            not degraded
            and not fallback_matches
            and "_server_rank_cache" in locals()
            and _server_rank_cache.get("ranked_srvs") is not None
            and _server_rank_cache.get("query") == intent.strip()
            and not _server_rank_cache.get("is_hash")
        ):
            reused_srvs = _server_rank_cache["ranked_srvs"]
        ranked_srvs = (
            reused_srvs
            if reused_srvs is not None
            else _rank_servers_for_query(
                index=index,
                config=config,
                manager=_backend_manager,
                query=intent,
                category=category,
                semantic_matches=matches,
                include_sample_tools=False,
            )
        )
        if server:
            ranked_srvs = [s for s in ranked_srvs if s["server"] == server]
        matched_servers = ranked_srvs[:5]
    except Exception as e:
        logger.debug(f"[compass] [{trace_id}] server rollup skipped: {e}")

    # Stats
    stats = index.get_stats()
    total_tools = stats.get("total_tools", 0)

    # Calculate latency
    latency_ms = (time.time() - start_time) * 1000

    # Record analytics (optional — a metrics-store failure must not poison
    # an otherwise-good search; F-d829270e).
    try:
        analytics = await get_analytics_instance()
    except Exception as e:
        logger.warning(f"[compass] [{trace_id}] analytics unavailable: {e}")
        analytics = None
    if analytics:
        try:
            await analytics.record_search(
                intent, results[:top_k], latency_ms, category, server
            )
        except Exception as rec_err:
            logger.debug(f"[compass] [{trace_id}] analytics record failed: {rec_err}")

    schemas_inlined = bool(include_schemas or not config.progressive_disclosure)

    # Hint for next steps
    if not matches and not chain_matches:
        if matched_servers:
            top_srv = matched_servers[0]["server"]
            hint = (
                f"No exact tool cleared min_confidence for '{intent}', but server "
                f"'{top_srv}' matched ({matched_servers[0]['score']:.0%}). "
                f"Try compass('{intent}', server='{top_srv}', min_confidence=0.2) or compass_servers('{intent}')."
            )
        else:
            hint = f"No tools found for '{intent}'. Try broader terms or use compass_servers() / compass_categories()."
    elif chain_matches and chain_matches[0]["confidence"] > (
        matches[0]["confidence"] if matches else 0
    ):
        # Chain is the best match
        chain_name = chain_matches[0]["name"]
        hint = (
            f"Found workflow '{chain_name}' ({chain_matches[0]['confidence']:.0%}). "
            f"Tools: {' → '.join(chain_matches[0]['tools'])}. "
            f"Use compass_chains(action='run', chain_name='{chain_name}') to execute."
        )
    elif not matches:
        chain_name = chain_matches[0]["name"]
        hint = (
            f"Found workflow '{chain_name}' ({chain_matches[0]['confidence']:.0%}). "
            f"Tools: {' → '.join(chain_matches[0]['tools'])}. "
            f"Use compass_chains(action='run', chain_name='{chain_name}') to execute."
        )
    elif len(matches) == 1:
        tool_name = matches[0]["tool"]
        if not schemas_inlined:
            hint = f"Found: {tool_name}. Use describe('{tool_name}') for full schema, then execute() to run."
        else:
            hint = f"Found: {tool_name}. Use execute('{tool_name}', {{...}}) to run."
    else:
        top_name = matches[0]["tool"]
        if not schemas_inlined:
            hint = f"Found {len(matches)} tools. Top: {top_name} ({matches[0]['confidence']:.0%}). Use describe() for schemas."
        else:
            hint = f"Found {len(matches)} tools. Top: {top_name} ({matches[0]['confidence']:.0%}). Use execute() to run."

    if include_schemas:
        workflow_str = "compass(include_schemas=True) -> execute()"
    elif config.progressive_disclosure:
        workflow_str = "compass() -> describe() -> execute()"
    else:
        workflow_str = "compass() -> execute()"

    response = {
        "trace_id": trace_id,
        "matches": matches,
        "total_indexed": total_tools,
        "tokens_saved": max(0, (total_tools - len(matches)) * 500),
        "hint": hint,
        "workflow": workflow_str,
        "degraded": degraded,
    }

    if matched_servers:
        response["servers"] = matched_servers

    # Include chains if any found
    if chain_matches:
        response["chains"] = chain_matches

    if warnings:
        response["warnings"] = warnings

    # BE-B-003: standardize degraded + degraded_reasons on every response.
    response = _augment_with_health(response)
    # BE-B-002: record degraded-response counter for /metrics.
    if response.get("degraded"):
        for reason in response.get("degraded_reasons", []) or ["unknown"]:
            _record_degraded_response(reason)
    return _stamp_query_truncation(
        response,
        was_truncated=was_truncated,
        original_length=original_length,
    )


async def _describe_single_tool(
    index: CompassIndex, tool_name: str, trace_id: str
) -> Dict[str, Any]:
    """Lookup schema for a single qualified tool name."""
    if index.db:
        try:
            cursor = index.db.execute(
                "SELECT name, description, category, server, parameters, examples FROM tools WHERE name = ?",
                (tool_name,),
            )
            row = cursor.fetchone()
        except sqlite3.Error as e:
            logger.error(
                f"[describe] [{trace_id}] index DB error: {type(e).__name__}: {e}"
            )
            _health_state["index_available"] = False
            _health_state["last_index_error"] = f"{type(e).__name__}: {e}"
            row = None
        else:
            _health_state["index_available"] = True

        if row:
            try:
                params = json.loads(row["parameters"]) if row["parameters"] else {}
                examples = json.loads(row["examples"]) if row["examples"] else []
            except (json.JSONDecodeError, TypeError) as e:
                logger.error(
                    f"[describe] [{trace_id}] malformed index JSON for "
                    f"{tool_name!r}: {type(e).__name__}: {e}"
                )
                _health_state["index_available"] = False
                _health_state["last_index_error"] = f"{type(e).__name__}: {e}"
                params = {}
                examples = []

            response: Dict[str, Any] = {
                "trace_id": trace_id,
                "tool": row["name"],
                "description": row["description"],
                "server": row["server"],
                "category": row["category"],
                "parameters": params,
                "examples": examples,
                "hint": f"Use execute('{tool_name}', {{...}}) to run this tool.",
            }
            full_schema = _load_raw_schema(index, tool_name, trace_id)
            if full_schema is not None:
                response["schema"] = full_schema
            return _augment_with_health(response)

    manager = await get_backends()
    _fb_denied = False
    if ":" in tool_name:
        _fb_server, _fb_bare = tool_name.split(":", 1)
        _fb_backend = None
        try:
            _fb_backend = manager.config.backends.get(_fb_server)
        except Exception:
            _fb_backend = None
        _fb_denied = _tool_denied_by_policy(_fb_backend, _fb_bare)
    schema = None if _fb_denied else manager.get_tool_schema(tool_name)
    if isinstance(schema, dict) and schema:
        response = {
            "trace_id": trace_id,
            **schema,
            "hint": f"Use execute('{tool_name}', {{...}}) to run this tool.",
        }
        if not _health_state.get("index_available", True):
            response["warnings"] = [
                "Index database unhealthy — served schema from backend directly. "
                "Try compass_sync(force=True) to rebuild the index."
            ]
        return _augment_with_health(response)

    nearest = _lexical_search_fallback(
        index, tool_name, top_k=3, category=None, server=None
    )
    nearest_envelope: Optional[List[Dict[str, Any]]] = None
    if nearest:
        nearest_envelope = [
            {
                "tool": m["tool"],
                "score": m["confidence"],
                "server": m.get("server"),
                "category": m.get("category"),
            }
            for m in nearest
        ]

    response = _error_envelope(
        code="tool_not_found",
        title="Tool not found",
        detail=f"Tool not found: {tool_name}",
        category="not_found",
        retryable=False,
        trace_id=trace_id,
        nearest_tools=nearest_envelope,
        suggestions=[
            "Use compass() to search for available tools.",
            "If you have a typo, try the nearest_tools[] suggestions.",
        ],
    )
    if not _health_state.get("index_available", True):
        response["warnings"] = [
            "Index database unhealthy — lookup may be incomplete. "
            "Try compass_sync(force=True) to rebuild the index."
        ]
    response["hint"] = "Use compass() to search for available tools."
    return _augment_with_health(response)


@mcp.tool(
    # Pure read: local index SELECT + in-memory backend schema cache. No
    # writes, no subprocess, no network -> closed-world read-only.
    annotations=_tool_annotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def describe(
    tool_name: str = "",
    tool_names: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Get the full schema for one or more tools.

    Use this after compass() to get complete parameter information before calling execute().
    Pass multiple comma-separated names in ``tool_name`` or a list in ``tool_names`` to
    fetch several schemas in a single round-trip.

    Args:
        tool_name: A single tool name (e.g. "bridge:read_file") or comma-separated names.
        tool_names: Optional list of tool names for batch schema lookup.

    Returns:
        Full tool schema (or ``{tools, not_found, count}`` for batch queries).
    """
    trace_id = uuid.uuid4().hex[:8]
    logger.info(
        f"[describe] [{trace_id}] tool_name={tool_name!r} tool_names={tool_names!r}"
    )

    try:
        index = await get_index()
    except RuntimeError as e:
        logger.error(f"[describe] [{trace_id}] index unavailable on cold start: {e}")
        return _cold_start_envelope(e, trace_id=trace_id)

    requested: List[str] = []
    if tool_names:
        for item in tool_names:
            if isinstance(item, str) and item.strip():
                for sub in item.split(","):
                    s = sub.strip()
                    if s and s not in requested:
                        requested.append(s)
    if isinstance(tool_name, str) and "," in tool_name:
        for sub in tool_name.split(","):
            s = sub.strip()
            if s and s not in requested:
                requested.append(s)

    if not requested:
        return await _describe_single_tool(index, tool_name, trace_id)

    if isinstance(tool_name, str) and tool_name.strip() and "," not in tool_name:
        lead = tool_name.strip()
        if lead not in requested:
            requested.insert(0, lead)

    requested = requested[:20]
    found: List[Dict[str, Any]] = []
    not_found: List[Dict[str, Any]] = []
    for name in requested:
        single = await _describe_single_tool(index, name, trace_id)
        if "error_envelope" in single:
            not_found.append(
                {
                    "tool": name,
                    "error": single.get("error"),
                    "nearest_tools": single.get("error_envelope", {}).get(
                        "nearest_tools"
                    ),
                }
            )
        else:
            found.append(single)

    batch_resp: Dict[str, Any] = {
        "trace_id": trace_id,
        "tools": found,
        "count": len(found),
        "hint": "Use execute('<server>:<tool>', {...}) to run any described tool.",
    }
    if not_found:
        batch_resp["not_found"] = not_found
    return _augment_with_health(batch_resp)


@mcp.tool(
    # Proxies an ARBITRARY tool call to a backend MCP server (open world) and
    # records analytics. The forwarded tool may delete/mutate anything, so
    # conservatively destructive and non-idempotent.
    annotations=_tool_annotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def execute(
    tool_name: str,
    arguments: Optional[Dict[str, Any]] = None,
    dry_run: bool = False,
    ctx: Optional[Context] = None,
) -> Dict[str, Any]:
    """
    Execute a tool on its backend server.

    This proxies the call to the appropriate MCP backend server.
    Use compass() to find tools and describe() to get parameter schemas.

    Args:
        tool_name: The tool to execute (e.g., "bridge:read_file" or "comfy:comfy_generate")
        arguments: Tool arguments as a dictionary. Check describe() for required parameters.
        dry_run: If True, validate arguments and return {would_call, server, policy,
            timeout, schema_errors} without connecting to the backend.

    Returns:
        The tool's response or an error message.
    """
    start_time = time.time()
    trace_id = uuid.uuid4().hex[:8]
    logger.info(f"[execute] [{trace_id}] tool_name={tool_name!r} dry_run={dry_run}")

    if arguments is None:
        arguments = {}

    await _report_progress(ctx, 5, 100, "resolving")
    manager = await get_backends()
    analytics = None
    try:
        analytics = await get_analytics_instance()
    except Exception as e:
        # Analytics is optional; a corrupt metrics sqlite must not block
        # connect/proxy work (F-d829270e).
        logger.warning(f"[execute] [{trace_id}] analytics unavailable: {e}")
        analytics = None

    # Check hot cache for faster schema lookup (optional optimization)
    if analytics:
        hot_tool = analytics.get_hot_tool(tool_name)
        if hot_tool:
            logger.debug(f"Using hot cache for {tool_name}")

    # FEAT-06: enforce the resolving backend's allow/deny glob policy at the
    # execute boundary (defense-in-depth — a denied tool must never proxy even
    # if it slipped past the index-time filter). Resolve server + BARE tool
    # name, look up the backend config, and reject with a structured
    # tool_denied envelope BEFORE any connect/proxy work happens.
    if ":" in tool_name:
        _policy_server = tool_name.split(":", 1)[0]
        _bare_tool = tool_name.split(":", 1)[1]
    else:
        _policy_server = None
        _bare_tool = tool_name
    _policy_backend = None
    try:
        _policy_backend = manager.config.backends.get(_policy_server)
    except Exception:
        _policy_backend = None
    if _tool_denied_by_policy(_policy_backend, _bare_tool):
        latency_ms = (time.time() - start_time) * 1000
        logger.warning(f"[execute] [{trace_id}] tool denied by policy: {tool_name!r}")
        if analytics:
            try:
                await analytics.record_tool_call(
                    tool_name,
                    success=False,
                    latency_ms=latency_ms,
                    error_message="tool_denied: blocked by backend allow/deny policy",
                )
            except Exception as rec_err:
                logger.debug(f"analytics record failed: {rec_err}")
        envelope = _error_envelope(
            code="tool_denied",
            title="Tool denied by policy",
            detail=(
                f"Tool {tool_name!r} is blocked by the backend's allow/deny "
                f"policy and was not proxied."
            ),
            category="forbidden",
            retryable=False,
            trace_id=trace_id,
            suggestions=[
                "This tool is administratively blocked; do not retry.",
                "Use compass() to find an allowed tool for this task.",
            ],
        )
        envelope["success"] = False
        return _augment_with_health(envelope)

    # F-65618c94: validate required/type/enum from describe schema BEFORE
    # connect so LLM argument mistakes do not pay CONNECTION_TIMEOUT.
    # Use the already-loaded index only — do not cold-start get_index()/Ollama
    # just to validate arguments.
    schema = _lookup_tool_schema(
        tool_name, index=_compass_index, manager=manager, trace_id=trace_id
    )
    schema_errors = _validate_arguments_against_schema(arguments, schema)

    server_name = tool_name.split(":", 1)[0] if ":" in tool_name else None
    cfg_backend = None
    try:
        cfg_backend = manager.config.backends.get(server_name) if server_name else None
    except Exception:
        cfg_backend = None
    resolved_timeout = TOOL_CALL_TIMEOUT
    if cfg_backend is not None:
        timeouts = getattr(cfg_backend, "tool_timeouts", None)
        default_t = getattr(cfg_backend, "default_timeout", None)
        if isinstance(timeouts, dict) and timeouts.get(_bare_tool) is not None:
            resolved_timeout = timeouts.get(_bare_tool)
        elif isinstance(default_t, (int, float)):
            resolved_timeout = default_t
    policy = (
        "denied" if _tool_denied_by_policy(_policy_backend, _bare_tool) else "allowed"
    )

    if schema_errors and not dry_run:
        latency_ms = (time.time() - start_time) * 1000
        if analytics:
            try:
                await analytics.record_tool_call(
                    tool_name,
                    success=False,
                    latency_ms=latency_ms,
                    error_message="invalid_argument: schema validation failed",
                )
            except Exception as rec_err:
                logger.debug(f"analytics record failed: {rec_err}")
        envelope = _error_envelope(
            code="invalid_argument",
            title="Invalid tool arguments",
            detail=f"Arguments for {tool_name!r} failed schema validation.",
            category="validation",
            retryable=False,
            trace_id=trace_id,
            schema_errors=schema_errors,
            suggestions=[
                f"Use describe('{tool_name}') to inspect required parameters.",
                "Fix missing/typed/enum fields and retry; do not reconnect yet.",
            ],
        )
        envelope["success"] = False
        envelope["schema_errors"] = schema_errors
        return _augment_with_health(envelope)

    if dry_run:
        return _augment_with_health(
            {
                "success": True,
                "dry_run": True,
                "would_call": tool_name,
                "server": server_name,
                "policy": policy,
                "timeout": resolved_timeout,
                "schema_errors": schema_errors,
                "schema": schema,
                "trace_id": trace_id,
            }
        )

    # Connect to backend if needed
    if ":" in tool_name:
        server_name = tool_name.split(":")[0]
        if not manager.is_backend_connected(server_name):
            logger.info(f"Connecting to backend: {server_name}")
            await _report_progress(ctx, 25, 100, f"connecting {server_name}")
            success = await manager.connect_backend(server_name)
            if not success:
                # Record failed call
                latency_ms = (time.time() - start_time) * 1000
                if analytics:
                    try:
                        await analytics.record_tool_call(
                            tool_name,
                            success=False,
                            latency_ms=latency_ms,
                            error_message=f"Failed to connect to backend: {server_name}",
                        )
                    except Exception as rec_err:
                        logger.debug(f"analytics record failed: {rec_err}")
                logger.warning(
                    f"[execute] [{trace_id}] backend connect failed: {server_name}"
                )
                retry_after = 5.0
                try:
                    retry_after = float(
                        manager._stats_for(server_name).breaker_retry_after() or 5.0
                    )
                except (TypeError, ValueError, AttributeError):
                    retry_after = 5.0
                envelope = _error_envelope(
                    code="backend_connect_failed",
                    title="Backend connect failed",
                    detail=f"Failed to connect to backend: {server_name}",
                    category="service_unavailable",
                    retryable=True,
                    retry_after_seconds=retry_after,
                    trace_id=trace_id,
                    suggestions=[
                        "Check that the backend server is configured correctly.",
                        "Inspect compass_status() for backend health.",
                    ],
                )
                envelope["success"] = False
                envelope["hint"] = (
                    "Check that the backend server is configured correctly."
                )
                return _augment_with_health(envelope)

    # BE-B-004: wrap manager.execute_tool() so an unhandled raise from the
    # backend client doesn't propagate a Python traceback through the MCP
    # JSON-RPC envelope. The MCP spec requires tool handlers to return a
    # structured payload, never raise unhandled.
    async def _forward_progress(progress, total=None, message=None):
        # Backend progress is 0..total; map into the latter half of our bar.
        try:
            frac = float(progress)
            if total:
                frac = (frac / float(total)) * 50.0
            else:
                frac = min(frac, 50.0)
            await _report_progress(ctx, 45 + frac, 100, message or "calling")
        except Exception:
            await _report_progress(ctx, 50, 100, message or "calling")

    await _report_progress(ctx, 45, 100, "calling")
    try:
        if ctx is not None:
            result = await manager.execute_tool(
                tool_name, arguments, progress_callback=_forward_progress
            )
        else:
            result = await manager.execute_tool(tool_name, arguments)
    except Exception as e:
        latency_ms = (time.time() - start_time) * 1000
        error_text = f"{type(e).__name__}: {e}"
        logger.error(
            f"[execute] [{trace_id}] tool={tool_name!r} unhandled exception: {error_text}"
        )
        if analytics:
            try:
                await analytics.record_tool_call(
                    tool_name,
                    success=False,
                    latency_ms=latency_ms,
                    error_message=error_text,
                )
            except Exception as rec_err:
                logger.debug(f"analytics record failed: {rec_err}")
        envelope = _error_envelope(
            code="execute_unhandled_exception",
            title="Tool execution failed (unhandled)",
            detail=error_text,
            category="backend_error",
            retryable=False,
            trace_id=trace_id,
            suggestions=[
                "Inspect server logs (search for the trace_id).",
                "Verify the backend is healthy via compass_status().",
            ],
        )
        envelope["success"] = False
        return _augment_with_health(envelope)

    # Record analytics
    latency_ms = (time.time() - start_time) * 1000
    if isinstance(result, dict):
        if "success" in result:
            success = result["success"]
        else:
            # Missing 'success' key: treat as failure to avoid masking backend errors
            logger.warning(
                f"Backend result for {tool_name} lacks 'success' key; defaulting to False"
            )
            success = False
    else:
        success = False
    error_msg = (
        result.get("error") if isinstance(result, dict) and not success else None
    )

    if analytics:
        try:
            await analytics.record_tool_call(
                tool_name,
                success=success,
                latency_ms=latency_ms,
                error_message=error_msg,
                arguments=arguments,
            )
        except Exception as rec_err:
            logger.debug(f"analytics record failed: {rec_err}")

    # GW-B-003: stamp trace_id into both success and failure envelopes so the
    # user can paste it into a bug report.
    if isinstance(result, dict):
        result.setdefault("trace_id", trace_id)
        if not success:
            logger.warning(
                f"[execute] [{trace_id}] tool={tool_name!r} failed: {error_msg}"
            )
        else:
            logger.info(
                f"[execute] [{trace_id}] tool={tool_name!r} ok in {latency_ms:.1f}ms"
            )
        await _report_progress(ctx, 100, 100, "done")
        augmented = _augment_with_health(result)
        if isinstance(ctx, Context):
            mm_res = _build_multimodal_call_tool_result(augmented)
            if mm_res is not None:
                return mm_res  # type: ignore[return-value]
        return augmented
    await _report_progress(ctx, 100, 100, "done")
    return result


def _build_multimodal_call_tool_result(
    envelope: Dict[str, Any],
) -> Optional[CallToolResult]:
    """MM-01: Convert non-text MCP content blocks (image/audio/resource) into a
    native FastMCP ``CallToolResult`` so MCP clients receive genuine vision/audio
    blocks instead of duplicate base64 inside a single JSON TextContent string.
    """
    content_items = envelope.get("content")
    if not isinstance(content_items, list) or not content_items:
        return None

    mm_blocks: List[Any] = []
    compact_content: List[Any] = []
    for item in content_items:
        if not isinstance(item, dict):
            compact_content.append(item)
            continue
        itype = item.get("type")
        if itype == "image" and isinstance(item.get("data"), str):
            mime = item.get("mimeType") or item.get("mime_type") or "image/png"
            mm_blocks.append(
                ImageContent(type="image", data=item["data"], mimeType=mime)
            )
            compact_content.append(
                {
                    "type": "image",
                    "mimeType": mime,
                    "base64_length": len(item["data"]),
                    "forwarded_as_mcp_block": True,
                }
            )
        elif itype == "audio" and isinstance(item.get("data"), str):
            mime = item.get("mimeType") or item.get("mime_type") or "audio/wav"
            mm_blocks.append(
                AudioContent(type="audio", data=item["data"], mimeType=mime)
            )
            compact_content.append(
                {
                    "type": "audio",
                    "mimeType": mime,
                    "base64_length": len(item["data"]),
                    "forwarded_as_mcp_block": True,
                }
            )
        elif itype == "resource" and isinstance(item.get("resource"), dict):
            res_obj = item["resource"]
            uri = str(res_obj.get("uri") or "compass://resource")
            mime = res_obj.get("mimeType") or res_obj.get("mime_type")
            try:
                if isinstance(res_obj.get("blob"), str):
                    mm_blocks.append(
                        EmbeddedResource(
                            type="resource",
                            resource=BlobResourceContents(
                                uri=uri,
                                blob=res_obj["blob"],
                                mimeType=mime,
                            ),
                        )
                    )
                    compact_content.append(
                        {
                            "type": "resource",
                            "uri": uri,
                            "mimeType": mime,
                            "base64_length": len(res_obj["blob"]),
                            "forwarded_as_mcp_block": True,
                        }
                    )
                elif isinstance(res_obj.get("text"), str):
                    mm_blocks.append(
                        EmbeddedResource(
                            type="resource",
                            resource=TextResourceContents(
                                uri=uri,
                                text=res_obj["text"],
                                mimeType=mime,
                            ),
                        )
                    )
                    compact_content.append(item)
                else:
                    compact_content.append(item)
            except Exception as e:
                logger.debug(f"EmbeddedResource passthrough skipped: {e}")
                compact_content.append(item)
        elif (
            itype == "resource_link"
            and _ResourceLink is not None
            and isinstance(item.get("uri"), str)
        ):
            try:
                mm_blocks.append(
                    _ResourceLink(
                        type="resource_link",
                        uri=item["uri"],
                        name=str(item.get("name") or item["uri"]),
                        mimeType=item.get("mimeType") or item.get("mime_type"),
                        description=item.get("description"),
                    )
                )
                compact_content.append(
                    {
                        "type": "resource_link",
                        "uri": item["uri"],
                        "forwarded_as_mcp_block": True,
                    }
                )
            except Exception as e:
                logger.debug(f"ResourceLink passthrough skipped: {e}")
                compact_content.append(item)
        else:
            compact_content.append(item)

    if not mm_blocks:
        return None

    compact_env = dict(envelope)
    compact_env["content"] = compact_content
    is_err = not bool(compact_env.get("success", False)) and bool(
        compact_env.get("error")
    )
    return CallToolResult(
        content=[
            TextContent(type="text", text=json.dumps(compact_env)),
            *mm_blocks,
        ],
        structuredContent={"result": compact_env},
        isError=is_err,
    )


@mcp.tool(
    # Pure read: returns local index category/server stats. No writes/network.
    annotations=_tool_annotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def compass_categories() -> Dict[str, Any]:
    """
    List available tool categories and servers.

    Use this to understand what kinds of tools are available before searching.
    """
    trace_id = uuid.uuid4().hex[:8]
    # GW-A-001: surface the cold-start RuntimeError as a structured envelope
    # rather than a raw stack (mirrors compass_status / compass_audit).
    try:
        index = await get_index()
    except RuntimeError as e:
        logger.error(
            f"[compass_categories] [{trace_id}] index unavailable on cold start: {e}"
        )
        return _cold_start_envelope(e, trace_id=trace_id)
    stats = index.get_stats()

    response = {
        "categories": stats.get("by_category", {}),
        "servers": stats.get("by_server", {}),
        "total_tools": stats.get("total_tools", 0),
        "hint": "Use compass(intent, category='file') or compass_servers(query) to filter searches.",
    }
    return _augment_with_health(response)


@mcp.tool(
    # Pure read: ranks MCP servers from local index + config metadata with zero
    # writes, zero subprocess spawns, and zero network calls.
    annotations=_tool_annotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def compass_servers(
    query: Optional[str] = None,
    category: Optional[str] = None,
    include_sample_tools: bool = True,
) -> Dict[str, Any]:
    """
    Find and inspect MCP servers by intent, keyword, or category.

    Use this when you want to know WHICH MCP server handles a domain (e.g.,
    "music midi piano", "voice prosody tts", "code audit", "storyboarding")
    before narrowing your search with ``compass(intent, server='...')``.

    Args:
        query: Optional natural-language intent, domain keyword, or server name.
               Omit to list all indexed and configured servers.
        category: Optional category filter (e.g., "audio", "file", "ai", "creative").
        include_sample_tools: Include up to 5 representative/matching tools per server.

    Returns:
        Ranked MCP servers with descriptions, keywords, categories, tool counts,
        and entry-point sample tools.
    """
    trace_id = uuid.uuid4().hex[:8]
    config = get_config()
    raw_query = (query or "").strip()
    was_truncated = len(raw_query) > _MAX_QUERY_LEN
    clamped_query = _clamp_query(raw_query) if raw_query else None

    index: Optional[CompassIndex] = None
    cold_err: Optional[RuntimeError] = None
    try:
        index = await get_index()
    except RuntimeError as e:
        cold_err = e

    if cold_err is not None and not getattr(config, "backends", None):
        logger.error(
            f"[compass_servers] [{trace_id}] index unavailable on cold start: {cold_err}"
        )
        return _stamp_query_truncation(
            _cold_start_envelope(cold_err, trace_id=trace_id),
            was_truncated=was_truncated,
            original_length=len(raw_query),
        )

    servers = _rank_servers_for_query(
        index=index,
        config=config,
        manager=_backend_manager,
        query=clamped_query,
        category=category,
        include_sample_tools=include_sample_tools,
    )

    if servers:
        top_srv = servers[0]["server"]
        hint = (
            f"Top server: '{top_srv}' ({servers[0]['tool_count']} tools). "
            f"Use compass('{clamped_query or top_srv}', server='{top_srv}') to search its tools."
        )
    elif clamped_query:
        hint = (
            f"No servers matched '{clamped_query}'. Call compass_servers() with "
            "no query to list all available servers."
        )
    else:
        hint = "No MCP servers indexed or configured yet. Run tool-compass init --preset <name>."

    resp: Dict[str, Any] = {
        "trace_id": trace_id,
        "servers": servers,
        "total_servers": len(servers),
        "hint": hint,
    }
    if cold_err is not None:
        resp["degraded"] = True
        resp["warnings"] = [
            "Index not built yet; serving configured backend metadata only."
        ]
    return _stamp_query_truncation(
        _augment_with_health(resp),
        was_truncated=was_truncated,
        original_length=len(raw_query),
    )


@mcp.tool(
    # Read-only status: reads local index/analytics/sync/chain subsystem stats
    # and never writes. open_world=True because active=True fires a live
    # liveness probe against connected backends.
    annotations=_tool_annotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
async def compass_status(active: bool = False) -> Dict[str, Any]:
    """
    Get Tool Compass gateway status and health information.

    Returns index stats, backend connection status, configuration, analytics summary,
    hot cache status, and sync status.

    Args:
        active: FEAT-03. When True, additionally fire an ACTIVE liveness probe
            per connected backend (manager.health_check(active=True)) and fold
            the per-backend probe/degraded results into response['backends']
            under a 'probes' key. Default False keeps the cheap passive
            behavior (get_stats only) so routine status calls stay fast and
            never touch the backends. A hung-but-alive backend is only
            detectable via the active probe.
    """
    config = get_config()
    trace_id = uuid.uuid4().hex[:8]
    logger.info(f"[compass_status] [{trace_id}] active={active}")

    # BE-B-004: each subsystem block is wrapped independently so a single
    # failure degrades that section rather than aborting the whole status.
    response: Dict[str, Any] = {"trace_id": trace_id}

    index_stats: Dict[str, Any] = {}
    try:
        index = await get_index()
        index_stats = index.get_stats()
        response["index"] = {
            "total_tools": index_stats.get("total_tools", 0),
            "by_category": index_stats.get("by_category", {}),
            "by_server": index_stats.get("by_server", {}),
        }
    except Exception as e:
        logger.error(f"[compass_status] [{trace_id}] index stats failed: {e}")
        response["index"] = {"error": f"{type(e).__name__}: {e}", "trace_id": trace_id}

    try:
        manager = await get_backends()
        response["backends"] = manager.get_stats()
        if isinstance(response["backends"], dict):
            response["last_notification_at"] = response["backends"].get(
                "last_notification_at"
            )
        # FEAT-03: fold active-probe results into the backends block on request.
        # Guarded independently so a probe failure never aborts the status
        # response — it degrades to "no probes" and records the error.
        if active:
            try:
                probes = await manager.health_check(active=True)
                if isinstance(response["backends"], dict):
                    response["backends"]["probes"] = probes
            except Exception as pe:
                logger.error(f"[compass_status] [{trace_id}] active probe failed: {pe}")
                if isinstance(response["backends"], dict):
                    response["backends"]["probes"] = {
                        "error": f"{type(pe).__name__}: {pe}"
                    }
    except Exception as e:
        logger.error(f"[compass_status] [{trace_id}] backend stats failed: {e}")
        response["backends"] = {
            "error": f"{type(e).__name__}: {e}",
            "trace_id": trace_id,
        }

    response["config"] = {
        "progressive_disclosure": config.progressive_disclosure,
        "auto_sync": config.auto_sync,
        "embedding_model": config.embedding_model,
        "analytics_enabled": config.analytics_enabled,
        "chain_indexing_enabled": config.chain_indexing_enabled,
    }
    # GW-B-001 / GW-B-009: expose degraded-mode flags so users / operators
    # can tell at a glance when compass() is serving lexical fallbacks or
    # when the index DB has gone sour.
    response["health"] = {
        "ollama_available": _health_state["ollama_available"],
        "last_ollama_error": _health_state["last_ollama_error"],
        "index_available": _health_state["index_available"],
        "last_index_error": _health_state["last_index_error"],
        "degraded_mode": (
            not _health_state["ollama_available"]
            or not _health_state["index_available"]
        ),
    }

    # Add analytics info if enabled
    if config.analytics_enabled:
        try:
            analytics = await get_analytics_instance()
            if analytics:
                response["hot_cache"] = {
                    "size": len(analytics._hot_cache),
                    "tools": list(analytics._hot_cache.keys()),
                }
                # PC-B-003: surface the analytics _degraded flag on the primary
                # runtime status surface. get_health() already computes it (so the
                # UI/status tab can distinguish "analytics fine" from "sqlite
                # broke; tool calls still work but metrics aren't recorded"), but
                # until now it was only readable via config.doctor(), a separate
                # out-of-process command. Fold it into the health block so the
                # degraded flag the code already tracks is visible here too.
                health = analytics.get_health()
                response["health"]["analytics_degraded"] = health.get("degraded", False)
                response["health"]["analytics_degraded_reason"] = health.get("reason")
        except Exception as e:
            # Status must never itself raise if analytics is unavailable
            # (BE-B-004): degrade this section, and surface the analytics-health
            # subsystem as unknown rather than asserting it is healthy.
            logger.error(f"[compass_status] [{trace_id}] analytics failed: {e}")
            response["hot_cache"] = {"error": f"{type(e).__name__}: {e}"}
            response["health"]["analytics_degraded"] = None
            response["health"]["analytics_degraded_reason"] = f"{type(e).__name__}: {e}"

    # Add sync status if enabled
    if config.auto_sync:
        try:
            sync_manager = await get_sync_manager_instance()
            if sync_manager:
                response["sync"] = await sync_manager.get_sync_status()
        except Exception as e:
            logger.error(f"[compass_status] [{trace_id}] sync status failed: {e}")
            response["sync"] = {"error": f"{type(e).__name__}: {e}"}

    # Add chain info if enabled
    if config.chain_indexing_enabled:
        try:
            chain_indexer = await get_chain_indexer_instance()
            if chain_indexer:
                chains = await chain_indexer.load_chains_from_db()
                response["chains"] = {
                    "total": len(chains),
                    "cached": len(chain_indexer._chain_cache),
                }
        except Exception as e:
            logger.error(f"[compass_status] [{trace_id}] chain info failed: {e}")
            response["chains"] = {"error": f"{type(e).__name__}: {e}"}

    return _augment_with_health(response)


@mcp.tool(
    # Pure read: queries the local analytics sqlite DB. No writes/network.
    annotations=_tool_annotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def compass_analytics(
    timeframe: str = "24h", include_failures: bool = True
) -> Dict[str, Any]:
    """
    Get detailed usage analytics and tool health metrics.

    Tracks search patterns, tool usage, success/failure rates, and latencies.
    Use this to understand how tools are being used and identify issues.

    Args:
        timeframe: Time window for stats ("1h", "24h", "7d", "30d")
        include_failures: Include details about failed tool calls

    Returns:
        Comprehensive analytics including top tools, failure rates, chains, etc.
    """
    config = get_config()
    trace_id = uuid.uuid4().hex[:8]

    if not config.analytics_enabled:
        return _augment_with_health(
            _error_envelope(
                code="analytics_disabled",
                title="Analytics is disabled",
                detail="Analytics is disabled.",
                category="configuration",
                retryable=False,
                trace_id=trace_id,
                suggestions=["Enable analytics_enabled in config to track usage."],
            )
        )

    try:
        analytics = await get_analytics_instance()
    except Exception as e:
        logger.error(f"[compass_analytics] [{trace_id}] init failed: {e}")
        return _augment_with_health(
            _error_envelope(
                code="analytics_unavailable",
                title="Analytics not initialized",
                detail=f"{type(e).__name__}: {e}",
                category="service_unavailable",
                retryable=True,
                trace_id=trace_id,
            )
        )
    if not analytics:
        return _augment_with_health(
            _error_envelope(
                code="analytics_unavailable",
                title="Analytics not initialized",
                detail="Analytics not initialized.",
                category="service_unavailable",
                retryable=True,
                trace_id=trace_id,
            )
        )

    try:
        summary = await analytics.get_analytics_summary(timeframe)
    except Exception as e:
        logger.error(f"[compass_analytics] [{trace_id}] failed: {e}")
        return _augment_with_health(
            _error_envelope(
                code="analytics_unavailable",
                title="Analytics query failed",
                detail=f"{type(e).__name__}: {e}",
                category="backend_error",
                retryable=True,
                trace_id=trace_id,
            )
        )

    if not include_failures:
        summary.pop("failures", None)

    return _augment_with_health(summary)


@mcp.tool(
    # Not read-only: action=create/detect embed (Ollama) and dual-write chains
    # to sqlite+HNSW; action=run executes an arbitrary tool chain via execute()
    # (open world, may be destructive) and records chain use. Non-idempotent.
    annotations=_tool_annotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def compass_chains(
    action: str = "list",
    chain_name: Optional[str] = None,
    tools: Optional[List[str]] = None,
    description: Optional[str] = None,
    arguments: Optional[Dict[str, Any]] = None,
    arg_map: Optional[Any] = None,
    ctx: Optional[Context] = None,
) -> Dict[str, Any]:
    """
    List, manage, and run tool chains (workflows).

    Tool chains are sequences of tools that commonly go together.
    They're auto-detected from usage patterns or can be manually defined.

    Args:
        action: "list", "create", "detect", or "run"
        chain_name: Name for new chain (required for "create") or chain to run
        tools: List of tool names for new chain (required for "create")
        description: Description for new chain (optional for "create")
        arguments: Arguments for hop 0 when action='run'
        arg_map: Per-hop argument templates. Values may be literals or
            $prev / $prev.result / $steps[n] JSON Pointers.

    Returns:
        Chain information based on action
    """
    config = get_config()
    trace_id = uuid.uuid4().hex[:8]

    if not config.chain_indexing_enabled:
        return _augment_with_health(
            _error_envelope(
                code="chain_indexing_disabled",
                title="Chain indexing is disabled",
                detail="Chain indexing is disabled.",
                category="configuration",
                retryable=False,
                trace_id=trace_id,
                suggestions=["Enable chain_indexing_enabled in config."],
            )
        )

    try:
        chain_indexer = await get_chain_indexer_instance()
    except Exception as e:
        logger.error(f"[compass_chains] [{trace_id}] init failed: {e}")
        return _augment_with_health(
            _error_envelope(
                code="chain_indexer_unavailable",
                title="Chain indexer not initialized",
                detail=f"{type(e).__name__}: {e}",
                category="service_unavailable",
                retryable=True,
                trace_id=trace_id,
            )
        )
    if not chain_indexer:
        return _augment_with_health(
            _error_envelope(
                code="chain_indexer_unavailable",
                title="Chain indexer not initialized",
                detail="Chain indexer not initialized.",
                category="service_unavailable",
                retryable=True,
                trace_id=trace_id,
            )
        )

    if action == "list":
        chains = await chain_indexer.load_chains_from_db()
        return _augment_with_health(
            {
                "chains": [
                    {
                        "name": c.name,
                        "tools": c.tools,
                        "description": c.description,
                        "use_count": c.use_count,
                        "is_auto_detected": c.is_auto_detected,
                    }
                    for c in chains
                ],
                "total": len(chains),
                "cached": len(chain_indexer._chain_cache),
            }
        )

    elif action == "create":
        if not chain_name or not tools:
            return _augment_with_health(
                _error_envelope(
                    code="invalid_argument",
                    title="Missing required arguments",
                    detail="chain_name and tools are required for create.",
                    category="validation",
                    retryable=False,
                    trace_id=trace_id,
                    suggestions=[
                        "compass_chains(action='create', chain_name='my_workflow', "
                        "tools=['tool1', 'tool2'])",
                    ],
                )
            )

        # GW-COMPOSED-002: add_chain() calls embedder.embed(), which raises
        # when Ollama is unreachable (breaker open -> RuntimeError; connect/
        # timeout -> httpx.TransportError/TimeoutException). Mirror the rest of
        # the surface (compass/execute) and return a structured
        # service_unavailable envelope instead of leaking a raw exception.
        try:
            chain = await chain_indexer.add_chain(
                name=chain_name,
                tools=tools,
                description=description,
                is_auto_detected=False,
            )
        except Exception as e:
            _mark_ollama_down(e)
            logger.warning(
                f"[compass_chains] [{trace_id}] create failed "
                f"({type(e).__name__}: {e}); embedding service unavailable"
            )
            return _augment_with_health(
                _error_envelope(
                    code="ollama_unavailable",
                    title="Embedding service unavailable",
                    detail=f"Could not embed chain '{chain_name}': {e}",
                    category="service_unavailable",
                    retryable=True,
                    trace_id=trace_id,
                    suggestions=_embedding_recovery_suggestions(
                        config, include_retry=True
                    ),
                )
            )

        return _augment_with_health(
            {
                "created": {
                    "name": chain.name,
                    "tools": chain.tools,
                    "description": chain.description,
                },
                "hint": f"Chain '{chain_name}' created. It will now appear in compass() search results.",
            }
        )

    elif action == "detect":
        try:
            analytics = await get_analytics_instance()
        except Exception as e:
            logger.error(f"[compass_chains] [{trace_id}] analytics unavailable: {e}")
            analytics = None
        if analytics:
            # GW-COMPOSED-002 + IDX-COMPOSED-003: detect_chains() raw-INSERTs
            # promoted chains into tool_chains but does NOT embed them into the
            # chain HNSW index, so they were unsearchable until process restart
            # even though the hint claimed "indexed and searchable". Add each
            # detected chain into the live index via chain_indexer.add_chain()
            # (embeds + dual-writes DB+HNSW). Both the detect call and the
            # per-chain embedding can fail when Ollama is down, so guard the
            # whole block and degrade into the same envelope as create.
            try:
                detected = await analytics.detect_chains()
                indexed = 0
                for c in detected:
                    await chain_indexer.add_chain(
                        name=c["name"],
                        tools=c["tools"],
                        description=c.get("description"),
                        is_auto_detected=True,
                    )
                    indexed += 1
            except Exception as e:
                _mark_ollama_down(e)
                logger.warning(
                    f"[compass_chains] [{trace_id}] detect failed "
                    f"({type(e).__name__}: {e}); embedding service unavailable"
                )
                return _augment_with_health(
                    _error_envelope(
                        code="ollama_unavailable",
                        title="Embedding service unavailable",
                        detail=f"Chain detection/indexing failed: {e}",
                        category="service_unavailable",
                        retryable=True,
                        trace_id=trace_id,
                        suggestions=_embedding_recovery_suggestions(
                            config, include_retry=True
                        ),
                    )
                )

            return _augment_with_health(
                {
                    "detected": detected,
                    "count": len(detected),
                    "indexed": indexed,
                    "hint": (
                        f"Detected {len(detected)} chain(s); {indexed} now indexed "
                        "and searchable via compass()."
                        if detected
                        else "No new chains detected."
                    ),
                }
            )
        return _augment_with_health(
            _error_envelope(
                code="analytics_unavailable",
                title="Analytics required for chain detection",
                detail="Analytics required for chain detection.",
                category="service_unavailable",
                retryable=True,
                trace_id=trace_id,
            )
        )

    elif action == "run":
        if not chain_name:
            return _augment_with_health(
                _error_envelope(
                    code="invalid_argument",
                    title="Missing required arguments",
                    detail="chain_name is required for run.",
                    category="validation",
                    retryable=False,
                    trace_id=trace_id,
                    suggestions=[
                        "compass_chains(action='run', chain_name='my_workflow', "
                        "arguments={...})",
                    ],
                )
            )
        chain = await chain_indexer.get_chain(chain_name)
        if chain is None:
            return _augment_with_health(
                _error_envelope(
                    code="chain_not_found",
                    title="Chain not found",
                    detail=f"No chain named {chain_name!r}.",
                    category="not_found",
                    retryable=False,
                    trace_id=trace_id,
                    suggestions=["Use compass_chains(action='list') to see workflows."],
                )
            )
        hop_tools = list(chain.tools or [])
        steps: List[Dict[str, Any]] = []
        prev: Any = None
        overall_success = True
        await _report_progress(ctx, 5, 100, f"running {chain_name}")
        for i, hop_tool in enumerate(hop_tools):
            hop_args = _hop_arguments(i, arguments, arg_map, prev, steps)
            hop_start = time.time()
            await _report_progress(
                ctx,
                10 + (80 * i / max(len(hop_tools), 1)),
                100,
                f"hop {i + 1}/{len(hop_tools)}: {hop_tool}",
            )
            try:
                hop_result = await execute(hop_tool, hop_args, dry_run=False, ctx=ctx)
            except Exception as hop_err:
                hop_result = _error_envelope(
                    code="execute_unhandled_exception",
                    title="Chain hop failed",
                    detail=f"{type(hop_err).__name__}: {hop_err}",
                    category="backend_error",
                    retryable=False,
                    trace_id=trace_id,
                )
                hop_result["success"] = False
            hop_ms = (time.time() - hop_start) * 1000
            hop_ok = bool(isinstance(hop_result, dict) and hop_result.get("success"))
            step = {
                "tool": hop_tool,
                "success": hop_ok,
                "latency_ms": round(hop_ms, 1),
            }
            if hop_ok:
                step["result"] = (
                    hop_result.get("result")
                    if isinstance(hop_result, dict)
                    else hop_result
                )
                if isinstance(hop_result, dict) and hop_result.get("content"):
                    step["content"] = hop_result["content"]
            else:
                step["error"] = (
                    hop_result.get("error")
                    if isinstance(hop_result, dict)
                    else str(hop_result)
                )
                overall_success = False
            steps.append(step)
            prev = hop_result
            if not hop_ok:
                break
        if overall_success:
            try:
                await chain_indexer.record_chain_use(chain_name)
            except Exception as rec_err:
                logger.debug(f"record_chain_use failed: {rec_err}")
        await _report_progress(ctx, 100, 100, "done")
        return _augment_with_health(
            {
                "success": overall_success,
                "chain": chain_name,
                "steps": steps,
                "trace_id": trace_id,
                "hint": (
                    f"Chain '{chain_name}' completed."
                    if overall_success
                    else f"Chain '{chain_name}' stopped at hop {len(steps)}."
                ),
            }
        )

    else:
        return _augment_with_health(
            _error_envelope(
                code="invalid_action",
                title="Unknown action",
                detail=f"Unknown action: {action}",
                category="validation",
                retryable=False,
                trace_id=trace_id,
                valid_actions=["list", "create", "detect", "run"],
            )
        )


@mcp.tool(
    # Indexing tool: connects to backends (open world) and rebuilds/updates the
    # local index. Destructive because a rebuild can drop tools that vanished
    # from a backend; idempotent because it converges the index to the current
    # backend state (re-running with unchanged backends has no extra effect).
    annotations=_tool_annotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
async def compass_sync(
    force: bool = False, ctx: Optional[Context] = None
) -> Dict[str, Any]:
    """
    Check for backend changes and sync the index.

    Normally, sync happens automatically on startup. Use this to manually
    trigger a sync check or force a full rebuild.

    Args:
        force: If True, force a full sync regardless of detected changes

    Returns:
        Sync status for each backend
    """
    config = get_config()
    trace_id = uuid.uuid4().hex[:8]

    if not config.auto_sync:
        return _augment_with_health(
            _error_envelope(
                code="sync_disabled",
                title="Auto-sync is disabled",
                detail="Auto-sync is disabled.",
                category="configuration",
                retryable=False,
                trace_id=trace_id,
                suggestions=[
                    "Enable auto_sync in config for automatic synchronization."
                ],
            )
        )

    try:
        sync_manager = await get_sync_manager_instance()
    except Exception as e:
        logger.error(f"[compass_sync] [{trace_id}] init failed: {e}")
        return _augment_with_health(
            _error_envelope(
                code="sync_manager_unavailable",
                title="Sync manager not initialized",
                detail=f"{type(e).__name__}: {e}",
                category="service_unavailable",
                retryable=True,
                trace_id=trace_id,
            )
        )
    if not sync_manager:
        return _augment_with_health(
            _error_envelope(
                code="sync_manager_unavailable",
                title="Sync manager not initialized",
                detail="Sync manager not initialized.",
                category="service_unavailable",
                retryable=True,
                trace_id=trace_id,
            )
        )

    global _startup_sync_done
    await _report_progress(ctx, 10, 100, "sync starting")
    if force:
        await _report_progress(ctx, 40, 100, "full sync")
        result = await sync_manager.full_sync()
        _startup_sync_done = True
        await _report_progress(ctx, 100, 100, "sync done")
        return _augment_with_health(
            {"action": "full_sync", "result": result, "trace_id": trace_id}
        )
    else:
        await _report_progress(ctx, 40, 100, "sync if needed")
        results = await sync_manager.sync_if_needed()
        _startup_sync_done = True
        await _report_progress(ctx, 100, 100, "sync done")
        return _augment_with_health(
            {
                "action": "sync_if_needed",
                "backends": results,
                "trace_id": trace_id,
                "hint": "Use force=True to rebuild the entire index",
            }
        )


@mcp.tool(
    # Passthrough to live backends (open world). Listing/reading resources does
    # not mutate the backend (non-destructive, idempotent), but it forwards
    # externally so it is not a pure-local read -> read_only=False.
    annotations=_tool_annotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
async def compass_resources(
    server: Optional[str] = None,
    uri: Optional[str] = None,
    ctx: Optional[Context] = None,
) -> Dict[str, Any]:
    """
    List or read MCP resources from live backends (no HNSW index).

    Args:
        server: Optional backend name to list. Omit to list every connected backend.
        uri: Qualified ``server:uri`` (or a raw uri when ``server`` is set) to read.
    """
    trace_id = uuid.uuid4().hex[:8]
    manager = await get_backends()
    await _report_progress(ctx, 20, 100, "resources")
    if uri:
        qualified = (
            uri
            if ":" in uri and server is None
            else (
                f"{server}:{uri}"
                if server and not uri.startswith(f"{server}:")
                else uri
            )
        )
        result = await manager.read_resource(qualified)
        if isinstance(result, dict):
            result.setdefault("trace_id", trace_id)
        await _report_progress(ctx, 100, 100, "done")
        return _augment_with_health(result)
    result = await manager.list_resources(server)
    result["trace_id"] = trace_id
    result["hint"] = (
        "Use compass_resources(uri='server:uri') or read_resource(uri) to fetch contents."
    )
    await _report_progress(ctx, 100, 100, "done")
    return _augment_with_health(result)


@mcp.tool(
    # Passthrough to live backends (open world). list/get prompts is a
    # non-destructive, idempotent read that forwards externally -> not a
    # pure-local read.
    annotations=_tool_annotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
async def compass_prompts(
    server: Optional[str] = None,
    name: Optional[str] = None,
    arguments: Optional[Dict[str, Any]] = None,
    ctx: Optional[Context] = None,
) -> Dict[str, Any]:
    """
    List or get MCP prompts from live backends (no HNSW index).

    Args:
        server: Optional backend name to list.
        name: Qualified ``server:prompt`` (or a raw name when ``server`` is set) to get.
        arguments: Prompt arguments for get.
    """
    trace_id = uuid.uuid4().hex[:8]
    manager = await get_backends()
    await _report_progress(ctx, 20, 100, "prompts")
    if name:
        qualified = (
            name
            if ":" in name and server is None
            else (
                f"{server}:{name}"
                if server and not name.startswith(f"{server}:")
                else name
            )
        )
        result = await manager.get_prompt(qualified, arguments)
        if isinstance(result, dict):
            result.setdefault("trace_id", trace_id)
        await _report_progress(ctx, 100, 100, "done")
        return _augment_with_health(result)
    result = await manager.list_prompts(server)
    result["trace_id"] = trace_id
    result["hint"] = "Use compass_prompts(name='server:prompt') to fill a template."
    await _report_progress(ctx, 100, 100, "done")
    return _augment_with_health(result)


@mcp.tool(
    # Passthrough read of a single backend resource (open world). Non-
    # destructive and idempotent, but forwards externally -> not pure-local.
    annotations=_tool_annotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    )
)
async def read_resource(uri: str, ctx: Optional[Context] = None) -> Dict[str, Any]:
    """Read an MCP resource qualified as server:uri (F-e126a298)."""
    trace_id = uuid.uuid4().hex[:8]
    manager = await get_backends()
    await _report_progress(ctx, 30, 100, f"reading {uri}")
    result = await manager.read_resource(uri)
    if isinstance(result, dict):
        result.setdefault("trace_id", trace_id)
        if result.get("success") is False and not result.get("error_envelope"):
            envelope = _error_envelope(
                code="resource_not_found",
                title="Resource read failed",
                detail=str(result.get("error") or "read failed"),
                category="not_found",
                retryable=False,
                trace_id=trace_id,
            )
            envelope.update({k: v for k, v in result.items() if k not in envelope})
            await _report_progress(ctx, 100, 100, "done")
            return _augment_with_health(envelope)
    await _report_progress(ctx, 100, 100, "done")
    return _augment_with_health(
        result if isinstance(result, dict) else {"result": result, "trace_id": trace_id}
    )


@mcp.tool(
    # Pure read: aggregates local index/analytics/chain/sync status. The
    # optional include_tools path is a local SELECT. No writes/network.
    annotations=_tool_annotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def compass_audit(
    include_tools: bool = False, timeframe: str = "24h"
) -> Dict[str, Any]:
    """
    Comprehensive audit of the Tool Compass system.

    Returns a complete overview including:
    - Index health and tool counts by category/server
    - Backend connection status
    - Hot cache status (top 10 most-used tools)
    - Tool chain definitions
    - Usage analytics summary
    - Configuration status

    Args:
        include_tools: If True, include full list of all indexed tools
        timeframe: Timeframe for analytics ("1h", "24h", "7d", "30d")

    Returns:
        Complete system audit with all subsystems
    """
    config = get_config()
    trace_id = uuid.uuid4().hex[:8]

    # BE-B-004: wrap each subsystem block independently so one failure
    # degrades that section to {error, trace_id} rather than aborting the
    # whole audit.
    audit: Dict[str, Any] = {"trace_id": trace_id}
    index: Optional[CompassIndex] = None
    index_stats: Dict[str, Any] = {}

    try:
        index = await get_index()
        index_stats = index.get_stats()
        audit["system"] = {
            "version": __version__,
            "total_tools": index_stats.get("total_tools", 0),
            "index_path": str(index.index_path),
            "db_path": str(index.db_path),
        }
        audit["categories"] = index_stats.get("by_category", {})
        audit["servers"] = index_stats.get("by_server", {})
    except Exception as e:
        logger.error(f"[compass_audit] [{trace_id}] index/system failed: {e}")
        audit["system"] = {"error": f"{type(e).__name__}: {e}"}
        audit["categories"] = {}
        audit["servers"] = {}

    try:
        manager = await get_backends()
        audit["backends"] = manager.get_stats()
    except Exception as e:
        logger.error(f"[compass_audit] [{trace_id}] backend stats failed: {e}")
        audit["backends"] = {"error": f"{type(e).__name__}: {e}"}

    audit["config"] = {
        "progressive_disclosure": config.progressive_disclosure,
        "auto_sync": config.auto_sync,
        "analytics_enabled": config.analytics_enabled,
        "chain_indexing_enabled": config.chain_indexing_enabled,
        "hot_cache_size": config.hot_cache_size,
        "embedding_model": config.embedding_model,
    }

    # Hot cache
    analytics = None
    if config.analytics_enabled:
        try:
            analytics = await get_analytics_instance()
            if analytics:
                hot_tools = list(analytics._hot_cache.keys())
                audit["hot_cache"] = {
                    "size": len(hot_tools),
                    "tools": hot_tools,
                    "status": "active" if hot_tools else "empty (populates with usage)",
                }

                # Analytics summary
                summary = await analytics.get_analytics_summary(timeframe)
                audit["analytics"] = {
                    "timeframe": timeframe,
                    "total_searches": summary["searches"]["total"],
                    "avg_search_latency_ms": summary["searches"]["avg_latency_ms"],
                    "total_tool_calls": summary["tool_calls"]["total"],
                    "success_rate": summary["tool_calls"]["success_rate"],
                    "top_tools": [
                        t["tool"] for t in summary["tool_calls"]["top_tools"][:5]
                    ],
                    "top_queries": [
                        q["query"] for q in summary["searches"]["top_queries"][:5]
                    ],
                }
        except Exception as e:
            logger.error(f"[compass_audit] [{trace_id}] analytics failed: {e}")
            audit["analytics"] = {"error": f"{type(e).__name__}: {e}"}

    # Chains
    if config.chain_indexing_enabled:
        try:
            chain_indexer = await get_chain_indexer_instance()
            if chain_indexer:
                chains = await chain_indexer.load_chains_from_db()
                audit["chains"] = {
                    "total": len(chains),
                    "cached": len(chain_indexer._chain_cache),
                    "workflows": [
                        {
                            "name": c.name,
                            "tools": [t.split(":")[-1] for t in c.tools],
                            "use_count": c.use_count,
                            "auto_detected": c.is_auto_detected,
                        }
                        for c in chains
                    ],
                }
        except Exception as e:
            logger.error(f"[compass_audit] [{trace_id}] chains failed: {e}")
            audit["chains"] = {"error": f"{type(e).__name__}: {e}"}

    # Sync status
    if config.auto_sync:
        try:
            sync_manager = await get_sync_manager_instance()
            if sync_manager:
                sync_status = await sync_manager.get_sync_status()
                audit["sync"] = sync_status
        except Exception as e:
            logger.error(f"[compass_audit] [{trace_id}] sync failed: {e}")
            audit["sync"] = {"error": f"{type(e).__name__}: {e}"}

    # Optionally include all tools
    if include_tools:
        try:
            if index is not None and index.db:
                cursor = index.db.execute(
                    "SELECT name, description, category, server FROM tools ORDER BY server, category, name"
                )
                audit["tools"] = [
                    {
                        "name": row["name"],
                        "description": row["description"][:80] + "..."
                        if len(row["description"]) > 80
                        else row["description"],
                        "category": row["category"],
                        "server": row["server"],
                    }
                    for row in cursor.fetchall()
                ]
            else:
                audit["tools"] = []
                audit["tools_note"] = "Index database not available; tool list empty."
        except Exception as e:
            logger.error(f"[compass_audit] [{trace_id}] tools list failed: {e}")
            audit["tools"] = []
            audit["tools_note"] = f"{type(e).__name__}: {e}"

    # Health check
    issues: List[str] = []
    if index_stats.get("total_tools", 0) == 0:
        issues.append("No tools indexed - run compass_sync(force=True)")
    if config.analytics_enabled and analytics and not analytics._hot_cache:
        issues.append("Hot cache empty - will populate as tools are used")
    if not config.chain_indexing_enabled:
        issues.append("Chain indexing disabled - enable for workflow detection")

    audit["health"] = {
        "status": "healthy" if not issues else "needs_attention",
        "issues": issues if issues else ["All systems operational"],
    }

    return _augment_with_health(audit)


# =============================================================================
# CLI COMMANDS
# =============================================================================


async def sync_from_backends() -> bool:
    """Sync tool definitions from live backend servers and rebuild index.

    Returns True when the index was rebuilt, False when the sync indexed
    nothing (no backends connected, no tools discovered, or Ollama
    unavailable). GW-SB-001: the caller turns a False into a non-zero exit
    so CI/deploy wrappers can't mistake an empty sync for success.
    """

    print("\n" + "=" * 60)
    print("  TOOL COMPASS - INDEX SYNC")
    print("=" * 60)

    # Step 1: Load config
    print("\n[1/4] Loading configuration...", end=" ", flush=True)
    config = load_config()
    print(f"OK ({len(config.backends)} backends configured)")

    # Step 2: Connect to backends
    print("\n[2/4] Connecting to backends...")
    manager = BackendManager(config)

    results = await manager.connect_all()

    connected = 0
    for name, success in results.items():
        if success:
            print(f"      ✓ {name}")
            connected += 1
        else:
            print(f"      ✗ {name} (FAILED)")

    if connected == 0:
        print("\n❌ No backends connected. Check that servers are running.")
        print("   Hint: Start MCP servers or check compass_config.json")
        return False

    # Step 3: Discover tools
    print("\n[3/4] Discovering tools...")
    tools = manager.get_all_tools()
    print(f"      Found {len(tools)} tools from {connected} backend(s)")

    if not tools:
        print("\n❌ No tools discovered. Backends may be misconfigured.")
        await manager.disconnect_all()
        return False

    # Convert to ToolDefinition format for indexing
    print("      Converting to index format...", end=" ", flush=True)
    tool_defs = []
    for tool in tools:
        # Parse server and name from qualified name
        if ":" in tool.qualified_name:
            server, name = tool.qualified_name.split(":", 1)
        else:
            server = tool.server
            name = tool.name

        # Extract parameter names from schema
        params = {}
        if tool.input_schema and "properties" in tool.input_schema:
            for param_name, param_info in tool.input_schema["properties"].items():
                param_type = param_info.get("type", "any")
                if isinstance(param_type, list):
                    param_type = "/".join(param_type)
                params[param_name] = param_type

        tool_defs.append(
            ToolDefinition(
                name=tool.qualified_name,
                description=tool.description,
                category=categorize_tool(tool.name, tool.description),
                server=server,
                parameters=params,
                examples=[],
                is_core=False,
            )
        )

    print(f"OK ({len(tool_defs)} definitions)")

    # Step 4: Build index
    print("\n[4/4] Building HNSW search index...")
    index = CompassIndex(
        index_path=resolve_runtime_hnsw_path(cfg=config),
        db_path=resolve_runtime_tools_db_path(cfg=config),
        embedder=_embedder_from_config(config),
    )

    provider = _embedding_provider_name(config)
    endpoint = _embedding_endpoint_display(config)
    print(
        f"      Checking {provider} embeddings service at {endpoint}...",
        end=" ",
        flush=True,
    )
    if not await index.embedder.health_check():
        print("FAILED")
        if _is_ollama_embedding_provider(config):
            model = config.embedding_model or "nomic-embed-text"
            print(
                "\n❌ Ollama not available. Please start Ollama and pull "
                "the embedding model:"
            )
            print("   1. ollama serve")
            print(f"   2. ollama pull {model}")
        else:
            print(
                f"\n❌ Embedding service ({provider}) not available at " f"{endpoint}."
            )
            print("   Check embedding_base_url, embedding_model, and")
            print("   embedding_api_key / TOOL_COMPASS_EMBEDDING_API_KEY.")
        await manager.disconnect_all()
        return False
    print("OK")

    print("      Generating embeddings and building index...")
    result = await index.build_index(tool_defs)

    # Cleanup
    await index.close()
    await manager.disconnect_all()

    # Summary
    print("\n" + "-" * 60)
    print("  SYNC COMPLETE")
    print("-" * 60)
    print(f"  Tools indexed: {result['tools_indexed']}")
    print(f"  Build time: {result['total_time']:.2f}s")
    print("  Index ready for queries")
    print("-" * 60 + "\n")

    return True


def categorize_tool(name: str, description: str) -> str:
    """Infer category from tool name and description."""
    name_lower = name.lower()
    description_lower = (description or "").lower()

    # Category keywords checked against both name and description
    categories = [
        ("file", ["file", "read", "write", "directory", "path"]),
        ("git", ["git", "commit", "branch", "repo"]),
        ("database", ["db_", "sql", "database", "query"]),
        ("search", ["search", "find", "lookup"]),
        ("ai", ["comfy", "image", "generate", "video"]),
        ("analysis", ["scan", "analyze", "health", "report"]),
        ("project", ["project", "session", "content"]),
        ("system", ["status", "health", "service"]),
    ]

    for category, keywords in categories:
        if any(kw in name_lower for kw in keywords):
            return category

    # Fallback: check description when name yields no match
    for category, keywords in categories:
        if any(kw in description_lower for kw in keywords):
            return category

    return "other"


async def run_tests():
    """Run test queries to verify gateway functionality."""
    print("\n" + "=" * 60)
    print("TOOL COMPASS GATEWAY - TEST SUITE")
    print("=" * 60)

    # GW-SB-002: get_index() raises RuntimeError on cold start (no baked index
    # AND Ollama unreachable) — the same error the MCP tools convert to a
    # structured envelope. Surface the human remediation to stderr instead of a
    # raw traceback, then exit non-zero so CLI callers see the failure.
    try:
        index = await get_index()
    except RuntimeError as e:
        import sys

        try:
            cfg = get_config()
        except Exception:
            cfg = None
        if _is_ollama_embedding_provider(cfg):
            hint = (
                "❌ No index yet — run 'python gateway.py --sync' first, "
                "ensure 'ollama serve' is running."
            )
        else:
            hint = (
                "❌ No index yet — run 'python gateway.py --sync' first, "
                "check embedding_base_url, embedding_model, and "
                "TOOL_COMPASS_EMBEDDING_API_KEY."
            )
        print(hint, file=sys.stderr)
        print(f"   ({e})", file=sys.stderr)
        sys.exit(1)
    stats = index.get_stats()

    print(f"\nIndex: {stats['total_tools']} tools")
    print(f"Categories: {list(stats['by_category'].keys())}")

    test_cases = [
        ("read a file from disk", "read_file"),
        ("write content to a file", "write_file"),
        ("show git commit history", "git_log"),
        ("generate an AI image from text", "comfy_generate"),
        ("search for documents", "search"),
        ("check database schema", "db_inspect"),
        ("analyze code quality", "scan"),
        ("create a video from prompt", "video_generate"),
        ("list all projects", "list_projects"),
        ("execute SQL query", "db_execute"),
    ]

    print("\n" + "-" * 60)
    print("Semantic Search Tests")
    print("-" * 60)

    passed = 0
    for query, expected in test_cases:
        results = await index.search(query, top_k=3)
        top_match = results[0] if results else None

        if top_match and expected.lower() in top_match.tool.name.lower():
            status = "PASS"
            passed += 1
        else:
            status = "FAIL"

        actual = top_match.tool.name if top_match else "None"
        score = f"{top_match.score:.3f}" if top_match else "N/A"
        print(f"[{status}] '{query}' -> {actual} ({score})")

    print(
        f"\nResults: {passed}/{len(test_cases)} passed ({100 * passed / len(test_cases):.0f}%)"
    )

    # Latency test
    print("\n" + "-" * 60)
    print("Latency Test")
    print("-" * 60)

    import time

    times = []
    for query, _ in test_cases:
        start = time.time()
        await index.search(query, top_k=5)
        times.append(time.time() - start)

    avg_ms = 1000 * sum(times) / len(times)
    print(f"Average search latency: {avg_ms:.1f}ms")

    await index.close()


def show_config():
    """Display current configuration."""
    config = load_config()

    print("\n" + "=" * 60)
    print("TOOL COMPASS GATEWAY - CONFIGURATION")
    print("=" * 60)

    print(f"\nConfig file: {CONFIG_PATH}")
    print(f"Config exists: {CONFIG_PATH.exists()}")

    print("\n--- Settings ---")
    print(f"Progressive disclosure: {config.progressive_disclosure}")
    print(f"Auto sync: {config.auto_sync}")
    print(f"Embedding provider: {config.embedding_provider}")
    print(f"Embedding model: {config.embedding_model}")
    # CFG-A-001 sibling: scrub credentials embedded in the URL before printing.
    print("Embedding base URL: " f"{_embedding_endpoint_display(config)}")
    if _is_ollama_embedding_provider(config):
        print(f"Ollama URL: {redact_url_credentials(config.ollama_url)}")
    print(f"Default top_k: {config.default_top_k}")
    print(f"Min confidence: {config.min_confidence}")

    print("\n--- Backends ---")
    for name, backend in config.backends.items():
        print(f"\n{name}:")
        print(f"  Type: {backend.type}")
        if hasattr(backend, "command"):
            print(f"  Command: {backend.command}")
            # backend.args carries ${VAR}-resolved secrets (e.g.
            # --password=...) exactly like env/headers, so redact each entry
            # rather than printing it raw. (CFG-A-001 sibling.)
            redacted_args = _redact_structural(backend.args)
            print(
                f"  Args: {redacted_args[:2]}..."
                if len(redacted_args) > 2
                else f"  Args: {redacted_args}"
            )


async def async_main(args) -> bool:
    """Handle async CLI operations.

    Returns True on success, False when --sync indexed nothing (GW-SB-001).
    """
    if args.sync:
        return await sync_from_backends()
    elif args.test:
        await run_tests()
    return True


def build_http_app(host=None, transport_security=None):
    """Construct the gateway's HTTP ASGI app with the ops endpoints attached.

    Registers /health, /ready and /metrics on the MCP server's custom Starlette
    route list (idempotently) and returns ``mcp.streamable_http_app()`` — the
    very app ``_run_http`` serves. Exposed at module scope (GW-FT-003) so tests
    and operators can mount the app, e.g. via ``starlette.testclient.TestClient``,
    without binding a socket. The route handlers below are byte-for-byte the
    ones used in production; nothing about their runtime behavior changes.

    ``host`` / ``transport_security`` are forwarded to ``streamable_http_app()``
    on mcp 2.x, where the DNS-rebinding allowlist and bind host became app-build
    keyword arguments. On mcp 1.x that method takes no arguments and reads the
    same values from ``mcp.settings`` (set by ``_run_http`` before calling this),
    so they are omitted; passing ``None`` from other call sites keeps the 1.x
    behavior unchanged.
    """
    from starlette.routing import Route
    from starlette.responses import JSONResponse, PlainTextResponse

    # GW-FT-003 + BE-B-011: cache /ready result so LB polling can't hammer
    # Ollama or the backend pool, but with asymmetric TTLs — 'ready' caches
    # generously, 'not_ready' caches briefly. Without asymmetry a transition
    # ready -> not_ready can route up to 30s of traffic into a degraded
    # instance after the failure.
    _ready_cache: Dict[str, Any] = {"at": 0.0, "status_code": 0, "body": None}
    _READY_CACHE_TTL_OK = 30.0  # generous when everything is fine
    _READY_CACHE_TTL_FAIL = 2.0  # tight when something is broken

    def _invalidate_local_ready_cache() -> None:
        _ready_cache["body"] = None
        _ready_cache["at"] = 0.0
        _ready_cache["status_code"] = 0

    # BE-B-011: a hook so _mark_ollama_down() can drop the cache immediately
    # rather than waiting for the next 2s TTL window — registered once, in the
    # guarded block below alongside the routes.

    async def health(_request):
        return JSONResponse(
            {
                "status": "ok",
                "server": "tool-compass-gateway",
                "version": __version__,
            }
        )

    async def ready(_request):
        """Deep readiness probe — 200 iff all dependencies are usable.

        BE-B-011: cache TTL is asymmetric. Failures cache for 2s only so a
        k8s liveness probe sees a state change within seconds; successes
        cache for 30s to keep dependency load low.
        """
        now = time.time()
        if _ready_cache["body"] is not None:
            ttl = (
                _READY_CACHE_TTL_OK
                if _ready_cache["status_code"] == 200
                else _READY_CACHE_TTL_FAIL
            )
            if (now - _ready_cache["at"]) < ttl:
                return JSONResponse(
                    _ready_cache["body"], status_code=_ready_cache["status_code"]
                )

        checks: Dict[str, Any] = {}

        # Index check — don't force a load here, just inspect current state.
        index_ok = False
        try:
            idx = _compass_index
            index_ok = idx is not None and getattr(idx, "db", None) is not None
            checks["index"] = {"ok": index_ok}
            if not index_ok:
                checks["index"]["reason"] = "not loaded"
        except Exception as e:  # defensive
            checks["index"] = {"ok": False, "reason": f"{type(e).__name__}: {e}"}

        # Ollama check — honour breaker state too. Breaker "closed" means
        # healthy; "open" means known-down; "half_open" means probing.
        ollama_ok = bool(_health_state.get("ollama_available"))
        breaker_state = None
        try:
            idx = _compass_index
            if idx is not None and getattr(idx, "embedder", None) is not None:
                breaker_state = idx.embedder.circuit_breaker_state()
                if breaker_state == "closed":
                    ollama_ok = True
        except Exception:
            pass
        checks["ollama"] = {
            "ok": ollama_ok,
            "breaker": breaker_state,
            "last_error": _health_state.get("last_ollama_error"),
        }

        # Backend check — at least one connected backend (and the manager exists).
        backend_ok = False
        connected_backends: List[str] = []
        configured_backends: List[str] = []
        try:
            mgr = _backend_manager
            if mgr is not None:
                configured_backends = list(mgr.config.backends.keys())
                for name in configured_backends:
                    if mgr.is_backend_connected(name):
                        connected_backends.append(name)
                backend_ok = bool(connected_backends) or not configured_backends
        except Exception as e:
            checks["backends"] = {"ok": False, "reason": f"{type(e).__name__}: {e}"}
        else:
            checks["backends"] = {
                "ok": backend_ok,
                "connected": connected_backends,
                "configured": configured_backends,
            }
            if not backend_ok:
                checks["backends"]["reason"] = (
                    "no backends connected"
                    if configured_backends
                    else "manager not initialized"
                )

        all_ok = index_ok and ollama_ok and backend_ok
        body = {
            "status": "ready" if all_ok else "not_ready",
            "checks": checks,
        }
        status_code = 200 if all_ok else 503
        _ready_cache["at"] = now
        _ready_cache["status_code"] = status_code
        _ready_cache["body"] = body
        return JSONResponse(body, status_code=status_code)

    # BE-B-002 + BE-B-015: Prometheus / OpenMetrics text format.
    #
    # Metrics added in BE-B-002:
    #   tool_compass_circuit_breaker_transitions_total{from,to,breaker}
    #   tool_compass_fallback_invocations_total{type}
    #   tool_compass_lexical_fallback_total
    #   tool_compass_degraded_responses_total{reason}
    #   tool_compass_hnsw_search_duration_seconds (gauge of p95)
    #   tool_compass_embedder_inflight (gauge)
    #   tool_compass_embedder_queue_wait_seconds (gauge of p95)
    #
    # Naming follows OpenMetrics rules (BE-B-015): _total suffix for
    # counters, _seconds suffix for time gauges. Emission terminates with
    # `# EOF\n` and the media type is application/openmetrics-text.

    async def metrics(_request):
        """Prometheus / OpenMetrics text format — no prometheus_client dep."""

        def _escape_label(v: str) -> str:
            # Prometheus label-value escaping: \, ", newline.
            return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

        def _int_fmt(v: Any) -> str:
            try:
                return str(int(v))
            except (TypeError, ValueError):
                return "0"

        def _float_fmt(v: Any) -> str:
            try:
                return f"{float(v):.6g}"
            except (TypeError, ValueError):
                return "0"

        lines: List[str] = []

        # Search counter from analytics.
        search_total: Optional[int] = None
        try:
            analytics = _analytics
            if analytics is not None:
                summary = await analytics.get_analytics_summary("24h")
                # get_analytics_summary returns a dict; tolerate shape drift.
                if isinstance(summary, dict):
                    stats = summary.get("search_stats") or summary
                    # Try common keys.
                    for k in ("total_searches", "total", "count"):
                        v = stats.get(k) if isinstance(stats, dict) else None
                        if isinstance(v, (int, float)):
                            search_total = int(v)
                            break
        except Exception as e:
            logger.debug(f"metrics: analytics read failed: {e}")

        lines.append(
            "# HELP tool_compass_search_total Total number of compass() searches (24h window)."
        )
        lines.append("# TYPE tool_compass_search_total counter")
        lines.append(f"tool_compass_search_total {_int_fmt(search_total or 0)}")

        # Ollama availability gauge — 1 closed, 0 otherwise.
        ollama_val = 1 if _health_state.get("ollama_available") else 0
        try:
            idx = _compass_index
            if idx is not None and getattr(idx, "embedder", None) is not None:
                ollama_val = (
                    1 if idx.embedder.circuit_breaker_state() == "closed" else 0
                )
        except Exception:
            pass
        lines.append(
            "# HELP tool_compass_ollama_available 1 if the Ollama circuit breaker is closed, else 0."
        )
        lines.append("# TYPE tool_compass_ollama_available gauge")
        lines.append(f"tool_compass_ollama_available {_int_fmt(ollama_val)}")

        # Per-backend gauges + call counters.
        lines.append(
            "# HELP tool_compass_backend_up 1 if the named backend is connected, else 0."
        )
        lines.append("# TYPE tool_compass_backend_up gauge")
        lines.append(
            "# HELP tool_compass_backend_call_total Backend tool-call counter, labelled by status."
        )
        lines.append("# TYPE tool_compass_backend_call_total counter")
        lines.append(
            "# HELP tool_compass_backend_breaker Per-backend circuit breaker state (1 = current)."
        )
        lines.append("# TYPE tool_compass_backend_breaker gauge")
        try:
            mgr = _backend_manager
            if mgr is not None:
                stats = mgr.get_stats()
                configured = stats.get("configured_backends") or list(
                    mgr.config.backends.keys()
                )
                connected = set(stats.get("connected_backends") or [])
                per_backend = stats.get("stats") or {}
                for name in configured:
                    label = _escape_label(name)
                    up = 1 if name in connected else 0
                    lines.append(
                        f'tool_compass_backend_up{{name="{label}"}} {_int_fmt(up)}'
                    )
                    entry = (
                        per_backend.get(name, {})
                        if isinstance(per_backend, dict)
                        else {}
                    )
                    total = int(entry.get("total_calls", 0) or 0)
                    failed = int(entry.get("failed_calls", 0) or 0)
                    success = max(0, total - failed)
                    lines.append(
                        f'tool_compass_backend_call_total{{name="{label}",status="success"}} {_int_fmt(success)}'
                    )
                    lines.append(
                        f'tool_compass_backend_call_total{{name="{label}",status="error"}} {_int_fmt(failed)}'
                    )
                    breaker_state = str(entry.get("breaker_state") or "closed")
                    lines.append(
                        f'tool_compass_backend_breaker{{name="{label}",state="{_escape_label(breaker_state)}"}} 1'
                    )
                    for trans_key, trans_count in (
                        (entry.get("breaker_transitions") or {})
                        if isinstance(entry.get("breaker_transitions"), dict)
                        else {}
                    ).items():
                        try:
                            from_s, to_s = str(trans_key).split("->", 1)
                        except ValueError:
                            continue
                        lines.append(
                            f"tool_compass_circuit_breaker_transitions_total"
                            f'{{from="{_escape_label(from_s)}",to="{_escape_label(to_s)}",'
                            f'breaker="backend:{label}"}} {_int_fmt(trans_count)}'
                        )
        except Exception as e:
            logger.debug(f"metrics: backend stats failed: {e}")

        # Embedder p95 + failures + new saturation gauges (BE-B-005 + BE-B-013).
        es: Dict[str, Any] = {}
        try:
            idx = _compass_index
            if idx is not None and getattr(idx, "embedder", None) is not None:
                es = idx.embedder.get_stats() or {}
        except Exception as e:
            logger.debug(f"metrics: embedder stats failed: {e}")

        embed_p95 = es.get("p95_latency_ms", 0.0)
        embed_failures = es.get("total_failures", 0)
        embed_inflight = es.get("inflight", 0)
        embed_consec = es.get("consecutive_failures", 0)
        embed_last_success_ms = es.get("time_since_last_success_ms")
        embed_qw_p95_ms = es.get("queue_wait_ms_p95", 0.0)

        lines.append(
            "# HELP tool_compass_embed_latency_p95_ms p95 embed latency in ms from the bounded sample window."
        )
        lines.append("# TYPE tool_compass_embed_latency_p95_ms gauge")
        lines.append(f"tool_compass_embed_latency_p95_ms {_float_fmt(embed_p95)}")

        lines.append(
            "# HELP tool_compass_embed_failures_total Total embed failures across the process lifetime."
        )
        lines.append("# TYPE tool_compass_embed_failures_total counter")
        lines.append(f"tool_compass_embed_failures_total {_int_fmt(embed_failures)}")

        # BE-B-005: embedder inflight gauge — saturation signal that surfaces
        # contention BEFORE Ollama latency p95 spikes.
        lines.append(
            "# HELP tool_compass_embedder_inflight In-flight Ollama embed calls."
        )
        lines.append("# TYPE tool_compass_embedder_inflight gauge")
        lines.append(f"tool_compass_embedder_inflight {_int_fmt(embed_inflight)}")

        # BE-B-005: queue-wait time. Use _seconds suffix per OpenMetrics
        # (BE-B-015) but report a gauge of p95 (full histogram would inflate
        # the /metrics body — operators paginate to the structured event log
        # for higher resolution).
        lines.append(
            "# HELP tool_compass_embedder_queue_wait_seconds p95 wait time for embedder concurrency slot."
        )
        lines.append("# TYPE tool_compass_embedder_queue_wait_seconds gauge")
        lines.append("# UNIT tool_compass_embedder_queue_wait_seconds seconds")
        lines.append(
            f"tool_compass_embedder_queue_wait_seconds {_float_fmt((embed_qw_p95_ms or 0.0) / 1000.0)}"
        )

        # BE-B-013: consecutive failures + time since last success — surfaces
        # "breaker about to trip" vs. "breaker just tripped" vs. "breaker
        # down all day".
        lines.append(
            "# HELP tool_compass_embed_consecutive_failures Live consecutive Ollama failure count."
        )
        lines.append("# TYPE tool_compass_embed_consecutive_failures gauge")
        lines.append(
            f"tool_compass_embed_consecutive_failures {_int_fmt(embed_consec)}"
        )

        if embed_last_success_ms is not None:
            lines.append(
                "# HELP tool_compass_embed_time_since_last_success_seconds "
                "Seconds since the last successful embed call."
            )
            lines.append(
                "# TYPE tool_compass_embed_time_since_last_success_seconds gauge"
            )
            lines.append(
                f"tool_compass_embed_time_since_last_success_seconds "
                f"{_float_fmt(float(embed_last_success_ms) / 1000.0)}"
            )

        # BE-B-002: circuit-breaker transitions counter. Distinguishes a
        # flapping breaker from a steadily-open breaker (Nygard 'Release It!').
        lines.append(
            "# HELP tool_compass_circuit_breaker_transitions_total "
            "Count of circuit-breaker state transitions."
        )
        lines.append("# TYPE tool_compass_circuit_breaker_transitions_total counter")
        transitions = _metric_counters["circuit_breaker_transitions_total"]
        emitted_any_transition = False
        for key, count in transitions.items():
            try:
                from_state, to_state = key.split("->", 1)
            except ValueError:
                continue
            emitted_any_transition = True
            lines.append(
                f"tool_compass_circuit_breaker_transitions_total"
                f'{{from="{_escape_label(from_state)}",to="{_escape_label(to_state)}",'
                f'breaker="ollama"}} {_int_fmt(count)}'
            )
        if not emitted_any_transition:
            # Always emit at least one zero-valued line so dashboards don't
            # break with "no such metric" errors on a fresh process.
            lines.append(
                "tool_compass_circuit_breaker_transitions_total"
                '{from="closed",to="closed",breaker="ollama"} 0'
            )

        # BE-B-002: lexical fallback counter — every time semantic search
        # falls back to LIKE. Alert on "served N lexical responses in 60s".
        lines.append(
            "# HELP tool_compass_lexical_fallback_total Lexical fallback invocations on compass()."
        )
        lines.append("# TYPE tool_compass_lexical_fallback_total counter")
        lines.append(
            f"tool_compass_lexical_fallback_total "
            f"{_int_fmt(_metric_counters['lexical_fallback_total'])}"
        )

        # BE-B-002: generic fallback-by-type counter (lexical | chain | ...)
        lines.append(
            "# HELP tool_compass_fallback_invocations_total "
            "Generic fallback invocation counter by type."
        )
        lines.append("# TYPE tool_compass_fallback_invocations_total counter")
        fb_invocations = _metric_counters["fallback_invocations_total"]
        if fb_invocations:
            for fb_type, count in fb_invocations.items():
                lines.append(
                    f'tool_compass_fallback_invocations_total{{type="{_escape_label(fb_type)}"}} '
                    f"{_int_fmt(count)}"
                )
        else:
            lines.append('tool_compass_fallback_invocations_total{type="lexical"} 0')

        # BE-B-002: degraded responses counter by reason.
        lines.append(
            "# HELP tool_compass_degraded_responses_total "
            "Responses served while a degraded reason was active."
        )
        lines.append("# TYPE tool_compass_degraded_responses_total counter")
        deg_by_reason = _metric_counters["degraded_responses_total"]
        if deg_by_reason:
            for reason, count in deg_by_reason.items():
                lines.append(
                    f'tool_compass_degraded_responses_total{{reason="{_escape_label(reason)}"}} '
                    f"{_int_fmt(count)}"
                )
        else:
            lines.append(
                'tool_compass_degraded_responses_total{reason="ollama_unavailable"} 0'
            )

        # BE-B-002: HNSW search latency p95 gauge with ef_search label so a
        # config change is visible in the time series.
        hnsw_p95_ms = 0.0
        hnsw_ef = 0
        index_age = 0.0
        orphaned = 0
        try:
            idx = _compass_index
            if idx is not None:
                istats = idx.get_stats()
                age = istats.get("index_age_seconds")
                if isinstance(age, (int, float)):
                    index_age = float(age)
                orphaned = int(istats.get("orphaned_vector_count", 0) or 0)
                hnsw_p95_ms = float(
                    istats.get("hnsw_search_latency_ms_p95", 0.0) or 0.0
                )
                hnsw = istats.get("hnsw") or {}
                hnsw_ef = int(hnsw.get("ef_search", 0) or 0)
        except Exception as e:
            logger.debug(f"metrics: index stats failed: {e}")

        lines.append(
            "# HELP tool_compass_hnsw_search_duration_seconds "
            "p95 HNSW knn_query latency (seconds), labelled by ef_search."
        )
        lines.append("# TYPE tool_compass_hnsw_search_duration_seconds gauge")
        lines.append("# UNIT tool_compass_hnsw_search_duration_seconds seconds")
        lines.append(
            f'tool_compass_hnsw_search_duration_seconds{{ef_search="{hnsw_ef}"}} '
            f"{_float_fmt(hnsw_p95_ms / 1000.0)}"
        )

        lines.append(
            "# HELP tool_compass_index_age_seconds Seconds since the index was last built (0 if unknown)."
        )
        lines.append("# TYPE tool_compass_index_age_seconds gauge")
        lines.append("# UNIT tool_compass_index_age_seconds seconds")
        lines.append(f"tool_compass_index_age_seconds {_float_fmt(index_age)}")

        lines.append(
            "# HELP tool_compass_orphaned_vectors HNSW entries with no DB mapping."
        )
        lines.append("# TYPE tool_compass_orphaned_vectors gauge")
        lines.append(f"tool_compass_orphaned_vectors {_int_fmt(orphaned)}")

        # OpenMetrics 1.0.0 terminator (BE-B-015).
        lines.append("# EOF")
        body = "\n".join(lines) + "\n"
        return PlainTextResponse(
            body,
            media_type="application/openmetrics-text; version=1.0.0; charset=utf-8",
        )

    # Add health / ready / metrics routes to FastMCP's custom routes
    # (included in streamable_http_app). Guarded against the *current* route
    # list so repeated build_http_app() calls don't stack duplicate routes —
    # keyed on path rather than a module flag so a test that swaps in a fresh
    # _custom_starlette_routes still gets its handlers registered.
    handlers = {"/health": health, "/ready": ready, "/metrics": metrics}
    existing = {getattr(r, "path", None) for r in mcp._custom_starlette_routes}
    if "/ready" not in existing:
        # First registration onto this list also wires the cache invalidator
        # so _mark_ollama_down() can drop the cached /ready result immediately.
        _ready_cache_invalidators.append(_invalidate_local_ready_cache)
    for path, handler in handlers.items():
        if path not in existing:
            mcp._custom_starlette_routes.append(Route(path, handler, methods=["GET"]))

    # mcp 2.x: streamable_http_app() grew keyword-only host / transport_security
    # parameters (the DNS-rebinding allowlist moved off mcp.settings). mcp 1.x:
    # the method takes no arguments and sources both from mcp.settings. Forward
    # only the kwargs the installed SDK actually accepts so one call site works
    # on both — and so a passing test that patches streamable_http_app with a
    # zero-arg stub still gets called with nothing.
    app_kwargs = {}
    try:
        _params = inspect.signature(mcp.streamable_http_app).parameters
    except (TypeError, ValueError):
        _params = {}
    if host is not None and "host" in _params:
        app_kwargs["host"] = host
    if transport_security is not None and "transport_security" in _params:
        app_kwargs["transport_security"] = transport_security
    return mcp.streamable_http_app(**app_kwargs)


# =============================================================================
# OPS-1: bearer-token auth for the HTTP transport.
#
# Required off loopback unless TOOL_COMPASS_GATEWAY_ALLOW_NO_TOKEN=1 is set;
# optional on loopback (127.0.0.1, localhost, ::1). When a non-empty token is
# configured, every MCP HTTP request must carry `Authorization: Bearer <token>`
# (constant-time compared); missing/mismatched -> 401. The liveness endpoints
# /health and /ready stay UNAUTHENTICATED so probes work without the token.
#
# Implemented as a raw ASGI middleware (not BaseHTTPMiddleware) so it is
# stream-safe with the streamable-http SSE responses — it only inspects request
# headers and either short-circuits with a 401 or passes the scope through
# untouched. This wrapper is HTTP-only and never touches the stdio transport.
# =============================================================================

# Paths that must remain reachable without the bearer token (liveness probes).
_OPS1_AUTH_EXEMPT_PATHS = frozenset({"/health", "/ready"})

# Loopback bind targets permitted to run the HTTP gateway without a token.
# Wildcard / unspecified forms ("0.0.0.0", "::", "*", "") and any other IP or
# hostname are non-loopback and require a token (or explicit proxy opt-out).
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _normalize_bind_host(raw_host: Optional[str]) -> str:
    """Normalize HOST from the environment for bind and loopback checks.

    When ``raw_host`` is ``None`` (``HOST`` unset), defaults to ``"127.0.0.1"``.
    Otherwise strips surrounding whitespace; an empty or whitespace-only ``HOST``
    becomes ``""`` (which Python/uvicorn treats as wildcard bind across all
    interfaces and therefore must not default back to loopback).
    """
    if raw_host is None:
        return "127.0.0.1"
    return raw_host.strip()


def _is_loopback_host(host: str) -> bool:
    """Return True iff ``host`` (after strip + ASCII lowercase) is loopback."""
    return host.strip().lower() in _LOOPBACK_HOSTS


def _extract_bearer_token(headers: List[tuple]) -> Optional[str]:
    """Pull the bearer token out of a raw ASGI headers list (list of
    (name, value) byte tuples). Case-insensitive on the header name and the
    'Bearer' scheme. Returns None when absent/malformed."""
    for name, value in headers:
        if name.lower() == b"authorization":
            try:
                decoded = value.decode("latin-1").strip()
            except Exception:
                return None
            parts = decoded.split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                return parts[1].strip()
            return None
    return None


def _make_bearer_auth_middleware(app, token: str):
    """Wrap an ASGI ``app`` so non-exempt HTTP requests require the bearer
    ``token`` (constant-time compared). Returns a new ASGI callable.

    Fail-closed: any http request without a matching token gets a 401 JSON
    body. Non-http scopes (lifespan, websocket) and the exempt liveness paths
    pass straight through.
    """
    token = (token if isinstance(token, str) else "").strip()
    if not token:
        raise ValueError("Bearer auth token must not be empty or whitespace")

    async def _send_401(send):
        body = b'{"error":"unauthorized","detail":"Missing or invalid bearer token"}'
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b"Bearer"),
                    (b"content-length", str(len(body)).encode("latin-1")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def _wrapped(scope, receive, send):
        if scope.get("type") != "http":
            # lifespan / websocket — not an authenticated MCP request path.
            await app(scope, receive, send)
            return
        path = scope.get("path", "")
        if path in _OPS1_AUTH_EXEMPT_PATHS:
            await app(scope, receive, send)
            return
        presented = _extract_bearer_token(scope.get("headers") or [])
        # Compare bytes, not str: hmac.compare_digest raises TypeError on non-ASCII str,
        # which turned a bad header into a 500 instead of a 401.
        if presented is None or not hmac.compare_digest(
            presented.encode("utf-8", "surrogateescape"),
            token.encode("utf-8", "surrogateescape"),
        ):
            await _send_401(send)
            return
        await app(scope, receive, send)

    return _wrapped


def _run_http(port: int) -> None:
    """Run the MCP gateway in HTTP mode with /health, /ready, /metrics.

    The HOST env var defaults to 127.0.0.1 (loopback). Off loopback, _run_http
    requires a non-empty bearer token via TOOL_COMPASS_GATEWAY_AUTH_TOKEN /
    gateway_auth_token unless TOOL_COMPASS_GATEWAY_ALLOW_NO_TOKEN=1 is set for
    a deployment behind an authenticating reverse proxy.
    """
    import os
    import sys
    from mcp.server.transport_security import TransportSecuritySettings

    host = _normalize_bind_host(os.environ.get("HOST"))
    raw_token = get_config().gateway_auth_token
    token = raw_token.strip() if isinstance(raw_token, str) else ""
    allow_no_token = (
        os.environ.get("TOOL_COMPASS_GATEWAY_ALLOW_NO_TOKEN") or ""
    ).strip() == "1"

    if not _is_loopback_host(host) and not token:
        if not allow_no_token:
            print(
                f"Refusing to start HTTP gateway on non-loopback HOST={host!r} without a token: "
                "set TOOL_COMPASS_GATEWAY_AUTH_TOKEN (or gateway_auth_token), or set "
                "TOOL_COMPASS_GATEWAY_ALLOW_NO_TOKEN=1 behind an authenticating proxy.",
                file=sys.stderr,
            )
            sys.exit(2)
        logger.warning(
            f"HTTP mode binding to non-loopback host {host!r} without a bearer token "
            "(TOOL_COMPASS_GATEWAY_ALLOW_NO_TOKEN is set). Ensure an authenticating "
            "reverse proxy sits in front, or set TOOL_COMPASS_GATEWAY_AUTH_TOKEN."
        )

    # Wildcard bind addresses are never valid Host headers; skip them so
    # DNS-rebinding protection is not bypassed. Known public proxy names
    # stay on the list because Fly/Smithery set HOST to a wildcard bind and
    # send the public hostname as Host. The actual HOST is included when it
    # is a usable hostname.
    _not_host_headers = frozenset({"0.0.0.0", "::", "*", ""})
    allowed = [
        "localhost",
        "127.0.0.1",
        "::1",
        "tool-compass-gateway.fly.dev",
        "tool-compass-gateway--mcp-tool-shop.run.tools",
    ]
    if host not in _not_host_headers and host not in allowed:
        allowed.append(host)

    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed,
    )

    # host / port / transport_security moved off mcp.settings in mcp 2.x and
    # became build/run keyword arguments; the 1.x Settings model still carries
    # them. Set them on settings when (and only when) that SDK exposes the
    # fields, so 1.x keeps its existing "configure then build/run" flow and 2.x
    # does not raise "object has no field" on assignment. Either way the local
    # host/port/transport_security variables are the source of truth passed to
    # build_http_app()/run() below, so both versions bind the same address with
    # the same allowlist.
    _settings_has_host = "host" in getattr(type(mcp.settings), "model_fields", {})
    if _settings_has_host:
        mcp.settings.host = host
        mcp.settings.port = port
        mcp.settings.transport_security = transport_security

    # Build + register the ops routes (idempotent). On 2.x the allowlist/host
    # ride in as kwargs; on 1.x build_http_app() ignores them (the method takes
    # no args) and streamable_http_app() reads mcp.settings set just above.
    app = build_http_app(host=host, transport_security=transport_security)

    # OPS-1: when a non-empty token is present, install the bearer middleware
    # and serve the wrapped app directly via uvicorn (mirroring
    # run_streamable_http_async). Otherwise fall back to mcp.run() (loopback
    # without a token, or non-loopback with explicit opt-out).
    if token:
        logger.info(
            "OPS-1: bearer-token auth ENABLED on the HTTP transport "
            "(/health + /ready remain open)."
        )
        import uvicorn

        wrapped = _make_bearer_auth_middleware(app, token)
        uv_config = uvicorn.Config(
            wrapped,
            host=host,
            port=port,
            log_level=mcp.settings.log_level.lower(),
        )
        server = uvicorn.Server(uv_config)
        asyncio.run(server.serve())
        return

    # mcp 2.x: run() forwards **kwargs to run_streamable_http_async, so host /
    # port / transport_security must be passed here (they are no longer on
    # settings). mcp 1.x: run(transport, mount_path=None) takes no such kwargs
    # and reads mcp.settings instead — so forward the kwargs only when the
    # running SDK's run() accepts arbitrary keywords (2.x uses **kwargs).
    run_kwargs = {}
    try:
        _run_params = inspect.signature(mcp.run).parameters
    except (TypeError, ValueError):
        _run_params = {}
    _accepts_var_kw = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in _run_params.values()
    )
    if _accepts_var_kw:
        run_kwargs = {
            "host": host,
            "port": port,
            "transport_security": transport_security,
        }
    mcp.run(transport="streamable-http", **run_kwargs)


def main():
    parser = argparse.ArgumentParser(
        prog="gateway",
        description="Tool Compass Gateway - Semantic MCP Proxy Server",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python gateway.py              Start the MCP gateway server (stdio mode)
  python gateway.py --sync       Sync tools from backends and rebuild index
  python gateway.py --test       Run test queries against the index
  python gateway.py --config     Show current configuration

Prerequisites:
  Configure embedding_provider (ollama | openai | openai-compatible) and
  embedding_base_url. For ollama (default): `ollama serve` then
  `ollama pull <embedding_model>`. For openai / openai-compatible: confirm
  embedding_base_url, embedding_model, and embedding_api_key
  (or TOOL_COMPASS_EMBEDDING_API_KEY).

Workflow:
  1. First run --sync to build the tool index from backend servers
  2. Then start the gateway for MCP clients to connect
  3. Use compass() -> describe() -> execute() pattern

For more info, see: https://github.com/mcp-tool-shop-org/tool-compass
        """,
    )
    parser.add_argument(
        "--sync",
        action="store_true",
        help="Sync tools from backend MCP servers and rebuild the HNSW index",
    )
    parser.add_argument(
        "--test",
        action="store_true",
        help="Run semantic search tests to verify index quality",
    )
    parser.add_argument(
        "--config",
        action="store_true",
        help="Display current configuration including backends and settings",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="DEBUG logs (backend stderr, retries)",
    )

    args = parser.parse_args()

    # Set verbose logging if requested
    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)
        logger.debug("Verbose mode enabled")

    if args.config:
        show_config()
    elif args.sync or args.test:
        # GW-SB-001: a sync that connected no backends / discovered no tools /
        # found Ollama down returns False — exit non-zero with a one-line hint
        # so CI/deploy wrappers don't mistake an empty sync for success.
        ok = asyncio.run(async_main(args))
        if not ok:
            import sys

            print(
                "Index NOT rebuilt: 0 backends connected "
                "(or no tools / embedding service down).",
                file=sys.stderr,
            )
            sys.exit(1)
    else:
        # NOTE: Never print() to stdout in MCP mode - it corrupts JSON-RPC!
        # Use stderr for diagnostics if needed
        import sys

        # FE-W11-008: read __version__ from _version.py rather than embedding
        # a hardcoded literal that drifts on every release. The Wave-10 audit
        # called this out as a stale banner.
        print(f"Starting Tool Compass Gateway v{__version__}...", file=sys.stderr)
        print(
            "Tools: compass, describe, execute, compass_categories, compass_status",
            file=sys.stderr,
        )
        print(
            "       compass_analytics, compass_chains, compass_sync, compass_audit",
            file=sys.stderr,
        )
        print(
            "Features: auto-sync, hot cache, usage analytics, tool chains",
            file=sys.stderr,
        )
        print("Workflow: compass() -> describe() -> execute()", file=sys.stderr)

        # Select transport: PORT env var → HTTP (Fly.io), else stdio (local)
        import os

        port = os.environ.get("PORT")
        if port:
            # GW-SB-003: a malformed PORT used to raise a bare ValueError with
            # no hint that PORT was the culprit. Catch it, name the variable and
            # the expected range, and exit 2 (usage error).
            try:
                port_num = int(port)
            except ValueError:
                print(
                    f"Invalid PORT={port!r}: must be an integer 1-65535",
                    file=sys.stderr,
                )
                sys.exit(2)
            if not 1 <= port_num <= 65535:
                print(
                    f"Invalid PORT={port!r}: must be an integer 1-65535",
                    file=sys.stderr,
                )
                sys.exit(2)
            host = os.environ.get("HOST", "127.0.0.1")
            print(f"Transport: streamable-http on {host}:{port}", file=sys.stderr)
            _run_http(port_num)
        else:
            print("Transport: stdio", file=sys.stderr)
            mcp.run()


if __name__ == "__main__":
    main()
