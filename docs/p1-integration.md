# Installed source-to-Edge integration

Status: installed Linux PG17 integration tests pass locally; full P1/P2 and
release acceptance remain open. Full exact-revision local act CI is required;
subset or development-probe success cannot satisfy it.
[ADR 0005](adr/0005-p1-ledger-integration.md) records consolidation
of the two earlier capture branches.

The managed-helper build installs the canonical ledger via `CREATE EXTENSION`.
It currently admits one non-null text column (at most 65,536 UTF-8 bytes per row)
and a bigint, UUID or text primary
key on an ordinary permanent heap table. [Declared dense BYOV](dense-representations.md)
adds fixed-generation named vectors through ordinary source-table updates.
[Declared learned sparse BYOV](sparse-representations.md) uses independent vocabulary
and IDF contracts, including native BM25/sparse RRF and DBSF.
[Declared token-vector BYOV](token-representations.md) adds bounded native MaxSim
and lexical/dense/sparse candidate reranking with an explicit candidate domain.
Multiple text fields, RLS,
partitions and alternative table access methods remain unimplemented. These
requirements remain in the formal acceptance contract.

```sql
CREATE EXTENSION pg_qdrant;
CREATE TABLE documents (id bigint PRIMARY KEY, body text NOT NULL);
INSERT INTO documents VALUES (1, 'transaction recovery');
SELECT qdrant.create_index('documents', 'documents', 'id',
                          '{"text":{"fields":["body"]}}');
-- Commit registration and inspect the asynchronous build:
SELECT qdrant.index_status('documents');
BEGIN;
UPDATE documents SET body = 'reliable transaction recovery' WHERE id = 1;
SELECT qdrant.track_changes('documents'); -- retain the returned UUID
COMMIT;
-- In a new READ COMMITTED transaction:
-- SELECT qdrant.await_changes('<returned UUID>', 5000);
SELECT d.id, h.score
FROM qdrant.search('documents', 'recovery') h
JOIN documents d ON d.id = h.source_key::bigint
ORDER BY h.rank;
```

Capture precedes a bounded online scan of 32 source rows per transaction, using
primary-key ordering and row locks. Source table/row locks use NOWAIT; conflict
rolls back the scan batch without advancing its cursor, then retries. A locked
first key cannot starve another index's committed event set.
Catalog changes use non-key update locks,
so a long source transaction's foreign-key references do not block consumption
of another key's committed events. Existing tombstones and newer identities
are never overwritten by backfill. Registration has no 1,000-row limit.

The worker selects a committed exact event set and commits dirty state before
native work. The helper applies current-source reconciliation and explicitly
deletes obsolete point IDs. Explicit successful Edge flush returns a receipt
bound to generation, storage epoch, consumer and exact event membership. Only
a matching receipt permits PostgreSQL ACK. Caller deadlines do not release a
running native operation's owner.

Source dispatch materializes pending work before checking source bindings. An
idle index therefore avoids repeating catalog, trigger and event-history
validation on each poll; selected pending sources still pass the same capture
gate. The installed regression measures actual function calls with a positive
control and requires zero binding validations and unchanged consumer state for
an idle dispatch. This does not establish a latency or memory guarantee.

Helper replacement rotates storage epoch, preserves dirty directories, and
replays retained PostgreSQL events into a fresh shard. It uses a fresh random
execution identity rather than PID equality as its fence.
Readiness checks compare this identity with the live supervisor, including
catalog rows temporarily skipped during management.
Every retained event is reconciled with the current identity. Old deletes cannot remove a new point;
old upserts cannot resurrect old incarnations. Readiness stays false until
backfill and reconciliation complete. Event retention, storage bounds and
garbage collection are open operating gates.

Consumer transactions hold the extension object lock while using installed
functions. Catalog key-share locks protect consumer-state insertion against
concurrent index deletion without blocking unrelated non-key source updates.
Rows locked for management are skipped and retried; an in-flight receipt for
such a row is left unacknowledged and may be replayed after rollback.
Uninstalled consumers remain dormant; reinstalling creates new generations.
After a [logical source restore](logical-source-restore.md), explicit
re-registration can replace a strictly recognized orphan capture pair under
the source DDL lock. Private readiness and old tickets are never imported.
Declared model guards are matched strictly; restored BYOV columns remain stale
until current encoding inputs are submitted under the fresh source identities.

