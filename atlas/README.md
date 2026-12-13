# tool-compass: how it works

Mapped at 2026-12-13 from commit 1b08ac2 by Atlas 1.28.0.

## What this is

9 parts, mostly Python (50 files), JavaScript (4), shell (4), CSS (2), TypeScript (2) and Astro (1). Work enters through 8 doors; the busiest is CI, which reaches 6 parts. It publishes to PyPI, @mcptoolshop/tool-compass to npm, and a container image. It deploys a site to GitHub Pages. People run tool-compass and tool-compass-ui.

## What changed since 2026-12-13 (351ce51)

- db/chains.hnsw is now written by chain_indexer.py.
- db/compass_analytics.db is now written by chain_indexer.py, config.py and sync_manager.py.
- db/ is now read by pyproject.toml.
- In cli.py, `main` gained a step, `load_config`, before `Embedder`.
- In cli.py, `main` gained a step, `Embedder`, before `CompassIndex`.
- In cli.py, `main` gained a step, `CompassIndex`, before `_lexical_search_fallback`.
- And 4 more changes to the order of work.
- db/chains.backend is new and belongs to no part, so atlas check fails on it against the previous map.
- db/chains.dim is new and belongs to no part, so atlas check fails on it against the previous map.
- 2 files added and 12 changed content, across 6 parts.

## What comes in

1. **CI.** On a pull request to main; on a push to main touching 17 paths; on a schedule (`0 9 * * 1`), Monday at 09:00 UTC; or by hand. Runs cli.py, docker-entrypoint.sh, gateway.py and 41 more; checks requirements.txt; packs LICENSE, README.md, _version.py and 15 more into an image. Except on a schedule or when run by hand, it also runs site/astro.config.mjs and site/src/.
2. **Publish.** When a tag matching `v*` is pushed; when a release is published; or by hand. Runs cli.py, docker-entrypoint.sh, gateway.py and 1 more; packs LICENSE, README.md, _version.py and 16 more into an image.
3. **Release.** When a tag matching `v*` is pushed; or by hand. Runs ui.py.
4. **Release Binaries.** When a release is published; on a `workflow_call` event; or by hand. Runs ui.py; builds cli.py.
5. **OpenSSF Scorecard.** On a `branch_protection_rule` event; on a schedule (`53 19 * * 1`), Monday at 19:53 UTC; or by hand. Runs no file this map can see.
6. **tool-compass** (a command people run, from npm/package.json). Runs npm/bin/tool-compass.js.
7. **tool-compass** (a command people run, from pyproject.toml). Runs cli.py.
8. **tool-compass-ui** (a command people run). Runs ui.py.

## What happens through CI

1. The workflow runs npm/test/ in npm, 4 files in the repository root, 4 files in scripts, and tests/ in tests; it checks requirements.txt in the repository root; it packs requirements/build-backend.txt and requirements/runtime.txt in requirements and 16 files in the repository root into an image.
   1. Inside gateway.py, `main` does, in order: `config.py` (6 steps), `backend_client_simple.py` (3 steps), `ToolDefinition`, `Embedder`, `indexer.py` (3 steps), `disconnect_all` (SimpleBackendManager) and `indexer.py` (3 steps).
   2. Or, when `isinstance(explicit, str) and explicit.strip()`, `main` does `redact_url_credentials` instead.
   3. Or, when `_is_ollama_embedding_provider(cfg)`, `main` does `redact_url_credentials` instead.
   4. Or, when `not tools`, `main` does `disconnect_all` (SimpleBackendManager) instead.
   5. `main` returns early 1 more way.
   6. Inside ui.py, `main` does, in order: `load_config`, `embedder.py` (3 steps), `load_config` and `embedder.py` (3 steps).
2. Except on a schedule or when run by hand, it also runs site/astro.config.mjs and site/src/.
3. It writes to db/chains.hnsw and db/compass_analytics.db, which are not tracked.
4. It uploads coverage to Codecov.
5. It runs the pre-commit hooks.
6. It deploys the site on a push to main.

## Who reads the results

CI writes only to db/chains.hnsw and db/compass_analytics.db, which are not tracked.

## The other doors

**Publish** runs cli.py, docker-entrypoint.sh, gateway.py and 1 more, packs LICENSE, README.md, _version.py and 16 more into an image, writes to db/chains.hnsw and db/compass_analytics.db, which are not tracked, and publishes to PyPI and a container image.

**Release** runs ui.py, writes to db/chains.hnsw and db/compass_analytics.db, which are not tracked, publishes @mcptoolshop/tool-compass to npm, creates a GitHub release, and uploads artifacts/* to the release.

**Release Binaries** runs ui.py, writes to db/chains.hnsw and db/compass_analytics.db, which are not tracked, creates a GitHub release, and builds cli.py into binaries for darwin-arm64, linux-x64 and win-x64 and uploads them to the release.

**OpenSSF Scorecard** runs no file this map can see and uploads a SARIF report to code scanning.

**tool-compass** (a command people run, from npm/package.json) runs npm/bin/tool-compass.js.

**tool-compass** (a command people run, from pyproject.toml) runs cli.py and writes to db/chains.hnsw and db/compass_analytics.db, which are not tracked.

**tool-compass-ui** (a command people run) runs ui.py and writes to db/chains.hnsw and db/compass_analytics.db, which are not tracked.

## What breaks what

- **the repository root** is imported only from tests, by 1 part (tests), and sits on the path of 6 doors.
- **npm** is imported by no other part and sits on the path of 2 doors.
- **requirements** is imported by no other part and sits on the path of 2 doors.
- **scripts** is imported only from tests, by 1 part (tests), and sits on the path of 1 door.

## What tends to change together

- **backend_client_simple.py** and **gateway.py** changed together in 5 of 10 commits, inside the repository root.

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

People write .github/, requirements/ and site/. The data in assets/ and docs/ is written by no code this map names; 11 writes with paths built at run time may land here.

## Where to start

.github/workflows/ci.yml → cli.py → gateway.py → config.py → tool_manifest.py

Read those in order to follow one pull request end to end.

Beside the path, cli.py also calls embedder.py, indexer.py, backend_client_simple.py and sync_manager.py. Beside the path, gateway.py also calls backend_client_simple.py, embedder.py and indexer.py.

## What this map cannot see

- 11 writes and 4 reads use paths built at run time and are not named here.
- 4 writes go to places this repository does not track, so they are not listed as generated.
- 5 writes and 37 reads go to a path their caller passes, not to this repository.
- 1 read goes to the directory the command is run in or a path its caller passes, not to this repository.
- There are a docker-compose.yml and a fly.toml that no workflow runs; what deploys from them does so from outside this repository, and is not on this page.
- 2 files belong to no part: db/chains.backend and db/chains.dim.
- Statistics confidence is low: fewer than 25 source files reach 10 revisions in the window.

Regenerate with `npx --yes @dogfood-lab/atlas map`.
