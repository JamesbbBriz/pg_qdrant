# Native build reuse and capacity

The native Docker build copies Cargo manifests, the lockfile, the pinned Rust
toolchain and crate inputs before compilation. Repository documentation and
top-level Python verification tools are copied afterwards. Crate-local test
scripts remain part of the crate inputs. A documentation-only change
therefore reuses the compiled native layer. Cargo's target and registry caches
survive source changes through locked BuildKit cache mounts. Cargo still checks
compiler version, flags, features, profiles and dependency fingerprints.

The mutable target cache never enters a running PostgreSQL process. Existing
native CPU/fault probes use immutable artifacts copied into their test image.
Only the runtime binaries and all Edge C-object/pgrx audit directories are
exported, with a two-GiB admission limit and per-file checksums. Cargo dependency
archives and completed test executables stay in the bounded target cache.
The target path links to that immutable copy; moving it between image layers
would duplicate large debug artifacts in the exported image.
Post-build dependency auditing uses the same registry mount. An immutable copy
of registry sources and archives supports offline license notice collection.
Dependencies and the PostgreSQL exception boundary retain their existing pins
and panic semantics until a candidate completes compatibility qualification.

All supported local launchers use one OS-held run lock and the same local cache
root. `PGQ_CACHE_ROOT` can select another dedicated local directory. Do not place
the cache inside a source checkout. Its mounted runner path is `/pgq-cache`.

| Resource | Default budget | Retention and refusal |
| --- | --- | --- |
| Dedicated BuildKit cache | 24 GiB; 2 GiB reserved; 40 GiB free-space target | Pinned BuildKit 0.34.0, project builder only; GC plus explicit pre/post-build prune and measurement |
| Saved local OCI inputs | 16 GiB, 16 entries | Exact image/manifest identities, every blob checksum, LRU; active input contexts protected |
| Compressed source snapshots | 2 GiB, 32 entries | SHA-256 manifests and archive receipts; dirty/failed inputs pinned; verified completed source views retired |
| Registered images and explicit image pins | 80 GiB conservative full-image sum | Prefer two passed families and one failed family; older eligible families can retire to satisfy bytes; latest family, pins and container references protected |
| Local evidence | 8 GiB admission threshold | Preserve failures/logs/receipts; refuse another invocation when full |
| Failed-cluster diagnostic archive | 512 MiB compressed, 8 GiB uncompressed, 90-second transfer deadline | Gzip/raw-stream hashes and all tar bodies verified before exact-container retirement; incomplete exports retain the original |

BuildKit GC is periodic, not a filesystem quota. Busy cache records can exceed
its target during a build. Pre/post-build checks reject unresolved excess.
The host launcher also samples free space every second and cancels its owned
workload when the host reserve is reached. Heavy jobs retain 10 GiB on evidence
and cache filesystems and 40 GiB on the detected Docker/repository backing drive.
`PGQ_DOCKER_STORAGE_PATH` identifies a relocated Docker backing directory when
automatic discovery does not cover it. Periodic cancellation cannot guarantee
zero overshoot or protect against an unrelated process filling the disk.

Legacy unregistered images, the shared default builder, business containers,
database volumes and historical evidence are not automatic deletion targets.
The image budget counts shared layers conservatively more than once; it does
not report physically reclaimed bytes. A pinned or referenced resource that
prevents admission is retained and the next build fails visibly.

Preview and measurement launchers record whether they added a reuse pin under
the shared run lock. After successful diagnostic retirement they release that
temporary pin with their exact alias. A pre-existing manual pin stays protected;
failed diagnostic retirement keeps the pin for recovery. Completed reuse does
not permanently protect every historical product image.

Inspect or trim a cache under the run lock:

```sh
python scripts/ci_cache.py status --bucket snapshots
python scripts/ci_cache.py status --bucket oci
python scripts/ci_cache.py trim --bucket oci
python scripts/ci_images.py status
```

After reviewing a protected snapshot, release only its exact key with
`python scripts/ci_cache.py unpin --key <sha256>`. Restore a retained snapshot
into an empty directory with
`python scripts/ci_cache.py restore --manifest <ci-input.json> --destination <empty-directory>`.
Unknown files, interrupted writes, changed hashes and links stop automated
retirement for review. No global Docker prune or force removal is used.

Package-preview diagnostics include the verified archives and their expanded
installation tree. Their complete export uses gzip with a 512 MiB compressed
limit and a separate 2 GiB raw limit; every member and the gzip stream are
verified before retiring the archive container. Other artifact export limits
remain unchanged.

For an exact failed run whose raw cluster exceeds the default diagnostic limit,
review its retained resources, then retry `scripts/ci_resources.py` with
`--failed-cluster-gib 16` or `32`. Compressed output remains limited to 512 MiB;
the explicit retry allows at most 32 GiB of raw data and a 180-second transfer
deadline. Archive validation follows the transfer and remains byte-bounded. It does
not change normal launcher limits or turn the failed test into a pass.

## Compiler measurement

