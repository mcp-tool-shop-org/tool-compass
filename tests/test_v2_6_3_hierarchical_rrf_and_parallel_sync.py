"""Regression tests for Tool Compass v2.6.3 multi-server upgrades:

1. Sibling conceptual disambiguation, 5-zone BM25F-lite relay splitting,
   intra-server-neutral 3-list Server-Prior RRF, suffix normalization, and
   non-meta passive tool guard across a 167-tool 8-server fixture.
2. Asymmetric query prefix discipline for BGE v1.5, Nomic, and E5 models.
3. Bounded parallel Semaphore(4) stdio backend connection & fault isolation.
4. Cross-shell BOM sniffing (UTF-8, UTF-8 BOM, UTF-16 LE/BE), non-JSON stderr
   prefix rejection (CONFIG_NON_JSON_PREFIX), and pipe-ready `tool-compass init`
   (--from -, --mode/--preset, --out, --stdout).
"""

from __future__ import annotations

import asyncio
import io
import json
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

import cli
import gateway
from backend_client_simple import SimpleBackendManager
from config import (
    CompassConfig,
    CompassConfigError,
    StdioBackend,
    decode_config_bytes,
)
from embedder import (
    BGE_QUERY_PREFIX,
    NOMIC_DOCUMENT_PREFIX,
    NOMIC_QUERY_PREFIX,
    Embedder,
    format_for_embedding,
)
from indexer import CompassIndex
from tool_manifest import ToolDefinition


# =============================================================================
# 1. 167-Tool 8-Server Sibling Disambiguation & Non-Meta Guard
# =============================================================================


