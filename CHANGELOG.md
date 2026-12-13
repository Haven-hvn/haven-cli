# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

## [Unreleased]

### Changed
- **js-runtime**: migrate `js-services/` and Python JS runtime discovery from
  Deno to Node.js (`>= 22.6.0`, `--experimental-strip-types`), eliminating the
  Deno `supportsStreamingFetchBody()` false negative (`FilOzone/synapse-sdk#1218`)
  that buffered full CAR pieces in RAM before PUT and caused OOM kills on
  memory-constrained hosts. Removed `js-services/deno.json`, ported all
  `js-services/*.ts` and `*_test.ts` modules from `Deno.*` / `npm:` specifiers
  to Node built-ins (`node:fs`, `node:stream`, `node:process`, `node:test`),
  and updated `Dockerfile`, `install.sh`, and `haven_cli.js_runtime.discovery`
  to require Node.js 22.6+ and `js-services/node_modules`.
- **deps**: upgrade the js-services Synapse stack — `@filoz/synapse-sdk`
  3.0.1 → 3.2.0, `@filoz/synapse-core` 0.11.1 → 0.13.1, `filecoin-pin`
  2.3.0 (deno.json) / 2.4.0 (package.json) → 3.0.0 in both `deno.json` and
  `package.json`. npm/deno `overrides` force filecoin-pin's nested
  `synapse-core ^0.12` / `synapse-sdk ^3.1` onto the single 0.13.1 / 3.2.0.
  Upstream breaking changes reviewed and not used here: core 0.12 removed
  piece merkle/fr32/sizing exports, core 0.13 regenerated ABIs, filecoin-pin
  3.0 encryption-v2. The wrapper's used APIs (`initializeSynapse`,
  `executeUpload`, `checkUploadReadiness`, payments funding/planning,
  unixfs CAR builder, `tryFrom`/`downloadStream`/resolvers, SP/chains) are
  unchanged in the new versions.

### Removed
- **TUI**: removed the broken Terminal User Interface — the `haven_tui`
  package, `haven_cli/tui`, the `haven tui` command, the `haven-tui`
  entry point/launcher, the `[tui]` extra (textual, plotille, tomli) and
  its tests. The download progress tracker used by the YouTube and
  BitTorrent plugins moved to `haven_cli.services.download_tracker`.

### Added
- **Chemistry-rule stage waste**: every stage now deletes its byproduct
  at the terminal point where its successor exists, instead of waiting
  for end-of-pipeline cleanup (still state-based, never age/TTL, and
  only when `cleanup_enabled` opted in; Tier 1 dedup inputs are never
  touched). Download-complete removes the torrent entry and stops
  seeding (qBittorrent/Transmission `release()`, files kept for import;
  internal client already did this); encrypt-complete wastes the
  original plaintext; upload-verified wastes `.encrypted`/`.meta`/
  `.AI.json` (or the plaintext when encryption was off), and terminal
  upload failure wastes `.encrypted`/`.meta` while keeping the original
  for re-encrypt; repin wastes its downloaded ciphertext on every
  outcome. The cleanup step remains as backstop.

### Added
- **Reputation-driven high replication**: raise `synapse_copies` (e.g. 15)
  to reliably reach that many distinct, 206-verified providers. Providers
  are picked by weighted-random reputation from all registered providers
  (`synapse.listProviders`, ~1h cache, parallel ping + range preflight),
  always with explicit `providerIds`; initial batch over-provisions +20%.
  A SQLite scorecard (`<data_dir>/reputation.db`) tracks commit/206/health
  outcomes with quarantine backoff (1h → 24h → 7d) and ~10% exploration;
  `provider_datasets` keeps one data set per provider and a copies table
  feeds the daemon health loop, which re-verifies every copy and marks
  dead providers. Top-up uses one batched multi-provider upload per
  round (SP-to-SP pull for secondaries). Results report `targetCopies`, `committedCopies`,
  `rangeCapableCopyCount`, `failedProviders`, and `degraded`; below the
  new `synapse_min_copies` the upload fails early. New override:
  `synapse_exclude_provider_ids` (`synapse_provider_ids` stays a pin).

### Changed
- **O(1) replication containment (interim, pending upstream streaming
  CAR)**: top-up now issues one batched multi-provider `synapse.upload`
  per round (`upload_batch`) instead of one upload per provider, so CAR
  builds and client uploads stay constant in copy count and secondaries
  are reached via SP-to-SP pull. Upstream temp CARs are routed to a
  dedicated dir (`synapse_car_temp_dir`, default `<data_dir>/car-tmp`,
  `HAVEN_CAR_TEMP_DIR`) swept at daemon startup -- any CAR predating the
  process is provably orphaned -- and disposal failures are logged
  instead of swallowed. Cleanup now also deletes the `.AI.json`
  byproduct at its terminal point, reports `files_failed`/`partial`
  instead of silent success, and uses per-run (not shared) state.
  Fixed `create_batched_pipeline` silently ignoring `cleanup_enabled`.
