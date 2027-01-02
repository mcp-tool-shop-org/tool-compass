"""
Fuzz Testing for Tool Compass

Tests input validation, security, and edge cases using Hypothesis.
"""

import pytest
from hypothesis import given, settings, assume, example, HealthCheck
from hypothesis import strategies as st
from unittest.mock import patch
import json
from pathlib import Path


# =============================================================================
# SECURITY FUZZING
# =============================================================================


def _table_names(db) -> set[str]:
    rows = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    names = set()
    for row in rows:
        names.add(row["name"] if not isinstance(row, tuple) else row[0])
    return names


def _row_value(row, key, index=0):
    if row is None:
        return None
    if isinstance(row, tuple):
        return row[index]
    return row[key]


class TestSecurityFuzzing:
    """Security-focused fuzz tests."""

    # Common injection payloads
    INJECTION_PAYLOADS = [
        "'; DROP TABLE tools; --",
        "{{7*7}}",
        "${7*7}",
        "__import__('os').system('whoami')",
        "<script>alert('xss')</script>",
        "../../../etc/passwd",
        "..\\..\\..\\windows\\system32",
        "\x00",
        "\n\r",
        "{{constructor.constructor('return this')()}}",
    ]

    @pytest.mark.slow  # max_examples=50, real search I/O (TST-B-006)
    @given(st.text(min_size=0, max_size=1000))
    @settings(
        max_examples=50,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture],
    )
    def test_search_query_sanitization(self, test_index, text):
        """Arbitrary search queries must not crash or drop the tools table.

        Injection payloads are pumped through both search and
        record_search in
        test_injection_payloads_do_not_break_search_or_analytics_sql.
        """
        import asyncio

        results = asyncio.run(test_index.search(text, top_k=5))
        assert isinstance(results, list)
        assert len(results) <= 5
        assert "tools" in _table_names(test_index.db)

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    def test_injection_payloads_do_not_break_search_or_analytics_sql(
        self, test_index, tmp_path, payload
    ):
        """Injection strings must not interpolate into SQL or drop tables.

        CompassIndex.search and CompassAnalytics.record_search are the
        retrieval-path sinks. A sentinel ``tools`` table is planted in
        the analytics DB so ``'; DROP TABLE tools; --`` would be visible
        if the payload were concatenated into the INSERT. ToolDefinition
        construction is a crash test only — see the renamed helpers below.
        """
        import asyncio
        from analytics import CompassAnalytics

        before = _row_value(
            test_index.db.execute("SELECT COUNT(*) AS n FROM tools").fetchone(),
            "n",
        )
        results = asyncio.run(
            test_index.search(
                payload, top_k=5, server_filter=payload, category_filter=payload
            )
        )
        assert isinstance(results, list)
        assert "tools" in _table_names(test_index.db)
        after = _row_value(
            test_index.db.execute("SELECT COUNT(*) AS n FROM tools").fetchone(),
            "n",
        )
        assert after == before and after >= 1

        analytics = CompassAnalytics(db_path=tmp_path / "injection.db")
        try:
            db = analytics._get_db()
            # Canary: DROP TABLE tools as a side-effect of interpolating the
            # payload would delete this table. Parameterized INSERT leaves it.
            db.execute(
                "CREATE TABLE IF NOT EXISTS tools (id INTEGER PRIMARY KEY, mark TEXT)"
            )
            db.execute("INSERT OR REPLACE INTO tools (id, mark) VALUES (1, 'canary')")
            db.commit()
            asyncio.run(
                analytics.record_search(
                    query=payload,
                    results=[],
                    latency_ms=1.0,
                    category_filter=payload,
                    server_filter=payload,
                )
            )
            assert "search_queries" in _table_names(db)
            assert "tools" in _table_names(db)
            canary = db.execute("SELECT mark FROM tools WHERE id = 1").fetchone()
            assert _row_value(canary, "mark") == "canary"
            # NUL does not round-trip through SQLite TEXT; every other
            # payload must be stored as a bound value, not executed.
            if "\x00" not in payload:
                stored = db.execute(
                    "SELECT query FROM search_queries WHERE query = ?",
                    (payload,),
                ).fetchone()
                assert stored is not None
                assert _row_value(stored, "query") == payload
        finally:
            analytics.close()

    @pytest.mark.slow  # max_examples=200 (TST-B-006)
    @given(st.text(min_size=0, max_size=1000))
    @settings(max_examples=200)
    def test_tool_definition_embedding_text_accepts_arbitrary_description(self, text):
        """ToolDefinition.embedding_text() must not crash on arbitrary text.

        Crash-only: does not exercise search or SQL. Security properties
        live in test_search_query_sanitization /
        test_injection_payloads_do_not_break_search_or_analytics_sql.
        """
        from tool_manifest import ToolDefinition

        tool = ToolDefinition(
            name="test_tool",
            description=text,
            server="test",
            category="test",
        )

        result = tool.embedding_text()
        assert isinstance(result, str)

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    def test_tool_definition_accepts_injection_payload_in_name(self, payload):
        """ToolDefinition must accept injection-shaped names without crashing.

        Crash-only: does not open SQLite or call search. See
        test_injection_payloads_do_not_break_search_or_analytics_sql.
        """
        from tool_manifest import ToolDefinition

        tool = ToolDefinition(
            name=payload,
            description="Test tool",
            server="test",
            category="test",
        )

        assert tool.name == payload
        text = tool.embedding_text()
        assert isinstance(text, str)

    @pytest.mark.parametrize("payload", INJECTION_PAYLOADS)
    def test_tool_definition_accepts_injection_payload_in_category(self, payload):
        """ToolDefinition must accept injection-shaped categories without crashing.

        Crash-only: does not open SQLite or call search. See
        test_injection_payloads_do_not_break_search_or_analytics_sql.
        """
        from tool_manifest import ToolDefinition

        tool = ToolDefinition(
            name="test_tool",
            description="Test tool",
            server="test",
            category=payload,
        )

        assert tool.category == payload

    @pytest.mark.slow  # max_examples=200 (TST-B-006)
    @given(
        st.text(
            min_size=0,
            max_size=500,
            alphabet=st.characters(blacklist_characters="\x00"),
        )
    )
    @settings(max_examples=200)
    def test_config_path_validation(self, fuzz_path):
        """Config paths should be safely handled.

        NOTE: the env var name is `TOOL_COMPASS_BASE_PATH` — an earlier
        revision of this test used `TOOL_COMPASS_BASE`, which silently
        never exercised the env-path branch.
        """
        from config import get_base_path
        import os

        # Reject inputs Path() cannot normalize (e.g. NUL-embedded strings
        # are already filtered; skip empty-only / whitespace-only strings
        # that the function's env-path check falls through on).
        assume(fuzz_path)  # Non-empty — empty string falls through to default
        try:
            Path(fuzz_path)
        except (ValueError, OSError):
            assume(False)

        with patch.dict(os.environ, {"TOOL_COMPASS_BASE_PATH": fuzz_path}):
            result = get_base_path()
            # Must always return a Path object — no exceptions from valid
            # (non-null-byte) strings. We don't assert `is_absolute()` here
            # because Windows accepts inputs like '0:' that Path.resolve()
            # cannot promote to an absolute path; the contract is "don't
            # crash", not "always absolute for pathological drive letters".
            assert isinstance(result, Path)


