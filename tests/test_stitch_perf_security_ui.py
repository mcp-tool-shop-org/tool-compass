"""Regression tests for Stitch Loop perf, security, and UI a11y fixes.

Covers:
1. e3c66cd2 (P1 Perf): batched incremental sync (single embed_batch + single
   SQLite commit + single HNSW save_index).
2. df5e5030 (P2 Perf): batched candidate hydration in CompassIndex.search
   (<= 1 SQLite IN query, no N+1 _get_tool_by_id loop).
3. 1a26323a (P1 Perf): lightweight cached catalog snapshot, single server
   ranking pass per compass() search, and O(1) case-insensitive exact-name
   lookup without LOWER(name) full-table scan.
4. df7c05d2 (P3 Security): ui._check_ollama_banner redacts HTTP userinfo.
5. 9c15be0d / 4fce59fb / 673ac1b5 (UI A11y): no <button> inside role="option",
   keyboard nav, tab aria-controls/tabpanel linkage, Run button target size &
   hover contrast, Analytics Recent Failures/Hot Cache contrast, live regions,
   logo alt, star rating role="img", heading hierarchy, table caption & scope.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

from backend_client_simple import ToolInfo
from config import CompassConfig, StdioBackend
from indexer import CompassIndex
from sync_manager import SyncManager
from tool_manifest import ToolDefinition
import gateway
import ui


def _hex_to_luminance(hex_color: str) -> float:
    hex_color = hex_color.lstrip("#")
    r, g, b = (int(hex_color[i : i + 2], 16) / 255.0 for i in (0, 2, 4))

    def _chan(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * _chan(r) + 0.7152 * _chan(g) + 0.0722 * _chan(b)


def _contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    l1 = _hex_to_luminance(fg_hex)
    l2 = _hex_to_luminance(bg_hex)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _make_fake_embedder(dim: int = 8):
    embedder = MagicMock()
    embedder.embedding_dim = dim
    embedder.provider_name = "hash"
    embedder.base_url = "http://localhost:11434"
    embedder.model = "test-model"

    def _vec(text: str) -> np.ndarray:
        rng = np.random.default_rng(abs(hash(text)) % (2**32))
        v = rng.standard_normal(dim).astype(np.float32)
        return v / np.linalg.norm(v)

    embedder.embed = AsyncMock(side_effect=lambda t: _vec(t))
    embedder.embed_query = AsyncMock(side_effect=lambda t: _vec(t))
    embedder.embed_batch = AsyncMock(
        side_effect=lambda texts: np.stack([_vec(t) for t in texts]).astype(np.float32)
    )
    embedder.close = AsyncMock()
    embedder.get_stats = MagicMock(return_value={})
    return embedder


class _CountingConnProxy:
    """Thin proxy around sqlite3.Connection to count SELECT queries."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self.queries: list[str] = []

    def execute(self, sql: str, *args, **kwargs):
        self.queries.append(sql)
        return self._conn.execute(sql, *args, **kwargs)

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


