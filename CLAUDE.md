# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

pg_qdrant is a PostgreSQL 17 extension (Rust + pgrx 0.19.3) that embeds the Qdrant Edge engine (`qdrant-edge` 0.9.0) to provide BM25, vector (dense/sparse/token MaxSim) and hybrid search over ordinary PostgreSQL tables through SQL. PostgreSQL is the source of truth; the Edge index is an asynchronously updated, rebuildable projection. It is still in early development and has no product release. Development is staged P0–P5, and `docs/acceptance.md` and `docs/capabilities.md` define what counts as done.

Target: self-hosted PostgreSQL 17 on Linux x86_64 only. Real builds and tests run inside Linux Docker containers. On this Windows host, only the standalone `edge-probe` crate and the Python script tests run natively.

## Commands

Toolchain is pinned in `rust-toolchain.toml` (Rust 1.99.0). Always pass `--locked`. The workspace `default-members` is only `edge-probe`.

**Inner dev loop (use this while implementing).** `scripts/dev.py` automatically uses the dedicated E-drive WSL2 Ubuntu 24.04 distro (`pgq-dev`, native PG17 + Rust 1.99 + `lld`, zero Docker Desktop overhead) when present on Windows, with `--backend docker` as fallback.

```sh
python scripts/dev.py status                      # active backend, toolchain and memory
python scripts/dev.py run --fast outbox models    # rsync + build + fast /dev/shm selective SQL
python scripts/dev.py test --fast tokens fusion   # rsync + selective SQL without rebuilding Rust
python scripts/dev.py build --ext-only            # rebuild extension/SQL only (skip helper)
python scripts/dev.py build --helper-only         # rebuild helper only (skip pgrx)
python scripts/dev.py build --release             # optimized build (thin LTO, helper x86-64-v3)
python scripts/dev.py test                        # full verify_p1 (fsync=on on /tmp)
python scripts/dev.py unit                        # check_contracts + all Linux scripts/tests
python scripts/dev.py cargo test -p pg-qdrant-protocol
python scripts/dev.py ci --profile static         # run local_ci.py via on-demand WSL docker-ce
python scripts/dev.py sh                          # interactive Linux shell in /src
```

SQL group names come from `FEATURE_MODULES` in `crates/pg_qdrant/tests/verify_p1.py`, plus `core`, `faults`, `fixtures`, `generations`, `restart`, `abandoned`, `retirements`, `logical_restore` and `physical_restore`. Prerequisite groups are added automatically. Selective runs without `core`/`faults`/`restart` skip the 110 MB `docs` fixture; `--fast` runs the disposable cluster on `/dev/shm` (dev-only, never used in CI). The uninstall/reinstall block only runs in a full run.

```sh
# Standalone engine probe (no PostgreSQL needed)
cargo check --locked -p pg-qdrant-edge-probe
cargo test  --locked -p pg-qdrant-edge-probe -- --test-threads=1
cargo test  --locked -p pg-qdrant-edge-probe --test lexical -- --test-threads=1   # single test file (crates/edge-probe/tests/*.rs)

# Extension (Linux, needs PG17 headers, libclang, cargo-pgrx 0.19.3)
cargo build --locked -p pg_qdrant --no-default-features --features pg17

# Contract/ledger checks + Python unit tests (fast, run before committing docs or pin changes)
python scripts/check_contracts.py
python -m unittest discover -s scripts/tests -p 'test_*.py'
python -m unittest scripts.tests.test_local_ci          # single Python test module

# Local CI (act + Docker Linux containers; GitHub-hosted CI is disabled)
python scripts/local_ci.py                     # full: required before merge/release
python scripts/local_ci.py --profile static    # contracts, Python tests, release-gate refusal
python scripts/local_ci.py --profile engine    # images, engine, SQL, faults, disk, OOM
python scripts/local_ci.py --profile ledger
```

- The CI step registry is `ci/steps.json`. Both the act workflow (`ci/verify.yml`, intentionally outside `.github/workflows`) and `scripts/verify.py` read it. Logs and evidence go to `artifacts/local-ci/<run>/`.
- Passing a subset profile never counts as full CI or acceptance. Missing, skipped or cancelled gates are not passes.
- `local_ci.py` snapshots tracked plus non-ignored files and hashes them. A dirty tree is flagged as such.
- Docker builds go through `scripts/retry_snapshot_build.py docker build ...`, which allows bounded retries for transport failures only.

Installed SQL integration tests run inside the Dockerfile.p0 images as a non-root user against a disposable cluster:
- `crates/pg_qdrant/tests/run-p0.sh`
- `run-p1.sh`, which runs `verify_p1.py`
- `run-faults.sh`, which needs `--build-arg P0_FAULTS=1`
- The managed-helper image is built with `--build-arg P0_HELPER=1`.