# =============================================================================
# INPUT VALIDATION FUZZING
# =============================================================================


class TestInputValidationFuzzing:
    """Test input validation with edge cases."""

    @given(st.integers())
    def test_top_k_boundaries(self, k):
        """top_k parameter should handle any integer.

        CompassConfig is a plain dataclass — it does NOT validate bounds.
        This test locks in the contract that ANY integer is accepted
        without raising; callers own validation.
        """
        from config import CompassConfig

        # No try/except: if this ever raises, that's a behavior change we
        # want to see, not swallow.
        config = CompassConfig(default_top_k=k)
        assert config.default_top_k == k

    @given(st.floats(allow_nan=False, allow_infinity=False))
    def test_min_confidence_boundaries(self, conf):
        """min_confidence should handle edge case floats.

        Same contract as top_k: dataclass accepts any finite float.
        """
        from config import CompassConfig

        config = CompassConfig(min_confidence=conf)
        assert config.min_confidence == conf
        assert isinstance(config.min_confidence, float)

    @given(
        st.dictionaries(
            keys=st.text(min_size=1, max_size=50),
            values=st.text(min_size=0, max_size=200),
            max_size=10,
        )
    )
    def test_arbitrary_tool_params(self, params):
        """Tool parameters should handle arbitrary dictionaries."""
        from tool_manifest import ToolDefinition

        tool = ToolDefinition(
            name="test_tool",
            description="Test",
            server="test",
            category="test",
            parameters=params,
        )

        # Should create successfully
        text = tool.embedding_text()
        assert isinstance(text, str)

    @pytest.mark.slow  # max_examples=50, real search I/O (TST-B-006)
    @given(st.text(min_size=0, max_size=100))
    @settings(
        max_examples=50,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture],
    )
    def test_server_filter_arbitrary(self, test_index, server):
        """Server filter must honor the fuzzed string on CompassIndex.search.

        Empty-string filters are skipped: search treats a falsy
        server_filter as "no filter". Every returned hit's tool.server
        must equal the filter; unknown servers yield an empty (bounded)
        result list.
        """
        assume(server)  # Non-empty — empty is treated as "no filter"

        import asyncio

        results = asyncio.run(test_index.search("file", top_k=5, server_filter=server))
        assert isinstance(results, list)
        assert len(results) <= 5
        for hit in results:
            assert hit.tool.server == server