class TestBatchedIncrementalSync:
    """e3c66cd2: incremental sync batches embed + SQLite commit + HNSW save."""

    @pytest.mark.asyncio
    async def test_sync_saves_hnsw_once_commits_once_and_batches_embeds(
        self, tmp_path: Path
    ):
        dim = 8
        embedder = _make_fake_embedder(dim=dim)
        idx = CompassIndex(
            index_path=tmp_path / "compass.hnsw",
            db_path=tmp_path / "tools.db",
            embedder=embedder,
            vector_backend="numpy",
        )
        idx.init_empty()

        # Spy on save_index
        save_calls = 0
        orig_save = idx.index.save_index

        def _counting_save(path: str) -> None:
            nonlocal save_calls
            save_calls += 1
            return orig_save(path)

        idx.index.save_index = _counting_save

        cfg = CompassConfig(
            backends={"alpha": StdioBackend(command="echo", args=[])},
            auto_sync=True,
            analytics_enabled=False,
        )
        backends = MagicMock()
        backends.is_backend_connected = MagicMock(return_value=True)
        tool_infos = [
            ToolInfo(
                f"tool_{i}",
                f"alpha:tool_{i}",
                f"Perform alpha operation number {i}",
                "alpha",
                {"type": "object", "properties": {"arg": {"type": "string"}}},
            )
            for i in range(6)
        ]
        backends.get_backend_tools = MagicMock(return_value=tool_infos)

        sync_mgr = SyncManager(
            config=cfg,
            index=idx,
            backends=backends,
            analytics_db_path=tmp_path / "analytics.db",
        )

        # Count SQLite commits during incremental sync.
        commit_calls = 0
        real_db = idx.db

        class _CommitSpy:
            def commit(self):
                nonlocal commit_calls
                commit_calls += 1
                return real_db.commit()

            def __getattr__(self, name):
                return getattr(real_db, name)

        idx.db = _CommitSpy()

        try:
            await sync_mgr._rebuild_for_backends(["alpha"])
        finally:
            idx.db = real_db
            sync_mgr.close()

        assert save_calls == 1, f"expected 1 HNSW save_index call, got {save_calls}"
        assert commit_calls == 1, f"expected 1 SQLite commit, got {commit_calls}"
        assert embedder.embed_batch.await_count == 1
        assert embedder.embed.await_count == 0
        assert len(idx._id_to_name) == 6

        await idx.close()


class TestVectorSearchBatchHydration:
    """df5e5030: vector search uses one batched IN lookup, never N+1."""

    @pytest.mark.asyncio
    async def test_search_runs_single_batch_query_for_candidates(self, tmp_path: Path):
        dim = 8
        embedder = _make_fake_embedder(dim=dim)
        idx = CompassIndex(
            index_path=tmp_path / "compass.hnsw",
            db_path=tmp_path / "tools.db",
            embedder=embedder,
            vector_backend="numpy",
        )
        tools = [
            ToolDefinition(
                name=f"srv:tool_{i}",
                description=f"Utility tool {i} for batch search test",
                category="file",
                server="srv",
                parameters={"path": "string"},
                examples=[],
                is_core=False,
            )
            for i in range(25)
        ]
        await idx.build_index(tools)

        real_db = idx.db
        proxy = _CountingConnProxy(real_db)
        idx.db = proxy
        idx._get_tool_by_id = MagicMock(
            side_effect=AssertionError("N+1 _get_tool_by_id called")
        )
        try:
            results = await idx.search("utility tool", top_k=10)
        finally:
            idx.db = real_db

        assert len(results) == 10
        hydrate_queries = [q for q in proxy.queries if "WHERE id IN (" in q]
        assert (
            len(hydrate_queries) == 1
        ), f"expected 1 batch hydration query, got {proxy.queries}"
        assert not any("WHERE id = ?" in q for q in proxy.queries)
        await idx.close()