class TestHierarchicalRrfAndSiblingDisambiguation:
    @pytest.mark.asyncio
    async def test_167_tool_8_server_sibling_collisions_and_status_guard(
        self, tmp_path: Path
    ):
        cfg = CompassConfig(
            backends={
                "voice": StdioBackend(
                    command="npx",
                    category="audio",
                    description=(
                        "Local neural TTS voice soundboard (Kokoro & Piper ONNX), comedic "
                        "prosody directives, SSML-lite micro-timing, -18 LUFS stem mastering, "
                        "and procedural sound effects."
                    ),
                    keywords=[
                        "voice",
                        "tts",
                        "speech",
                        "speak",
                        "aloud",
                        "dialogue",
                        "narration",
                        "kokoro",
                        "piper",
                        "prosody",
                        "soundboard",
                        "sfx",
                        "audio",
                        "lufs",
                        "loudness",
                        "broadcast",
                    ],
                ),
                "jam": StdioBackend(
                    command="npx",
                    category="audio",
                    description="AI Jam Sessions music practice, MIDI playback, piano/guitar synthesis.",
                    keywords=["music", "jam", "midi", "piano", "guitar", "chords"],
                ),
                "storyboard": StdioBackend(
                    command="npx",
                    category="creative",
                    description=(
                        "Storyboard OS across RPG, Marketing, Cinematic, and Screenplay verticals: "
                        "inspect, validate, signals, structural diff, Gold templates, and compilers."
                    ),
                    keywords=[
                        "storyboard",
                        "screenplay",
                        "shots",
                        "cinematic",
                        "rpg",
                        "narrative",
                    ],
                ),
                "world": StdioBackend(
                    command="npx",
                    category="creative",
                    description=(
                        "World Forge 2D/2.5D RPG world scaffolding, schema validation, "
                        "Unreal pack migration/diffing, and Godot 4 / UE5 export."
                    ),
                    keywords=[
                        "world",
                        "world-forge",
                        "rpg",
                        "dungeon",
                        "godot",
                        "unreal",
                        "ue5",
                    ],
                ),
                "humor": StdioBackend(
                    command="npx",
                    category="creative",
                    description=(
                        "Character-first comedy sidekick director with 6 personas, "
                        "session rapport, rhetorical improv reactions, and adaptive voice cues."
                    ),
                    keywords=[
                        "humor",
                        "comedy",
                        "sidekick",
                        "roast",
                        "improv",
                        "mood",
                        "jokes",
                    ],
                ),
                "intern": StdioBackend(
                    command="npx",
                    category="analysis",
                    description="42-tool local-LLM cognitive labor server for incident/log triage and code review.",
                    keywords=[
                        "intern",
                        "ollama",
                        "incident",
                        "logs",
                        "triage",
                        "summarize",
                    ],
                ),
                "knowledge": StdioBackend(
                    command="npx",
                    category="search",
                    description="Repo Knowledge SQLite + FTS5 repository knowledge and 80-control audit evidence.",
                    keywords=[
                        "repo",
                        "knowledge",
                        "fts5",
                        "sqlite",
                        "audit",
                        "findings",
                    ],
                ),
                "polyglot": StdioBackend(
                    command="npx",
                    category="translation",
                    description="Local TranslateGemma multi-language README and Markdown translation.",
                    keywords=[
                        "translate",
                        "translation",
                        "readme",
                        "i18n",
                        "polyglot",
                        "markdown",
                    ],
                ),
            },
            embedding_provider="hash",
            hybrid_search=True,
            auto_sync=False,
        )

        # Build exact 167-tool distribution: voice(5) + jam(56) + storyboard(9) + world(7) +
        # humor(12) + intern(42) + knowledge(30) + polyglot(6) = 167 tools.
        tools: list[ToolDefinition] = [
            # voice (5) — unmodified upstream prose + terse voice_status
            ToolDefinition(
                name="voice:voice_status",
                description="Check TTS voice engine health, ready state, and available voices.",
                category="system",
                server="voice",
                raw_schema={"type": "object", "properties": {}},
            ),
            ToolDefinition(
                name="voice:voice_speak",
                description=(
                    "Synthesize text to speech audio using Kokoro or Piper neural TTS with "
                    "prosody speed, emotion preset, and -18 LUFS normalization."
                ),
                category="audio",
                server="voice",
                parameters={"text": "string", "voice": "string", "preset": "string"},
                raw_schema={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "voice": {"type": "string"},
                        "preset": {
                            "type": "string",
                            "enum": ["announcer", "narrator", "whisper"],
                        },
                    },
                },
            ),
            ToolDefinition(
                name="voice:voice_dialogue",
                description=(
                    "Synthesize multi-speaker character dialogue lines from a script with "
                    "per-character voice casting and -18 LUFS mastered concatenation."
                ),
                category="audio",
                server="voice",
                parameters={"script": "string", "cast": "object", "concat": "boolean"},
                raw_schema={
                    "type": "object",
                    "properties": {
                        "script": {"type": "string"},
                        "cast": {"type": "object"},
                        "concat": {"type": "boolean"},
                    },
                },
            ),
            ToolDefinition(
                name="voice:voice_interrupt",
                description="Stop active audio playback immediately.",
                category="audio",
                server="voice",
            ),
            ToolDefinition(
                name="voice:voice_inner_monologue",
                description="Render hushed aside inner monologue speech.",
                category="audio",
                server="voice",
            ),
        ]

        # jam (56)
        tools.append(
            ToolDefinition(
                name="jam:practice_loop",
                description="Build a jazz chord progression backing groove for improvising practice.",
                category="audio",
                server="jam",
            )
        )
        for i in range(55):
            tools.append(
                ToolDefinition(
                    name=f"jam:jam_tool_{i:02d}",
                    description=f"Music practice audio balance and panel helper {i}.",
                    category="audio",
                    server="jam",
                )
            )

        # storyboard (9)
        tools.extend(
            [
                ToolDefinition(
                    name="storyboard:storyboard_diff",
                    description="Compute structural diff between two quest or screenplay storyboard packs.",
                    category="creative",
                    server="storyboard",
                    parameters={"base_pack": "string", "target_pack": "string"},
                ),
                ToolDefinition(
                    name="storyboard:storyboard_validate",
                    description="Validate pacing and shot continuity across screenplay animatic panels.",
                    category="creative",
                    server="storyboard",
                ),
            ]
        )
        for i in range(7):
            tools.append(
                ToolDefinition(
                    name=f"storyboard:storyboard_helper_{i:02d}",
                    description=f"Storyboard template and signal helper {i}.",
                    category="creative",
                    server="storyboard",
                )
            )

        # world (7)
        tools.extend(
            [
                ToolDefinition(
                    name="world:diff_unreal_packs",
                    description="Diff two Unreal Engine 2.5D spatial DataAsset packs for world migration.",
                    category="creative",
                    server="world",
                    parameters={"pack_a": "string", "pack_b": "string"},
                ),
                ToolDefinition(
                    name="world:export_world",
                    description="Export a grid dungeon layout into a playable Godot or Unreal level bundle.",
                    category="creative",
                    server="world",
                ),
            ]
        )
        for i in range(5):
            tools.append(
                ToolDefinition(
                    name=f"world:world_helper_{i:02d}",
                    description=f"World Forge district validation helper {i}.",
                    category="creative",
                    server="world",
                )
            )

        # humor (12) — including bridge prose mentioning character lines & voice sidecar!
        tools.extend(
            [
                ToolDefinition(
                    name="humor:mood_set",
                    description=(
                        "Set comedic persona and sarcastic character spoken lines attitude "
                        "before passing prosody directive to voice sidecar."
                    ),
                    category="creative",
                    server="humor",
                ),
                ToolDefinition(
                    name="humor:comic_timing",
                    description=(
                        "Adjust sarcastic pause micro-timing and beat pacing on a comedic punchline "
                        "before sending directive to voice sidecar."
                    ),
                    category="creative",
                    server="humor",
                ),
                ToolDefinition(
                    name="humor:sidekick_react",
                    description="Improvise a deadpan sarcastic sidekick reaction when tests blow up.",
                    category="creative",
                    server="humor",
                ),
            ]
        )
        for i in range(9):
            tools.append(
                ToolDefinition(
                    name=f"humor:humor_helper_{i:02d}",
                    description=f"Comedic rapport helper {i}.",
                    category="creative",
                    server="humor",
                )
            )

        # intern (42)
        tools.append(
            ToolDefinition(
                name="intern:incident_pack",
                description="Digest a huge failing CI stack trace into a compact incident brief.",
                category="analysis",
                server="intern",
            )
        )
        for i in range(41):
            tools.append(
                ToolDefinition(
                    name=f"intern:intern_helper_{i:02d}",
                    description=f"Local LLM cognitive analysis atom {i}.",
                    category="analysis",
                    server="intern",
                )
            )

        # knowledge (30)
        tools.append(
            ToolDefinition(
                name="knowledge:audit_detail",
                description="Look up which repositories in our org own release audit evidence controls.",
                category="search",
                server="knowledge",
            )
        )
        for i in range(29):
            tools.append(
                ToolDefinition(
                    name=f"knowledge:knowledge_helper_{i:02d}",
                    description=f"Repository FTS5 note helper {i}.",
                    category="search",
                    server="knowledge",
                )
            )

        # polyglot (6)
        tools.append(
            ToolDefinition(
                name="polyglot:translate_all",
                description="Localize markdown documentation into Japanese, Spanish, Hindi, and 7 locales.",
                category="translation",
                server="polyglot",
            )
        )
        for i in range(5):
            tools.append(
                ToolDefinition(
                    name=f"polyglot:polyglot_helper_{i:02d}",
                    description=f"Translation helper {i}.",
                    category="translation",
                    server="polyglot",
                )
            )

        assert len(tools) == 167

        idx = CompassIndex(
            index_path=tmp_path / "compass167.hnsw",
            db_path=tmp_path / "tools167.db",
            embedder=Embedder(provider="hash"),
            vector_backend="numpy",
        )
        await idx.build_index(tools=tools, use_cache=False)

        gateway._compass_index = idx
        gateway._config = cfg
        gateway._startup_sync_done = True
        mgr = Mock()
        mgr.config = cfg
        mgr.is_backend_connected = Mock(return_value=True)
        mgr.get_tool_schema = Mock(return_value=None)
        gateway._backend_manager = mgr

        # 1. Previously missed dogfood query: must resolve to voice_dialogue / voice_speak (neither humor:mood_set nor voice:voice_status)
        r_voice = await gateway.compass(
            intent="read character lines out loud with natural broadcast loudness",
            top_k=3,
            min_confidence=0.05,
        )
        assert r_voice["matches"][0]["tool"] in {
            "voice:voice_dialogue",
            "voice:voice_speak",
        }

        # 2. Comedic punchline micro-timing -> humor:comic_timing
        r_timing = await gateway.compass(
            intent="adjust sarcastic pause micro-timing on a comedic punchline before sending directive to voice sidecar",
            top_k=3,
            min_confidence=0.05,
        )
        assert r_timing["matches"][0]["tool"] == "humor:comic_timing"

        # 3. Unreal 2.5D spatial pack diff -> world:diff_unreal_packs
        r_world_diff = await gateway.compass(
            intent="diff two Unreal Engine 2.5D spatial packs",
            top_k=3,
            min_confidence=0.05,
        )
        assert r_world_diff["matches"][0]["tool"] == "world:diff_unreal_packs"

        # 4. Storyboard quest pack diff -> storyboard:storyboard_diff
        r_story_diff = await gateway.compass(
            intent="diff two quest storyboard packs",
            top_k=3,
            min_confidence=0.05,
        )
        assert r_story_diff["matches"][0]["tool"] == "storyboard:storyboard_diff"

        # 5. Diagnostic health/status query -> voice:voice_status (meta guard lifts when query asks for health/status!)
        r_status = await gateway.compass(
            intent="check TTS voice engine health status",
            top_k=3,
            min_confidence=0.05,
        )
        assert r_status["matches"][0]["tool"] == "voice:voice_status"

    @pytest.mark.asyncio
    async def test_real_fleet_description_domain_and_duplicate_stem_dedup(
        self, tmp_path: Path
    ):
        """Regression lock for live sensor-humor@1.7.0 full-studio config + live
        voice-soundboard-mcp@1.3.0 / ai-jam-sessions@2.11.0 / ollama-intern-mcp@2.12.0:
        - `voice` puts 'table-reads' and 'loudness-normalized' in `description` (not `keywords`).
        - `voice:voice_dialogue` description mentions 'one line per speaker' (no 'loudness').
        - `jam:compare_balance` mentions 'loudness' and 'natural balance'.
        - `intern:ollama_artifact_read` has 'read' in Zone 1 tool name.
        - Query contains BOTH 'loud' and 'loudness' ('out loud ... broadcast loudness')
          plus stopwords 'out' and 'with' across 56 jam tools containing 'output'/'with'.
        """
        cfg = CompassConfig(
            backends={
                "voice": StdioBackend(
                    command="npx",
                    category="voice",
                    description=(
                        "Voice Soundboard: low-latency neural TTS table-reads, "
                        "ComedicVoiceDirective v2 synthesis, dialogue cues, and "
                        "-18 LUFS loudness-normalized playback."
                    ),
                    keywords=[
                        "tts",
                        "voice",
                        "speech",
                        "speak",
                        "dialogue",
                        "soundboard",
                        "prosody",
                        "narrate",
                    ],
                ),
                "jam": StdioBackend(
                    command="npx",
                    category="music",
                    description=(
                        "AI Jam Sessions (56 tools): piano, guitar & vocal synthesis, "
                        "109 annotated MIDI songs, SVG piano rolls, CQT PNG spectrograms, "
                        "and BS.1770-4 LUFS audio QA."
                    ),
                    keywords=[
                        "music",
                        "piano",
                        "guitar",
                        "midi",
                        "soundtrack",
                        "cue",
                        "spectrogram",
                        "lufs",
                        "singing",
                    ],
                ),
                "humor": StdioBackend(
                    command="npx",
                    category="creative",
                    description="Sensor Humor comedy sidekick across 6 inhabited characters.",
                    keywords=["humor", "comedy", "character", "prosody", "timing"],
                ),
                "intern": StdioBackend(
                    command="npx",
                    category="analysis",
                    description="Ollama Intern 44-tool local-LLM analysis pack.",
                    keywords=["intern", "ollama", "triage", "logs"],
                ),
            },
            embedding_provider="hash",
            hybrid_search=True,
            auto_sync=False,
        )

        tools: list[ToolDefinition] = [
            ToolDefinition(
                name="voice:voice_status",
                description="Get engine health and status. compact=true returns health and queue depth.",
                category="voice",
                server="voice",
            ),
            ToolDefinition(
                name="voice:voice_speak",
                description="Synthesize speech from text. Supports voice IDs or preset names.",
                category="voice",
                server="voice",
            ),
            ToolDefinition(
                name="voice:voice_dialogue",
                description=(
                    "Synthesize multi-speaker dialogue. Script format: one line per speaker as "
                    '"Name: text", with optional [pause 500ms] directives.'
                ),
                category="voice",
                server="voice",
                parameters={
                    "script": "string",
                    "speed": "Base speed multiplier for all lines",
                },
            ),
            ToolDefinition(
                name="jam:compare_balance",
                description=(
                    "Compare stem loudness balance and natural mix headroom with output diagnostics."
                ),
                category="music",
                server="jam",
            ),
            ToolDefinition(
                name="intern:ollama_artifact_read",
                description="Read a stored analysis artifact chunk with pagination.",
                category="analysis",
                server="intern",
            ),
        ]
        for i in range(55):
            tools.append(
                ToolDefinition(
                    name=f"jam:jam_helper_{i:02d}",
                    description=f"Music helper {i} with audio output and dropout metrics.",
                    category="music",
                    server="jam",
                )
            )
        for i in range(40):
            tools.append(
                ToolDefinition(
                    name=f"intern:intern_atom_{i:02d}",
                    description=f"Cognitive helper {i} with structured output.",
                    category="analysis",
                    server="intern",
                )
            )

        idx = CompassIndex(
            index_path=tmp_path / "real_fleet.hnsw",
            db_path=tmp_path / "real_fleet.db",
            embedder=Embedder(provider="hash"),
            vector_backend="numpy",
        )
        await idx.build_index(tools=tools, use_cache=False)

        gateway._compass_index = idx
        gateway._config = cfg
        gateway._startup_sync_done = True
        mgr = Mock()
        mgr.config = cfg
        mgr.is_backend_connected = Mock(return_value=True)
        mgr.get_tool_schema = Mock(return_value=None)
        gateway._backend_manager = mgr

        res = await gateway.compass(
            intent="read character lines out loud with natural broadcast loudness",
            top_k=3,
            min_confidence=0.05,
        )
        assert res["matches"][0]["tool"] == "voice:voice_dialogue"
        assert res["servers"][0]["server"] == "voice"