# =============================================================================
# JSON SCHEMA FUZZING
# =============================================================================


class TestJSONSchemaFuzzing:
    """Fuzz JSON schema handling."""

    @given(
        st.recursive(
            st.none()
            | st.booleans()
            | st.integers()
            | st.floats(allow_nan=False)
            | st.text(),
            lambda children: st.lists(children, max_size=5)
            | st.dictionaries(st.text(min_size=1, max_size=20), children, max_size=5),
            max_leaves=20,
        )
    )
    @pytest.mark.slow  # max_examples=100 (TST-B-006)
    # dev/nightly profiles already suppress HealthCheck.too_slow; keep the
    # explicit suppression so CI (which has a deadline) doesn't flap on
    # particularly deep recursive trees.
    @settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow])
    def test_arbitrary_json_as_params(self, data):
        """Tool params should handle arbitrary JSON structures.

        Contract: any JSON-like value can be stuffed into `parameters`
        (boxed into a dict if not already one) and `embedding_text()`
        must return a string without raising.
        """
        from tool_manifest import ToolDefinition

        params = data if isinstance(data, dict) else {"value": data}
        tool = ToolDefinition(
            name="test",
            description="test",
            server="test",
            category="test",
            parameters=params,
        )
        text = tool.embedding_text()
        assert isinstance(text, str)
        # The tool's name should always appear in its embedding text.
        assert "test" in text

    @given(st.binary(min_size=0, max_size=1000))
    @settings(max_examples=50)
    def test_malformed_json_bytes(self, data):
        """Malformed JSON bytes should NOT crash ToolDefinition.

        Contract: only well-formed dict-shaped JSON can be used as
        parameters. Random bytes should raise exactly the documented
        exception set and nothing else (no silent AttributeErrors, no
        hidden memory corruption crashes, etc.).
        """
        from tool_manifest import ToolDefinition

        try:
            parsed = json.loads(data)
        except (json.JSONDecodeError, UnicodeDecodeError):
            # Expected for random bytes — nothing further to test.
            return

        # If JSON parsed but isn't a dict, skip (contract requires dict).
        if not isinstance(parsed, dict):
            return

        # If it IS a dict, constructing the ToolDefinition must succeed
        # and its embedding_text must be a string.
        tool = ToolDefinition(
            name="test",
            description="test",
            server="test",
            category="test",
            parameters=parsed,
        )
        assert isinstance(tool.embedding_text(), str)


# =============================================================================
# CONFIG FUZZING
# =============================================================================


