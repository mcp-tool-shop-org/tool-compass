"""
Tool Compass - Pytest Fixtures and Configuration

Provides shared fixtures for testing the semantic search gateway.
Based on FastMCP testing best practices:
https://gofastmcp.com/patterns/testing

Note: pythonpath is configured in pyproject.toml to allow direct imports.

Fast-loop invocation — skip slow + integration tests for tight iteration:

    pytest -m "not slow and not integration"

Full local run (default dev profile, 50 Hypothesis examples):

    pytest

CI run (200 examples, strict 2s deadline):

    HYPOTHESIS_PROFILE=ci pytest

Nightly run (1000 examples, no deadline):

    HYPOTHESIS_PROFILE=nightly pytest

`pytest-timeout` is picked up automatically from pyproject.toml when
installed. The dep is wired into [project.optional-dependencies].dev in
pyproject.toml (pinned at >=2.3.0); the soft-import probe below remains
the canonical mechanism in case it's ever made optional again.
"""

import copy
import os
import pytest
from pathlib import Path
from unittest.mock import Mock, AsyncMock, patch
import numpy as np

from hypothesis import settings as hyp_settings, HealthCheck

from config import CompassConfig, StdioBackend
from tool_manifest import ToolDefinition


# =============================================================================
# Hypothesis Profiles (TST-B-005)
# =============================================================================
# Three profiles so dev loops stay snappy while CI gets real coverage and
# nightly can hammer on pathological inputs. Select with the
# HYPOTHESIS_PROFILE env var; default is "dev".

hyp_settings.register_profile(
    "dev",
    max_examples=50,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
hyp_settings.register_profile(
    "ci",
    max_examples=200,
    deadline=2000,
)
hyp_settings.register_profile(
    "nightly",
    max_examples=1000,
    deadline=None,
)
hyp_settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))


# =============================================================================
# pytest-timeout soft import (TST-B-007)
# =============================================================================
# If pytest-timeout is installed, it auto-registers and reads its config
# from pyproject.toml. We don't want the absence of the plugin to be a
# hard import error — this makes the suite usable without it while still
# picking up protections when it's present.
try:  # pragma: no cover - import probe only
    import pytest_timeout  # noqa: F401

    _HAS_PYTEST_TIMEOUT = True
except ImportError:  # pragma: no cover
    _HAS_PYTEST_TIMEOUT = False


# =============================================================================
# Configuration Fixtures
# =============================================================================


@pytest.fixture
def test_config() -> CompassConfig:
    """Minimal test configuration without real backends."""
    return CompassConfig(
        backends={},  # No backends for unit tests
        embedding_model="nomic-embed-text",
        ollama_url="http://localhost:11434",
        index_dir="./test_db",
        auto_sync=False,
        default_top_k=5,
        min_confidence=0.3,
        progressive_disclosure=True,
        analytics_enabled=False,
        chain_indexing_enabled=False,
    )


@pytest.fixture
def test_config_with_backends() -> CompassConfig:
    """Test configuration with mock backend definitions."""
    return CompassConfig(
        backends={
            "test_backend": StdioBackend(
                command="python",
                args=["-c", "print('mock')"],
                env={},
            ),
        },
        auto_sync=False,
        analytics_enabled=True,
        chain_indexing_enabled=True,
    )


# =============================================================================
# Tool Definition Fixtures
# =============================================================================


@pytest.fixture
def sample_tools() -> list[ToolDefinition]:
    """Sample tool definitions for testing."""
    return [
        ToolDefinition(
            name="test:read_file",
            description="Read contents of a file from disk",
            category="file",
            server="test",
            parameters={"filepath": "str"},
            examples=["read file", "get file contents", "open document"],
            is_core=True,
        ),
        ToolDefinition(
            name="test:write_file",
            description="Write content to a file on disk",
            category="file",
            server="test",
            parameters={"filepath": "str", "content": "str"},
            examples=["write file", "save content", "create file"],
            is_core=True,
        ),
        ToolDefinition(
            name="test:git_status",
            description="Show the working tree status",
            category="git",
            server="test",
            parameters={"repo_path": "str?"},
            examples=["git status", "show changes", "list modifications"],
            is_core=False,
        ),
        ToolDefinition(
            name="test:generate_image",
            description="Generate an image from a text prompt using AI",
            category="ai",
            server="test",
            parameters={"prompt": "str", "size": "str?"},
            examples=["create image", "text to image", "generate artwork"],
            is_core=False,
        ),
        ToolDefinition(
            name="test:search_docs",
            description="Search through document collection",
            category="search",
            server="test",
            parameters={"query": "str", "limit": "int?"},
            examples=["search documents", "find text", "lookup content"],
            is_core=False,
        ),
    ]


