"""Regression tests and benchmarks for Round-2 Stitch Loop insights.

Covers all 5 WS04 insights on mcp-tool-shop-org/tool-compass:
1. [d41cbad3] (P2) Combobox aria-controls targets valid role="listbox" with
   role="option" owned elements and no nested <button> controls.
2. [673ac1b5] (P2) Live regions (role="status" aria-live="polite") on every
   tool_details, workflow search, tool filter, and workflows status state.
3. [dfe0162f] (P2) NumpyVectorStore lazily caches normalized float32 matrix
   and invalidates on add/delete/load; verified at 2,000 x 768 scale.
4. [854a98b5] (P2) In-process embedders and cold SentenceTransformer loads
   run via asyncio.to_thread without stalling the event loop, with
   single-init locking on cold loads.
5. [84428c54] (P2) Analytics record_tool_call coalesces writes into a single
   SQLite commit, schedules periodic hot-cache refreshes asynchronously, and
   runs SQLite I/O + incremental_vacuum/VACUUM off the event loop without
   holding self._lock during reclaim.
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import threading
import time
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

from analytics import CompassAnalytics
from embedder import Embedder, EmbeddingProvider, LocalEmbeddingProvider
from indexer import NumpyVectorStore
import ui


class _AriaDomParser(HTMLParser):
    """Minimal HTML tree parser for strict ARIA role/ownership assertions."""

    VOID_TAGS = frozenset(
        {
            "area",
            "base",
            "br",
            "col",
            "embed",
            "hr",
            "img",
            "input",
            "link",
            "meta",
            "param",
            "source",
            "track",
            "wbr",
        }
    )

    def __init__(self):
        super().__init__()
        self.stack: list[dict] = []
        self.nodes: list[dict] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]):
        attr_map = {k: (v if v is not None else "") for k, v in attrs}
        node = {
            "tag": tag,
            "attrs": attr_map,
            "parent": self.stack[-1] if self.stack else None,
            "children": [],
        }
        if self.stack:
            self.stack[-1]["children"].append(node)
        self.nodes.append(node)
        if tag not in self.VOID_TAGS:
            self.stack.append(node)

    def handle_endtag(self, tag: str):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i]["tag"] == tag:
                del self.stack[i:]
                break

    def by_id(self, elem_id: str) -> dict | None:
        return next((n for n in self.nodes if n["attrs"].get("id") == elem_id), None)

    def descendants(self, node: dict) -> list[dict]:
        out = []
        for ch in node["children"]:
            out.append(ch)
            out.extend(self.descendants(ch))
        return out


def _parse_html(markup: str) -> _AriaDomParser:
    p = _AriaDomParser()
    p.feed(markup)
    return p


def _assert_live_status_region(markup: str, *, require_atomic: bool = False) -> None:
    p = _parse_html(markup)
    live = [
        n
        for n in p.nodes
        if n["attrs"].get("role") == "status"
        and n["attrs"].get("aria-live") == "polite"
    ]
    assert live, f"missing role='status' aria-live='polite' in: {markup[:300]!r}"
    if require_atomic:
        assert any(
            n["attrs"].get("aria-atomic") == "true" for n in live
        ), f"missing aria-atomic='true' on live status region in: {markup[:300]!r}"


def _reference_knn(
    vectors: dict[int, np.ndarray],
    deleted: set[int],
    query: np.ndarray,
    k: int,
    space: str,
) -> tuple[np.ndarray, np.ndarray]:
    live_ids = [i for i in vectors if i not in deleted]
    q = np.asarray(query, dtype=np.float32)
    if q.ndim == 1:
        q = q.reshape(1, -1)
    if not live_ids:
        return np.zeros((q.shape[0], 0), dtype=np.int64), np.zeros(
            (q.shape[0], 0), dtype=np.float32
        )
    mat = np.stack([vectors[i] for i in live_ids]).astype(np.float32)
    id_arr = np.asarray(live_ids, dtype=np.int64)
    labels, dists_out = [], []
    for row in q:
        r = row.reshape(-1)
        if space == "l2":
            dists = np.linalg.norm(mat - r, axis=1)
        else:
            qn = np.linalg.norm(r)
            nn = np.linalg.norm(mat, axis=1)
            denom = np.clip(nn * (qn if qn > 0 else 1.0), 1e-12, None)
            sims = (mat @ r) / denom
            dists = 1.0 - sims if space == "cosine" else -sims
        kk = max(1, min(int(k), len(live_ids)))
        idx = np.argpartition(dists, kk - 1)[:kk]
        order = np.argsort(dists[idx])
        labels.append(id_arr[idx[order]])
        dists_out.append(dists[idx[order]].astype(np.float32))
    return np.vstack(labels), np.vstack(dists_out)


async def _run_with_heartbeat(coro, tick_interval: float = 0.01):
    """Run coroutine while counting asyncio event-loop ticks."""
    ticks = 0
    done = False

    async def _ticker():
        nonlocal ticks
        while not done:
            await asyncio.sleep(tick_interval)
            ticks += 1

    ticker = asyncio.create_task(_ticker())
    try:
        result = await coro
    finally:
        done = True
        await ticker
    return result, ticks


class TestComboboxListboxSemantics:
    """[d41cbad3] Combobox aria-controls strictly targets valid role='listbox'."""

    def test_search_results_listbox_owns_options_with_no_nested_buttons(self):
        fake_results = [
            SimpleNamespace(
                tool=SimpleNamespace(
                    name=f"alpha:tool_{i}",
                    description=f"Tool description {i}",
                    server="alpha",
                    category="file",
                    parameters={"path": "string"},
                    examples=[],
                ),
                score=0.9 - i * 0.1,
            )
            for i in range(3)
        ]
        fake_idx = MagicMock()
        fake_idx.get_stats.return_value = {"total_tools": 3}
        fake_idx.search = AsyncMock(return_value=fake_results)

        prev_vis = ui._ui_execute_visible
        ui._ui_execute_visible = True
        try:
            with patch.object(ui, "get_index", return_value=fake_idx):
                html_out, _ = ui.search_tools("tool", top_k=3)
        finally:
            ui._ui_execute_visible = prev_vis

        dom = _parse_html(html_out)
        listbox = dom.by_id("search-results-list")
        assert listbox is not None
        assert listbox["attrs"].get("role") == "listbox"
        assert listbox["attrs"].get("aria-label") == "Tool search results"

        owned_ids = listbox["attrs"].get("aria-owns", "").split()
        options = [n for n in dom.nodes if n["attrs"].get("role") == "option"]
        assert owned_ids == [n["attrs"].get("id") for n in options]
        assert len(options) == 3

        for opt in options:
            assert opt["attrs"].get("aria-selected") == "false"
            # [ed0276d6] Omit overriding aria-label so accessible name derives from visible card text (SC 2.5.3)
            assert "aria-label" not in opt["attrs"]
            desc = dom.descendants(opt)
            assert not any(d["tag"] == "button" for d in desc)
            assert not any(
                d["attrs"].get("role") in ("button", "link", "option") for d in desc
            )

        listbox_desc = dom.descendants(listbox)
        assert not any(d["tag"] == "button" for d in listbox_desc)

        run_buttons = [
            n
            for n in dom.nodes
            if n["tag"] == "button" and "tc-run-tool" in n["attrs"].get("class", "")
        ]
        assert len(run_buttons) == 3

    def test_create_ui_wires_combobox_activedescendant_and_listbox_helpers(self):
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

        blob = "\n".join(
            str(getattr(b, "value", ""))
            for b in demo.blocks.values()
            if isinstance(getattr(b, "value", None), str)
        )
        assert "aria-controls" in blob
        assert "aria-activedescendant" in blob
        assert "aria-selected" in blob
        assert "_getSearchResultOptions" in blob
        assert "_setActiveResultOption" in blob


class TestStatusViewLiveRegions:
    """[673ac1b5] Live regions on every status, empty-match, disabled, and tool_details state."""

    def test_search_chains_all_status_states_have_live_regions(self):
        # Empty query
        _assert_live_status_region(ui.search_chains(""))

        # Disabled chain indexing
        with patch.object(ui, "get_chain_indexer_instance", return_value=None):
            _assert_live_status_region(
                ui.search_chains("workflow"), require_atomic=True
            )

        # No matches
        fake_ci = MagicMock()
        fake_ci.search_chains = AsyncMock(return_value=[])
        with patch.object(ui, "get_chain_indexer_instance", return_value=fake_ci):
            _assert_live_status_region(
                ui.search_chains("nonexistent"), require_atomic=True
            )

        # Populated matches
        fake_hit = SimpleNamespace(
            score=0.85,
            chain=SimpleNamespace(
                name="read_to_write",
                tools=["a:read", "a:write"],
                description="Read then write",
                use_count=2,
                is_auto_detected=True,
            ),
        )
        fake_ci.search_chains = AsyncMock(return_value=[fake_hit])
        with patch.object(ui, "get_chain_indexer_instance", return_value=fake_ci):
            _assert_live_status_region(ui.search_chains("write"))

    def test_filter_tools_empty_match_and_empty_index_have_live_regions(self):
        sample_tools = [
            {
                "name": "alpha:read",
                "description": "Read file",
                "category": "file",
                "server": "alpha",
                "parameters": {},
                "examples": [],
            }
        ]
        with patch.object(ui, "get_all_tools", return_value=[]):
            _assert_live_status_region(ui.filter_tools("All", "All", ""))
        with patch.object(ui, "get_all_tools", return_value=sample_tools):
            _assert_live_status_region(
                ui.filter_tools("beta", "All", ""), require_atomic=True
            )
            _assert_live_status_region(
                ui.filter_tools("All", "All", "zzznomatch"), require_atomic=True
            )

    def test_get_tool_details_all_non_error_states_have_live_regions(self):
        # Empty input
        _assert_live_status_region(ui.get_tool_details(""), require_atomic=True)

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
                '["read()"]',
            ),
        )
        fake_idx = MagicMock(db=conn)
        try:
            with patch.object(ui, "get_index", return_value=fake_idx):
                _assert_live_status_region(
                    ui.get_tool_details("missing_tool"), require_atomic=True
                )
                _assert_live_status_region(
                    ui.get_tool_details("alpha:read"), require_atomic=True
                )
        finally:
            conn.close()

    def test_get_chains_view_disabled_and_empty_have_live_regions(self):
        with patch.object(ui, "get_chain_indexer_instance", return_value=None):
            _assert_live_status_region(ui.get_chains_view(), require_atomic=True)
        fake_ci = MagicMock()
        fake_ci.load_chains_from_db = AsyncMock(return_value=[])
        with patch.object(ui, "get_chain_indexer_instance", return_value=fake_ci):
            _assert_live_status_region(ui.get_chains_view())

    def test_create_ui_initial_tool_details_placeholder_has_live_region(self):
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

        placeholder_blocks = [
            str(getattr(b, "value", ""))
            for b in demo.blocks.values()
            if isinstance(getattr(b, "value", None), str)
            and "Enter a tool name to view details." in str(getattr(b, "value", ""))
        ]
        assert placeholder_blocks
        _assert_live_status_region(placeholder_blocks[0], require_atomic=True)


class TestNumpyVectorStoreCache:
    """[dfe0162f] Cached normalized matrix avoids per-query rebuild & matches mutations."""

    @pytest.mark.parametrize("space", ["cosine", "ip", "l2"])
    def test_cache_reuse_invalidation_and_exact_parity(
        self, tmp_path: Path, space: str
    ):
        rng = np.random.default_rng(42)
        dim = 64
        store = NumpyVectorStore(dim=dim, space=space)
        vecs = rng.standard_normal((120, dim)).astype(np.float32) * 3.5
        ids = list(range(120))
        store.add_items(vecs, ids)
        assert store._dirty is True

        query = rng.standard_normal((3, dim)).astype(np.float32)
        got_labels, got_dists = store.knn_query(query, k=10)
        ref_labels, ref_dists = _reference_knn(
            store._vectors, store._deleted, query, 10, space
        )
        np.testing.assert_array_equal(got_labels, ref_labels)
        np.testing.assert_allclose(got_dists, ref_dists, atol=1e-5, rtol=1e-5)

        cached_mat = store._cached_matrix
        assert cached_mat is not None and not store._dirty

        # Subsequent query must reuse the cached matrix without rebuilding.
        with patch(
            "indexer.np.stack",
            side_effect=AssertionError("np.stack called on warm cache"),
        ):
            got_labels_2, got_dists_2 = store.knn_query(query, k=10)
        assert store._cached_matrix is cached_mat
        np.testing.assert_array_equal(got_labels_2, ref_labels)
        np.testing.assert_allclose(got_dists_2, ref_dists, atol=1e-5, rtol=1e-5)

        # Mutate via mark_deleted -> invalidates cache -> parity preserved.
        store.mark_deleted(ids[0])
        store.mark_deleted(ids[5])
        assert store._dirty is True
        del_labels, del_dists = store.knn_query(query, k=10)
        ref_labels, ref_dists = _reference_knn(
            store._vectors, store._deleted, query, 10, space
        )
        np.testing.assert_array_equal(del_labels, ref_labels)
        np.testing.assert_allclose(del_dists, ref_dists, atol=1e-5, rtol=1e-5)

        # Mutate via add_items(replace_deleted=True) -> invalidates cache.
        replacement = rng.standard_normal((1, dim)).astype(np.float32)
        store.add_items(replacement, [ids[0]], replace_deleted=True)
        assert store._dirty is True
        rep_labels, rep_dists = store.knn_query(query, k=10)
        ref_labels, ref_dists = _reference_knn(
            store._vectors, store._deleted, query, 10, space
        )
        np.testing.assert_array_equal(rep_labels, ref_labels)
        np.testing.assert_allclose(rep_dists, ref_dists, atol=1e-5, rtol=1e-5)

        # Save + load_index invalidates cache on target store.
        index_file = tmp_path / f"store_{space}.npz"
        store.save_index(str(index_file))
        # Prime target cache with a dummy vector first.
        target = NumpyVectorStore(dim=dim, space=space)
        target.add_items(np.ones((1, dim), dtype=np.float32), [999])
        target.knn_query(query[:1], k=1)
        assert not target._dirty
        target.load_index(str(index_file))
        assert target._dirty is True
        loaded_labels, loaded_dists = target.knn_query(query, k=10)
        np.testing.assert_array_equal(loaded_labels, ref_labels)
        np.testing.assert_allclose(loaded_dists, ref_dists, atol=1e-5, rtol=1e-5)

    def test_empty_store_and_zero_vector_parity(self):
        store = NumpyVectorStore(dim=8, space="cosine")
        labels, dists = store.knn_query(np.ones((1, 8), dtype=np.float32), k=5)
        assert labels.shape == (1, 0)
        assert dists.shape == (1, 0)

        store.add_items(np.zeros((1, 8), dtype=np.float32), [1])
        labels, dists = store.knn_query(np.zeros((1, 8), dtype=np.float32), k=1)
        assert labels.tolist() == [[1]]
        np.testing.assert_allclose(dists, [[1.0]], atol=1e-6)

    def test_2000x768_benchmark_cached_vs_naive_stack(self):
        rng = np.random.default_rng(7)
        n_vecs, dim = 2000, 768
        vecs = rng.standard_normal((n_vecs, dim)).astype(np.float32)
        store = NumpyVectorStore(dim=dim, space="cosine")
        store.add_items(vecs, list(range(n_vecs)))
        query = rng.standard_normal((1, dim)).astype(np.float32)

        # Warm the cache once.
        warm_labels, warm_dists = store.knn_query(query, k=10)
        cached_mat = store._cached_matrix

        # Time 30 cached queries.
        t0 = time.perf_counter()
        for _ in range(30):
            labels, dists = store.knn_query(query, k=10)
        cached_s = time.perf_counter() - t0
        assert store._cached_matrix is cached_mat
        np.testing.assert_array_equal(labels, warm_labels)
        np.testing.assert_allclose(dists, warm_dists, atol=1e-6)

        # Compare against 30 naive stack + normalize queries.
        t1 = time.perf_counter()
        for _ in range(30):
            live_ids = [i for i in store._vectors if i not in store._deleted]
            mat = np.stack([store._vectors[i] for i in live_ids]).astype(np.float32)
            q = query[0]
            qn = np.linalg.norm(q)
            nn = np.linalg.norm(mat, axis=1)
            _ = 1.0 - (mat @ q) / np.clip(nn * qn, 1e-12, None)
        naive_s = time.perf_counter() - t1

        assert (
            cached_s < naive_s
        ), f"cached ({cached_s:.4f}s) should beat naive ({naive_s:.4f}s)"


class _DelayedInProcessProvider(EmbeddingProvider):
    name = "delayed-test"
    is_in_process = True

    def __init__(self, delay_s: float = 0.08, dim: int = 8):
        super().__init__(base_url="", model="delayed", embedding_dim=dim)
        self.delay_s = delay_s

    @property
    def endpoint_path(self) -> str:
        return ""

    def embed_one(self, text: str) -> list:
        time.sleep(self.delay_s)
        return [1.0] * self.embedding_dim

    def embed_batch(self, texts: list[str]) -> list[list]:
        time.sleep(self.delay_s)
        return [[1.0] * self.embedding_dim for _ in texts]


class TestInProcessEmbedderOffload:
    """[854a98b5] In-process embed & cold ST load do not block the event loop."""

    @pytest.mark.asyncio
    async def test_delayed_in_process_embed_and_batch_keep_event_loop_responsive(self):
        emb = Embedder(provider="hash", embedding_dim=8)
        emb._provider = _DelayedInProcessProvider(delay_s=0.1, dim=8)

        vec, ticks1 = await _run_with_heartbeat(emb.embed("hello"), tick_interval=0.01)
        assert vec.shape == (8,)
        assert ticks1 >= 3, f"event loop stalled during embed(): ticks={ticks1}"

        qvec, ticks2 = await _run_with_heartbeat(
            emb.embed_query("query"), tick_interval=0.01
        )
        assert qvec.shape == (8,)
        assert ticks2 >= 3, f"event loop stalled during embed_query(): ticks={ticks2}"

        batch, ticks3 = await _run_with_heartbeat(
            emb.embed_batch(["a", "b"]), tick_interval=0.01
        )
        assert batch.shape == (2, 8)
        assert ticks3 >= 3, f"event loop stalled during embed_batch(): ticks={ticks3}"
        await emb.close()

    @pytest.mark.asyncio
    async def test_cold_local_st_load_is_offloaded_and_single_init(self):
        init_calls = 0
        init_lock = threading.Lock()
        expected_vec = np.linspace(1.0, 8.0, 8, dtype=np.float32)

        class _FakeST:
            def __init__(self, model_name: str):
                nonlocal init_calls
                with init_lock:
                    init_calls += 1
                time.sleep(0.12)
                self.model_name = model_name

            def encode(self, texts, convert_to_numpy=True, show_progress_bar=False):
                if isinstance(texts, list):
                    return np.stack([expected_vec for _ in texts])
                return expected_vec

        fake_mod = SimpleNamespace(SentenceTransformer=_FakeST)
        emb = Embedder(provider="local", model="mock/mini-model", embedding_dim=8)
        assert isinstance(emb._provider, LocalEmbeddingProvider)

        with (
            patch.dict(sys.modules, {"sentence_transformers": fake_mod}),
            patch("embedder._sentence_transformers_available", return_value=True),
        ):
            results, ticks = await _run_with_heartbeat(
                asyncio.gather(*[emb.embed_query(f"q-{i}") for i in range(4)]),
                tick_interval=0.01,
            )
            assert await emb._provider.pull_model(None) is True

        assert (
            init_calls == 1
        ), f"expected single SentenceTransformer init, got {init_calls}"
        assert ticks >= 4, f"event loop stalled during cold ST load: ticks={ticks}"
        normed = expected_vec / np.linalg.norm(expected_vec)
        for vec in results:
            np.testing.assert_allclose(vec, normed, atol=1e-6)
        await emb.close()

    @pytest.mark.asyncio
    async def test_local_st_skips_default_model_handles_load_error_and_health_check(
        self,
    ):
        class _RaisingST:
            def __init__(self, model_name: str):
                raise RuntimeError(f"cannot load {model_name}")

        fake_mod = SimpleNamespace(SentenceTransformer=_RaisingST)
        with (
            patch.dict(sys.modules, {"sentence_transformers": fake_mod}),
            patch("embedder._sentence_transformers_available", return_value=True),
        ):
            # Default Ollama model name skips ST and falls back to hash.
            default_prov = LocalEmbeddingProvider(
                base_url="", model="nomic-embed-text", embedding_dim=8
            )
            assert default_prov._maybe_st_model() is None
            assert await default_prov.health_check(None) is True

            # Load error logs warning and falls back to hash (returning None).
            bad_prov = LocalEmbeddingProvider(
                base_url="", model="org/broken-model", embedding_dim=8
            )
            assert bad_prov._maybe_st_model() is None
            assert bad_prov._st_load_attempted is True
            assert await bad_prov.health_check(None) is False


class TestAnalyticsNonBlockingAndSingleCommit:
    """[84428c54] Single-transaction writes, background refresh, non-blocking prune/vacuum."""

    @pytest.mark.asyncio
    async def test_record_tool_call_uses_single_commit_including_chain_patterns(
        self, tmp_path: Path
    ):
        analytics = CompassAnalytics(db_path=tmp_path / "analytics.db")
        db = analytics._get_db()
        real_commit = db.commit
        commit_count = 0

        class _CommitSpy:
            def commit(self):
                nonlocal commit_count
                commit_count += 1
                return real_commit()

            def __getattr__(self, name):
                return getattr(db, name)

        analytics.db = _CommitSpy()
        try:
            await analytics.record_tool_call("srv:first", success=True, latency_ms=10.0)
            await analytics.record_tool_call(
                "srv:second", success=True, latency_ms=20.0
            )
            await analytics.record_tool_call(
                "srv:third", success=False, latency_ms=30.0, error_message="boom"
            )
        finally:
            analytics.db = db

        assert (
            commit_count == 3
        ), f"expected 1 commit per record_tool_call, got {commit_count}"
        assert db.execute("SELECT COUNT(*) FROM tool_calls").fetchone()[0] == 3
        assert db.execute("SELECT COUNT(*) FROM tool_usage_stats").fetchone()[0] == 3
        assert db.execute("SELECT COUNT(*) FROM chain_patterns").fetchone()[0] > 0
        analytics.close()

    @pytest.mark.asyncio
    async def test_record_tool_call_rolls_back_and_skips_deque_on_sqlite_error(
        self, tmp_path: Path
    ):
        analytics = CompassAnalytics(db_path=tmp_path / "analytics_err.db")
        db = analytics._get_db()
        await analytics.record_tool_call("srv:ok", success=True, latency_ms=5.0)
        assert list(analytics._session_tool_sequence) == ["srv:ok"]

        class _FailingConn:
            def __init__(self, real):
                self._real = real
                self.rolled_back = False

            def execute(self, sql, *args, **kwargs):
                if "INSERT INTO chain_patterns" in sql:
                    raise sqlite3.OperationalError("simulated disk full")
                return self._real.execute(sql, *args, **kwargs)

            def rollback(self):
                self.rolled_back = True
                return self._real.rollback()

            def __getattr__(self, name):
                return getattr(self._real, name)

        spy = _FailingConn(db)
        analytics.db = spy
        try:
            await analytics.record_tool_call("srv:fail", success=True, latency_ms=5.0)
        finally:
            analytics.db = db

        assert spy.rolled_back is True
        assert analytics._degraded is True
        assert list(analytics._session_tool_sequence) == ["srv:ok"]
        assert (
            db.execute(
                "SELECT COUNT(*) FROM tool_calls WHERE tool_name = 'srv:fail'"
            ).fetchone()[0]
            == 0
        )
        analytics.close()

    @pytest.mark.asyncio
    async def test_delayed_record_and_prune_keep_event_loop_responsive(
        self, tmp_path: Path
    ):
        analytics = CompassAnalytics(db_path=tmp_path / "analytics_async.db")
        db = analytics._get_db()
        mode = db.execute("PRAGMA auto_vacuum").fetchone()[0]
        assert int(mode) == 2, f"expected INCREMENTAL auto_vacuum (2), got {mode}"

        orig_record_sync = analytics._record_tool_call_sync

        def _slow_record_sync(*args, **kwargs):
            time.sleep(0.1)
            return orig_record_sync(*args, **kwargs)

        with patch.object(
            analytics, "_record_tool_call_sync", side_effect=_slow_record_sync
        ):
            _, rec_ticks = await _run_with_heartbeat(
                analytics.record_tool_call("srv:slow", success=True, latency_ms=12.0),
                tick_interval=0.01,
            )
        assert (
            rec_ticks >= 3
        ), f"event loop stalled during record_tool_call: ticks={rec_ticks}"

        # Insert an old row so prune triggers reclaim.
        db.execute(
            "INSERT INTO tool_calls (tool_name, server, success, latency_ms, created_at) "
            "VALUES ('srv:old', 'srv', 1, 5.0, datetime('now', '-60 days'))"
        )
        db.commit()

        lock_was_free_during_reclaim = False
        orig_reclaim = analytics._reclaim_space_sync

        def _slow_reclaim():
            nonlocal lock_was_free_during_reclaim
            acquired = analytics._lock.acquire(blocking=False)
            if acquired:
                lock_was_free_during_reclaim = True
                analytics._lock.release()
            time.sleep(0.1)
            return orig_reclaim()

        with patch.object(analytics, "_reclaim_space_sync", side_effect=_slow_reclaim):
            deleted, prune_ticks = await _run_with_heartbeat(
                analytics.prune_old_records(30),
                tick_interval=0.01,
            )
        assert deleted == 1
        assert lock_was_free_during_reclaim is True
        assert (
            prune_ticks >= 3
        ), f"event loop stalled during prune_old_records: ticks={prune_ticks}"
        analytics.close()

    @pytest.mark.asyncio
    async def test_100th_call_schedules_background_hot_cache_refresh(
        self, tmp_path: Path
    ):
        analytics = CompassAnalytics(db_path=tmp_path / "analytics_bg.db")
        refresh_started = asyncio.Event()
        release_refresh = asyncio.Event()
        refresh_calls = 0

        async def _slow_refresh():
            nonlocal refresh_calls
            refresh_calls += 1
            refresh_started.set()
            await release_refresh.wait()
            return ["srv:hot"]

        analytics._call_count_since_refresh = 99
        with patch.object(analytics, "refresh_hot_cache", side_effect=_slow_refresh):
            # Must return immediately without awaiting _slow_refresh inline.
            await asyncio.wait_for(
                analytics.record_tool_call("srv:hot", success=True, latency_ms=1.0),
                timeout=1.0,
            )
            await asyncio.wait_for(refresh_started.wait(), timeout=1.0)
            assert analytics._refresh_in_flight is True
            release_refresh.set()
            await asyncio.gather(*list(analytics._bg_tasks))

        assert refresh_calls == 1
        assert analytics._refresh_in_flight is False
        assert analytics._call_count_since_refresh == 0
        analytics.close()

    def test_reclaim_space_sync_vacuums_legacy_db_without_incremental_mode(
        self, tmp_path: Path
    ):
        legacy_path = tmp_path / "legacy.db"
        raw = sqlite3.connect(str(legacy_path))
        raw.execute("CREATE TABLE tool_calls (id INTEGER PRIMARY KEY, payload TEXT)")
        raw.execute("INSERT INTO tool_calls (payload) VALUES (?)", ("x" * 4096,))
        raw.commit()
        raw.execute("DELETE FROM tool_calls")
        raw.commit()
        mode = raw.execute("PRAGMA auto_vacuum").fetchone()[0]
        raw.close()
        assert int(mode) == 0

        analytics = CompassAnalytics(db_path=legacy_path)
        analytics._reclaim_space_sync()
        analytics.close()

    @pytest.mark.asyncio
    async def test_refresh_hot_cache_hydrates_valid_rows_and_skips_corrupt_blob(
        self, tmp_path: Path
    ):
        analytics = CompassAnalytics(db_path=tmp_path / "analytics_hot.db")
        db = analytics._get_db()
        good_blob = np.ones(4, dtype=np.float32).tobytes()
        bad_blob = b"\x01\x02\x03"  # not multiple of 4
        db.execute(
            "INSERT INTO tool_usage_stats (tool_name, call_count, success_count, failure_count, avg_latency_ms) "
            "VALUES ('srv:good', 10, 10, 0, 5.0), ('srv:bad', 9, 9, 0, 5.0)"
        )
        db.execute(
            "INSERT INTO hot_tools (tool_name, rank, call_count, embedding, schema_json, description) "
            "VALUES ('srv:good', 1, 10, ?, '{\"type\":\"object\"}', 'Good tool'), "
            "('srv:bad', 2, 9, ?, '{}', 'Corrupt tool')",
            (good_blob, bad_blob),
        )
        db.commit()

        keys = await analytics.refresh_hot_cache()
        assert keys == ["srv:good"]
        entry = analytics.get_hot_tool("srv:good")
        assert entry is not None and entry.embedding is not None
        assert entry.schema == {"type": "object"}
        assert analytics._degraded is True
        # Second refresh when degraded returns [] immediately.
        assert await analytics.refresh_hot_cache() == []
        analytics.close()

    @pytest.mark.asyncio
    async def test_reclaim_and_schedule_guards(self, tmp_path: Path):
        analytics = CompassAnalytics(db_path=tmp_path / "analytics_guards.db")
        # _schedule_background_refresh outside a running loop is a safe no-op.
        ran_in_thread = []

        def _call_no_loop():
            analytics._schedule_background_refresh()
            ran_in_thread.append(analytics._refresh_in_flight)

        t = threading.Thread(target=_call_no_loop)
        t.start()
        t.join(timeout=2.0)
        assert ran_in_thread == [False]

        # _save_chain_pattern with <2 entries is a no-op.
        await analytics._save_chain_pattern()

        # _reclaim_space_sync guards: :memory:, closed, degraded, and sqlite error.
        mem = CompassAnalytics(db_path=Path(":memory:"))
        mem._reclaim_space_sync()
        mem._degraded = True
        mem._reclaim_space_sync()
        mem.close()

        closed = CompassAnalytics(db_path=tmp_path / "closed.db")
        closed.close()
        closed._reclaim_space_sync()

        with patch(
            "analytics.sqlite3.connect", side_effect=sqlite3.OperationalError("locked")
        ):
            analytics._reclaim_space_sync()

        # Degraded record_search is a no-op.
        analytics._degraded = True
        await analytics.record_search("query", [], 1.0)
        analytics._record_search_sync("query", "h", None, 0, 1.0, None, None)
        analytics.close()


class TestWaveGG18A11yAndCI:
    """[fd89c4d7, b90f6aa3, f5ea2b1e, 6c55b45f, 583d7015] UI a11y & CI hygiene."""

    def test_tool_details_examples_are_keyboard_focusable_regions(self):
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
                '["read(a)", "read(b)"]',
            ),
        )
        fake_idx = MagicMock(db=conn)
        try:
            with patch.object(ui, "get_index", return_value=fake_idx):
                markup = ui.get_tool_details("alpha:read")
        finally:
            conn.close()
        assert (
            "tabindex='0' role='region' aria-label='Example 1 for alpha:read'" in markup
        )
        assert (
            "tabindex='0' role='region' aria-label='Example 2 for alpha:read'" in markup
        )

    def test_system_status_grid_reflows_at_320px(self):
        fake_idx = MagicMock()
        fake_idx.get_stats.return_value = {
            "total_tools": 1,
            "core_tools": 1,
            "by_server": {"alpha": 1},
            "by_category": {"file": 1},
        }
        with (
            patch.object(ui, "get_index", return_value=fake_idx),
            patch.object(ui, "get_analytics_instance", return_value=None),
        ):
            markup = ui.get_system_status()
        assert "minmax(min(100%, 300px), 1fr)" in markup
        assert "minmax(300px, 1fr)" not in markup

    def test_search_results_heading_omits_disallowed_status_role(self):
        ui_src = (Path(__file__).resolve().parent.parent / "ui.py").read_text(
            encoding="utf-8"
        )
        assert '<h2 id="search-results-count" role="status"' not in ui_src
        assert '<div role="status" aria-live="polite" aria-atomic="true">' in ui_src

    def test_ci_checkout_steps_disable_persist_credentials_and_single_linux_pytest(
        self,
    ):
        ci_text = (
            Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"
        ).read_text(encoding="utf-8")
        checkouts = [
            idx
            for idx, line in enumerate(ci_text.splitlines())
            if "uses: actions/checkout@" in line
        ]
        assert len(checkouts) >= 8
        lines = ci_text.splitlines()
        for idx in checkouts:
            window = "\n".join(lines[idx : idx + 4])
            assert (
                "persist-credentials: false" in window
            ), f"checkout at line {idx + 1} missing persist-credentials: false"
        assert "if: matrix.os != 'ubuntu-latest'" in ci_text
        assert "npm audit --audit-level=high" in ci_text


class TestWaveAHA11y:
    """[3b4d7fde] Combobox Escape collapses results and stays synced."""

    def test_combobox_escape_collapses_popup_and_stays_synced(self):
        ui_src = (Path(__file__).resolve().parent.parent / "ui.py").read_text(
            encoding="utf-8"
        )
        sync_start = ui_src.index("function syncComboboxState()")
        sync_end = ui_src.index("function collapseSearchResults(")
        sync_body = ui_src[sync_start:sync_end]
        assert "dataset.tcDismissed === '1'" in sync_body
        assert "list.hidden = dismissed;" in sync_body
        assert "if (cards) cards.hidden = dismissed;" in sync_body
        assert "dismissed ? 'false' : 'true'" in sync_body

        collapse_end = ui_src.index("function expandSearchResults(")
        collapse_body = ui_src[sync_end:collapse_end]
        assert "list.dataset.tcDismissed = '1';" in collapse_body
        assert "list.hidden = true;" in collapse_body
        assert "if (cards) cards.hidden = true;" in collapse_body
        assert "input.removeAttribute('aria-activedescendant');" in collapse_body
        assert "input.setAttribute('aria-expanded', 'false');" in collapse_body

        wire_start = ui_src.index("function wireResultKeyboardNav()")
        enhance_start = ui_src.index("function enhanceCombobox()")
        fill_start = ui_src.index("function fillExecField(")
        wire_body = ui_src[wire_start:enhance_start]
        enhance_body = ui_src[enhance_start:fill_start]
        assert "collapseSearchResults(input);" in wire_body
        assert "collapseSearchResults(input);" in enhance_body
        assert "expandSearchResults(input);" in enhance_body
        assert "if (input) input.focus();" in wire_body


class TestWaveGG34SearchAndDiscoveryPerf:
    """[d6e97090][d3aa2b53][c951b22c] Single query embed, cached server meta,
    and concurrent resource/prompt backend discovery."""

    @pytest.mark.asyncio
    async def test_compass_embeds_query_once_across_tool_and_chain_search(
        self, tmp_path: Path
    ):
        """d6e97090: compass() reuses the tool-search query vector for chains."""
        import gateway
        from chain_indexer import ChainIndexer
        from indexer import CompassIndex
        from tool_manifest import ToolDefinition

        embed_calls = 0
        shared_embedder = MagicMock()
        shared_embedder.embedding_dim = 8
        shared_embedder.provider_name = "mock"
        shared_embedder.base_url = ""
        shared_embedder.model = "mock-embed"

        vec = np.ones(8, dtype=np.float32)
        vec /= np.linalg.norm(vec)

        async def _embed_query(_q: str) -> np.ndarray:
            nonlocal embed_calls
            embed_calls += 1
            return vec.copy()

        shared_embedder.embed_query = _embed_query
        shared_embedder.embed = AsyncMock(return_value=vec.copy())
        shared_embedder.embed_batch = AsyncMock(
            side_effect=lambda texts: np.stack([vec.copy() for _ in texts])
        )
        shared_embedder.close = AsyncMock()

        idx = CompassIndex(
            index_path=tmp_path / "compass.hnsw",
            db_path=tmp_path / "compass.db",
            embedder=shared_embedder,
            vector_backend="numpy",
        )
        await idx.build_index(
            [
                ToolDefinition(
                    name="srv:read_file",
                    description="Read file contents",
                    category="file",
                    server="srv",
                    parameters={"path": "str"},
                    examples=[],
                    is_core=False,
                )
            ]
        )

        analytics = CompassAnalytics(db_path=tmp_path / "analytics.db")
        analytics._get_db()
        ci = ChainIndexer(
            embedder=shared_embedder,
            analytics=analytics,
            vector_backend="numpy",
            index_path=tmp_path / "chains.hnsw",
            analytics_db_path=tmp_path / "analytics.db",
        )
        await ci.add_chain(
            name="read_chain",
            tools=["srv:read_file"],
            description="Read file workflow",
        )
        await ci.build_chain_index()

        fake_cfg = MagicMock(
            hybrid_search=False,
            chain_indexing_enabled=True,
            progressive_disclosure=True,
            backends={},
        )
        with (
            patch.object(gateway, "get_config", return_value=fake_cfg),
            patch.object(gateway, "maybe_startup_sync", new=AsyncMock()),
            patch.object(gateway, "get_index", new=AsyncMock(return_value=idx)),
            patch.object(
                gateway,
                "get_chain_indexer_instance",
                new=AsyncMock(return_value=ci),
            ),
        ):
            res = await gateway.compass(
                "read file contents", top_k=3, min_confidence=0.1
            )

        assert embed_calls == 1, "compass() must embed intent once, not twice"
        assert len(res["matches"]) == 1
        assert len(res["chains"]) == 1
        await idx.close()
        ci.close()
        analytics.close()

    def test_lexical_fallback_caches_server_metadata_once_per_server(
        self, tmp_path: Path
    ):
        """d3aa2b53: server metadata is tokenized once per server, not per tool."""
        import gateway
        from indexer import CompassIndex

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE tools ("
            "name TEXT, description TEXT, category TEXT, "
            "server TEXT, parameters TEXT, examples TEXT, raw_schema TEXT)"
        )
        for s_idx in range(3):
            for t_idx in range(20):
                conn.execute(
                    "INSERT INTO tools VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        f"srv{s_idx}:action_{t_idx}",
                        f"Perform quantum task {t_idx}",
                        "analysis",
                        f"srv{s_idx}",
                        "{}",
                        "[]",
                        "{}",
                    ),
                )
        conn.commit()
        fake_idx = MagicMock(spec=CompassIndex)
        fake_idx.db = conn
        fake_idx._db_write_lock = threading.RLock()
        fake_idx._cache_generation = 0
        fake_idx._catalog_cache_key = None
        fake_idx._catalog_cache = None

        fake_cfg = SimpleNamespace(
            backends={
                f"srv{i}": SimpleNamespace(
                    description=f"Server {i} quantum audio tools",
                    keywords=["quantum", "audio"],
                    category="analysis",
                )
                for i in range(3)
            }
        )
        meta_calls = 0
        orig_meta = gateway._backend_meta_for_server

        def _counting_meta(cfg, srv_name):
            nonlocal meta_calls
            meta_calls += 1
            return orig_meta(cfg, srv_name)

        try:
            with (
                patch.object(gateway, "_config", fake_cfg),
                patch.object(
                    gateway, "_backend_meta_for_server", side_effect=_counting_meta
                ),
            ):
                hits = gateway._lexical_search_fallback(
                    fake_idx, "quantum task", top_k=5, category=None, server=None
                )
        finally:
            conn.close()

        assert len(hits) == 5
        # 3 servers in pre-check + 3 unique servers in scoring loop = 6 (not 63)
        assert meta_calls <= 6

    @pytest.mark.asyncio
    async def test_list_resources_and_prompts_query_backends_concurrently(self):
        """c951b22c: discovery across backends runs concurrently via gather."""
        from backend_client_simple import SimpleBackendManager

        cfg = SimpleNamespace(backends={f"srv{i}": SimpleNamespace() for i in range(4)})
        mgr = SimpleBackendManager(cfg)

        class _SlowConn:
            def __init__(self, name: str, fail: bool = False):
                self._name = name
                self._fail = fail

            async def list_resources(self):
                await asyncio.sleep(0.08)
                if self._fail:
                    raise RuntimeError("boom")
                return [{"uri": f"file:///{self._name}.txt"}]

            async def list_prompts(self):
                await asyncio.sleep(0.08)
                if self._fail:
                    raise RuntimeError("boom")
                return [{"name": f"prompt_{self._name}"}]

        conns = {f"srv{i}": _SlowConn(f"srv{i}", fail=(i == 2)) for i in range(4)}

        async def _ensure_named(name: str):
            return conns.get(name)

        mgr._ensure_named = _ensure_named

        t0 = time.perf_counter()
        res = await mgr.list_resources()
        t_res = time.perf_counter() - t0
        assert t_res < 0.24
        assert [r["server"] for r in res["resources"]] == ["srv0", "srv1", "srv3"]
        assert "srv2" in res["errors"]

        t1 = time.perf_counter()
        prm = await mgr.list_prompts()
        t_prm = time.perf_counter() - t1
        assert t_prm < 0.24
        assert [p["server"] for p in prm["prompts"]] == ["srv0", "srv1", "srv3"]
        assert "srv2" in prm["errors"]