class TestConfigFuzzing:
    """Fuzz configuration handling."""

    @given(
        st.dictionaries(
            keys=st.text(min_size=1, max_size=30),
            values=st.text(min_size=0, max_size=100),
            max_size=5,
        )
    )
    # Regression pin (CFG-A-002): a string value under a numeric field key
    # (here hnsw_ef_construction) used to reach validate_and_clamp's range
    # check `40 <= self.hnsw_ef_construction <= 800` and raise TypeError
    # (str vs int). This exact shape was the nightly-fuzz falsifying example
    # before 2ba9ee1 added coerce-or-reset. The strategy only finds the magic
    # key stochastically, so pin it deterministically here forever.
    @example(data={"hnsw_ef_construction": ""})
    @settings(max_examples=50)
    def test_config_from_arbitrary_dict(self, data):
        """CompassConfig.from_dict should handle arbitrary dicts.

        Contract: unknown keys are ignored; a non-numeric string under a
        numeric field key (e.g. ``hnsw_ef_construction``) is coerced-or-reset
        by validate_and_clamp rather than crashing (CFG-A-002). The only
        shape still out of scope is a non-dict ``backends`` value, which the
        backends loop rejects with .items(); we ``assume()`` it away.
        """
        from config import CompassConfig

        # `backends` must be dict-shaped to avoid a known .items() crash;
        # fuzzing that bug is out of scope here.
        assume("backends" not in data)

        config = CompassConfig.from_dict(data)
        assert isinstance(config, CompassConfig)
        # Defaults preserved when keys aren't present or ignored.
        assert isinstance(config.embedding_model, str)
        assert isinstance(config.ollama_url, str)

    @pytest.mark.parametrize(
        "field, bad_value, expected_default",
        [
            # CFG-A-002 regression: these (field, string-value) pairs are the
            # nightly-fuzz falsifying class that raised TypeError in
            # validate_and_clamp's range checks before 2ba9ee1 (v2.4.0) added
            # the coerce-or-reset pass. from_dict must now reset each to its
            # class default instead of crashing. Pinned explicitly so a revert
            # of the coercion is caught deterministically, not by Hypothesis luck.
            ("hnsw_ef_construction", "", 200),
            ("hnsw_ef_construction", "abc", 200),
            ("hnsw_ef_search", "", 50),
            ("hnsw_m", "", 16),
            ("default_top_k", "", 5),
            ("min_confidence", "high", 0.3),
        ],
    )
    def test_from_dict_coerces_non_numeric_string_for_numeric_field(
        self, field, bad_value, expected_default
    ):
        """Non-numeric string under a numeric field resets to default (CFG-A-002).

        Deterministic regression for the pre-2ba9ee1 nightly-fuzz TypeError:
        ``40 <= self.hnsw_ef_construction <= 800`` (and sibling range checks)
        crashed when from_dict copied a string into a numeric field. The fix
        coerces-or-resets up front; this asserts both no-crash and the exact
        reset value.
        """
        from config import CompassConfig

        config = CompassConfig.from_dict({field: bad_value})
        assert isinstance(config, CompassConfig)
        assert getattr(config, field) == expected_default

    @given(st.text(min_size=0, max_size=200))
    def test_ollama_url_arbitrary(self, url):
        """Ollama URL should handle arbitrary strings."""
        from config import CompassConfig

        config = CompassConfig(ollama_url=url)
        assert config.ollama_url == url


# =============================================================================
# ANALYTICS FUZZING
# =============================================================================


class TestAnalyticsFuzzing:
    """Fuzz analytics recording — exercises the REAL async record_* API.

    Earlier revisions bypassed record_search/record_tool_call with raw
    INSERTs to a table name that did not exist (`searches` vs
    `search_queries`), so the tests would silently never execute — every
    INSERT raised and was swallowed. These now call the real async paths
    via asyncio.run so bugs in arg-hashing, lock usage, or chain-pattern
    saving are actually exercised.
    """

    @pytest.mark.slow  # max_examples=100, DB I/O (TST-B-006)
    @given(st.text(min_size=0, max_size=200))
    @settings(max_examples=100, deadline=None)
    def test_record_search_arbitrary_query(self, fuzz_query):
        """record_search() must handle arbitrary search queries."""
        import asyncio
        import tempfile
        from analytics import CompassAnalytics

        with tempfile.TemporaryDirectory() as tmp:
            analytics = CompassAnalytics(db_path=Path(tmp) / "test.db")
            try:
                asyncio.run(
                    analytics.record_search(
                        query=fuzz_query,
                        results=[],
                        latency_ms=10.0,
                        category_filter=None,
                        server_filter=None,
                    )
                )
                # Verify it was stored — run summary to confirm non-crashing
                # read path.
                summary = asyncio.run(analytics.get_analytics_summary("1h"))
                assert summary["searches"]["total"] >= 1
            finally:
                analytics.close()

    @given(st.text(min_size=1, max_size=100), st.floats(min_value=0, max_value=10000))
    @settings(max_examples=50, deadline=None)
    def test_record_tool_call_arbitrary(self, tool_name, latency):
        """record_tool_call() must handle arbitrary tool names & latencies."""
        import asyncio
        import tempfile
        from analytics import CompassAnalytics

        with tempfile.TemporaryDirectory() as tmp:
            analytics = CompassAnalytics(db_path=Path(tmp) / "test.db")
            try:
                asyncio.run(
                    analytics.record_tool_call(
                        tool_name=tool_name,
                        success=True,
                        latency_ms=latency,
                    )
                )
                summary = asyncio.run(analytics.get_analytics_summary("1h"))
                assert summary["tool_calls"]["total"] >= 1
            finally:
                analytics.close()


