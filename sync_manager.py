"""
Tool Compass - Sync Manager
Detects backend changes and triggers index rebuilds.
"""

import asyncio
import contextlib
import fnmatch
import hashlib
import inspect
import json
import sqlite3
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, List, TYPE_CHECKING

if TYPE_CHECKING:
    from config import CompassConfig
    from indexer import CompassIndex
    from backend_client_simple import SimpleBackendManager as BackendManager

logger = logging.getLogger(__name__)

# Use same analytics DB for sync state (module constant preserved for tests)
ANALYTICS_DB_PATH = Path(__file__).parent / "db" / "compass_analytics.db"
_DEFAULT_ANALYTICS_DB_PATH = ANALYTICS_DB_PATH


def _resolve_sync_analytics_db_path(
    analytics_db_path: Optional[Path] = None,
    config: Optional[Any] = None,
) -> Path:
    """Resolve sync analytics DB path, honoring explicit arg and monkeypatched global."""
    if analytics_db_path is not None:
        return Path(analytics_db_path)
    if ANALYTICS_DB_PATH != _DEFAULT_ANALYTICS_DB_PATH:
        return Path(ANALYTICS_DB_PATH)
    from config import resolve_analytics_db_path

    return resolve_analytics_db_path(config)


class SyncManager:
    """
    Manages automatic synchronization with backend servers.

    Strategies:
    1. Hash-based change detection: Compare tool list hashes
    2. On-demand refresh: Check on first compass() call per session
    3. Background polling: Optional periodic check (configurable)
    """

    def __init__(
        self,
        config: "CompassConfig",
        index: "CompassIndex",
        backends: "BackendManager",
        analytics_db_path: Optional[Path] = None,
    ):
        self.config = config
        self.index = index
        self.backends = backends
        self._explicit_db_path = (
            Path(analytics_db_path) if analytics_db_path is not None else None
        )
        self.analytics_db_path = _resolve_sync_analytics_db_path(
            analytics_db_path, config
        )

        self._sync_lock = asyncio.Lock()
        self._last_check: Dict[str, datetime] = {}
        self._polling_task: Optional[asyncio.Task] = None
        self._db: Optional[sqlite3.Connection] = None

        # MSYNC-A-002: the incremental diff path removes vanished tools via
        # index.remove_tool, which only deletes the SQLite row — the HNSW
        # vector is orphaned (hnswlib has no true delete). High-churn backends
        # accumulate orphan vectors that consume the fixed search candidate
        # window, thinning results until a full rebuild. We count incremental
        # cycles that actually removed tools and force a real build_index()
        # rebuild after this many, which atomically rebuilds a clean HNSW.
        self._incremental_cycles_since_rebuild = 0
        self._rebuild_after_incremental_cycles = 20

        # Ensure resolved state directory exists (never touch site-packages/db/)
        self.analytics_db_path.parent.mkdir(parents=True, exist_ok=True)

    def _get_db(self) -> sqlite3.Connection:
        """Get or create database connection.

        BE-A-011 + BE-B-010: check_same_thread=False is needed because the
        sync poll_loop runs on the asyncio event loop while the sync DB may
        also be touched from worker threads. WAL + busy_timeout serialize
        across this connection AND the analytics + chain_indexer connections
        without losing throughput.
        """
        if self._db is None:
            db_path = (
                Path(ANALYTICS_DB_PATH)
                if self._explicit_db_path is None
                and ANALYTICS_DB_PATH != _DEFAULT_ANALYTICS_DB_PATH
                else self.analytics_db_path
            )
            db_path.parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(str(db_path), check_same_thread=False)
            self._db.row_factory = sqlite3.Row
            try:
                self._db.execute("PRAGMA busy_timeout = 5000")
                self._db.execute("PRAGMA journal_mode = WAL")
                self._db.execute("PRAGMA synchronous = NORMAL")
            except sqlite3.Error as e:
                logger.debug(f"sqlite PRAGMA setup failed: {e}")
            self._init_sync_table()
        return self._db

    def _init_sync_table(self):
        """Ensure sync state table exists."""
        db = self._get_db()
        db.execute("""
            CREATE TABLE IF NOT EXISTS backend_sync_state (
                backend_name TEXT PRIMARY KEY,
                tool_count INTEGER,
                tool_hash TEXT,
                last_sync_at TIMESTAMP,
                sync_status TEXT DEFAULT 'unknown'
            )
        """)
        # DEG-02: sync_status is the only durable per-backend health surface
        # (get_sync_status reads it), but it was only ever written 'synced'.
        # last_error / last_error_at let an 'error' row carry *why* it failed
        # so triage isn't blind. Added via ALTER for forward-compat on
        # pre-existing tables; ignore the "duplicate column" error on re-init.
        for column_ddl in (
            "ALTER TABLE backend_sync_state ADD COLUMN last_error TEXT",
            "ALTER TABLE backend_sync_state ADD COLUMN last_error_at TIMESTAMP",
        ):
            try:
                db.execute(column_ddl)
            except sqlite3.OperationalError:
                pass  # column already exists
        db.commit()

    def _mark_backend_error(self, backend_name: str, message: str) -> None:
        """DEG-02: persist a per-backend failure so triage isn't blind.

        Writes sync_status='error' plus a truncated last_error / last_error_at.
        F-5ceaec1a: also NULL out tool_hash. Leaving the last-good fingerprint
        in place made check_backend_changes return False after reconnect
        (live list still matched the preserved hash), so dropped tools never
        re-entered the index. tool_count is kept as last-known for triage.
        Best-effort: a failure to record the failure must never mask the
        original error, so DB problems are only logged.
        """
        try:
            db = self._get_db()
            db.execute(
                """
                INSERT INTO backend_sync_state
                    (backend_name, sync_status, last_error, last_error_at,
                     tool_hash)
                VALUES (?, 'error', ?, CURRENT_TIMESTAMP, NULL)
                ON CONFLICT(backend_name) DO UPDATE SET
                    sync_status = 'error',
                    last_error = excluded.last_error,
                    last_error_at = CURRENT_TIMESTAMP,
                    tool_hash = NULL
            """,
                (backend_name, message[:200]),
            )
            db.commit()
        except sqlite3.Error as e:
            logger.debug(f"_mark_backend_error({backend_name}) failed: {e}")

    def _mark_backends_synced(self, backend_names: List[str]) -> None:
        """DEG-02: promote backends to terminal 'synced' after a good rebuild.

        Clears any stale last_error so a backend that previously failed and
        now recovers doesn't keep showing an error. tool_count/tool_hash were
        already written in the 'rebuilding' interim, so we only flip the
        status here.
        """
        if not backend_names:
            return
        try:
            db = self._get_db()
            for name in backend_names:
                db.execute(
                    """
                    UPDATE backend_sync_state
                    SET sync_status = 'synced',
                        last_sync_at = CURRENT_TIMESTAMP,
                        last_error = NULL,
                        last_error_at = NULL
                    WHERE backend_name = ?
                """,
                    (name,),
                )
            db.commit()
        except sqlite3.Error as e:
            logger.debug(f"_mark_backends_synced failed: {e}")

    def _resolved_policy(
        self, backend_name: Optional[str]
    ) -> tuple[List[str], List[str]]:
        """Return sorted (allow_tools, deny_tools) for a backend.

        F-302f6853: these globs are part of the stored fingerprint so a
        policy-only edit (deny_tools / allow_tools) is a detected change even
        when the live tool list is identical. Unknown / missing backends
        resolve to empty lists so callers without a name keep the historical
        hash (tools-only).
        """
        if not backend_name:
            return [], []
        backends = getattr(self.config, "backends", None) or {}
        backend = backends.get(backend_name)
        if backend is None:
            return [], []
        allow = sorted(str(p) for p in (getattr(backend, "allow_tools", None) or []))
        deny = sorted(str(p) for p in (getattr(backend, "deny_tools", None) or []))
        return allow, deny

    def _resolved_backend_meta(
        self, backend_name: Optional[str]
    ) -> tuple[str, List[str], str]:
        """DISC-03: Return normalized (description, keywords, category) for a backend."""
        if not backend_name:
            return "", [], ""
        backends = getattr(self.config, "backends", None) or {}
        backend = backends.get(backend_name)
        if backend is None:
            return "", [], ""
        raw_desc = getattr(backend, "description", None)
        desc = raw_desc.strip() if isinstance(raw_desc, str) else ""
        raw_cat = getattr(backend, "category", None)
        cat = raw_cat.strip().lower() if isinstance(raw_cat, str) else ""
        raw_kw = getattr(backend, "keywords", None)
        kws = (
            [str(k).strip() for k in raw_kw if str(k).strip()]
            if isinstance(raw_kw, (list, tuple))
            else []
        )
        return desc, kws, cat

    def _compute_tool_hash(
        self, tools: List[Any], backend_name: Optional[str] = None
    ) -> str:
        """
        Compute deterministic hash of tool list for change detection.

        FEAT-02: the fingerprint hashes a sorted list of
        ``(qualified_name, description, canonical_json(input_schema))`` tuples,
        NOT just names. Hashing names alone meant a backend that revised a
        tool's description or inputSchema in place (same name) read as
        "unchanged" and was never re-synced/re-embedded. The schema is
        serialized with ``json.dumps(..., sort_keys=True)`` so dict key
        ordering can't cause spurious hash churn (two byte-different but
        structurally-identical schemas hash the same).

        F-302f6853 / DISC-03: when ``backend_name`` is given, non-empty
        allow_tools / deny_tools globs and non-empty server description /
        keywords / category are mixed into the fingerprint so a policy or
        metadata change triggers rebuild. Empty policy/metadata is omitted so
        the tools-only hash matches callers that pass no backend name.

        F-ec226cba: an empty tool list still hashes (sentinel ``b"empty"``,
        or that sentinel mixed with policy) rather than being skipped.
        """
        allow, deny = self._resolved_policy(backend_name)
        srv_desc, srv_kws, srv_cat = self._resolved_backend_meta(backend_name)
        policy_fields: Dict[str, Any] = {}
        if allow or deny:
            policy_fields["allow_tools"] = allow
            policy_fields["deny_tools"] = deny
        if srv_desc:
            policy_fields["description"] = srv_desc
        if srv_kws:
            policy_fields["keywords"] = sorted(srv_kws)
        if srv_cat:
            policy_fields["category"] = srv_cat
        policy = policy_fields if policy_fields else None

        if not tools:
            if policy is None:
                return hashlib.sha256(b"empty").hexdigest()[:32]
            content = json.dumps({"tools": "empty", **policy}, sort_keys=True)
            return hashlib.sha256(content.encode()).hexdigest()[:32]

        # Per-tool fingerprint: (qualified_name, description, canonical schema).
        # sort_keys canonicalizes nested dicts so key reordering is a no-op.
        # F-19fbf0e3 sibling: one non-dict / non-JSON schema must not abort
        # hashing for the rest of the backend.
        fingerprints = []
        for t in tools:
            try:
                schema = getattr(t, "input_schema", None)
                if not isinstance(schema, dict):
                    schema = {}
                try:
                    canonical_schema = json.dumps(schema, sort_keys=True)
                except (TypeError, ValueError):
                    canonical_schema = "{}"
                fingerprints.append(
                    (
                        getattr(t, "qualified_name", None) or "",
                        getattr(t, "description", None) or "",
                        canonical_schema,
                    )
                )
            except Exception as e:
                logger.debug(f"_compute_tool_hash: skipping malformed tool: {e}")
                continue

        # Sort the tuples for deterministic ordering independent of the
        # backend's tool-list ordering.
        fingerprints.sort()
        if policy is None:
            content = json.dumps(fingerprints, sort_keys=True)
        else:
            content = json.dumps({"tools": fingerprints, **policy}, sort_keys=True)
        return hashlib.sha256(content.encode()).hexdigest()[:32]

    async def get_stored_hash(self, backend_name: str) -> Optional[str]:
        """Get the stored tool hash for a backend."""
        db = self._get_db()
        row = db.execute(
            "SELECT tool_hash FROM backend_sync_state WHERE backend_name = ?",
            (backend_name,),
        ).fetchone()
        return row["tool_hash"] if row else None

    async def check_backend_changes(self, backend_name: str) -> bool:
        """
        Check if a backend's tools have changed since last sync.
        Returns True if changes detected.
        """
        # Connect to backend if needed
        if not self.backends.is_backend_connected(backend_name):
            success = await self.backends.connect_backend(backend_name)
            if not success:
                logger.warning(
                    f"Could not connect to backend {backend_name} for sync check"
                )
                return False

        # Get current tools. F-ec226cba: an empty live list is still hashed
        # and compared to the stored fingerprint — a backend that previously
        # indexed N tools and now publishes zero must rebuild (and drop the
        # stale rows). The empty sentinel already exists in _compute_tool_hash.
        tools = self.backends.get_backend_tools(backend_name) or []
        current_hash = self._compute_tool_hash(tools, backend_name)
        stored_hash = await self.get_stored_hash(backend_name)

        changed = current_hash != stored_hash
        if changed:
            logger.info(
                f"Backend {backend_name} has changed: {stored_hash} -> {current_hash}"
            )

        self._last_check[backend_name] = datetime.now()
        return changed

    async def sync_if_needed(self) -> Dict[str, str]:
        """
        Check all backends and sync if changes detected.
        Returns dict of {backend: status} where status is 'synced', 'unchanged', or 'error'.
        """
        async with self._sync_lock:
            from config import HttpBackend

            names = list(self.config.backends.keys())
            raw_conc = getattr(self.config, "sync_concurrency", 4)
            max_conc = max(
                1,
                min(16, int(raw_conc) if isinstance(raw_conc, (int, float)) else 4),
            )
            sem = asyncio.Semaphore(max_conc)

            outcome_map: Dict[str, str] = {}
            changed_set: set = set()

            async def _probe_one(bname: str) -> None:
                async with sem:
                    try:
                        has_changes = await self.check_backend_changes(bname)
                        if has_changes:
                            changed_set.add(bname)
                            outcome_map[bname] = "changed"
                        else:
                            outcome_map[bname] = "unchanged"
                    except Exception as e:
                        logger.error(f"Error checking backend {bname}: {e}")
                        outcome_map[bname] = f"error: {str(e)[:50]}"
                        self._mark_backend_error(bname, f"check failed: {e}")

            stdio_names = [
                n
                for n in names
                if not isinstance(self.config.backends.get(n), HttpBackend)
            ]
            http_names = [
                n for n in names if isinstance(self.config.backends.get(n), HttpBackend)
            ]

            if stdio_names:
                await asyncio.gather(*(_probe_one(n) for n in stdio_names))

            for hname in http_names:
                try:
                    has_changes = await self.check_backend_changes(hname)
                    if has_changes:
                        changed_set.add(hname)
                        outcome_map[hname] = "changed"
                    else:
                        outcome_map[hname] = "unchanged"
                except Exception as e:
                    logger.error(f"Error checking backend {hname}: {e}")
                    outcome_map[hname] = f"error: {str(e)[:50]}"
                    self._mark_backend_error(hname, f"check failed: {e}")

            results = {n: outcome_map.get(n, "unchanged") for n in names}
            changed_backends = [n for n in names if n in changed_set]

            unconfigured_servers = self._get_unconfigured_indexed_servers()
            if unconfigured_servers or (
                changed_backends and self._is_real_empty_index()
            ):
                if unconfigured_servers:
                    logger.warning(
                        f"Detected unconfigured server namespace(s) {unconfigured_servers} "
                        f"in tool index (configured: {sorted(self.config.backends.keys())}); "
                        f"performing clean full rebuild of configured backends only."
                    )
                else:
                    logger.info(
                        f"Cold empty index detected; performing batch rebuild for "
                        f"configured backends: {changed_backends}"
                    )
                try:
                    rebuilt_backends = await self._full_rebuild_configured_backends(
                        unconfigured_servers=unconfigured_servers
                    )
                    for name in rebuilt_backends:
                        results[name] = "synced"
                except Exception as e:
                    logger.error(f"Error rebuilding index: {e}")
                    err_targets = changed_backends or list(self.config.backends.keys())
                    for name in err_targets:
                        results[name] = f"sync_error: {str(e)[:50]}"
                        self._mark_backend_error(name, f"rebuild failed: {e}")
            elif changed_backends:
                logger.info(
                    f"Rebuilding index for changed backends: {changed_backends}"
                )
                try:
                    await self._rebuild_for_backends(changed_backends)
                    for name in changed_backends:
                        results[name] = "synced"
                except Exception as e:
                    logger.error(f"Error rebuilding index: {e}")
                    for name in changed_backends:
                        results[name] = f"sync_error: {str(e)[:50]}"
                        # DEG-02: persist the rebuild failure too.
                        self._mark_backend_error(name, f"rebuild failed: {e}")

            return results

    def _is_real_empty_index(self) -> bool:
        """True when self.index.db is a real SQLite connection with 0 indexed tools."""
        idx_db = getattr(self.index, "db", None)
        if not isinstance(idx_db, sqlite3.Connection):
            return False
        try:
            with self._index_read_lock():
                row = idx_db.execute("SELECT COUNT(*) AS c FROM tools").fetchone()
            return bool(row is not None and int(row["c"]) == 0)
        except Exception:
            return False

    def _get_unconfigured_indexed_servers(self) -> List[str]:
        """Return sorted server namespaces in tools DB that are not in config.backends.

        Returns [] when config.backends is empty (demo mode) or index DB is unavailable.
        """
        configured = set((getattr(self.config, "backends", None) or {}).keys())
        if not configured:
            return []
        idx_db = getattr(self.index, "db", None)
        if idx_db is None:
            return []
        try:
            with self._index_read_lock():
                rows = idx_db.execute("SELECT DISTINCT server FROM tools").fetchall()
        except Exception as e:
            logger.debug(f"_get_unconfigured_indexed_servers failed: {e}")
            return []
        if not isinstance(rows, (list, tuple)):
            return []
        stale: List[str] = []
        for row in rows:
            srv = self._row_get(row, "server")
            if isinstance(srv, str) and srv and srv not in configured:
                stale.append(srv)
        return sorted(set(stale))

    async def _full_rebuild_configured_backends(
        self, unconfigured_servers: Optional[List[str]] = None
    ) -> List[str]:
        """Rebuild the entire index cleanly from ONLY configured backends.

        Self-heals databases polluted with unconfigured namespaces (such as
        legacy static ``bridge:*`` demo rows) and populates a cold empty index
        via a single atomic ``build_index`` pass.
        """
        all_tools: List[Any] = []
        staged_backends: List[str] = []
        db = self._get_db()

        for backend_name in self.config.backends.keys():
            is_connected = getattr(self.backends, "is_backend_connected", None)
            if callable(is_connected) and not is_connected(backend_name):
                all_tools.extend(
                    self._carry_forward_unreachable(
                        backend_name, "unreachable during configured rebuild"
                    )
                )
                continue

            tools = self.backends.get_backend_tools(backend_name) or []
            try:
                definitions = self._tool_infos_to_definitions(tools)
            except Exception as e:
                logger.error(f"Tool conversion failed for backend {backend_name}: {e}")
                self._mark_backend_error(backend_name, f"conversion failed: {e}")
                continue

            all_tools.extend(definitions)
            tool_hash = self._compute_tool_hash(tools, backend_name)
            db.execute(
                """
                INSERT INTO backend_sync_state (backend_name, tool_count, tool_hash, last_sync_at, sync_status)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP, 'rebuilding')
                ON CONFLICT(backend_name) DO UPDATE SET
                    tool_count = excluded.tool_count,
                    tool_hash = excluded.tool_hash,
                    last_sync_at = CURRENT_TIMESTAMP,
                    sync_status = 'rebuilding'
            """,
                (backend_name, len(definitions), tool_hash),
            )
            staged_backends.append(backend_name)

        if unconfigured_servers:
            for stale_srv in unconfigured_servers:
                db.execute(
                    "DELETE FROM backend_sync_state WHERE backend_name = ?",
                    (stale_srv,),
                )
        db.commit()

        await self.index.build_index(all_tools)
        self._incremental_cycles_since_rebuild = 0
        self._mark_backends_synced(staged_backends)
        logger.info(
            f"Clean configured-backend rebuild complete: {len(all_tools)} tool(s) "
            f"across {len(staged_backends)} connected backend(s)"
        )
        return staged_backends

    def _index_read_lock(self):
        """Return the indexer's DB write lock as a context manager.

        MSYNC-A-003: cross-thread reads of self.index.db from the event-loop
        thread race with worker-thread index writes (search_sync dispatches
        embedding work to a ThreadPoolExecutor; add_single_tool / remove_tool
        mutate the same connection). The indexer serializes all of its own
        mutations via _db_write_lock; we acquire that SAME lock here so our
        reads can't observe a half-applied write (sqlite3.ProgrammingError on
        a recursive-use connection). If the lock isn't present (older index or
        a test double), fall back to a no-op so behaviour is unchanged.
        """
        lock = getattr(self.index, "_db_write_lock", None)
        if lock is not None:
            return lock
        return contextlib.nullcontext()

    def _get_backend_tool_names(self, backend_name: str) -> set:
        """Return set of currently-indexed tool names for a backend.

        Used by diffing sync (IDX-FT-004) to compute which tools disappeared
        since the last rebuild so we can remove them instead of only adding.
        """
        names: set = set()
        idx_db = getattr(self.index, "db", None)
        if idx_db is None:
            return names
        try:
            # MSYNC-A-003: hold the indexer's write lock for this cross-thread
            # read so a concurrent worker-thread index write can't raise.
            with self._index_read_lock():
                cursor = idx_db.execute(
                    "SELECT name FROM tools WHERE server = ?", (backend_name,)
                )
                rows = cursor.fetchall()
            for row in rows:
                names.add(row["name"])
        except Exception as e:
            logger.debug(f"_get_backend_tool_names({backend_name}) failed: {e}")
        return names

    def _tool_allowed(self, backend_name: str, bare_name: str) -> bool:
        """FEAT-06 (index-time half): decide whether a tool is indexable under
        the resolving backend's allow_tools/deny_tools glob lists.

        Semantics (matched against the BARE tool name via fnmatch):
        - deny wins over allow — a name matching any deny glob is excluded even
          if it also matches an allow glob.
        - an empty allow_tools list = allow all (back-compat).
        - a non-empty allow_tools = only names matching at least one allow glob.

        A backend the SyncManager can't resolve (not in self.config.backends,
        or a config with no filter attrs) degrades to "allowed" so unknown
        backends aren't silently starved.
        """
        backend = self.config.backends.get(backend_name)
        if backend is None:
            return True
        deny = getattr(backend, "deny_tools", None) or []
        allow = getattr(backend, "allow_tools", None) or []

        # Deny takes precedence.
        for pattern in deny:
            if fnmatch.fnmatch(bare_name, pattern):
                return False
        # Empty allow-list = allow all.
        if not allow:
            return True
        # Non-empty allow-list = only-those.
        return any(fnmatch.fnmatch(bare_name, pattern) for pattern in allow)

    def _tool_infos_to_definitions(self, tools: List[Any]) -> List[Any]:
        """Convert a backend's ToolInfo list into ToolDefinition objects.

        BE-COMPACT-001: factored out of _rebuild_for_backends / full_sync so
        the compaction path can rebuild the CURRENT FULL tool set (across every
        connected backend) with identical conversion semantics — the qualified
        name stays the globally-unique ToolDefinition.name, server is parsed
        from the "server:tool" prefix, and list-typed param schemas collapse to
        a "/"-joined string.

        FEAT-01: the FULL inputSchema is preserved verbatim onto
        ToolDefinition.raw_schema (the Wave-A field) — the collapsed
        ``parameters`` view is still built (embedding_text + back-compat depend
        on it), but the lossless original survives for downstream describe().

        FEAT-06: the resolving backend's allow_tools/deny_tools globs are
        applied so denied tools are NEVER indexed (skipped here → never
        embedded, never in the index). Sibling B2 enforces the same filter at
        the execute() boundary for defense-in-depth.

        F-19fbf0e3: conversion is per-tool. Non-dict ``properties`` yields
        empty collapsed params while a dict ``input_schema`` is still kept as
        raw_schema; a bad tool is logged and skipped so the rest convert.
        """
        from tool_manifest import ToolDefinition

        definitions: List[Any] = []
        for tool in tools:
            # F-19fbf0e3: one malformed tool (non-dict properties, non-dict
            # property value, missing attrs) must skip itself, not abort
            # conversion for the rest of the backend.
            try:
                qualified = getattr(tool, "qualified_name", None) or getattr(
                    tool, "name", None
                )
                if not qualified:
                    logger.warning(
                        "Skipping tool with no name during schema conversion"
                    )
                    continue

                # Parse server from the qualified name ("server:tool"). The
                # short name is intentionally dropped — ToolDefinition.name
                # uses the fully-qualified name to keep names globally unique
                # across backends.
                if ":" in qualified:
                    server, _short_name = qualified.split(":", 1)
                else:
                    server = getattr(tool, "server", None) or ""

                tool_name = getattr(tool, "name", None) or (
                    qualified.split(":", 1)[-1] if ":" in qualified else qualified
                )

                # FEAT-06: apply the resolving backend's allow/deny globs
                # against the BARE tool name. Denied tools are skipped
                # entirely (not indexed, not embedded).
                if not self._tool_allowed(server, tool_name):
                    logger.debug(
                        f"Tool {qualified} filtered out by "
                        f"allow/deny globs for backend {server}"
                    )
                    continue

                params: Dict[str, Any] = {}
                input_schema = getattr(tool, "input_schema", None)
                # FEAT-01: carry the full inputSchema verbatim when it is a
                # dict. Empty/falsy dict → None so the DB stores SQL NULL.
                # Non-dict schema is not preserved.
                raw_schema = (
                    input_schema
                    if isinstance(input_schema, dict) and input_schema
                    else None
                )
                if isinstance(input_schema, dict):
                    properties = input_schema.get("properties")
                    # Non-dict properties: no collapsed params, raw_schema kept.
                    if isinstance(properties, dict):
                        for param_name, param_info in properties.items():
                            if not isinstance(param_info, dict):
                                params[str(param_name)] = "any"
                                continue
                            param_type = param_info.get("type", "any")
                            if isinstance(param_type, list):
                                param_type = "/".join(str(x) for x in param_type)
                            params[str(param_name)] = param_type

                description = getattr(tool, "description", None) or ""
                srv_desc, srv_kws, srv_cat = self._resolved_backend_meta(server)
                definitions.append(
                    ToolDefinition(
                        name=qualified,
                        description=description,
                        category=self._categorize_tool(
                            tool_name, description, default_category=srv_cat
                        ),
                        server=server,
                        parameters=params,
                        examples=[],
                        is_core=False,
                        raw_schema=raw_schema,
                        server_description=srv_desc,
                        keywords=list(srv_kws),
                    )
                )
            except Exception as e:
                logger.warning(f"Skipping malformed tool during schema conversion: {e}")
                continue
        return definitions

    def _row_get(self, row: Any, key: str, default: Any = None) -> Any:
        """Read a sqlite3.Row or mapping column; missing keys return default."""
        if row is None:
            return default
        if isinstance(row, dict):
            return row.get(key, default)
        try:
            return row[key]
        except (KeyError, IndexError, TypeError):
            return default

    def _parse_json_field(self, value: Any, fallback: Any) -> Any:
        """Best-effort JSON decode of an index-table TEXT column."""
        if value is None or value == "":
            return fallback
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError, ValueError):
            return fallback

    def _load_indexed_definitions_for_backend(self, backend_name: str) -> List[Any]:
        """Reconstruct last-known ToolDefinitions from the index DB.

        F-5ceaec1a: a full-replace rebuild (full_sync / compaction) must not
        drop a backend that failed to connect this pass. We rehydrate the
        previously indexed rows so search keeps last-known tools. Incomplete
        or unparseable rows are skipped rather than inventing a catalog.
        """
        from tool_manifest import ToolDefinition

        definitions: List[Any] = []
        idx_db = getattr(self.index, "db", None)
        if idx_db is None:
            return definitions
        try:
            with self._index_read_lock():
                try:
                    cursor = idx_db.execute(
                        "SELECT name, description, category, server, "
                        "parameters, examples, is_core, raw_schema "
                        "FROM tools WHERE server = ?",
                        (backend_name,),
                    )
                except Exception:
                    cursor = idx_db.execute(
                        "SELECT name, description, category, server, "
                        "parameters, examples, is_core "
                        "FROM tools WHERE server = ?",
                        (backend_name,),
                    )
                rows = cursor.fetchall()
        except Exception as e:
            logger.debug(
                f"_load_indexed_definitions_for_backend({backend_name}) " f"failed: {e}"
            )
            return definitions

        for row in rows:
            try:
                name = self._row_get(row, "name")
                description = self._row_get(row, "description")
                category = self._row_get(row, "category")
                server = self._row_get(row, "server") or backend_name
                if not name or description is None or category is None:
                    continue
                if server != backend_name:
                    continue
                params = self._parse_json_field(self._row_get(row, "parameters"), {})
                if not isinstance(params, dict):
                    params = {}
                examples = self._parse_json_field(self._row_get(row, "examples"), [])
                if not isinstance(examples, list):
                    examples = []
                raw_schema = self._parse_json_field(
                    self._row_get(row, "raw_schema"), None
                )
                if raw_schema is not None and not isinstance(raw_schema, dict):
                    raw_schema = None
                definitions.append(
                    ToolDefinition(
                        name=str(name),
                        description=str(description),
                        category=str(category),
                        server=str(server),
                        parameters=params,
                        examples=examples,
                        is_core=bool(self._row_get(row, "is_core", 0)),
                        raw_schema=raw_schema,
                    )
                )
            except Exception as e:
                logger.debug(
                    f"_load_indexed_definitions_for_backend: skip row for "
                    f"{backend_name}: {e}"
                )
                continue
        return definitions

    def _carry_forward_unreachable(self, backend_name: str, reason: str) -> List[Any]:
        """Keep last-known tools for an unreachable backend and invalidate hash.

        F-5ceaec1a: full replace + compaction both call this instead of
        skipping the backend (which deleted its rows). _mark_backend_error
        NULLs tool_hash so the next successful connect is a detected change.
        """
        self._mark_backend_error(backend_name, reason)
        carried = self._load_indexed_definitions_for_backend(backend_name)
        logger.warning(
            f"Backend {backend_name} is UNREACHABLE ({reason}); "
            f"carrying forward {len(carried)} last-known tool(s). "
            f"tool_hash cleared so reconnect re-syncs."
        )
        return carried

    def _collect_all_connected_tools(self) -> List[Any]:
        """Collect ToolDefinitions from EVERY currently-connected backend.

        BE-COMPACT-001: build_index is a FULL table-truncating replace, so the
        orphan-vector compaction rebuild MUST see the whole live catalog, not
        just the changed subset. Iterate all configured backends and gather
        tools from those that are connected (get_backend_tools already returns
        [] for a disconnected backend, so an explicit is_backend_connected
        check keeps us defensive when the manager exposes it).

        F-5ceaec1a: a backend that is not connected this pass is NOT skipped
        into oblivion — last-known index rows are carried forward and its
        tool_hash is invalidated so reconnect re-syncs.
        """
        all_tools: List[Any] = []
        for backend_name in self.config.backends.keys():
            is_connected = getattr(self.backends, "is_backend_connected", None)
            if callable(is_connected) and not is_connected(backend_name):
                all_tools.extend(
                    self._carry_forward_unreachable(
                        backend_name, "unreachable during compaction rebuild"
                    )
                )
                continue
            tools = self.backends.get_backend_tools(backend_name)
            if not tools:
                continue
            try:
                all_tools.extend(self._tool_infos_to_definitions(tools))
            except Exception as e:
                logger.error(f"Tool conversion failed for backend {backend_name}: {e}")
                self._mark_backend_error(backend_name, f"conversion failed: {e}")
                continue
        return all_tools

    async def _rebuild_for_backends(self, backend_names: List[str]):
        """Rebuild index for specified backends."""
        # Collect all tools from changed backends (ToolDefinition conversion is
        # delegated to _tool_infos_to_definitions, which imports ToolDefinition).
        all_tools = []
        db = self._get_db()

        # Per-backend diff counters (IDX-FT-004).
        diff_stats: Dict[str, Dict[str, int]] = {}

        # DEG-02: backends whose tools we actually staged this pass. We defer
        # the durable sync_status='synced' write until AFTER the index rebuild
        # below succeeds — writing 'synced' before a rebuild that can still
        # fail (DEG-01) is exactly what blinded triage.
        staged_backends: List[str] = []

        for backend_name in backend_names:
            # F-ec226cba: do not skip an empty live list — still diff against
            # old_names so vanished tools are remove_tool'd, and still store
            # the empty hash so the next poll sees a stable fingerprint.
            tools = self.backends.get_backend_tools(backend_name) or []

            # Convert first so new_names is the post-filter (FEAT-06) set.
            # F-302f6853: denied tools must not stay in new_names or they
            # survive the incremental remove pass.
            # F-19fbf0e3: one backend's conversion failure must not abort
            # the rest of the changed set.
            try:
                definitions = self._tool_infos_to_definitions(tools)
            except Exception as e:
                logger.error(f"Tool conversion failed for backend {backend_name}: {e}")
                self._mark_backend_error(backend_name, f"conversion failed: {e}")
                continue

            # Diff: old names in this backend vs. new names — anything
            # that vanished (or is now denied) is removed from the index
            # (IDX-FT-004 + F-302f6853).
            old_names = self._get_backend_tool_names(backend_name)
            new_names = {d.name for d in definitions}
            removed = old_names - new_names
            removed_count = 0
            for name in removed:
                ok = await self.index.remove_tool(name)
                if ok:
                    removed_count += 1

            diff_stats[backend_name] = {
                "added": len(new_names - old_names),
                "updated": len(new_names & old_names),
                "removed": removed_count,
            }
            staged_backends.append(backend_name)

            # Convert to ToolDefinition format (BE-COMPACT-001: shared helper
            # so the compaction full-set path below uses identical semantics).
            all_tools.extend(definitions)

            # DEG-02: write an interim 'rebuilding' state (not 'synced') with
            # the fresh count/hash. The terminal 'synced' is written only once
            # the index rebuild below actually succeeds.
            # F-302f6853: hash includes allow/deny so a policy-only edit is
            # a detected change. tool_count is the post-filter (indexed) size.
            tool_hash = self._compute_tool_hash(tools, backend_name)
            db.execute(
                """
                INSERT INTO backend_sync_state (backend_name, tool_count, tool_hash, last_sync_at, sync_status)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP, 'rebuilding')
                ON CONFLICT(backend_name) DO UPDATE SET
                    tool_count = excluded.tool_count,
                    tool_hash = excluded.tool_hash,
                    last_sync_at = CURRENT_TIMESTAMP,
                    sync_status = 'rebuilding'
            """,
                (backend_name, len(definitions), tool_hash),
            )

        db.commit()

        # Per-backend diff summary (IDX-FT-004).
        for bname, stats in diff_stats.items():
            logger.info(
                f"Sync diff for {bname}: {stats['added']} added, "
                f"{stats['updated']} updated, {stats['removed']} removed"
            )

        # MSYNC-A-002: did this incremental cycle remove any tools? Each
        # removal orphans an HNSW vector (remove_tool only deletes the SQLite
        # row), so removals — not adds — are what accumulate cruft. Count
        # cycles that actually removed something and force a periodic full
        # rebuild to compact the HNSW back to a clean state.
        removed_this_cycle = sum(s["removed"] for s in diff_stats.values())
        if removed_this_cycle:
            self._incremental_cycles_since_rebuild += 1

        if (
            all_tools
            and self._incremental_cycles_since_rebuild
            >= self._rebuild_after_incremental_cycles
        ):
            # Enough churn has accumulated — do a real rebuild so orphaned
            # vectors no longer eat the fixed search candidate window.
            #
            # BE-COMPACT-001: build_index is a FULL table-truncating replace
            # (DELETE FROM tools + rebuild HNSW from ONLY the passed tools).
            # `all_tools` here holds ONLY the changed subset (backend_names),
            # so passing it would silently delete every OTHER connected
            # backend's tools — compass() would then return "no matching tool"
            # for them until a manual full_sync. Re-collect the CURRENT FULL
            # catalog across every connected backend and rebuild from that.
            full_tools = self._collect_all_connected_tools()
            logger.info(
                f"Orphan-vector compaction: {self._incremental_cycles_since_rebuild} "
                f"incremental cycles with removals reached threshold "
                f"({self._rebuild_after_incremental_cycles}); doing a full "
                f"build_index rebuild of {len(full_tools)} tool(s) across all "
                f"connected backends (changed subset: {len(all_tools)})."
            )
            await self.index.build_index(full_tools)
            self._incremental_cycles_since_rebuild = 0
            logger.info(
                f"Full rebuild complete: {len(full_tools)} tools across all "
                f"connected backends (triggered by: {backend_names})"
            )
            # DEG-02: rebuild succeeded — promote staged backends to 'synced'.
            self._mark_backends_synced(staged_backends)
        elif all_tools:
            # Normal incremental path — prefer batched upsert (single
            # embed_batch + single SQLite commit + single HNSW save_index).
            # Keep the per-tool fallback for legacy mocks that only patch
            # add_single_tool as an AsyncMock.
            batch_fn = getattr(self.index, "add_tools_batch", None)
            if inspect.iscoroutinefunction(batch_fn):
                batch_results = await batch_fn(all_tools)
                if isinstance(batch_results, (list, tuple)):
                    failed = sum(1 for ok in batch_results if not ok)
                else:
                    failed = 0 if batch_results else len(all_tools)
            else:
                # DEG-01: add_single_tool swallows exceptions and returns False on
                # Ollama-down / breaker-open. Count failures instead of discarding
                # the bool, so we don't claim a clean 'Added N' on a partial add.
                failed = 0
                for tool in all_tools:
                    ok = await self.index.add_single_tool(tool)
                    if not ok:
                        failed += 1

            if failed:
                # DEG-01: do NOT emit the unconditional success line — be
                # honest that some adds failed.
                logger.warning(
                    f"Sync partial: {failed}/{len(all_tools)} tool add(s) "
                    f"failed for backends {backend_names} (index/embedder "
                    f"unavailable?)"
                )
                # DEG-02: a partial add means the index does not reflect these
                # backends — mark them 'error', not 'synced'.
                for name in staged_backends:
                    self._mark_backend_error(
                        name, f"{failed}/{len(all_tools)} tool add(s) failed"
                    )
            else:
                logger.info(
                    f"Added {len(all_tools)} tools from backends: {backend_names}"
                )
                # DEG-02: all adds landed — now it's genuinely synced.
                self._mark_backends_synced(staged_backends)
        elif staged_backends:
            # Tools were staged (removals applied + state written) but nothing
            # remained to add — that's still a successful sync.
            self._mark_backends_synced(staged_backends)

    def _categorize_tool(
        self, name: str, description: str, default_category: str = ""
    ) -> str:
        """Infer category from tool name, description, and optional backend default."""
        name_lower = (name or "").lower()
        desc_lower = (description or "").lower()

        if any(x in name_lower for x in ["translat", "polyglot", "i18n"]):
            return "translation"
        if any(x in name_lower for x in ["file", "read", "write", "directory", "path"]):
            return "file"
        if any(x in name_lower for x in ["git", "commit", "branch", "repo"]):
            return "git"
        if any(x in name_lower for x in ["db_", "sql", "database", "query"]):
            return "database"
        if any(x in name_lower for x in ["search", "find", "lookup"]):
            return "search"
        if any(x in name_lower for x in ["comfy", "image", "generate", "video"]):
            return "ai"
        if any(x in name_lower for x in ["scan", "analyze", "health", "report"]):
            return "analysis"
        if any(x in name_lower for x in ["project", "session", "content"]):
            return "project"
        if any(x in name_lower for x in ["status", "health", "service"]):
            return "system"

        combined = f"{name_lower} {desc_lower}"
        if any(
            x in combined
            for x in [
                "song",
                "midi",
                "chord",
                "piano",
                "guitar",
                "vocal",
                "sing",
                "melody",
                "harmony",
                "spectrogram",
                "ensemble",
                "tempo",
                "measure",
                "voice",
                "tts",
                "speak",
                "prosody",
                "soundboard",
                "sfx",
                "lufs",
                "audio",
            ]
        ):
            return "audio"
        if any(x in combined for x in ["translat", "polyglot", "locale", "i18n"]):
            return "translation"
        if any(
            x in combined
            for x in [
                "story",
                "scene",
                "character",
                "mood",
                "roast",
                "comedy",
                "sidekick",
                "world",
                "room",
                "quest",
                "district",
                "npc",
                "dialogue",
            ]
        ):
            return "creative"
        if any(
            x in combined
            for x in ["pytest", "vitest", "fuzz", "verify", "audit", "shipcheck"]
        ):
            return "testing"

        if default_category:
            return default_category

        return "other"

    async def full_sync(self) -> Dict[str, Any]:
        """
        Force a full sync from all backends.
        Rebuilds the entire index.
        """
        async with self._sync_lock:
            logger.info("Starting full sync from all backends...")

            # Connect to all backends. connect_all() iterates every CONFIGURED
            # backend (config.backends.keys()), so connect_results is the full
            # configured set mapped to connect-success.
            connect_results = await self.backends.connect_all()

            # CONTRACT: split the configured set into who connected vs. who
            # failed THIS pass. The cli's _cmd_sync reads failed_backends to
            # warn on partial failure.
            connected_backends = [n for n, ok in connect_results.items() if ok]
            failed_backends = [n for n, ok in connect_results.items() if not ok]

            # Collect all tools (ToolDefinition conversion — incl. FEAT-01
            # raw_schema + FEAT-06 filtering — is delegated to the shared
            # _tool_infos_to_definitions helper below).
            all_tools = []
            db = self._get_db()

            # Pre-compute the OLD name-set across ALL backends so we can log
            # the diff after build_index clears the old rows (IDX-FT-004).
            # build_index already truncates the tools table, so we capture
            # baseline before it runs. We also keep the per-row (name, server)
            # pairs so DEG-03 can tell which dropped tools belonged to a
            # backend that merely failed to connect (unreachable) vs. one that
            # genuinely went away.
            old_all_names: set = set()
            old_name_server: List[tuple] = []
            idx_db = getattr(self.index, "db", None)
            if idx_db is not None:
                try:
                    # MSYNC-A-003: hold the indexer's write lock for this
                    # cross-thread read so a concurrent worker-thread write
                    # can't raise sqlite3.ProgrammingError mid-fetch.
                    with self._index_read_lock():
                        cursor = idx_db.execute("SELECT name, server FROM tools")
                        rows = cursor.fetchall()
                    old_all_names = {row["name"] for row in rows}
                    old_name_server = [(row["name"], row["server"]) for row in rows]
                except Exception as e:
                    logger.debug(f"full_sync: baseline fetch failed: {e}")

            # DEG-02 + F-5ceaec1a: a configured backend that failed to connect
            # this pass is a durable health signal (persist 'error') AND must
            # not lose its last-known index rows. Carry those ToolDefinitions
            # into the full replace and NULL tool_hash so reconnect re-syncs.
            for backend_name in failed_backends:
                all_tools.extend(
                    self._carry_forward_unreachable(
                        backend_name, "connect failed during full_sync"
                    )
                )

            # Per-backend diff counters (IDX-FT-004).
            diff_stats: Dict[str, Dict[str, int]] = {}

            # DEG-02: backends successfully staged this pass; promoted to
            # 'synced' only after build_index succeeds below.
            staged_backends: List[str] = []

            for backend_name, connected in connect_results.items():
                if not connected:
                    continue

                tools = self.backends.get_backend_tools(backend_name) or []
                # F-ec226cba sibling: an empty live list is still hashed and
                # staged. build_index is a full replace so the stale rows drop
                # with the rebuild; skipping here left the stored hash on the
                # previous non-empty fingerprint.

                # Convert first so new_names is the post-filter set
                # (F-302f6853 sibling of the incremental path).
                # F-19fbf0e3: one backend's conversion failure must not abort
                # the remaining backends.
                try:
                    definitions = self._tool_infos_to_definitions(tools)
                except Exception as e:
                    logger.error(
                        f"Tool conversion failed for backend {backend_name}: {e}"
                    )
                    self._mark_backend_error(backend_name, f"conversion failed: {e}")
                    continue

                # Diff this backend's old vs. new names.
                old_names = self._get_backend_tool_names(backend_name)
                new_names = {d.name for d in definitions}
                diff_stats[backend_name] = {
                    "added": len(new_names - old_names),
                    "updated": len(new_names & old_names),
                    "removed": len(old_names - new_names),
                }

                # Convert to ToolDefinition via the shared helper so full_sync
                # inherits identical semantics: FEAT-01 raw_schema fidelity and
                # FEAT-06 allow/deny filtering (previously this path had its own
                # inline copy that dropped the schema and ignored the filters).
                all_tools.extend(definitions)

                # DEG-02: interim 'rebuilding' state; promoted to 'synced'
                # only after build_index succeeds below.
                tool_hash = self._compute_tool_hash(tools, backend_name)
                db.execute(
                    """
                    INSERT INTO backend_sync_state (backend_name, tool_count, tool_hash, last_sync_at, sync_status)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP, 'rebuilding')
                    ON CONFLICT(backend_name) DO UPDATE SET
                        tool_count = excluded.tool_count,
                        tool_hash = excluded.tool_hash,
                        last_sync_at = CURRENT_TIMESTAMP,
                        sync_status = 'rebuilding'
                """,
                    (backend_name, len(definitions), tool_hash),
                )
                staged_backends.append(backend_name)

            unconfigured_servers = self._get_unconfigured_indexed_servers()
            if unconfigured_servers:
                logger.info(
                    f"Full sync pruning unconfigured server namespace(s): {unconfigured_servers}"
                )
                for stale_srv in unconfigured_servers:
                    db.execute(
                        "DELETE FROM backend_sync_state WHERE backend_name = ?",
                        (stale_srv,),
                    )

            db.commit()

            # Emit diff summary per backend (IDX-FT-004).
            for bname, stats in diff_stats.items():
                logger.info(
                    f"Sync diff for {bname}: {stats['added']} added, "
                    f"{stats['updated']} updated, {stats['removed']} removed"
                )
            # Also note globally removed tools (tools present last pass but not
            # this one). F-5ceaec1a / DEG-03: unreachable backends are carried
            # forward (not dropped). Anything still missing from a failed
            # backend is a carry-forward miss (no last-known row), not a
            # retirement — tool_hash was already NULLed so reconnect re-syncs.
            new_all_names = {t.name for t in all_tools}
            globally_removed = old_all_names - new_all_names
            failed_set = set(failed_backends)
            dropped_unreachable = {
                name
                for (name, server) in old_name_server
                if name in globally_removed and server in failed_set
            }
            dropped_gone = globally_removed - dropped_unreachable
            if dropped_gone:
                logger.info(
                    f"Full sync will drop {len(dropped_gone)} tool(s) "
                    f"from removed backends"
                )
            if dropped_unreachable:
                logger.warning(
                    f"Could not carry forward {len(dropped_unreachable)} "
                    f"UNREACHABLE tool(s) from {sorted(failed_set)}; "
                    f"tool_hash invalidated so they re-sync on reconnect."
                )

            # Rebuild entire index
            if all_tools:
                result = await self.index.build_index(all_tools)
                logger.info(f"Full sync complete: {len(all_tools)} tools indexed")
                # DEG-02: rebuild landed — promote staged backends to 'synced'.
                self._mark_backends_synced(staged_backends)
                return {
                    "status": "complete",
                    "tools_indexed": len(all_tools),
                    "backends_synced": list(connect_results.keys()),
                    "connected_backends": connected_backends,
                    "failed_backends": failed_backends,
                    "build_result": result,
                }
            else:
                # MSYNC-A-001: no tools across all backends. We MUST still
                # rebuild with an empty set so build_index([]) atomically
                # clears the tools table + resets the HNSW index. Returning
                # early without this left the prior index live, so compass
                # kept routing to dead tools — and the globally_removed log
                # above claimed they were dropped when nothing was.
                build_result = await self.index.build_index([])
                logger.info("Full sync complete: index emptied (0 tools)")
                self._mark_backends_synced(staged_backends)
                return {
                    "status": "no_tools",
                    "tools_indexed": 0,
                    "backends_synced": list(connect_results.keys()),
                    "connected_backends": connected_backends,
                    "failed_backends": failed_backends,
                    "build_result": build_result,
                }

    async def get_sync_status(self) -> Dict[str, Any]:
        """Get current sync status for all backends."""
        db = self._get_db()

        cursor = db.execute("""
            SELECT backend_name, tool_count, tool_hash, last_sync_at,
                   sync_status, last_error, last_error_at
            FROM backend_sync_state
        """)

        backends = {}
        for row in cursor.fetchall():
            backends[row["backend_name"]] = {
                "tool_count": row["tool_count"],
                "tool_hash": row["tool_hash"][:8] + "..." if row["tool_hash"] else None,
                "last_sync_at": row["last_sync_at"],
                "status": row["sync_status"],
                # DEG-02: surface the persisted failure reason so triage can
                # see *why* a backend is in 'error' without reading logs.
                "last_error": row["last_error"],
                "last_error_at": row["last_error_at"],
            }

        # Add any backends not yet synced
        for name in self.config.backends.keys():
            if name not in backends:
                backends[name] = {
                    "tool_count": None,
                    "tool_hash": None,
                    "last_sync_at": None,
                    "status": "never_synced",
                    "last_error": None,
                    "last_error_at": None,
                }

        return {
            "backends": backends,
            "polling_active": self._polling_task is not None
            and not self._polling_task.done(),
        }

    async def start_background_polling(self, interval_seconds: int = 300):
        """Start background task that polls for changes."""
        if self._polling_task and not self._polling_task.done():
            logger.warning("Background polling already running")
            return

        async def poll_loop():
            # BE-A-017 + BE-B-012: removed asyncio.shield wrapper around
            # sync_if_needed. Shield was intended to prevent corruption
            # during cancellation, but it fights graceful shutdown — a
            # SIGTERM during a 60s rebuild would wait the full 60s before
            # unwinding, often escalating to SIGKILL and losing the
            # in-flight DB commit. Sync operations are designed to be
            # cancellable: each backend's update commits atomically via
            # BEGIN IMMEDIATE / COMMIT (see indexer.build_index), so a
            # cancellation between backends leaves a coherent state.
            while True:
                try:
                    await asyncio.sleep(interval_seconds)
                    results = await self.sync_if_needed()
                    synced = [k for k, v in results.items() if v == "synced"]
                    if synced:
                        logger.info(f"Background sync completed for: {synced}")
                except asyncio.CancelledError:
                    logger.info("Background polling cancelled")
                    raise
                except Exception as e:
                    logger.error(f"Background sync error: {e}")

        self._polling_task = asyncio.create_task(poll_loop())
        logger.info(f"Started background polling every {interval_seconds}s")

    async def stop_background_polling(self):
        """Stop background polling task."""
        if self._polling_task:
            self._polling_task.cancel()
            try:
                await self._polling_task
            except asyncio.CancelledError:
                pass
            self._polling_task = None
            logger.info("Stopped background polling")

    def close(self):
        """Close database connection."""
        if self._db:
            self._db.close()
            self._db = None


# Singleton instance
_sync_manager_instance: Optional[SyncManager] = None


def get_sync_manager(
    config: "CompassConfig",
    index: "CompassIndex",
    backends: "BackendManager",
    *,
    analytics_db_path: Optional[Path] = None,
) -> SyncManager:
    """Get or create the sync manager singleton."""
    global _sync_manager_instance
    target_db_path = _resolve_sync_analytics_db_path(analytics_db_path, config)
    if (
        _sync_manager_instance is None
        or _sync_manager_instance.analytics_db_path != target_db_path
        or _sync_manager_instance.index is not index
    ):
        _sync_manager_instance = SyncManager(
            config, index, backends, analytics_db_path=target_db_path
        )
    return _sync_manager_instance
