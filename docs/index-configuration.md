# Index configuration, engine layout and retention

Status: development contract with installed regressions (`verify_configuration.py`, `verify_compaction.py`). Full acceptance, upgrade and release gates remain open.

## `qdrant.configure_index(index_name, settings)`

Owner-only. `settings` holds the keys to change. Each key is classified by its effect:

| Key | Classification | Effect |
| --- | --- | --- |
| `search` | `query_only` | Applied in place to the serving generation. No new generation. |
| `engine` | `reindex` | Builds a complete new generation from the ledger with the new native layout. The serving generation keeps answering until the existing atomic switch. Returns a `task_id` for `qdrant.await_task`. |
| `text`, `representations`, `payload` | rejected (`0A000`) if changed | Still require `drop_index` and `create_index`. Passing the current value is allowed. |

An identical request returns `unchanged`. While a build is active, an engine request equal to the pending layout returns `reindex_pending` with that build's `task_id`; any other engine request raises `55006`. A reindex has the same preconditions as `rebuild_index`: a trusted ready generation, completed backfill, active capture and no other build. `create_index` accepts the same `search` and `engine` keys.

### `search`

```json
{"exact": false, "hnsw_ef": 128, "acorn": true,
 "quantization": {"ignore": false, "rescore": true, "oversampling": 2.0}}
```

When omitted, every native stage stays exact, which was the only behavior before this setting existed. Approximate search only differs from exact search once Edge has built an HNSW index for a segment. Below Edge's indexing threshold, segments are scanned exactly regardless of `exact`.

### `engine`

```json
{"payload_memory": "cached",
 "vectors": {"dense": {
   "hnsw_config": {"m": 16, "ef_construct": 128},
   "quantization_config": {"scalar": {"type": "int8", "quantile": 0.99, "always_ram": true}},
   "datatype": "float16",
   "memory": "cached"}}}
```

Values use the published Edge 0.9.0 serde shapes. SQL checks the shape and bounds, and the helper deserializes the values into Edge types before it creates the generation's shard.

| Field | Accepted values |
| --- | --- |
| `hnsw_config` | `m`, `payload_m` ≤ 128; `ef_construct` 4..4096; `full_scan_threshold`; `max_indexing_threads` ≤ 16 |
| `quantization_config` | exactly one of `scalar` (`type: int8`, `quantile` 0.5..1), `product` (`compression` x4..x64), `binary` (`encoding`) |
| `datatype` | `float32`, `float16`. `uint8` is refused (`0A000`): Edge truncates each float32 component, and representation contracts have no integer 0..255 value class. |
| `memory` / `payload_memory` | `cold`, `cached`, `pinned` (payload: `cold`, `cached`) |

With `float16`, every stored component must lie within ±65504. A reindex to float16 checks the stored ready vectors first, and while the serving or a building generation stores a slot as float16, a model output outside that range is refused with `22023`.

Learned sparse representations accept only `memory`. The layout is fixed for a generation: the helper refuses a batch whose layout differs from the one its shard was created with. The building generation's layout replaces `settings.engine` and `index_catalog.engine_config` atomically at the switch.

## Idle optimization

Edge builds HNSW graphs, applies quantization and merges or vacuums segments only in its optimizer. After the supervisor has been idle for one second, the helper runs `optimize_with_budget` (2 CPU / 2 IO permits) for one shard that received a flushed write since its previous pass, then flushes it. Only generations with an explicit `engine.vectors` layout are optimized; an index without one keeps exact segment scans and never runs the optimizer. Edge 0.9.0 cannot interrupt a pass, so a request that arrives during a pass waits for it. A failed pass is reported on the helper's stderr; data remains served from the previous segments.

## Outbox retention

The outbox is both the delivery log and the key set a rebuild reads, so the newest event for every key is always kept. `qdrant.compact_index(index_name, limit)` (owner-only) and the idle dispatch path, at most once per 60 seconds per index, remove an event only when all of these hold:

- the serving epoch has acknowledged it;
- a newer event exists for the same key;
- no generation build is active for the index;
- it belongs to no live ticket.

Tickets verify exact membership. A ticket expires once every one of its events was acknowledged by the serving epoch and the last acknowledgement is older than `qdrant.ticket_retention_seconds` (default 3600). Expiry first marks the ticket, so awaiting it raises `22023` from then on; its events are then detached in batches bounded by `limit`, the empty ticket is deleted, and superseded unticketed events are removed by the rules above.

A pass holds a share lock on the index's catalog row. Delivery, ACK and generation dispatch take that row with `SKIP LOCKED`, so no batch for the index starts or is acknowledged during a pass, and a batch already in flight leaves the consumer `dirty`, which skips compaction. The idle path takes the row with `SKIP LOCKED` as well, so an open `drop_index` or management transaction is skipped rather than waited on, and it tries up to four due indexes so a not-ready index cannot starve the others. Errors and skip reasons are recorded in `qdrant_internal.outbox_compaction.last_error` and never interrupt dispatch. A retrying or quarantined consumer is not `ready`, so its outbox is not compacted and grows until delivery resumes; `index_status` reports `outbox_events`, `pending_events` and `oldest_pending_age_seconds`, and source writes are never throttled (see [bounded source-batch retries](p1-integration.md#bounded-source-batch-retries)).

## Not established

- Recall or latency of approximate search, quantization or reduced-precision storage on a real corpus.
- Changing text fields, representations or payload declarations in place.
- Interrupting a long optimization pass for an arriving query.