# =============================================================================
# SEARCH RESULT FUZZING
# =============================================================================


class TestSearchResultFuzzing:
    """Fuzz search result handling."""

    @given(
        st.floats(allow_nan=False, allow_infinity=False),
        st.integers(min_value=1, max_value=1000),
    )
    @settings(deadline=None)  # First run may be slow due to imports
    def test_search_result_arbitrary_score(self, score, rank):
        """SearchResult should handle edge case scores.

        Contract: SearchResult is a plain dataclass — any finite float
        score and positive int rank is accepted without raising.
        """
        from indexer import SearchResult
        from tool_manifest import ToolDefinition

        tool = ToolDefinition(
            name="test",
            description="test",
            server="test",
            category="test",
        )

        result = SearchResult(tool=tool, score=score, rank=rank)
        assert result.tool is tool
        assert result.score == score
        assert result.rank == rank


# =============================================================================
# STRESS TESTS
# =============================================================================


class TestStressFuzzing:
    """Stress tests with extreme inputs."""

    def test_very_long_tool_name(self):
        """Handle extremely long tool names."""
        from tool_manifest import ToolDefinition

        long_name = "a" * 10000
        tool = ToolDefinition(
            name=long_name,
            description="test",
            server="test",
            category="test",
        )

        text = tool.embedding_text()
        assert isinstance(text, str)

    def test_very_long_description(self):
        """Handle extremely long descriptions."""
        from tool_manifest import ToolDefinition

        long_desc = "test description " * 10000
        tool = ToolDefinition(
            name="test",
            description=long_desc,
            server="test",
            category="test",
        )

        text = tool.embedding_text()
        assert isinstance(text, str)

    def test_deeply_nested_params(self):
        """Handle deeply nested parameter schemas."""
        from tool_manifest import ToolDefinition

        # Create 50-level deep nesting
        params = {"type": "object"}
        current = params
        for i in range(50):
            current["nested"] = {"level": i}
            current = current["nested"]

        tool = ToolDefinition(
            name="test",
            description="test",
            server="test",
            category="test",
            parameters=params,
        )

        text = tool.embedding_text()
        assert isinstance(text, str)

    @pytest.mark.slow  # constructs 1000 tools (TST-B-006)
    def test_many_tools_in_batch(self):
        """Handle large batches of tool definitions."""
        from tool_manifest import ToolDefinition

        tools = []
        for i in range(1000):
            tools.append(
                ToolDefinition(
                    name=f"tool_{i}",
                    description=f"Tool number {i}",
                    server="test",
                    category="test",
                    parameters={"index": i},
                )
            )

        # All should have valid embedding text
        for tool in tools:
            text = tool.embedding_text()
            assert isinstance(text, str)
            assert tool.name in text

    @pytest.mark.slow  # max_examples=100 (TST-B-006)
    @given(
        st.text(
            alphabet=st.characters(blacklist_categories=("Cs",)),
            min_size=1,
            max_size=500,
        )
    )
    @settings(max_examples=100)
    def test_unicode_tool_names(self, name):
        """Handle Unicode tool names."""
        from tool_manifest import ToolDefinition

        tool = ToolDefinition(
            name=name,
            description="Unicode test",
            server="test",
            category="test",
        )

        text = tool.embedding_text()
        assert isinstance(text, str)


# =============================================================================
# BACKEND CONFIG FUZZING
# =============================================================================


class TestBackendConfigFuzzing:
    """Fuzz backend configuration."""

    @given(st.text(min_size=0, max_size=100))
    def test_stdio_backend_command(self, command):
        """StdioBackend should handle arbitrary commands."""
        from config import StdioBackend

        backend = StdioBackend(
            command=command,
            args=[],
            env={},
        )

        assert backend.command == command
        assert backend.type == "stdio"

    @given(st.lists(st.text(min_size=0, max_size=50), max_size=20))
    def test_stdio_backend_args(self, args):
        """StdioBackend should handle arbitrary args."""
        from config import StdioBackend

        backend = StdioBackend(
            command="python",
            args=args,
            env={},
        )

        assert backend.args == args

    @given(
        st.dictionaries(
            keys=st.text(min_size=1, max_size=30),
            values=st.text(min_size=0, max_size=100),
            max_size=10,
        )
    )
    def test_stdio_backend_env(self, env):
        """StdioBackend should handle arbitrary env vars."""
        from config import StdioBackend

        backend = StdioBackend(
            command="python",
            args=[],
            env=env,
        )

        assert backend.env == env

    @given(st.text(min_size=0, max_size=200))
    def test_http_backend_url(self, url):
        """HttpBackend should handle arbitrary URLs."""
        from config import HttpBackend

        backend = HttpBackend(url=url)
        assert backend.url == url
        assert backend.type == "http"