Tickets seal previously unsealed events in the current transaction. Later
writes require another ticket. Own uncommitted waits fail. Timeout returns
`durable=false`; cancellation raises a PostgreSQL error. Empty tickets still
require a validated generation. A historical ACK does not authorize serving a
later dirty generation. ALTER TABLE, ALTER TRIGGER and source/trigger drops
invalidate capture persistently; re-enabling a trigger does not repair missed
changes. Source writes remain possible in degraded state; drop and register
the index again to reconstruct it. The conservative policy also invalidates
benign source table alterations. The tested persistence fence is process-crash flush
ordering, not power-loss, PITR or replication support.

The current permission domain is the registered source owner and effective
roles inheriting that owner, with complete table and indexed-column SELECT.
Ordinary writers need no ledger access. Search rejects RLS and joins hits to
real source rows, checking incarnation, revision and source SHA-256. Candidate
underfill remains possible; candidate counts are not exact match counts.
Search pins the catalog binding and source relation across native execution,
uses NOWAIT for conflicting management locks, and repeats permission and DDL
checks before exposing source rows. A concurrent RLS change waits for the
in-flight search and makes subsequent searches fail closed.
Native candidate responses fetch only identity/version fields, keeping long
source bodies out of IPC; excerpts are read from the authorized source JOIN.

BM25 uses the pinned multilingual tokenizer, no stemming or stopwords,
lowercase, disabled extra ASCII folding and average length 16. The tokenizer
still performs its own lossy multilingual normalization. This fixed configuration is
not a validated language quality policy. [Native candidate matching](lexical-matching.md)
adds bounded term/phrase and distinct token/whole-key prefixes across recall
and reranking branches. Full lexical quality, configurable analyzers and
advanced APIs remain separate implementation gates.

A source batch receipt is acknowledged only when its generation, storage
epoch and consumer match and the consumer is `dirty`. A receipt that names only
events already acknowledged by that exact consumer is discarded unchanged. It
cannot move an in-flight consumer back to `building`, because that would also
discard the genuine receipt of the in-flight batch. `ack_batch` trusts its
caller for event membership and has no PUBLIC execute grant. A forged receipt for unflushed events is therefore outside the
tested boundary.

The adversarial installed suite (`verify_adversarial.py`, group `adversarial`)
adds the following cases on fresh tables:

- User trigger failures roll back capture, tickets and source rows. Covered
  triggers are BEFORE ROW, AFTER ROW firing after `qdrant_p1_rows`, AFTER
  STATEMENT with a transition table, a failing COPY row and a DEFERRABLE
  INITIALLY DEFERRED constraint trigger that fails at COMMIT. The trigger
  reports that capture had already written its event before the failure. A
  ticket printed before the failed COMMIT is unknown afterwards. A trapped
  subtransaction error keeps only the surviving write. The index stays ready
  and the next valid write is delivered.
- Superuser-forged duplicate receipts do not change consumer or ACK rows,
  whether the consumer is ready or has another batch in flight.
  Previous-storage-epoch receipts, captured before a helper SIGKILL, and
  wrong-generation receipts cannot acknowledge an in-flight event.
- ALTER TABLE ADD COLUMN, ALTER COLUMN TYPE, TRUNCATE and DROP TABLE are queued
  behind a row lock that pauses an online backfill after its first 32-row
  batch. Unrelated delivery stays durable while the DDL waits. ALTER degrades
  capture, search fails with 55000, the backfill stops and later writes are
  not captured. Re-registration rebuilds after ADD COLUMN and is rejected
  (0A000) after the type change. TRUNCATE tombstones the 32 backfilled keys.
  The cursor then completes without reviving truncated rows or overwriting the
  reinserted identities. DROP reports `source_exists=false`.
