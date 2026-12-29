# tool-compass: how it works

Mapped at 2026-12-29 from commit fc1fe20 by Atlas 1.28.0.

## What this is

9 parts, mostly Python (52 files), JavaScript (4), shell (4), Astro (3), CSS (2) and TypeScript (2). Work enters through 8 doors; the busiest is CI, which reaches 6 parts. It publishes to PyPI, @mcptoolshop/tool-compass to npm, and a container image. It deploys a site to GitHub Pages. People run tool-compass and tool-compass-ui.

## What changed since 2026-12-14 (c49d8a1)

- site/ is now also read by tests/test_site_a11y.py.
- site/astro.config.mjs is now read by tests/test_site_a11y.py.
- site/package.json is now read by tests/test_site_a11y.py.
- And 5 more new writers and readers of places.
- 3 files added and 10 changed content, across 5 parts.

## What comes in

1. **CI.** On a pull request to main; on a push to main touching 17 paths; on a schedule (`0 9 * * 1`), Monday at 09:00 UTC; or by hand. Runs cli.py, docker-entrypoint.sh, gateway.py and 43 more; checks requirements.txt; packs LICENSE, README.md, _version.py and 15 more into an image. Except on a schedule or when run by hand, it also runs site/astro.config.mjs and site/src/.
2. **Publish.** When a tag matching `v*` is pushed; when a release is published; or by hand. Runs cli.py, docker-entrypoint.sh, gateway.py and 1 more; packs LICENSE, README.md, _version.py and 16 more into an image.
3. **Release.** When a tag matching `v*` is pushed; or by hand. Runs ui.py.
4. **Release Binaries.** When a release is published; on a `workflow_call` event; or by hand. Runs ui.py; builds cli.py.
5. **OpenSSF Scorecard.** On a `branch_protection_rule` event; on a schedule (`53 19 * * 1`), Monday at 19:53 UTC; or by hand. Runs no file this map can see.
6. **tool-compass** (a command people run, from npm/package.json). Runs npm/bin/tool-compass.js.
7. **tool-compass** (a command people run, from pyproject.toml). Runs cli.py.
8. **tool-compass-ui** (a command people run). Runs ui.py.

## What happens through CI

1. The workflow runs npm/test/ in npm, 4 files in the repository root, 4 files in scripts, and tests/ in tests; it checks requirements.txt in the repository root; it packs requirements/build-backend.txt and requirements/runtime.txt in requirements and 16 files in the repository root into an image.
   1. Inside gateway.py, `main` does, in order:
      1. `config.py` (6 steps)
      2. `backend_client_simple.py` (3 steps)
      3. `ToolDefinition`
      4. `resolve_runtime_hnsw_path`
      5. `resolve_runtime_tools_db_path`
      6. `Embedder`
      7. `indexer.py` (3 steps)
      8. `disconnect_all` (SimpleBackendManager)
      9. `resolve_runtime_hnsw_path`
      10. `resolve_runtime_tools_db_path`
   2. Or, when `isinstance(explicit, str) and explicit.strip()`, `main` does `redact_url_credentials` instead.
   3. Or, when `_is_ollama_embedding_provider(cfg)`, `main` does `redact_url_credentials` instead.
   4. Or, when `not tools`, `main` does `disconnect_all` (SimpleBackendManager) instead.
   5. `main` returns early 1 more way.
   6. Inside ui.py, `main` does, in order: `load_config`, `embedder.py` (3 steps), `load_config` and `embedder.py` (3 steps).
2. Except on a schedule or when run by hand, it also runs site/astro.config.mjs and site/src/.
3. It uploads coverage to Codecov.
4. It runs the pre-commit hooks.
5. It deploys the site on a push to main.

## Who reads the results

CI writes nothing this map can see.

## The other doors

**Publish** runs cli.py, docker-entrypoint.sh, gateway.py and 1 more, packs LICENSE, README.md, _version.py and 16 more into an image, and publishes to PyPI and a container image.

**Release** runs ui.py, publishes @mcptoolshop/tool-compass to npm, creates a GitHub release, and uploads artifacts/* to the release.

**Release Binaries** runs ui.py, creates a GitHub release, and builds cli.py into binaries for darwin-arm64, linux-x64 and win-x64 and uploads them to the release.

**OpenSSF Scorecard** runs no file this map can see and uploads a SARIF report to code scanning.

**tool-compass** (a command people run, from npm/package.json) runs npm/bin/tool-compass.js.

**tool-compass** (a command people run, from pyproject.toml) runs cli.py.

**tool-compass-ui** (a command people run) runs ui.py.

## What breaks what

- **the repository root** is imported only from tests, by 1 part (tests), and sits on the path of 6 doors.
- **npm** is imported by no other part and sits on the path of 2 doors.
- **requirements** is imported by no other part and sits on the path of 2 doors.
- **scripts** is imported only from tests, by 1 part (tests), and sits on the path of 1 door.

## What tends to change together

- **cli.py** and **config.py** changed together in 6 of 10 commits, inside the repository root.
- **backend_client_simple.py** and **gateway.py** changed together in 7 of 13 commits, inside the repository root.
- **cli.py** and **site/src/site-config.ts** changed together in 5 of 10 commits, though neither part imports the other.
- **config.py** and **sync_manager.py** changed together in 4 of 8 commits, inside the repository root.

Confidence is low: fewer than 25 source files reach 10 revisions in the window.

Window: 180 days; a pair counts from 3 shared commits, since 2 source files reach 10 revisions; the floor rises to 10 when 25 do.

## What no test touches

Every code part is touched by at least one test.

npm is tested only by its package's own test script, which a workflow runs.

## Written but never read

Every written place has a reader.

## Helpers that look duplicated

No two parts export a helper that looks alike.

## Generated, never hand-edited

- **npm/bin/tool-compass.js** has a block written by scripts/sync-version.mjs.
- **npm/package.json** has a block written by scripts/sync-version.mjs.

## Hand-authored

People write .github/, requirements/ and site/. The data in assets/ and docs/ is written by no code this map names; 13 writes with paths built at run time may land here.

## Where to start

.github/workflows/ci.yml → cli.py → gateway.py → config.py → tool_manifest.py

Read those in order to follow one pull request end to end.

Beside the path, cli.py also calls indexer.py and embedder.py. Beside the path, gateway.py also calls backend_client_simple.py, indexer.py and embedder.py.

## What this map cannot see

- 13 writes and 4 reads use paths built at run time and are not named here.
- 7 writes and 38 reads go to a path their caller passes, not to this repository.
- 1 write and 1 read go to the directory the command is run in (.config/, AppData/ and Library/), the home directory (.config/, AppData/, Library/ and 1 more place) or a path their caller passes, not to this repository.
- 1 read goes to the directory the command is run in or a path its caller passes, not to this repository.
- There are a docker-compose.yml and a fly.toml that no workflow runs; what deploys from them does so from outside this repository, and is not on this page.
- Statistics confidence is low: fewer than 25 source files reach 10 revisions in the window.

Regenerate with `npx --yes @dogfood-lab/atlas map`.