# =============================================================================
# 2. Asymmetric Query Prefix Discipline (BGE v1.5, Nomic, E5)
# =============================================================================


class TestAsymmetricPrefixes:
    def test_bge_v15_prefixes_queries_only_even_when_config_passed_empty_string(self):
        # Default None AND legacy `--embedder npu` "" both resolve to asymmetric BGE query prefix
        for qp in (None, ""):
            emb = Embedder(
                base_url="http://127.0.0.1:11491",
                model="bge-base-en-v1.5",
                provider="ollama",
                query_prefix=qp,
                document_prefix="",
            )
            assert emb._provider.apply_prefix("export dungeon to godot", "query") == (
                f"{BGE_QUERY_PREFIX}export dungeon to godot"
            )
            # No double-prefixing
            already = f"{BGE_QUERY_PREFIX}export dungeon to godot"
            assert emb._provider.apply_prefix(already, "query") == already
            # Indexed passages stay strictly unprefixed
            assert (
                emb._provider.apply_prefix("Tool: world:export_world", "document")
                == "Tool: world:export_world"
            )

    def test_nomic_and_e5_asymmetric_prefixes_without_double_prefixing(self):
        nomic = Embedder(model="nomic-embed-text", provider="ollama")
        assert (
            nomic._provider.apply_prefix("find file", "query")
            == f"{NOMIC_QUERY_PREFIX}find file"
        )
        assert (
            nomic._provider.apply_prefix(f"{NOMIC_QUERY_PREFIX}find file", "query")
            == f"{NOMIC_QUERY_PREFIX}find file"
        )
        assert (
            nomic._provider.apply_prefix("Tool: read_file", "document")
            == f"{NOMIC_DOCUMENT_PREFIX}Tool: read_file"
        )

        assert (
            format_for_embedding("hello", "intfloat/e5-base-v2", is_query=True)
            == "query: hello"
        )
        assert (
            format_for_embedding("hello", "intfloat/e5-base-v2", is_query=False)
            == "passage: hello"
        )