# =============================================================================
# RETRIEVAL FUZZING (TS-B-007)
# =============================================================================
# Property-based coverage for the retrieval surface itself. The existing
# fuzz tests cover inputs to ToolDefinition / CompassConfig / analytics, but
# nothing pumped arbitrary text through index.search(). These tests close
# that gap: long queries, mixed-script unicode, control characters, and
# argument-hash determinism all flow through the real production paths.
#
# Research basis: Liu et al. 2018 'A Survey of Adversarial Attacks on
# Information Retrieval Systems' (arXiv:1812.02565) documents that
# retrieval systems break on inputs example-based tests rarely cover.


class TestRetrievalPropertyBased:
    """Property-based tests for the retrieval pipeline (TS-B-007)."""

    @pytest.mark.slow
    @given(st.text(min_size=0, max_size=1000))
    @settings(
        max_examples=50,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture],
    )
    def test_search_never_crashes_on_arbitrary_text(self, test_index, query):
        """search() must return a list (not raise) for any text input.

        The contract: search returns a list[SearchResult]; it never raises
        for input-shape reasons. Property covers empty queries, very long
        queries, unicode salad, control characters, mixed-script content.
        """
        import asyncio

        results = asyncio.run(test_index.search(query, top_k=5))
        assert isinstance(results, list)
        # Top_k is honored even for adversarial queries.
        assert len(results) <= 5

    @pytest.mark.slow
    @given(
        st.text(
            alphabet=st.characters(
                whitelist_categories=("L", "N", "P", "Z"),
                blacklist_categories=("Cs",),
            ),
            min_size=1,
            max_size=200,
        )
    )
    @settings(
        max_examples=50,
        deadline=None,
        suppress_health_check=[HealthCheck.function_scoped_fixture],
    )
    def test_unicode_search_does_not_crash(self, test_index, query):
        """Every printable-category unicode codepoint in the query is safe.

        Surrogate halves (Cs) are excluded — they're not valid as standalone
        codepoints in str. Everything else (Letter, Number, Punctuation,
        Space) must pump through to a result list cleanly.
        """
        import asyncio

        results = asyncio.run(test_index.search(query, top_k=3))
        assert isinstance(results, list)

    @given(
        st.dictionaries(
            keys=st.text(min_size=1, max_size=20),
            values=st.one_of(
                st.text(max_size=50),
                st.integers(),
                st.booleans(),
                st.none(),
            ),
            min_size=0,
            max_size=8,
        )
    )
    @settings(max_examples=100, deadline=None)
    def test_arguments_hash_is_deterministic(self, args):
        """analytics.arguments_hash must be deterministic per-value.

        Property: hash(args) == hash(args) for the same dict (across two
        independent calls). This is the contract MCC-A-003 (regression test
        already exists for same-keys-different-values producing different
        hashes; this test asserts the reverse — same args produce the same
        hash).
        """
        import asyncio
        import tempfile
        from analytics import CompassAnalytics

        with tempfile.TemporaryDirectory() as tmp:
            analytics = CompassAnalytics(db_path=Path(tmp) / "test.db")
            try:
                asyncio.run(
                    analytics.record_tool_call(
                        "fuzz:hash_check",
                        success=True,
                        latency_ms=1.0,
                        arguments=args,
                    )
                )
                asyncio.run(
                    analytics.record_tool_call(
                        "fuzz:hash_check",
                        success=True,
                        latency_ms=1.0,
                        arguments=args,
                    )
                )

                db = analytics._get_db()
                rows = db.execute(
                    "SELECT arguments_hash FROM tool_calls "
                    "WHERE tool_name='fuzz:hash_check' ORDER BY id"
                ).fetchall()
            finally:
                analytics.close()

            assert len(rows) == 2
            # Same args -> same hash. Different runs -> same hash.
            assert rows[0]["arguments_hash"] == rows[1]["arguments_hash"], (
                "TS-B-007 property violation: same arguments produced "
                "different hashes — arguments_hash is not deterministic."
            )
