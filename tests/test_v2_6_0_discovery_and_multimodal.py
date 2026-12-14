"""Comprehensive tests for Tool Compass v2.6.0 upgrades:

- DISC-03: Server-level intent & keyword metadata (`description`, `keywords`,
  `category` on Stdio/Http/ImportBackend), enriched `ToolDefinition` embeddings,
  domain categorization (`audio`, `translation`, `creative`, `testing`),
  multi-field `_lexical_search_fallback`, `compass_servers` MCP tool & CLI,
  and `servers` rollup + server-keyword rescue inside `compass()`.
- FAST-01: 2-hop inline schemas (`compass(..., include_schemas=True)` and
  `compass_inline_schemas_top_n`), plus batch `describe(tool_names=[...])`.
- MM-01: Native FastMCP `CallToolResult` multimodal passthrough (`ImageContent`,
  `AudioContent`, `EmbeddedResource`, `ResourceLink`) over `mcp.call_tool("execute")`
  without base64 duplication, while preserving dict return shape for direct Python callers.
- CLI-260: Curated `@mcptoolshop` studio presets (`jam-studio`, `creative-worlds`,
  `dev-bench`, `full-studio`), `--list-presets`, `--embedder npu|hash|openai-compatible`,
  `--client antigravity`, and `tool-compass servers`.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import cli
import gateway
from backend_client_simple import SimpleBackendConnection, _resolve_stdio_command
from config import CompassConfig, HttpBackend, ImportBackend, StdioBackend
from embedder import Embedder, HashEmbeddingProvider
from indexer import CompassIndex
from sync_manager import SyncManager
from tool_manifest import ToolDefinition


# =============================================================================
# 1. Config, ToolDefinition & SyncManager Server Metadata (DISC-03)
# =============================================================================


class TestBackendServerMetadataConfig:
    def test_backend_metadata_roundtrip_all_transports(self):
        cfg = CompassConfig(
            backends={
                "jam": StdioBackend(
                    command="npx",
                    args=["-y", "@mcptoolshop/ai-jam-sessions"],
                    description="  Music jam server  ",
                    keywords=["Music", "midi", "music", "  piano  ", ""],
                    category="  AUDIO ",
                ),
                "voice": HttpBackend(
                    url="http://127.0.0.1:11435/mcp",
                    description="Kokoro TTS soundboard",
                    keywords=["tts", "kokoro"],
                    category="audio",
                ),
                "local": ImportBackend(
                    module="my_mcp",
                    description="In-process tools",
                    keywords=["local"],
                    category="system",
                ),
            },
            compass_inline_schemas_top_n=3,
        )
        cfg.validate_and_clamp()
        assert cfg.backends["jam"].description == "Music jam server"
        # Case-insensitive dedup preserving first occurrence
        assert cfg.backends["jam"].keywords == ["Music", "midi", "piano"]
        assert cfg.backends["jam"].category == "audio"
        assert cfg.compass_inline_schemas_top_n == 3

        dumped = cfg.to_dict()
        restored = CompassConfig.from_dict(dumped)
        assert restored.to_dict() == dumped
        assert restored.backends["voice"].description == "Kokoro TTS soundboard"
        assert restored.backends["local"].keywords == ["local"]

    def test_invalid_backend_metadata_and_inline_n_clamped_safely(self):
        cfg = CompassConfig.from_dict(
            {
                "backends": {
                    "bad": {
                        "type": "stdio",
                        "command": "echo",
                        "description": 12345,
                        "keywords": "not-a-list",
                        "category": ["bad"],
                    }
                },
                "compass_inline_schemas_top_n": 99,
            }
        )
        assert cfg.backends["bad"].description == ""
        assert cfg.backends["bad"].keywords == []
        assert cfg.backends["bad"].category == ""
        assert cfg.compass_inline_schemas_top_n == 10


class TestManifestAndSyncMetadata:
    def test_embedding_text_preserves_legacy_when_meta_empty(self):
        base = ToolDefinition(
            name="srv:ping",
            description="Ping a host",
            category="system",
            server="srv",
        )
        assert "Server (" not in base.embedding_text()
        assert "Keywords:" not in base.embedding_text()

        enriched = ToolDefinition(
            name="jam:play_song",
            description="Play a song from the library",
            category="audio",
            server="jam",
            server_description="AI Jam Sessions MIDI & synthesis",
            keywords=["music", "midi", "piano"],
        )
        emb_txt = enriched.embedding_text()
        assert "Domain (jam): AI Jam Sessions MIDI & synthesis" in emb_txt
        assert "Keywords: music, midi, piano" in emb_txt

        # v2.6.3: passive meta tools (`*_status`, `*_health`, `*_list`, `*_info`)
        # deliberately omit server-wide keywords so terse status descriptions never
        # gain disproportionate L2 vector concentration on domain action queries.
        passive = ToolDefinition(
            name="voice:voice_status",
            description="Check voice engine health",
            category="system",
            server="voice",
            server_description="Voice soundboard TTS",
            keywords=["voice", "broadcast", "loudness"],
        )
        assert "Domain (" not in passive.embedding_text()
        assert "Keywords:" not in passive.embedding_text()

        roundtripped = ToolDefinition.from_dict(enriched.to_dict())
        assert roundtripped.server_description == enriched.server_description
        assert roundtripped.keywords == ["music", "midi", "piano"]

    def test_sync_manager_propagates_metadata_hash_and_modern_categories(
        self, tmp_path
    ):
        cfg = CompassConfig(
            backends={
                "jam": StdioBackend(
                    command="npx",
                    description="Music & MIDI server",
                    keywords=["midi", "piano"],
                    category="audio",
                ),
                "poly": StdioBackend(command="npx"),
                "story": StdioBackend(command="npx"),
                "qa": StdioBackend(command="npx"),
                "custom": StdioBackend(command="npx", category="custom_cat"),
            }
        )
        idx = Mock()
        idx.db = None
        mgr = Mock()
        sm = SyncManager(cfg, idx, mgr)

        fake_tools = [
            SimpleNamespace(
                name="render_spectrogram",
                qualified_name="jam:render_spectrogram",
                description="Render audio spectrogram PNG",
                server="jam",
                input_schema={
                    "type": "object",
                    "properties": {"song_id": {"type": "string"}},
                },
            ),
            SimpleNamespace(
                name="polyglot_readme",
                qualified_name="poly:polyglot_readme",
                description="Translate markdown into 7 locales",
                server="poly",
                input_schema={"type": "object", "properties": {}},
            ),
            SimpleNamespace(
                name="draft_scene",
                qualified_name="story:draft_scene",
                description="Write character dialogue beat",
                server="story",
                input_schema={"type": "object", "properties": {}},
            ),
            SimpleNamespace(
                name="shipcheck_gate",
                qualified_name="qa:shipcheck_gate",
                description="Run vitest release verification",
                server="qa",
                input_schema={"type": "object", "properties": {}},
            ),
            SimpleNamespace(
                name="do_widget",
                qualified_name="custom:do_widget",
                description="Opaque helper",
                server="custom",
                input_schema={"type": "object", "properties": {}},
            ),
        ]

        defs = sm._tool_infos_to_definitions(fake_tools)
        by_name = {d.name: d for d in defs}
        assert by_name["jam:render_spectrogram"].category == "audio"
        assert (
            by_name["jam:render_spectrogram"].server_description
            == "Music & MIDI server"
        )
        assert by_name["jam:render_spectrogram"].keywords == ["midi", "piano"]
        assert by_name["poly:polyglot_readme"].category == "translation"
        assert by_name["story:draft_scene"].category == "creative"
        assert by_name["qa:shipcheck_gate"].category == "testing"
        assert by_name["custom:do_widget"].category == "custom_cat"

        # Changing backend keywords/description changes the sync fingerprint
        h1 = sm._compute_tool_hash([fake_tools[0]], "jam")
        cfg.backends["jam"].keywords.append("guitar")
        h2 = sm._compute_tool_hash([fake_tools[0]], "jam")
        assert h1 != h2


# =============================================================================
# 2. Server Discovery by Intent/Keyword + 2-Hop Schemas + Batch Describe
# =============================================================================


@pytest.fixture
async def multi_server_env(tmp_path):
    """Build a real SQLite + Numpy/HNSW index with offline hash embedder across 3 studio servers."""
    cfg = CompassConfig(
        backends={
            "jam": StdioBackend(
                command="npx",
                description="AI Jam Sessions music practice, MIDI playback, piano/guitar/vocal synthesis, and spectrograms",
                keywords=[
                    "music",
                    "jam",
                    "midi",
                    "piano",
                    "guitar",
                    "chords",
                    "spectrogram",
                ],
                category="audio",
            ),
            "voice": StdioBackend(
                command="npx",
                description="Neural TTS voice soundboard (Kokoro/Piper), comedic prosody, -18 LUFS mastering",
                keywords=["voice", "tts", "kokoro", "prosody", "lufs", "speech"],
                category="audio",
            ),
            "intern": StdioBackend(
                command="npx",
                description="28-tool local-LLM bulk analysis server for incident, diff, and log triage",
                keywords=["intern", "incident", "diff", "triage", "logs"],
                category="analysis",
            ),
        },
        embedding_provider="hash",
        auto_sync=False,
    )
    emb = Embedder(provider="hash")
    idx = CompassIndex(
        index_path=tmp_path / "compass.hnsw",
        db_path=tmp_path / "tools.db",
        embedder=emb,
        vector_backend="numpy",
    )
    tools = [
        ToolDefinition(
            name="jam:play_song",
            description="Play a song from the music sheet library over MIDI or synth",
            category="audio",
            server="jam",
            parameters={"song_id": "string", "tempo": "number"},
            raw_schema={
                "type": "object",
                "properties": {
                    "song_id": {"type": "string"},
                    "tempo": {"type": "number"},
                },
                "required": ["song_id"],
            },
            server_description=cfg.backends["jam"].description,
            keywords=cfg.backends["jam"].keywords,
            is_core=True,
        ),
        ToolDefinition(
            name="jam:view_spectrogram",
            description="Render a PNG frequency spectrogram image for rendered audio",
            category="audio",
            server="jam",
            parameters={"song_id": "string"},
            raw_schema={
                "type": "object",
                "properties": {"song_id": {"type": "string"}},
                "required": ["song_id"],
            },
            server_description=cfg.backends["jam"].description,
            keywords=cfg.backends["jam"].keywords,
        ),
        ToolDefinition(
            name="voice:voice_speak",
            description="Synthesize spoken dialogue with Kokoro or Piper neural TTS",
            category="audio",
            server="voice",
            parameters={"text": "string", "voice": "string"},
            raw_schema={
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "voice": {"type": "string"},
                },
                "required": ["text"],
            },
            server_description=cfg.backends["voice"].description,
            keywords=cfg.backends["voice"].keywords,
            is_core=True,
        ),
        ToolDefinition(
            name="intern:incident_pack",
            description="Summarize error logs and stack traces into a structured incident brief",
            category="analysis",
            server="intern",
            parameters={"log_path": "string"},
            raw_schema={
                "type": "object",
                "properties": {"log_path": {"type": "string"}},
                "required": ["log_path"],
            },
            server_description=cfg.backends["intern"].description,
            keywords=cfg.backends["intern"].keywords,
            is_core=True,
        ),
    ]
    await idx.build_index(tools=tools, use_cache=False)

    gateway._compass_index = idx
    gateway._config = cfg
    gateway._startup_sync_done = True
    gateway._analytics = None
    mgr = Mock()
    mgr.config = cfg
    mgr.is_backend_connected = Mock(side_effect=lambda s: s == "jam")
    mgr.get_tool_schema = Mock(return_value=None)
    gateway._backend_manager = mgr
    gateway._health_state["ollama_available"] = True
    gateway._health_state["index_available"] = True
    return idx, cfg, mgr


class TestServerDiscoveryAndFastPath:
    @pytest.mark.asyncio
    async def test_compass_servers_finds_server_by_intent_and_keyword(
        self, multi_server_env
    ):
        # 1. Intent / domain keywords for music & MIDI -> jam ranks #1
        res_music = await gateway.compass_servers(query="midi piano chords music")
        assert res_music["servers"], "expected matching servers"
        assert res_music["servers"][0]["server"] == "jam"
        assert res_music["servers"][0]["connected"] is True
        assert res_music["servers"][0]["sample_tools"]

        # 2. TTS / prosody keywords -> voice ranks #1
        res_voice = await gateway.compass_servers(query="kokoro prosody tts")
        assert res_voice["servers"][0]["server"] == "voice"

        # 3. Unfiltered listing returns all 3 servers
        res_all = await gateway.compass_servers()
        assert res_all["total_servers"] == 3

        # 4. Category filter narrows cleanly
        res_analysis = await gateway.compass_servers(category="analysis")
        assert [s["server"] for s in res_analysis["servers"]] == ["intern"]

    @pytest.mark.asyncio
    async def test_compass_servers_cold_start_serves_configured_backends(self):
        cfg = CompassConfig(
            backends={
                "jam": StdioBackend(
                    command="npx",
                    description="AI Jam Sessions music server",
                    keywords=["midi", "piano"],
                    category="audio",
                )
            }
        )
        gateway._config = cfg
        gateway._compass_index = None

        async def _boom():
            raise RuntimeError("cold start")

        orig_get_index = gateway.get_index
        gateway.get_index = _boom
        try:
            res = await gateway.compass_servers(query="midi")
            assert res["degraded"] is True
            assert res["servers"][0]["server"] == "jam"
        finally:
            gateway.get_index = orig_get_index

    @pytest.mark.asyncio
    async def test_compass_includes_servers_rollup_and_2hop_inline_schemas(
        self, multi_server_env
    ):
        res = await gateway.compass(
            intent="spectrogram",
            top_k=3,
            min_confidence=0.1,
            include_schemas=True,
        )
        assert res["workflow"] == "compass(include_schemas=True) -> execute()"
        assert res["matches"], "expected matches for spectrogram"
        top = res["matches"][0]
        assert top["tool"] == "jam:view_spectrogram"
        assert "schema" in top
        assert top["schema"]["required"] == ["song_id"]
        assert "servers" in res
        assert res["servers"][0]["server"] == "jam"

    @pytest.mark.asyncio
    async def test_batch_describe_resolves_multiple_tools_and_not_found(
        self, multi_server_env
    ):
        batch = await gateway.describe(
            tool_names=["jam:play_song", "voice:voice_speak", "jam:nonexistent_tool"]
        )
        assert batch["count"] == 2
        described_names = [t["tool"] for t in batch["tools"]]
        assert described_names == ["jam:play_song", "voice:voice_speak"]
        assert len(batch["not_found"]) == 1
        assert batch["not_found"][0]["tool"] == "jam:nonexistent_tool"

        # Comma-separated string on tool_name also triggers batch mode
        comma_batch = await gateway.describe(
            tool_name="jam:play_song, intern:incident_pack"
        )
        assert comma_batch["count"] == 2


# =============================================================================
# 3. Multimodal MCP Content Passthrough (MM-01)
# =============================================================================


class TestMultimodalPassthrough:
    @pytest.mark.asyncio
    async def test_execute_emits_native_image_and_audio_blocks_over_fastmcp_wire(
        self, multi_server_env
    ):
        _idx, _cfg, mgr = multi_server_env
        fake_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        mgr.execute_tool = AsyncMock(
            return_value={
                "success": True,
                "result": f"[image: image/png ({len(fake_png_b64)} base64 chars)]",
                "content": [
                    {"type": "text", "text": "Rendered spectrogram for autumn-leaves"},
                    {
                        "type": "image",
                        "mimeType": "image/png",
                        "data": fake_png_b64,
                    },
                    {
                        "type": "audio",
                        "mimeType": "audio/wav",
                        "data": "UklGRg==",
                    },
                ],
            }
        )

        # 1. Direct Python call preserves dict contract
        direct = await gateway.execute(
            "jam:view_spectrogram", {"song_id": "autumn-leaves"}
        )
        assert isinstance(direct, dict)
        assert direct["success"] is True

        # 2. FastMCP wire call emits real ImageContent + AudioContent without duplicating base64 in JSON text
        wire_result = await gateway.mcp.call_tool(
            "execute",
            {
                "tool_name": "jam:view_spectrogram",
                "arguments": {"song_id": "autumn-leaves"},
            },
        )
        blocks = (
            wire_result.content if hasattr(wire_result, "content") else wire_result[0]
        )
        block_types = [getattr(b, "type", None) for b in blocks]
        assert "text" in block_types
        assert "image" in block_types
        assert "audio" in block_types

        text_json = blocks[0].text
        assert (
            fake_png_b64 not in text_json
        ), "base64 must not be duplicated in JSON text"
        parsed_meta = json.loads(text_json)
        assert parsed_meta["content"][1]["forwarded_as_mcp_block"] is True

        img_block = next(b for b in blocks if b.type == "image")
        assert img_block.data == fake_png_b64
        assert (
            getattr(img_block, "mimeType", None)
            or getattr(img_block, "mime_type", None)
        ) == "image/png"
        assert img_block.model_dump(by_alias=True)["mimeType"] == "image/png"

    @pytest.mark.asyncio
    async def test_stdio_call_tool_summarizes_multimodal_without_raw_dict_repr(self):
        conn = SimpleBackendConnection("jam", StdioBackend(command="node"))
        conn._connected = True
        conn._process = SimpleNamespace(returncode=None)
        big_b64 = "A" * 4096
        conn._send_request = AsyncMock(
            return_value={
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "content": [
                        {"type": "image", "mimeType": "image/png", "data": big_b64},
                        {
                            "type": "resource",
                            "resource": {
                                "uri": "jam://tab/1",
                                "mimeType": "text/plain",
                                "text": "e|---0---|",
                            },
                        },
                    ]
                },
            }
        )
        res = await conn.call_tool("view_spectrogram", {})
        assert res["success"] is True
        assert big_b64 not in res["result"]
        assert "[image: image/png (4096 base64 chars)]" in res["result"]
        assert "e|---0---|" in res["result"]


# =============================================================================
# 4. CLI Presets, Embedder Profiles, Antigravity Client & `servers` Subcommand
# =============================================================================


class TestCliPresetsAndServers:
    def test_list_presets_json_and_text(self, capsys):
        rc = cli.main(["init", "--list-presets", "--json"])
        assert rc == 0
        parsed = json.loads(capsys.readouterr().out)
        assert "jam-studio" in parsed["presets"]
        assert "full-studio" in parsed["presets"]
        assert "jam" in parsed["presets"]["jam-studio"]["servers"]

        rc_txt = cli.main(["--no-color", "init", "--list-presets"])
        assert rc_txt == 0
        assert "jam-studio" in capsys.readouterr().out

    def test_init_preset_npu_and_antigravity_client(
        self, tmp_path: Path, monkeypatch, capsys
    ):
        cfg_path = tmp_path / "compass_config.json"
        monkeypatch.setenv("TOOL_COMPASS_CONFIG", str(cfg_path))
        rc = cli.main(
            [
                "init",
                "--preset",
                "jam-studio",
                "--embedder",
                "npu",
                "--client",
                "antigravity",
                "--json",
            ]
        )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["preset"] == "jam-studio"
        assert out["embedder"] == "npu"
        assert out["client"] == "antigravity"
        assert "antigravity" in out["clients"]
        assert (
            out["clients"]["antigravity"]["mcpServers"]["tool-compass"]["command"]
            == "npx"
        )

        loaded = CompassConfig.from_file(cfg_path)
        assert set(loaded.backends.keys()) == {"jam", "voice", "humor"}
        assert loaded.ollama_url == "http://127.0.0.1:11491"
        assert loaded.embedding_model == "bge-base-en-v1.5"
        assert "music" in [k.lower() for k in loaded.backends["jam"].keywords]

    def test_cli_servers_subcommand_json_and_text(self, multi_server_env, capsys):
        rc = cli.main(["servers", "midi piano", "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["servers"][0]["server"] == "jam"

        rc_txt = cli.main(["--no-color", "servers", "kokoro"])
        assert rc_txt == 0
        txt_out = capsys.readouterr().out
        assert "voice" in txt_out

    def test_from_file_accepts_utf8_bom_and_non_ascii_descriptions(
        self, tmp_path: Path
    ):
        cfg_path = tmp_path / "compass_config.json"
        payload = {
            "embedding_provider": "hash",
            "backends": {
                "world": {
                    "type": "stdio",
                    "command": "npx",
                    "args": ["-y", "@world-forge/mcp"],
                    "description": "World Forge 2D/2.5D → 3× engine exporters",
                    "keywords": ["world", "godot", "unreal"],
                }
            },
        }
        # Simulate Windows PowerShell 5.1 `Set-Content -Encoding UTF8` (UTF-8 with BOM)
        cfg_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"))

        loaded = CompassConfig.from_file(cfg_path)
        assert loaded.embedding_provider == "hash"
        assert loaded.backends["world"].args == ["-y", "@world-forge/mcp"]
        assert "→" in loaded.backends["world"].description
        assert not cfg_path.with_suffix(".json.bak").exists()

    def test_studio_presets_use_verified_npm_entrypoints(
        self, tmp_path: Path, monkeypatch, capsys
    ):
        cfg_path = tmp_path / "full_compass_config.json"
        monkeypatch.setenv("TOOL_COMPASS_CONFIG", str(cfg_path))
        rc = cli.main(
            ["init", "--preset", "full-studio", "--embedder", "hash", "--json"]
        )
        assert rc == 0
        capsys.readouterr()

        loaded = CompassConfig.from_file(cfg_path)
        assert loaded.backends["world"].args == ["-y", "@world-forge/mcp"]
        assert loaded.backends["knowledge"].args == [
            "-y",
            "-p",
            "@mcptoolshop/repo-knowledge",
            "rk",
            "mcp",
        ]
        assert loaded.backends["jam"].args == [
            "-y",
            "-p",
            "@mcptoolshop/ai-jam-sessions",
            "ai-jam-sessions-mcp",
        ]
        assert loaded.backends["storyboard"].args == ["-y", "@storyboard-os/mcp"]
        assert loaded.backends["voice"].args == [
            "-y",
            "@mcptoolshop/voice-soundboard-mcp",
        ]
        assert loaded.backends["humor"].args == ["-y", "@mcptoolshop/sensor-humor"]
        assert loaded.backends["intern"].args == ["-y", "ollama-intern-mcp"]
        assert loaded.backends["polyglot"].args == ["-y", "@mcptoolshop/polyglot-mcp"]

    def test_cli_build_index_honors_hash_embedder_without_ollama(
        self, tmp_path: Path, monkeypatch
    ):
        cfg_path = tmp_path / "hash_config.json"
        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(
            json.dumps(
                {
                    "embedding_provider": "hash",
                    "ollama_url": "http://127.0.0.1:1",
                    "backends": {},
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("TOOL_COMPASS_CONFIG", str(cfg_path))
        monkeypatch.setenv("TOOL_COMPASS_DATA_DIR", str(data_dir))

        idx = cli._build_cli_index()
        assert isinstance(idx.embedder._provider, HashEmbeddingProvider)
        vec = asyncio.run(idx.embedder.embed("scaffold a starter RPG dungeon"))
        assert len(vec) > 0

    def test_windows_cmd_shim_resolution_preserves_exe_and_resolves_cmd(
        self, monkeypatch
    ):
        monkeypatch.setattr("backend_client_simple.sys.platform", "win32")
        monkeypatch.setattr(
            "backend_client_simple.shutil.which",
            lambda cmd, path=None: (
                r"C:\Program Files\nodejs\npx.CMD"
                if cmd == "npx"
                else (r"C:\Python312\python.EXE" if cmd == "python" else None)
            ),
        )
        assert (
            _resolve_stdio_command("npx", {"PATH": ""})
            == r"C:\Program Files\nodejs\npx.CMD"
        )
        # .exe commands and synthetic test commands stay untouched
        assert _resolve_stdio_command("python", {"PATH": ""}) == "python"
        assert _resolve_stdio_command("fake-test-bin", {"PATH": ""}) == "fake-test-bin"

    @pytest.mark.asyncio
    async def test_large_multi_server_fleet_does_not_starve_later_servers_by_insertion_order(
        self, tmp_path: Path
    ):
        cfg = CompassConfig(
            backends={
                "jam": StdioBackend(
                    command="npx",
                    description="AI Jam Sessions music practice and audio tools",
                    keywords=["music", "midi", "piano"],
                    category="audio",
                ),
                "world": StdioBackend(
                    command="npx",
                    description="World Forge 2D/2.5D RPG dungeon scaffolding and Godot/Unreal exporters",
                    keywords=["world", "dungeon", "godot", "unreal", "rpg"],
                    category="creative",
                ),
            },
            embedding_provider="hash",
            hybrid_search=True,
            auto_sync=False,
        )
        idx = CompassIndex(
            index_path=tmp_path / "fleet.hnsw",
            db_path=tmp_path / "fleet.db",
            embedder=Embedder(provider="hash"),
            vector_backend="numpy",
        )
        # Insert 65 jam tools FIRST (exceeding the legacy LIMIT 50 cutoff), then world:export_world
        tools = [
            ToolDefinition(
                name=f"jam:audio_helper_{i:02d}",
                description=f"Analyze a musical groove or panel layout helper {i}",
                category="audio",
                server="jam",
                server_description=cfg.backends["jam"].description,
                keywords=cfg.backends["jam"].keywords,
            )
            for i in range(65)
        ]
        tools.append(
            ToolDefinition(
                name="world:export_world",
                description="Export a validated RPG world layout bundle to Godot or Unreal",
                category="creative",
                server="world",
                raw_schema={
                    "type": "object",
                    "properties": {"target": {"type": "string"}},
                },
                server_description=cfg.backends["world"].description,
                keywords=cfg.backends["world"].keywords,
            )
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
            intent="turn a grid dungeon layout into a playable Godot or Unreal level bundle",
            top_k=3,
            min_confidence=0.05,
            include_schemas=True,
        )
        assert res["matches"], "expected matches across 66-tool index"
        assert res["matches"][0]["tool"] == "world:export_world"

    def test_audiobook_studio_preset_includes_audiobooker_and_voice(
        self, tmp_path: Path, monkeypatch, capsys
    ):
        cfg_path = tmp_path / "ab_compass_config.json"
        monkeypatch.setenv("TOOL_COMPASS_CONFIG", str(cfg_path))
        rc = cli.main(
            ["init", "--preset", "audiobook-studio", "--embedder", "npu", "--json"]
        )
        assert rc == 0
        capsys.readouterr()
        loaded = CompassConfig.from_file(cfg_path)
        assert "audiobooker" in loaded.backends
        assert loaded.backends["audiobooker"].command == "uvx"
        assert "loudness" in loaded.backends["voice"].keywords