class TestCompassSingleScanAndExactLookup:
    """1a26323a: cached lightweight snapshot, single server rank pass, no LOWER scan."""

    @pytest.mark.asyncio
    async def test_warm_compass_avoids_repeated_table_scans_and_duplicate_server_rank(
        self, tmp_path: Path
    ):
        dim = 8
        embedder = _make_fake_embedder(dim=dim)
        idx = CompassIndex(
            index_path=tmp_path / "compass.hnsw",
            db_path=tmp_path / "tools.db",
            embedder=embedder,
            vector_backend="numpy",
        )
        tools = [
            ToolDefinition(
                name=f"alpha:read_doc_{i}",
                description=f"Read document artifact {i} from storage",
                category="file",
                server="alpha",
                parameters={"path": "string"},
                examples=[],
                raw_schema={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "x" * 2048}
                    },
                },
            )
            for i in range(10)
        ] + [
            ToolDefinition(
                name=f"beta:synth_audio_{i}",
                description=f"Synthesize audio waveform clip {i}",
                category="audio",
                server="beta",
                parameters={"hz": "number"},
                examples=[],
                raw_schema={
                    "type": "object",
                    "properties": {"hz": {"type": "number", "description": "y" * 2048}},
                },
            )
            for i in range(10)
        ]
        await idx.build_index(tools)

        # Ensure idx_tools_name_nocase exists.
        indexes = {
            r[1] for r in idx.db.execute("PRAGMA index_list('tools')").fetchall()
        }
        assert "idx_tools_name_nocase" in indexes

        cfg = CompassConfig(
            backends={
                "alpha": StdioBackend(
                    command="echo", args=[], description="Documents and files"
                ),
                "beta": StdioBackend(
                    command="echo", args=[], description="Audio synthesis"
                ),
            },
            hybrid_search=True,
            exact_name_boost=True,
            chain_indexing_enabled=False,
            analytics_enabled=False,
            auto_sync=False,
            embedding_provider="ollama",
        )

        # Prime snapshot on first call.
        snap = gateway._get_lightweight_catalog_snapshot(idx)
        assert snap is not None
        assert "raw_schema" not in snap["rows"][0]

        # Count SQLite queries + _rank_servers_for_query calls during a warm compass() call.
        sql_log: list[str] = []
        real_db = idx.db

        def _trace_cb(stmt: str):
            sql_log.append(stmt)

        real_db.set_trace_callback(_trace_cb)
        rank_calls = 0
        orig_rank = gateway._rank_servers_for_query

        def _spy_rank(*args, **kwargs):
            nonlocal rank_calls
            rank_calls += 1
            return orig_rank(*args, **kwargs)

        try:
            with (
                patch.object(gateway, "get_config", return_value=cfg),
                patch.object(gateway, "get_index", AsyncMock(return_value=idx)),
                patch.object(
                    gateway, "get_analytics_instance", AsyncMock(return_value=None)
                ),
                patch.object(gateway, "maybe_startup_sync", AsyncMock()),
                patch.object(gateway, "_rank_servers_for_query", side_effect=_spy_rank),
            ):
                resp = await gateway.compass("read document artifact", top_k=5)
        finally:
            real_db.set_trace_callback(None)

        assert resp.get("matches")
        assert rank_calls == 1, f"expected 1 server ranking pass, got {rank_calls}"
        assert not any(
            "raw_schema" in q for q in sql_log
        ), f"unexpected raw_schema read: {sql_log}"
        assert not any(
            "lower(name)" in q.lower() for q in sql_log
        ), f"unexpected lower(name) scan: {sql_log}"

        # Verify exact-name lookup works case-insensitively and respects filters.
        hit = gateway._exact_name_boost_lookup(idx, "ALPHA:READ_DOC_0")
        assert hit is not None and hit["tool"] == "alpha:read_doc_0"
        bare_hit = gateway._exact_name_boost_lookup(idx, "synth_audio_2", server="beta")
        assert bare_hit is not None and bare_hit["tool"] == "beta:synth_audio_2"
        assert (
            gateway._exact_name_boost_lookup(idx, "synth_audio_2", server="alpha")
            is None
        )
        assert gateway._exact_name_boost_lookup(idx, "does_not_exist_at_all") is None

        await idx.close()


class TestOllamaUrlRedaction:
    """df7c05d2: ui._check_ollama_banner never leaks HTTP userinfo credentials."""

    def test_banner_redacts_ollama_url_credentials(self):
        ui._config = MagicMock(
            ollama_url="http://user:secretpass@127.0.0.1:11434",
            embedding_provider="ollama",
            embedding_base_url=None,
            embedding_model="nomic-embed-text",
        )
        fake_embedder = MagicMock()
        fake_embedder.health_check = AsyncMock(return_value=False)
        fake_embedder.close = AsyncMock()
        with patch("embedder.Embedder", return_value=fake_embedder):
            banner = ui._check_ollama_banner()

        assert "secretpass" not in banner
        assert "user:" not in banner
        assert "127.0.0.1:11434" in banner
        assert "Ollama unavailable" in banner