- With the helper stopped, one key goes through insert, update, delete,
  reinsert and update. The transaction that commits last holds the lowest
  event ID. After resume, Edge holds exactly the current incarnation's point.
  Its payload incarnation, fingerprint and revision match `source_state`.
  Obsolete point IDs and old text are absent from native candidates.

The suite does not cover power loss, concurrent DDL without a paused backfill,
or model-output races. It also does not cover receipts arriving from a real
second helper process.

Run `crates/pg_qdrant/tests/run-p1.sh` against the installed helper build.
`experiments/p1-ledger/run.sh` preserves the original independent transaction
regressions. The full local act pipeline also runs the installed source-to-search and crash
integration. Remaining model kinds/migration, comprehensive DDL, storage/OOM faults, upgrade/rollback,
quality, resource limits and public packaging still require acceptance.

The dedicated storage fixture fills a 384 MiB tmpfs hosting only Edge indexes;
PostgreSQL WAL, source tables and IPC remain on another device. Native I/O
failure or mapped-page SIGBUS must leave events unacknowledged. After capacity
is released, helper replacement (or explicit supervisor restart after budget
exhaustion) reconstructs a fresh storage epoch and proves exact-ticket durability
and source search. Failed directories are retained. This is a bounded process
recovery test; public recovery tasks and comprehensive capacity management remain
open. The guarded kernel OOM fixture additionally checks pending delete/key-reuse
events across helper replacement; kernel victim attribution remains required.

Same-contract asynchronous rebuild tasks now construct, catch up and switch a
separate native generation; see [generation lifecycle](p3-resource-generation.md)
for precise receipts, long-transaction fencing, cleanup and remaining limits.
This does not repair invalidated source capture or migrate model/analyzer contracts.

Index removal returns a committed cleanup task rather than equating catalog
deletion with native storage deletion. Rollback performs no native retirement;
replacement owners verify persisted exact epoch/consumer bindings and retirement
receipts. Missing or mismatched bindings preserve uncertain storage and report
failure. Await the returned
task before uninstalling. See the generation lifecycle for the full boundary.

After a native transport failure, the supervisor checks its current connection
before claiming another source batch. A cleared connection cannot receive work
based on an earlier readiness snapshot. The installed fault regression queues
two indexes, verifies that the PostgreSQL supervisor survives native owner
replacement, and checks both exact durable tickets and current-only search.
Committed removal cleans both prior and current epochs only with their exact
persisted ownership and task receipts; an owner change alone is not uncertainty.

### Bounded source-batch retries

A failed source batch (engine error, invalid receipt or transport loss) starts
or extends a per-index failure streak. The streak is marked by the leading
event ID of the batch that started it (0 for an event-less backfill step). A
later failure extends it when the failing batch still contains that marker;
otherwise it starts a new streak.

- Below `qdrant_internal.consumer_retry_limit()` (3) the consumer returns to
  `building` with `next_retry_at` 1 s, then 4 s, later. The same storage epoch
  is retried. Every event is reconciled against current source state, so an
  unflushed partial attempt is overwritten point by point. Other indexes keep
  their dispatch turn during the backoff.
- The third failure of one streak quarantines the consumer: state `failed`,
  `last_error` kept, no further dispatch.
- The streak ends when a receipt containing the marker is acknowledged, or
  when the consumer catches up. Earlier batches replayed after an owner
  replacement do not end it.
- Helper replacement within one supervisor process keeps both the counters
  and the quarantine. Replay after a replacement starts at the epoch's first
  event, so the batch that crashed the helper is re-sent inside a wider batch
  that still contains the marker. When batch boundaries do not move, it is
  quarantined by its third crash, inside the supervisor's four-start budget,
  and the next helper serves the other indexes.
- A fresh supervisor process (worker or PostgreSQL restart) starts a new
  supervisor session (`qdrant_internal.supervisor_session`). The first
  rotation of each consumer under that session clears its counters and
  quarantine, including a consumer whose catalog row was locked by a
  management transaction at startup and is rotated later by dispatch.