# =============================================================================
# 3. Bounded Parallel Semaphore(4) Connect & Fault Isolation
# =============================================================================


class TestParallelConnectAll:
    @pytest.mark.asyncio
    async def test_connect_all_parallel_semaphore_4_and_fault_isolation(
        self, monkeypatch
    ):
        cfg = CompassConfig(
            backends={f"srv{i}": StdioBackend(command="npx") for i in range(8)},
            sync_concurrency=4,
        )
        mgr = SimpleBackendManager(cfg)
        inflight = 0
        peak_inflight = 0

        async def _fake_connect_backend(name: str, timeout=None) -> bool:
            nonlocal inflight, peak_inflight
            inflight += 1
            peak_inflight = max(peak_inflight, inflight)
            try:
                await asyncio.sleep(0.12)
                if name == "srv5":
                    raise asyncio.TimeoutError("simulated cold timeout")
                return True
            finally:
                inflight -= 1

        monkeypatch.setattr(mgr, "connect_backend", _fake_connect_backend)

        t0 = time.perf_counter()
        results = await mgr.connect_all()
        elapsed = time.perf_counter() - t0

        # 8 servers x 0.12s = 0.96s serially; at Semaphore(4) -> 2 waves (~0.24s, well under 0.55s)
        assert elapsed < 0.55, f"expected parallel connect <0.55s, took {elapsed:.3f}s"
        assert peak_inflight == 4
        assert list(results.keys()) == [f"srv{i}" for i in range(8)]
        assert sum(1 for ok in results.values() if ok) == 7
        assert results["srv5"] is False