class TestUiAccessibilityRemediations:
    """9c15be0d / 4fce59fb / 673ac1b5: ARIA, keyboard nav, contrast, headings, tables."""

    def test_search_results_no_button_in_option_and_star_role_img(self):
        fake_result = SimpleNamespace(
            tool=SimpleNamespace(
                name="alpha:read_file",
                description="Read a file from disk safely.",
                server="alpha",
                category="file",
                parameters={"path": "string"},
                examples=[],
            ),
            score=0.88,
        )
        fake_idx = MagicMock()
        fake_idx.get_stats.return_value = {"total_tools": 1}
        fake_idx.search = AsyncMock(return_value=[fake_result])

        prev_vis = ui._ui_execute_visible
        ui._ui_execute_visible = True
        try:
            with patch.object(ui, "get_index", return_value=fake_idx):
                html_out, _ = ui.search_tools("read file", top_k=5)
        finally:
            ui._ui_execute_visible = prev_vis

        assert 'id="search-results-list" role="listbox"' in html_out
        assert 'aria-owns="search-result-0"' in html_out
        assert 'role="option"' in html_out
        assert 'aria-selected="false"' in html_out
        assert 'class="tc-run-tool"' in html_out
        assert 'role="img"' in html_out
        assert "out of 5 stars" in html_out
        # No <button> nested inside role="option" or role="listbox".
        opt_start = html_out.index('role="option"')
        actions_start = html_out.index('<div class="tc-result-actions"', opt_start)
        assert "<button" not in html_out[opt_start:actions_start]
        # No role-less span with aria-label on confidence text.
        assert not re.search(r'<span\s+style="color:[^"]+"\s+aria-label=', html_out)
        # Dynamic region / status live markup.
        assert 'role="status"' in html_out
        assert 'aria-live="polite"' in html_out

    def test_create_ui_css_target_size_contrast_tabs_and_headings(self):
        ui._config = MagicMock(
            ollama_url="http://localhost:11434",
            embedding_provider="ollama",
            embedding_base_url=None,
            embedding_model="nomic-embed-text",
            progressive_disclosure=True,
            auto_sync=False,
            analytics_enabled=False,
            chain_indexing_enabled=False,
            hot_cache_size=10,
            backends={},
        )
        fake_idx = MagicMock()
        fake_idx.get_stats.return_value = {
            "total_tools": 0,
            "by_server": {},
            "by_category": {},
        }
        fake_idx.db = None

        with (
            patch.object(ui, "get_index", return_value=fake_idx),
            patch.object(ui, "_check_ollama_banner", return_value=""),
        ):
            demo = ui.create_ui()

        # Gradio 5 exposes .css; Gradio 6 moves constructor css= to _deprecated_css.
        css = demo.css or getattr(demo, "_deprecated_css", "") or ""
        assert "min-height: 28px" in css
        # Hover contrast >= 4.5:1
        hover_match = re.search(r"\.tc-run-tool:hover\s*\{([^}]+)\}", css)
        assert hover_match is not None
        hover_block = hover_match.group(1)
        bg = re.search(r"background:\s*(#[0-9a-fA-F]{6})", hover_block).group(1)
        fg = re.search(r"color:\s*(#[0-9a-fA-F]{6})", hover_block).group(1)
        assert _contrast_ratio(fg, bg) >= 4.5

        blob = "\n".join(
            str(getattr(b, "value", ""))
            for b in demo.blocks.values()
            if isinstance(getattr(b, "value", None), str)
        )
        # Keyboard nav & tabpanel ARIA linkage in JS.
        assert "aria-controls" in blob
        assert "role', 'tabpanel" in blob or "role', 'tabpanel" in blob
        assert "aria-labelledby" in blob
        for key in ("ArrowDown", "ArrowUp", "Enter", "Escape"):
            assert key in blob
        # Meaningful alt text wiring for logo <img>.
        assert "Tool Compass logo" in blob
        # No skipped heading (### directly under #) on tab sections.
        assert "### 🔗 Workflow Search" not in blob
        assert "### 🔎 Tool Details" not in blob
        assert "## 🔗 Workflow Search" in blob
        assert "## 🔎 Tool Details" in blob

    def test_analytics_contrast_tables_headings_and_live_region(self):
        fake_analytics = MagicMock()
        fake_analytics.get_analytics_summary = AsyncMock(
            return_value={
                "searches": {
                    "total": 5,
                    "avg_latency_ms": 42,
                    "top_queries": [{"query": "read file", "count": 3}],
                },
                "tool_calls": {
                    "total": 4,
                    "success_rate": 75,
                    "top_tools": [
                        {
                            "tool": "alpha:read_file",
                            "calls": 4,
                            "success_rate": 75,
                            "avg_latency_ms": 18,
                        }
                    ],
                },
                "failures": [{"tool": "alpha:bad", "error": "timeout", "count": 2}],
                "hot_cache": {"size": 1, "tools": ["alpha:read_file"]},
            }
        )
        with patch.object(ui, "get_analytics_instance", return_value=fake_analytics):
            html_out = ui.get_analytics_dashboard("24h")

        assert 'role="status"' in html_out
        assert 'aria-live="polite"' in html_out
        assert "<caption" in html_out
        assert '<th scope="col"' in html_out
        assert "<h3" not in html_out
        assert "<h2" in html_out
        # Recent Failures & Hot Cache foreground contrast against #22223e >= 4.5:1.
        assert _contrast_ratio("#ff8a80", "#22223e") >= 4.5
        assert _contrast_ratio("#d8a0e6", "#22223e") >= 4.5
        assert _contrast_ratio("#d4d4e0", "#22223e") >= 4.5
        assert "#ff8a80" in html_out
        assert "#d8a0e6" in html_out

    def test_tool_details_table_and_headings(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE tools (name TEXT, description TEXT, category TEXT, server TEXT, parameters TEXT, examples TEXT)"
        )
        conn.execute(
            "INSERT INTO tools VALUES (?, ?, ?, ?, ?, ?)",
            (
                "alpha:read",
                "Read data",
                "file",
                "alpha",
                '{"path": "string"}',
                "[\"read(path='a')\"]",
            ),
        )
        fake_idx = MagicMock(db=conn)
        with patch.object(ui, "get_index", return_value=fake_idx):
            out = ui.get_tool_details("alpha:read")
        conn.close()

        assert "<h2" in out
        assert "<h3" in out
        assert "<h4" not in out
        assert "<caption" in out
        assert '<th scope="col"' in out

    def test_system_status_bare_emojis_have_text_labels(self):
        ui._config = MagicMock(
            ollama_url="http://localhost:11434",
            embedding_model="nomic-embed-text",
            progressive_disclosure=True,
            auto_sync=False,
            analytics_enabled=True,
            chain_indexing_enabled=False,
            hot_cache_size=10,
            backends={"alpha": object()},
        )
        fake_idx = MagicMock()
        fake_idx.index_path = Path("compass.hnsw")
        fake_idx.get_stats.return_value = {
            "total_tools": 1,
            "core_tools": 0,
            "by_server": {"alpha": 1},
            "by_category": {"file": 1},
        }
        fake_analytics = MagicMock(_hot_cache={})
        fake_embedder = MagicMock()
        fake_embedder.health_check = AsyncMock(return_value=True)
        fake_embedder.close = AsyncMock()
        with (
            patch.object(ui, "get_index", return_value=fake_idx),
            patch.object(ui, "get_analytics_instance", return_value=fake_analytics),
            patch("embedder.Embedder", return_value=fake_embedder),
        ):
            out = ui.get_system_status()

        assert 'role="status"' in out
        assert 'aria-live="polite"' in out
        assert (
            'Progressive disclosure: <span aria-hidden="true">✅</span> Enabled' in out
        )
        assert 'Auto sync: <span aria-hidden="true">❌</span> Disabled' in out
        assert "<h2" in out
        assert "<h3" in out
        assert "<h4" not in out