# =============================================================================
# Mock Embedder
# =============================================================================


@pytest.fixture
def mock_embedder():
    """Mock embedder that returns deterministic vectors."""
    embedder = Mock()

    # Create deterministic embeddings based on text hash
    def mock_embed(text: str) -> np.ndarray:
        # Use hash of text to create reproducible embedding
        hash_val = hash(text) % (2**32)
        np.random.seed(hash_val)
        vec = np.random.randn(768).astype(np.float32)
        return vec / np.linalg.norm(vec)  # Normalize

    # Accept **kwargs so Stage C's trace_id propagation + IDX-FT-003 cache
    # keying on provider metadata both work against this mock.
    async def async_embed(text: str, **kwargs) -> np.ndarray:
        return mock_embed(text)

    async def async_embed_batch(texts: list[str], **kwargs) -> np.ndarray:
        return np.array([mock_embed(t) for t in texts])

    async def async_embed_query(query: str, **kwargs) -> np.ndarray:
        return mock_embed(f"search_query: {query}")

    async def health_check() -> bool:
        return True

    embedder.embed = AsyncMock(side_effect=async_embed)
    embedder.embed_batch = AsyncMock(side_effect=async_embed_batch)
    embedder.embed_query = AsyncMock(side_effect=async_embed_query)
    embedder.health_check = AsyncMock(side_effect=health_check)
    embedder.close = AsyncMock()
    # IDX-FT-003: indexer._cache_put binds provider metadata into sqlite;
    # these must be real strings, not Mock attributes.
    embedder.base_url = "mock://embedder"
    embedder.model = "mock-embed-test"

    return embedder


@pytest.fixture
def down_embedder():
    """Ollama-down / breaker-open embedder double.

    health_check is False; embed / embed_query / embed_batch raise
    RuntimeError('circuit breaker open'). IDX-A-002's healthy mock_embedder
    cannot observe embed_query running before the empty-index guard.
    """
    embedder = Mock()

    async def _raise(*_args, **_kwargs):
        raise RuntimeError("circuit breaker open")

    async def health_check() -> bool:
        return False

    embedder.embed = AsyncMock(side_effect=_raise)
    embedder.embed_batch = AsyncMock(side_effect=_raise)
    embedder.embed_query = AsyncMock(side_effect=_raise)
    embedder.health_check = AsyncMock(side_effect=health_check)
    embedder.close = AsyncMock()
    embedder.base_url = "mock://embedder-down"
    embedder.model = "mock-embed-test"

    return embedder


# =============================================================================
# Temporary Database Fixtures
# =============================================================================


@pytest.fixture
def temp_db_dir(tmp_path: Path) -> Path:
    """Temporary directory for test databases."""
    db_dir = tmp_path / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    return db_dir


@pytest.fixture
def temp_index_path(temp_db_dir: Path) -> Path:
    """Path for temporary HNSW index."""
    return temp_db_dir / "test_compass.hnsw"


@pytest.fixture
def temp_db_path(temp_db_dir: Path) -> Path:
    """Path for temporary SQLite database."""
    return temp_db_dir / "test_tools.db"


# =============================================================================
# Index Fixtures
# =============================================================================


@pytest.fixture
async def test_index(temp_index_path, temp_db_path, mock_embedder, sample_tools):
    """Pre-built test index with sample tools."""
    from indexer import CompassIndex

    index = CompassIndex(
        index_path=temp_index_path,
        db_path=temp_db_path,
        embedder=mock_embedder,
    )

    await index.build_index(sample_tools)

    try:
        yield index
    finally:
        # try/finally so KeyboardInterrupt / test timeout still releases
        # SQLite+HNSW handles — matters on Windows where unreleased
        # sqlite files block tmp_path cleanup. (TST-B-010)
        await index.close()