`verify_p1.py` imports and calls each `verify_<feature>.py` module's `run(...)`. A new feature suite is a module plus an entry in `FEATURE_MODULES`; `PGQ_VERIFY_ONLY` selects groups.

Build knobs in `Dockerfile.p0`: `PGQ_PROFILE` (release default, or debug), `PGQ_HELPER_CPU` (x86-64-v3 for the helper only; the extension stays generic and checks CPUID before spawning the helper), `PGQ_RUN_TESTS` and `PGQ_BUILD_JOBS`. The helper builds in its own `target/helper` directory. See `docs/build-cache.md`.

## Architecture

The Cargo workspace has four crates:

- **`crates/pg_qdrant`**: the pgrx extension.
  - `sql/*.sql` holds the installed schema. Public API lives in the `qdrant` schema (`create_index`, `index_status`, `search`, `track_changes`/`await_changes`, ...), and all ledger objects live in `qdrant_internal`.
  - A per-database background worker (`worker.rs`) is the supervisor. It owns queue admission, deadlines and the Unix-socket protocol (`ipc.rs`), and launches the managed helper (`helper.rs`, `helper_child.rs`).
  - Phase-specific logic sits in `p1_lifecycle.rs`, `p2_query.rs` (query admission), `p3_operations.rs` and `recheck.rs` (source/permission rechecks).
- **`crates/pg_qdrant-helper`**: a separately exec'ed process that owns the Edge shard.
  - `source.rs` applies source reconciliation and Edge writes; it is the largest file.
  - `storage.rs` handles generations and storage epochs.
  - The `lexical_*` modules cover candidates, synonyms, suggestions, snippets and syntax.
  - The helper is installed beside PostgreSQL. SQL can never choose the executable.
- **`crates/pg_qdrant-protocol`**: the shared supervisor↔helper message types, budgets, payload filters, formula scoring and advanced query shapes.
- **`crates/edge-probe`**: the P0 feasibility harness against the pinned Edge API: persistence, faults, OOM, CPU policy and API inventory.

Data flow (ADR 0005, `docs/p1-integration.md`):
1. Triggers capture source-table changes into a transactional ledger. The ledger tracks typed keys (bigint/uuid/text), stable allocated point IDs, SHA-256 content fingerprints and TRUNCATE tombstones.
2. Initial backfill is a bounded online scan of 32 rows per transaction, using NOWAIT locks.
3. The worker selects an exact committed event set and marks it dirty.
4. The helper reconciles against current source state, explicitly deletes obsolete point IDs, and flushes Edge.
5. The flush returns a receipt bound to generation, storage epoch, consumer and exact event membership. Only a matching receipt allows a PostgreSQL ACK; a max-event-ID watermark never does.
6. Recovery rebuilds from the ledger into a new generation. Loading Edge alone never makes an unclean generation ready.

Read `docs/adr/` (0001–0006) for the binding decisions: the embedded engine boundary, lexical gap strategy, durability and recovery, the P0 go/no-go, ledger integration, and query-local lexical. Per-feature contracts live in `docs/*.md` (`dense-representations.md`, `hybrid-search.md`, `lexical-matching.md`, `search-pages.md`, ...). `experiments/` holds isolated probes (a Tantivy workspace with its own lockfile, and a p1-ledger fixture) that are not part of the extension graph.

## Repo-specific rules

- **Dependency pins are enforced by `scripts/check_contracts.py`.** Direct deps must use exact `=` versions and match lockfile checksums and `docs/dependency-*.json`. pgrx and cargo-pgrx move together. The toolchain version must be exact and must match the baseline, and `qdrant-client` is forbidden. Changing `Cargo.lock` invalidates the recorded graph hashes, so update the docs/evidence JSON alongside it.
- **Scope ledgers are enforced too.** `docs/capabilities.md` must contain exactly 54 capability IDs (F01–F20, V01–V08, Q01–Q14, L01–L12). Every capability needs exactly one primary work item in `docs/work-items.json`, and completed items need evidence.
- **Docs are evidence-bounded.** Status claims cite a specific revision and run (`docs/evidence/*.json`) and state what they do *not* establish. Never advance a "passed/supported" claim without new run evidence for the exact source. `scripts/check_release_gate.py` must keep rejecting the example draft attestation.
- Native/OS pins (digest-pinned Ubuntu snapshot, PGDG archives) live in `Dockerfile.p0`. Byte budgets for caches and images are in `docs/build-cache.md`.
- Commit messages follow Conventional Commits (`feat:`, `fix(ci):`, `test:`, `docs:`, `perf:`).
- `.planning/` and `.local-notes/` are untracked design/research notes (via `.git/info/exclude`); `artifacts/` is git-ignored CI output.