# =============================================================================
# 4. Cross-Shell BOM Sniffing, Prefix-Noise Guard & Pipe-Ready `init`
# =============================================================================


class TestCrossShellConfigEncodingsAndPipeInit:
    @pytest.mark.parametrize(
        "encoder",
        [
            lambda s: s.encode("utf-8"),
            lambda s: b"\xef\xbb\xbf" + s.encode("utf-8"),
            lambda s: b"\xff\xfe" + s.encode("utf-16-le"),
            lambda s: b"\xfe\xff" + s.encode("utf-16-be"),
        ],
    )
    def test_decode_config_bytes_and_from_file_support_utf8_and_utf16_boms(
        self, tmp_path: Path, encoder
    ):
        payload = {
            "embedding_provider": "hash",
            "sync_concurrency": 6,
            "backends": {
                "world": {
                    "type": "stdio",
                    "command": "npx",
                    "args": ["-y", "@world-forge/mcp"],
                    "description": "World Forge 2.5D → Godot/UE5",
                }
            },
        }
        raw = encoder(json.dumps(payload, ensure_ascii=False))
        decoded = decode_config_bytes(raw)
        assert decoded["sync_concurrency"] == 6

        cfg_file = tmp_path / "compass_config.json"
        cfg_file.write_bytes(raw)
        loaded = CompassConfig.from_file(cfg_file)
        assert loaded.sync_concurrency == 6
        assert "→" in loaded.backends["world"].description
        assert not cfg_file.with_suffix(".json.bak").exists()

    def test_decode_config_bytes_rejects_non_json_stderr_prefix_noise(self):
        contaminated = b'npm warn deprecated foo@1.0.0\n{"backends": {}}\n'
        with pytest.raises(CompassConfigError) as exc_info:
            decode_config_bytes(contaminated, source_label="<stdin>")
        assert exc_info.value.code == "CONFIG_NON_JSON_PREFIX"

    def test_cli_init_from_stdin_mode_alias_out_and_stdout(
        self, tmp_path: Path, monkeypatch, capsys
    ):
        # 1. `--mode` alias + `--stdout` emits clean JSON without writing disk
        rc_stdout = cli.main(
            ["init", "--mode", "dev-bench", "--embedder", "npu", "--stdout"]
        )
        assert rc_stdout == 0
        emitted = capsys.readouterr().out
        parsed = json.loads(emitted)
        assert set(parsed["backends"].keys()) == {"intern", "knowledge", "polyglot"}
        assert parsed["embedding_query_prefix"] == BGE_QUERY_PREFIX

        # 2. Pipe UTF-16 LE BOM stdin into `tool-compass init --from - --out <path>`
        utf16_stdin = b"\xff\xfe" + emitted.encode("utf-16-le")
        monkeypatch.setattr(
            "sys.stdin",
            io.TextIOWrapper(
                io.BytesIO(utf16_stdin), encoding="utf-8", errors="replace"
            ),
        )
        out_file = tmp_path / "piped_compass_config.json"
        rc_pipe = cli.main(
            [
                "init",
                "--from",
                "-",
                "--out",
                str(out_file),
                "--client",
                "antigravity",
                "--json",
            ]
        )
        assert rc_pipe == 0
        capsys.readouterr()
        # Written file is clean BOM-free UTF-8
        raw_written = out_file.read_bytes()
        assert not raw_written.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff"))
        reloaded = CompassConfig.from_file(out_file)
        assert set(reloaded.backends.keys()) == {"intern", "knowledge", "polyglot"}

    def test_to_public_dict_and_init_never_persist_secret_fields(
        self, tmp_path: Path, monkeypatch, capsys
    ):
        from config import HttpBackend, ImportBackend

        monkeypatch.setenv("TOOL_COMPASS_EMBEDDING_API_KEY", "dummy_env_embed_secret")
        monkeypatch.setenv("TOOL_COMPASS_GATEWAY_AUTH_TOKEN", "dummy_env_gw_secret")

        src_file = tmp_path / "with_cred.json"
        src_file.write_text(
            json.dumps(
                {
                    "embedding_provider": "openai-compatible",
                    "embedding_base_url": "http://user:dummy_url_secret@127.0.0.1:1234",
                    "embedding_api_key": "dummy_file_embed_secret",
                    "gateway_auth_token": "dummy_file_gw_secret",
                    "backends": {
                        "remote": {
                            "type": "http",
                            "url": "http://user:dummy_http_secret@127.0.0.1:8080/mcp",
                            "headers": {"Authorization": "Bearer dummy_hdr_secret"},
                        },
                        "inproc": {
                            "type": "import",
                            "module": "local_mod",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

        rc = cli.main(["init", "--from", str(src_file), "--stdout"])
        assert rc == 0
        out_txt = capsys.readouterr().out
        for forbidden in (
            "dummy_env_embed_secret",
            "dummy_env_gw_secret",
            "dummy_file_embed_secret",
            "dummy_file_gw_secret",
            "dummy_url_secret",
            "dummy_http_secret",
            "dummy_hdr_secret",
        ):
            assert forbidden not in out_txt
        parsed = json.loads(out_txt)
        assert parsed["embedding_api_key"] is None
        assert parsed["gateway_auth_token"] is None
        assert parsed["backends"]["remote"]["headers"] == {}

        # Preset init with TOOL_COMPASS_EMBEDDING_API_KEY set in env also omits secrets
        rc_preset = cli.main(
            ["init", "--preset", "minimal", "--embedder", "openai", "--stdout"]
        )
        assert rc_preset == 0
        preset_out = capsys.readouterr().out
        assert "dummy_env_embed_secret" not in preset_out
        assert "dummy_env_gw_secret" not in preset_out
        assert isinstance(
            CompassConfig.from_dict(parsed).backends["remote"], HttpBackend
        )
        assert isinstance(
            CompassConfig.from_dict(parsed).backends["inproc"], ImportBackend
        )