# =============================================================================
# Analytics Fixtures
# =============================================================================


@pytest.fixture
def temp_analytics_db(temp_db_dir: Path) -> Path:
    """Path for temporary analytics database."""
    return temp_db_dir / "test_analytics.db"


@pytest.fixture
def test_analytics(temp_analytics_db):
    """Test analytics instance with temp database."""
    from analytics import CompassAnalytics

    analytics = CompassAnalytics(
        db_path=temp_analytics_db,
        hot_cache_size=5,
        chain_min_occurrences=2,
    )

    try:
        yield analytics
    finally:
        # See TST-B-010 — ensure the sqlite handle is released even on
        # KeyboardInterrupt / test timeout.
        analytics.close()


# =============================================================================
# Backend Client Fixtures
# =============================================================================


@pytest.fixture
def mock_backend_manager():
    """Mock BackendManager for gateway tests."""
    manager = Mock()
    manager._backends = {}
    manager.connect_backend = AsyncMock(return_value=True)
    manager.connect_all = AsyncMock(return_value={})
    manager.disconnect_all = AsyncMock()
    manager.get_all_tools = Mock(return_value=[])
    manager.get_backend_tools = Mock(return_value=[])
    manager.get_tool_schema = Mock(return_value=None)
    manager.execute_tool = AsyncMock(return_value={"success": True, "result": "ok"})
    manager.get_stats = Mock(
        return_value={
            "configured_backends": [],
            "connected_backends": [],
            "total_tools": 0,
            "tools_by_backend": {},
        }
    )

    return manager


# =============================================================================
# Chain Indexer Fixtures
# =============================================================================