- `synapse_copies` / `synapse_min_copies` now default to **1** (top-up is
  a no-op until an operator raises copies), replacing the previous
  default of 2 below.
- **Multi-source uploads for foc-cache retrieval**: `synapse_copies` at 2
  lands every piece on two *distinct* PDP providers,
  letting the Android `foc-cache` multi-provider engine stripe HTTP Range
  reads across both (~2.6x vs one SP in the Calibration benchmark). Multi-copy
  uploads reuse one live data set per distinct provider
  (`resolveReuseDataSetIds`, epoch set first) so each provider's fixed lockup
  is paid once; otherwise SDK selection creates the missing sets and funding
  budgets their lockups. Set `synapse_copies = 1` for the old single-source shape.

### Added
- Post-commit Range probe (`probeRangeCapability`, `Range: bytes=0-0` → 206)
  on every copy; upload results now report `rangeCapable` per copy plus
  `distinctProviderCount` / `rangeCapableCopyCount` (also on
  `FocUploadVerification`), with a warning when fewer than two copies can
  serve multi-source retrieval.
- **Prowlarr plugin** (`ProwlarrPlugin`, `docs/prowlarr.md`): scheduled saved
  searches across any Prowlarr indexers (typed parameters, id/name/tag
  selection, filters, sorting, dedupe, paging). Releases are acquired by
  direct fetch, Prowlarr download proxy, built-in libtorrent, qBittorrent,
  Transmission, SABnzbd, NZBGet, or a Prowlarr grab plus watch directory.
  Pending downloads, retry backoff and permanent-failure tracking persist
  across runs.
- `haven prowlarr` commands: `status`, `indexers`, `search`, `searches`,
  `preview`, `pending`, `retry`, `schedule`.
- `haven jobs create --option KEY=VALUE` / `--options-json` for per-job
  plugin and pipeline options.
- Generic-file pipeline path (opt-in via `generic_files_enabled`): non-A/V
  files are ingested without ffprobe/pHash, skip VLM, keep sha256 dedup, and
  sync to `haven.image.full` / `haven.text.full` / `haven.file.full`.
  ARKIV_FORMAT 2.1.0 (additive).
- Per-record Arkiv options: `arkiv_expires_in` / `arkiv_expiration_weeks`,
  `arkiv_grp`, `arkiv_payload_extra`.
- Plugin API: `discover_sources_for(options)`, multi-file `ArchiveResult`
  (`metadata["output_paths"]`), opt-in `supports_concurrent_archive`.

### Fixed
- Saving config no longer fails on list or table values inside
  `[[plugins.settings.*.*]]` rows.

### Fixed
- **Batch sync singleton dedup parity** (`BATCH_SYNC_REMEDIATION_PLAN.md`
  Phases 1–3). The accumulator and arkiv-sync code paths now produce the
  correct entity for `len == 1` flushes. Previously a daemon flushing a
  single re-archived item created a duplicate Arkiv entity instead of
  updating the existing one.
  - **Phase 1**: `BatchAccumulator.add()` now always sets `_ready`. The
    previous implementation only signaled when the buffer reached
    `batch_size`, so a `flush()` waiting on an empty buffer for a single
    incoming `add()` would time out instead of returning the item. Worst-
    case singleton latency was ~2× `flush_timeout`.
  - **Phase 2**: `haven upload file` no longer routes through the batched
    pipeline. The CLI is one-shot by construction, so a 1-item batch
    served no amortization purpose and additionally lost
    `find_existing_entity()` dedup. The default `SyncStep` (which calls
    `sync_context()`) handles N=1 correctly.
  - **Phase 3**: `ArkivSyncClient.batch_sync_contexts()` now short-
    circuits to `sync_context()` when called with exactly one context,
    restoring dedup parity for daemon flush-timeout boundaries and
    shutdown drains.

### Changed
- **JS bridge upgraded to `@filoz/synapse-core` 0.11.0** (`js-services/deno.json`,
  `js-services/package.json`, `js-services/package-lock.json`). Direct core usage
  now resolves provider piece URLs with 0.11.0's `serviceURLJoin` fix (keeps
  path-prefixed provider URLs), uses `SP.isReachable` for provider probes, and
  downloads FOC pieces through `Piece.downloadStream` so bytes are PieceCID-
  validated and size-capped before the file is kept. `filecoin-pin` 2.x and
  `@filoz/synapse-sdk` 2.x still pin core `^0.10.0`, so their runtime path keeps
  a nested 0.10.3; bump those when filecoin-pin publishes a core-0.11-compatible
  release.