- `qdrant.retry_index(name)` (owner-only, `42501` otherwise) releases a
  quarantined consumer. It rotates the storage epoch and consumer identity,
  records the failed epoch in `prior_epochs` for drop cleanup, and replays
  every retained event into a fresh shard with a fresh budget. A live helper
  closes the superseded epoch's shard when the first batch of the new epoch
  opens, so repeated retries do not accumulate open shards. On a
  non-quarantined index it returns `retried=false` and changes nothing. It
  does not repair the cause; an unrepaired batch is quarantined again.
  `rebuild_index` still requires a ready consumer and cannot do this.
- `await_changes` returns immediately with `error='consumer_failed'`,
  `last_error` and `consecutive_failures` once the consumer is quarantined,
  instead of waiting out its timeout.

Generation builds, retirements and abandoned-storage cleanup keep their
existing first-failure task semantics. A generation switch resets the counters.

**Backpressure contract.** PostgreSQL is the source of truth. Source DML is
never rejected, delayed or throttled because of indexing backlog, a retrying
consumer or a quarantined one; capture stays transactional and the outbox
grows. Callers that need admission control use `track_changes` and
`await_changes` with a timeout. `index_status` reports the backlog:

- `pending_events`: events not acknowledged by the current epoch;
- `oldest_pending_age_seconds`: age of the oldest of them, measured from its
  capture statement (`outbox.captured_at`), not its commit; `null` when none;
- `outbox_events`: all retained events, acknowledged or not;
- `consecutive_failures`, `retry_limit` and `next_retry_at`.

A quarantined index is not compacted (`index_not_ready`), so its outbox grows
until it is retried or dropped. No byte or age limit is enforced on the outbox.

The installed regression `verify_outbox.py` (group `outbox`) uses a
deterministic, non-fault-build trigger. As superuser, in the same transaction
as a source update, it replaces the ledger body with 70000 bytes, which the
helper rejects (`source batch exceeds bounds`) on every attempt. It checks:

- a repaired row is delivered by the next backoff retry in the same epoch;
- three failures quarantine the index within about 5 s, and `await_changes`
  returns `consumer_failed`;
- a second index stays durable throughout;
- 50 writer inserts succeed during quarantine while backlog size and age are
  reported;
- SIGKILL of the helper keeps the quarantine, and SIGTERM of the supervisor
  clears it;
- `retry_index` is owner-only, is a no-op on a healthy index, requarantines an
  unrepaired batch, and after a repair rotates the epoch and delivers.

It does not establish crash-looping helper quarantine: a batch that kills
the helper repeatedly is reasoned about above but has no persistent fault
hook or test. It also does not establish behavior under a real Edge engine
error or a sustained storage failure; the ENOSPC fixture
(`run-p1-storage.sh`) was not rerun with this policy. The fault build's
one-shot markers, `verify_transport.py` and the crash matrix, still pass.

The dedicated ENOSPC fixture mounts tmpfs directly at the database's exact Edge
root, without a root symlink. A fresh container prepares fixed mount parents,
then initializes and runs PostgreSQL as its non-root account. PostgreSQL source,
WAL and IPC stay on the other device. The outer runner removes a successful
container; cluster cleanup never recursively traverses the active mount.

Scoped local act `faultfixture-25c88675d991b039` passed the live transport cut
with two pending indexes, exact durable tickets and current-only search, followed
by cleanup of all four prior/current directories and verification of each exact
owner/retirement receipt. Its dedicated 384 MiB engine tmpfs reached ENOSPC,
the native helper exited with SIGBUS, and the event remained unacknowledged.
After releasing capacity, replacement reconstructed a fresh epoch, retained the
failed directory and proved durable delivery and final source search. Eight
frozen fixture inputs and the act log were hash-verified; the log SHA-256 is
`e13db6cfbfd3af6221c8e574ea3e43e807bc27a8f9db815700f5302ccceb198a`.
The native binaries were unchanged from clean `119bbea`; this scope does not
replace the full product regression or complete P1 acceptance.