@pytest.fixture
def temp_chain_db(temp_db_dir: Path) -> Path:
    """Path for temporary chain database."""
    import sqlite3

    db_path = temp_db_dir / "test_chains.db"

    # Create required tables
    db = sqlite3.connect(str(db_path))
    db.execute("""
        CREATE TABLE IF NOT EXISTS tool_chains (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chain_name TEXT UNIQUE NOT NULL,
            chain_tools TEXT NOT NULL,
            description TEXT,
            use_count INTEGER DEFAULT 0,
            is_auto_detected INTEGER DEFAULT 0,
            embedding_text TEXT,
            last_used_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.commit()
    db.close()

    return db_path


@pytest.fixture
def test_chain_indexer(mock_embedder, temp_chain_db, temp_db_dir):
    """Test chain indexer with temp storage."""
    from chain_indexer import ChainIndexer

    chain_index_path = temp_db_dir / "test_chains.hnsw"

    with patch("chain_indexer.ANALYTICS_DB_PATH", temp_chain_db):
        with patch("chain_indexer.CHAIN_INDEX_PATH", chain_index_path):
            with patch("chain_indexer.DB_DIR", temp_db_dir):
                indexer = ChainIndexer(
                    embedder=mock_embedder,
                    analytics=None,
                    top_chains_cache_size=5,
                )
                try:
                    yield indexer
                finally:
                    # TST-B-010 — guaranteed close on interrupt/timeout.
                    indexer.close()


# =============================================================================
# Sync Manager Fixtures
# =============================================================================


@pytest.fixture
def temp_sync_db(temp_db_dir: Path) -> Path:
    """Path for temporary sync state database."""
    return temp_db_dir / "test_sync.db"


@pytest.fixture
def test_sync_manager(
    test_config,
    mock_backend_manager,
    temp_sync_db,
    temp_index_path,
    temp_db_path,
    mock_embedder,
    sample_tools,
):
    """Test sync manager with mocks."""
    from sync_manager import SyncManager
    from indexer import CompassIndex

    # Create a real index for sync manager
    index = CompassIndex(
        index_path=temp_index_path,
        db_path=temp_db_path,
        embedder=mock_embedder,
    )

    with patch("sync_manager.ANALYTICS_DB_PATH", temp_sync_db):
        manager = SyncManager(
            config=test_config,
            index=index,
            backends=mock_backend_manager,
        )
        try:
            yield manager
        finally:
            # TST-B-010 — guaranteed close on interrupt/timeout.
            manager.close()


# =============================================================================
# Gateway global state reset (TS-A-011)
# =============================================================================
# `gateway` is a module-level singleton container — tests mutate
# `gateway._compass_index`, `gateway._config`, `gateway._analytics`,
# `gateway._backend_manager`, `gateway._chain_indexer`, `gateway._sync_manager`,
# `gateway._startup_sync_done`, `gateway._analytics_pruned_once`,
# `gateway._health_state`, `gateway._metric_counters`, `gateway._ready_cache`
# (when published on the module), and `gateway._ready_cache_invalidators`.
# Without an autouse reset, the state from one test leaks into the next: a
# test that forgets to set `_analytics = None` can inherit a (now-closed)
# analytics handle from a prior test, masking real regressions in
# record_tool_call. A describe-sqlite-error test that leaves
# index_available=False, or a prune-wiring test that leaves the once-latch
# True, hides health/prune regressions. The fixture snapshots these names
# before each test and restores them after.
#
# Mutable containers (`_health_state`, `_metric_counters`, `_ready_cache`,
# `_ready_cache_invalidators`) are deep-copied into the snapshot AND
# deep-copied on restore. A shallow getattr of a live dict/list is an
# alias: in-place mutations would poison the snapshot, and restoring the
# same object would leak those mutations into the next test.
#
# The fixture is `try`/`yield`/`finally` so the restore runs even when a
# test raises. The asyncio locks defined on the gateway module are NOT
# reset — they are reusable across tests and resetting them would itself
# race the event loop. Only the mutable state singletons are restored.
#
# `gateway` is imported lazily inside the fixture so test modules that
# never touch the gateway (e.g. pure analytics/indexer tests) pay nothing.
_GATEWAY_SCALAR_NAMES = (
    "_compass_index",
    "_backend_manager",
    "_config",
    "_analytics",
    "_sync_manager",
    "_chain_indexer",
    "_startup_sync_done",
    "_analytics_pruned_once",
)

# Deep-copied on snapshot and again on restore (copy-on-restore, not alias).
_GATEWAY_COPY_NAMES = (
    "_health_state",
    "_metric_counters",
    "_ready_cache",
    "_ready_cache_invalidators",
)

_GATEWAY_MISSING = object()


@pytest.fixture(autouse=True)
def _reset_gateway_globals():
    """Snapshot + restore gateway module globals around every test."""
    try:
        import gateway  # noqa: WPS433 — lazy import to keep non-gateway suites fast
    except ImportError:
        # If gateway can't be imported in this environment, nothing to reset.
        yield
        return

    snapshot = {}
    for name in _GATEWAY_SCALAR_NAMES:
        snapshot[name] = getattr(gateway, name, _GATEWAY_MISSING)
    for name in _GATEWAY_COPY_NAMES:
        if hasattr(gateway, name):
            snapshot[name] = copy.deepcopy(getattr(gateway, name))
        else:
            snapshot[name] = _GATEWAY_MISSING
    try:
        yield
    finally:
        for name in _GATEWAY_SCALAR_NAMES:
            value = snapshot[name]
            if value is _GATEWAY_MISSING:
                if hasattr(gateway, name):
                    delattr(gateway, name)
            else:
                setattr(gateway, name, value)
        for name in _GATEWAY_COPY_NAMES:
            value = snapshot[name]
            if value is _GATEWAY_MISSING:
                if hasattr(gateway, name):
                    delattr(gateway, name)
            else:
                setattr(gateway, name, copy.deepcopy(value))


# =============================================================================
# Integration Test Markers
# =============================================================================


def pytest_configure(config):
    """Register custom markers.

    ``golden`` is also listed in pyproject.toml; registering it here too so
    ``--strict-markers`` collection cannot fail if a runner loads conftest
    without the ini markers (F-51b39f48 / F-dfc9708a).
    """
    config.addinivalue_line(
        "markers", "integration: marks tests requiring external services (Ollama)"
    )
    config.addinivalue_line("markers", "slow: marks tests that take a long time to run")
    config.addinivalue_line(
        "markers",
        "golden: frozen golden-set retrieval benchmark (hard-negatives + filters)",
    )