- **`batch_sync_flush_timeout` default raised from 30 s → 18000 s (30 min)**
  (`BATCH_SYNC_REMEDIATION_PLAN.md` Phase 4b). Typical Haven ingest cadence
  is 1–6 minutes per item (yt-dlp + VLM + encryption + Filecoin upload),
  so the old 30 s default forced the accumulator to time out into
  singletons every cycle and the size-based trigger never fired. New
  default lets a steady-ingest daemon actually amortize entity creation
  over real batches; the timeout becomes a latency cap rather than the
  primary flush mechanism. **If you depend on near-realtime Arkiv
  visibility, set `HAVEN_BATCH_SYNC_FLUSH_TIMEOUT=30` (or any other
  value) explicitly.** See `docs/BATCH_SYNC_TUNING.md` for per-workload
  presets.
- **`batch_sync_enabled` no longer affects `haven upload file`.** The
  setting now only controls the daemon (`haven daemon`) and scheduled
  jobs (`haven jobs run`). One-shot CLI uploads always sync inline. The
  `haven config init` wizard prompt has been updated to reflect this.

### Added
- **Configurable `flush_timeout` and `max_pending` end-to-end**
  (`BATCH_SYNC_REMEDIATION_PLAN.md` Phase 4). `create_batched_pipeline()`
  now accepts `flush_timeout` and `max_pending` parameters; daemon and
  `haven jobs` call sites now read all three batch-sync knobs from
  `PipelineConfig` and thread them into the accumulator. Previously the
  declared `HAVEN_BATCH_SYNC_FLUSH_TIMEOUT` and
  `HAVEN_BATCH_SYNC_MAX_PENDING` env vars were silently ignored.
- **`haven config init` now prompts for `batch_sync_max_pending`** and
  links to `docs/BATCH_SYNC_TUNING.md` from the batch-sync section.
- **Tier 1 pre-upload deduplication.** `IngestStep` now hashes
  the source file with SHA-256 and looks the result up in the local
  catalog before any expensive downstream work (encrypt, VLM analyze,
  Filecoin upload, Arkiv sync). On a hit, every downstream step
  short-circuits via context skip flags, avoiding 2–15 minutes of
  redundant Filecoin upload (and possibly hours of VLM analysis) per
  re-archive on the slow-hardware target.
  - New indexed `videos.original_hash` column (SHA-256 hex).
  - In-place `ALTER TABLE` shim in `database/connection.py:create_tables()`
    so existing databases pick up the new column on next startup.
  - New `VideoRepository.get_by_original_hash()` lookup.
  - New `--no-dedup` / `--force` flag on `haven upload` to bypass
    dedup intentionally.
  - See `docs/BATCH_SYNC_TIER1_PREUPLOAD_DEDUP.md` for the design.

## [0.1.0] - 2026-02-08

### Features

#### TUI (Terminal User Interface)
- Real-time pipeline visualization with live updates
- Support for YouTube and BitTorrent downloads
- Stage-specific progress indicators (download, analyze, encrypt, upload, sync)
- ASCII speed graphs showing download/upload speeds over time
- Video detail view with full pipeline history
- Filter and search capabilities for videos
- Batch operations (retry, remove, export)
- Pipeline analytics dashboard with statistics
- Event log viewer for monitoring system events
- Vim-style keyboard navigation (j/k, g/G, / for search, etc.)

#### Core Functionality
- Event-driven real-time updates using SSE
- Unified download progress interface
- Repository pattern for data access
- Table-based database design
- Thread-safe state management
- Metrics collection and aggregation

### Technical

#### Architecture
- Modular plugin system for archivers
- Configuration system with TOML support
- Repository pattern for database access
- Event-driven architecture for real-time updates
- Refresh strategy with configurable intervals

#### Database
- SQLAlchemy ORM for database operations
- Repository pattern implementation
- Support for SQLite and PostgreSQL

#### Testing
- Comprehensive test suite with pytest
- Unit tests for all core components
- Integration tests for TUI components
- E2E tests for critical user flows

### Dependencies
- Python 3.11+
- Textual >= 0.40.0 (TUI framework)
- Plotille >= 4.0.0 (ASCII graphs)
- Typer >= 0.21.0 (CLI framework)
- Rich >= 14.0.0 (terminal formatting)
- SQLAlchemy >= 2.0.0 (ORM)

---

## Release Notes

### Installation

```bash
pip install haven-cli
```

To use the TUI:
```bash
pip install "haven-cli[tui]"
haven-tui
```

### Documentation

- [User Guide](docs/user-guide.md)
- [TUI User Guide](docs/tui-user-guide.md)
- [Configuration](docs/configuration.md)
- [Keyboard Shortcuts](docs/keyboard-shortcuts.md)