`python scripts/local_ci.py --profile compiler_benchmark --compiler <candidate>`
runs the independent measurement profile through local act. Candidates are
locked in `ci/compiler-candidates.json`: LLVM 1.96, LLVM 1.99, a dated nightly
parallel frontend, and the same dated nightly with Cranelift. The existing
`pg-qdrant-build-tools:1.96` image supplies the native baseline; its exact image
ID is recorded, and derived compiler inputs are saved and hash-verified locally.

Each candidate runs two empty-target builds, two unchanged builds, a README
change and one declared protocol-source change, then installed P0 SQL.
Compiler measurement does not repeat the full transaction/recovery workload for
every candidate. Reports explicitly leave qualification pending. The selected
configuration must pass all 37 product gates, including P1 transactions and
native crash/storage/OOM recovery, before becoming the qualified default.
Timings include cache checks; complete Cargo/BuildKit logs separately record the
native build layer and distinguish compiler work from layer reuse. Intermediate
measurements use cache-only output; only the final image is loaded for SQL tests.
Empty-target repetitions share registry downloads.
Candidate compiler installation is recorded separately from native timings.
`cargo_build_seconds` sums Cargo's completed build durations in the native RUN;
it includes compilation/linking but excludes the subsequent test executables.
`compile_install_seconds` retains the RUN timestamp of the final extension
installation and includes earlier tests and probes. The full native-layer and
wall times also include auditing, export or cache maintenance as applicable.
Compare native recipe and crate
input hashes before comparing compiler timings; later audit/export changes can
change total wall time without changing compiler work.
The compiler probe requires panic unwinding across a callback, destructor cleanup
and native SIMD before the full Edge build. Unsupported candidates fail; no
abort-only workaround is permitted. Measurements are diagnostic evidence and
cannot replace the complete 37-gate product regression or formal acceptance.

Select a default only after measuring compatible candidates on the same source,
CPU/memory budget and lockfile. Compiler feedback (`cargo check`), native code
generation, linking and runtime test time are different workloads; a faster
code generator need not be the fastest end-to-end configuration.

## Measured default

The local comparison selects LLVM Rust `1.99.0` with panic unwinding. All three
LLVM candidates built the same source at `e9d3907` with two CPUs, eight GiB and
two Cargo jobs. The [measurement record](evidence/compiler-comparison.json)
binds exact source, dependency, image and log hashes. The selected native
configuration at `46389c1` passed the separate 37-gate local regression
`ea765ff365066519`, including 196 installed P1 checks and 15 crash cuts.
The installed package preview `b5371ebdf40310ee` passed four checks with native
code at `46389c1` and packaging tools at `1337587`. The record keeps those
identities separate from the earlier compiler timings and later retention
changes. Formal P1-P5 acceptance and release support remain open.

| Compiler | Cold Cargo build median, two trials | Cargo build after one Rust edit | Unchanged build wall median |
| --- | ---: | ---: | ---: |
| LLVM 1.96.0 | 258.15 s | 11.95 s | 8.75 s |
| LLVM 1.99.0 | 250.70 s | 11.18 s | 8.34 s |
| LLVM nightly-2026-10-11, `-Zthreads=2` | 294.39 s | 10.90 s | 9.60 s |

The single edited-source trial differs by only 0.28 seconds between 1.99 and
the dated nightly, while 1.99 has the lower cold-build median. This supports
the practical default selection; it does not establish a universal fastest
compiler or a statistically conclusive edited-source winner. No third-party
crates recompiled after the declared protocol edit. Unchanged and README-only
builds reused the native layer.

The dated Cranelift preview failed the actual callback-unwinding probe with
exit 101 and is not selected. No panic-abort workaround is used. The workspace
minimum Rust version remains 1.96; historical evidence retains its original
compiler and does not qualify the new default automatically.

## Build profiles and parallelism

The measurements above used two CPUs, eight GiB and two Cargo jobs with debug
binaries. The current defaults raise throughput within the 9 GiB WSL budget:

| Setting | Value |
| --- | --- |
| Dedicated builder `pg-qdrant-bounded-v2` | 8 CPUs, 7 GiB memory and swap |
| `CARGO_BUILD_JOBS` (`PGQ_BUILD_JOBS`) | 4 (default; bounds peak rustc RSS within the 7 GiB builder) |
| Shipped and CI binaries (`PGQ_PROFILE`) | `release`: `opt-level=3`, thin LTO, one codegen unit, unwind |
| Helper CPU target (`PGQ_HELPER_CPU`) | `x86-64-v3`, in its own `target/helper` directory; the extension stays generic |
| In-image test chain (`PGQ_RUN_TESTS`) | `1` on `engine_base_image`; `delta` on `engine_fault_image` (fault-only unit tests); `0` on derived helper images that require the tested base/fault images |
| Dev profile dependencies | `opt-level=2`, compiled once and cached |

The builder rename invalidates the previous builder's cache, and the target
cache id moved to `pgq-rust-1.99-pg17-pgrx0.19.3-v2`. SQL verification scripts
are copied after compilation, so editing only `crates/pg_qdrant/tests` reuses
the native layer. The development loop in `scripts/dev.py` keeps one container
with incremental compilation and named-volume caches; it shares the local CI
run lock so the two never compete for memory, and it produces no CI evidence.
