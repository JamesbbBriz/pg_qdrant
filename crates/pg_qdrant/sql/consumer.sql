-- Consecutive failures of one source batch before its consumer is quarantined
-- ('failed'). Three keeps a batch that kills the helper inside the
-- supervisor's four-start budget, so the replacement still serves other indexes.
CREATE FUNCTION qdrant_internal.consumer_retry_limit() RETURNS integer
LANGUAGE sql IMMUTABLE SET search_path=pg_catalog,pg_temp AS $$ SELECT 3 $$;

-- Owner replacement rotates every epoch. Within one supervisor process the
-- failure counters survive it: a batch that crashes the helper is retried in
-- each new epoch and must still reach the bound, and a quarantined consumer
-- stays 'failed' with its last error. A fresh supervisor process (worker or
-- PostgreSQL restart, p_clear_failures) is an explicit recovery like
-- qdrant.retry_index: it starts a new supervisor session, and the first
-- rotation of each consumer under that session clears its failures. A row
-- skipped here because management holds its catalog row is cleared when
-- next_source_batch rotates it later.
CREATE FUNCTION qdrant_internal.consumer_reset(p_instance text,p_clear_failures boolean DEFAULT false) RETURNS void
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 IF p_clear_failures THEN
   INSERT INTO qdrant_internal.supervisor_session(singleton,session_id) VALUES(true,gen_random_uuid())
   ON CONFLICT(singleton) DO UPDATE SET session_id=excluded.session_id;
 END IF;
 PERFORM qdrant_internal.consumer_rotate(p_instance,true);
END $$;

-- Rotate consumers not yet owned by p_instance (all of them when p_all) to a
-- new storage epoch. Failure counters carry over within the current
-- supervisor session and are cleared on the first rotation in a new one.
CREATE FUNCTION qdrant_internal.consumer_rotate(p_instance text,p_all boolean) RETURNS void
LANGUAGE sql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
 INSERT INTO qdrant_internal.consumer_state AS old(index_name,generation,engine_instance,failure_session)
 SELECT idx.index_name,idx.generation,p_instance,(SELECT session_id FROM qdrant_internal.supervisor_session)
 FROM qdrant_internal.index_catalog idx
 LEFT JOIN qdrant_internal.consumer_state previous USING(index_name)
 WHERE p_all OR previous.index_name IS NULL OR previous.engine_instance<>p_instance
 FOR KEY SHARE OF idx SKIP LOCKED
 ON CONFLICT(index_name) DO UPDATE SET generation=excluded.generation,
   storage_epoch=gen_random_uuid(),consumer_id=gen_random_uuid(),engine_instance=excluded.engine_instance,
   state=CASE WHEN old.state='failed' AND old.failure_session IS NOT DISTINCT FROM excluded.failure_session
     THEN 'failed' ELSE 'building' END,
   last_error=CASE WHEN old.failure_count>0 AND old.failure_session IS NOT DISTINCT FROM excluded.failure_session
     THEN old.last_error END,
   failure_count=CASE WHEN old.failure_session IS NOT DISTINCT FROM excluded.failure_session THEN old.failure_count ELSE 0 END,
   failure_event=CASE WHEN old.failure_session IS NOT DISTINCT FROM excluded.failure_session THEN old.failure_event END,
   retry_after=CASE WHEN old.failure_session IS NOT DISTINCT FROM excluded.failure_session THEN old.retry_after END,
   failure_session=excluded.failure_session
 WHERE p_all OR old.engine_instance<>excluded.engine_instance
$$;

CREATE FUNCTION qdrant_internal.next_source_batch(p_instance text) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE i qdrant_internal.index_catalog%ROWTYPE; c qdrant_internal.consumer_state%ROWTYPE; events jsonb;
BEGIN
 -- A row skipped during owner replacement must rotate after management unlocks.
 -- Do not lock an unchanged consumer on every idle poll: even a rejected
 -- ON CONFLICT UPDATE can write a tuple lock and require a WAL commit.
 PERFORM qdrant_internal.consumer_rotate(p_instance,false);
 -- Materialize pending work before validating a source binding. A planner can
 -- otherwise evaluate the catalog/trigger checks and history counts for every
 -- idle index on each dispatch. Bind validation to the materialized name, not
 -- the outer catalog scan; every eligible source still passes the same gate.
 WITH pending AS MATERIALIZED (
   SELECT idx.index_id,idx.index_name,cs.updated_at
   FROM qdrant_internal.index_catalog idx
   JOIN qdrant_internal.consumer_state cs USING(index_name)
   -- A quarantined consumer is never dispatched; a failing one waits out its
   -- backoff while every other index keeps its turn.
   WHERE cs.state<>'failed' AND (cs.retry_after IS NULL OR cs.retry_after<=clock_timestamp())
     AND (cs.state<>'ready' OR NOT idx.backfill_done OR EXISTS (
     SELECT 1 FROM qdrant_internal.outbox e LEFT JOIN qdrant_internal.event_ack a USING(event_id)
     WHERE e.index_name=idx.index_name AND (a.event_id IS NULL OR a.storage_epoch<>cs.storage_epoch)))
 )
 SELECT idx.* INTO i FROM pending p JOIN qdrant_internal.index_catalog idx USING(index_id)
 WHERE qdrant_internal.p1_index_status(p.index_name)->>'capture_state'='capturing'
 ORDER BY p.updated_at,idx.index_id LIMIT 1 FOR NO KEY UPDATE OF idx SKIP LOCKED;
 IF NOT FOUND THEN RETURN NULL; END IF;
 PERFORM qdrant_internal.backfill_step(i.index_name);
 IF qdrant_internal.p1_index_status(i.index_name)->>'capture_state'<>'capturing' THEN
   RETURN NULL;
 END IF;
 SELECT * INTO STRICT c FROM qdrant_internal.consumer_state WHERE index_name=i.index_name;
 -- Reconcile each event against its committed current identity. Old point IDs
 -- are explicitly deleted; old upserts never revive obsolete incarnations.
 SELECT coalesce(jsonb_agg(v.data ORDER BY v.event_id),'[]'::jsonb) INTO events FROM (
   SELECT e.event_id,jsonb_build_object('event_id',e.event_id,'point_id',e.point_id,
     'revision',s.revision,'incarnation',e.incarnation,'key',e.tagged_key,
     'fingerprint',s.fingerprint,'body',CASE WHEN s.point_id=e.point_id
       AND s.incarnation=e.incarnation AND NOT s.tombstone THEN s.body END,
     'payload',CASE WHEN s.point_id=e.point_id AND s.incarnation=e.incarnation AND NOT s.tombstone THEN s.payload END,
     'payload_fingerprint',CASE WHEN s.point_id=e.point_id AND s.incarnation=e.incarnation AND NOT s.tombstone THEN s.payload_fingerprint END,
     'vectors',CASE WHEN s.point_id=e.point_id AND s.incarnation=e.incarnation AND NOT s.tombstone
       THEN qdrant_internal.ready_vectors(s.index_name,s.tagged_key,s.incarnation) ELSE '{}'::jsonb END) AS data
   FROM qdrant_internal.outbox e JOIN qdrant_internal.source_state s
     ON s.index_name=e.index_name AND s.tagged_key=e.tagged_key
   LEFT JOIN qdrant_internal.event_ack a ON a.event_id=e.event_id
   WHERE e.index_name=i.index_name AND (a.event_id IS NULL OR a.storage_epoch<>c.storage_epoch)
   ORDER BY e.event_id LIMIT 16
 ) v;
 events:=qdrant_internal.pack_source_events(events);
 UPDATE qdrant_internal.consumer_state SET state='dirty',updated_at=clock_timestamp()
 WHERE index_name=i.index_name;
 RETURN jsonb_build_object('source_contract_version',23,'index_id',i.index_id,'generation',i.generation,
   'payload_contract',qdrant_internal.payload_contract(i.index_name),
   'engine',i.engine_config,
   'representations',coalesce((SELECT jsonb_object_agg(name,contract) FROM qdrant_internal.representation_catalog WHERE index_name=i.index_name),'{}'::jsonb),
   'storage_epoch',c.storage_epoch,'consumer_id',c.consumer_id,'events',events);
END $$;

CREATE FUNCTION qdrant_internal.ack_batch(p_batch jsonb) RETURNS void
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE i qdrant_internal.index_catalog%ROWTYPE; c qdrant_internal.consumer_state%ROWTYPE;
        caught_up boolean; streak_ended boolean;
BEGIN
 IF coalesce((p_batch->>'retire')::boolean,false) THEN
   PERFORM qdrant_internal.ack_retirement_batch(p_batch);
   RETURN;
 END IF;
 IF p_batch->>'task_id' IS NOT NULL THEN
   PERFORM qdrant_internal.ack_generation_batch(p_batch);
   RETURN;
 END IF;
 SELECT * INTO i FROM qdrant_internal.index_catalog WHERE index_id=(p_batch->>'index_id')::bigint FOR NO KEY UPDATE SKIP LOCKED;
 IF NOT FOUND THEN RETURN; END IF;
 SELECT * INTO STRICT c FROM qdrant_internal.consumer_state WHERE index_name=i.index_name FOR UPDATE;
 IF i.generation::text<>p_batch->>'generation' OR c.storage_epoch::text<>p_batch->>'storage_epoch'
    OR c.consumer_id::text<>p_batch->>'consumer_id' OR c.state<>'dirty' THEN
   -- A replacement owner may already have rotated the epoch while this
   -- receipt was in flight. Discard it; the new exact event set remains pending.
   RETURN;
 END IF;
 IF qdrant_internal.p1_index_status(i.index_name)->>'capture_state'<>'capturing' THEN RETURN; END IF;
 -- A replayed receipt naming only events this exact consumer already
 -- acknowledged carries no new durability fact. Discard it unchanged: it must
 -- not recompute state underneath a different in-flight batch, whose own
 -- receipt would then be discarded and its work repeated. An empty receipt
 -- (a backfill-only step) still advances state below.
 IF jsonb_array_length(coalesce(p_batch->'events','[]'::jsonb))>0 AND NOT EXISTS (
   SELECT 1 FROM jsonb_array_elements(p_batch->'events') v
   LEFT JOIN qdrant_internal.event_ack a ON a.event_id=(v->>'event_id')::bigint
     AND a.generation=i.generation AND a.storage_epoch=c.storage_epoch AND a.consumer_id=c.consumer_id
   WHERE a.event_id IS NULL) THEN
   RETURN;
 END IF;
 INSERT INTO qdrant_internal.event_ack(event_id,generation,storage_epoch,consumer_id)
 SELECT e.event_id,i.generation,c.storage_epoch,c.consumer_id
 FROM jsonb_array_elements(p_batch->'events') v JOIN qdrant_internal.outbox e
   ON e.event_id=(v->>'event_id')::bigint AND e.index_name=i.index_name
 ON CONFLICT(event_id) DO UPDATE SET generation=excluded.generation,
   storage_epoch=excluded.storage_epoch,consumer_id=excluded.consumer_id,flushed_at=clock_timestamp();
 caught_up:=i.backfill_done AND NOT EXISTS (
   SELECT 1 FROM qdrant_internal.outbox e LEFT JOIN qdrant_internal.event_ack a USING(event_id)
   WHERE e.index_name=i.index_name AND (a.event_id IS NULL OR a.storage_epoch<>c.storage_epoch));
 -- The failure streak ends when its marker event is durable (in this
 -- receipt; an event-less step matches an event-less receipt) or the consumer
 -- caught up. Earlier batches replayed after an owner replacement without the
 -- marker do not end it, so a batch that kills the helper reaches the bound.
 streak_ended:=coalesce(caught_up,false) OR c.failure_event=0 AND jsonb_array_length(coalesce(p_batch->'events','[]'::jsonb))=0
   OR EXISTS(SELECT 1 FROM jsonb_array_elements(p_batch->'events') v WHERE (v->>'event_id')::bigint=c.failure_event);
 UPDATE qdrant_internal.consumer_state SET state=CASE WHEN caught_up THEN 'ready' ELSE 'building' END,
   last_error=NULL,updated_at=clock_timestamp(),retry_after=NULL,
   failure_count=CASE WHEN streak_ended THEN 0 ELSE c.failure_count END,
   failure_event=CASE WHEN streak_ended THEN NULL ELSE c.failure_event END
 WHERE index_name=i.index_name;
END $$;

-- Record a failed source batch (no receipt, engine error or transport loss).
-- Below the bound the same exact epoch is retried after an exponential
-- backoff; every event is reconciled against current source state, so a
-- partially applied, unflushed attempt is overwritten point by point. At the
-- bound the consumer is quarantined: no further dispatch until retry_index.
-- The streak continues while each failing batch still contains the event
-- that marked it (or, event-less, both are backfill steps). Replay after an
-- owner replacement starts at an earlier event, so the marker is kept rather
-- than replaced by the new, wider batch's lead.
CREATE FUNCTION qdrant_internal.record_source_failure(p_name text,p_error jsonb) RETURNS void
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE c qdrant_internal.consumer_state%ROWTYPE; lead bigint; same boolean; n integer;
BEGIN
 SELECT * INTO c FROM qdrant_internal.consumer_state WHERE index_name=p_name
   AND storage_epoch::text=p_error->>'epoch' FOR UPDATE;
 IF NOT FOUND OR c.state='failed' THEN RETURN; END IF;
 lead:=coalesce((p_error->>'lead_event')::bigint,0);
 same:=coalesce(c.failure_event=lead
   OR coalesce(p_error->'event_ids','[]'::jsonb) @> jsonb_build_array(c.failure_event),false);
 n:=CASE WHEN same THEN c.failure_count+1 ELSE 1 END;
 UPDATE qdrant_internal.consumer_state SET failure_count=n,
   failure_event=CASE WHEN same THEN c.failure_event ELSE lead END,
   state=CASE WHEN n>=qdrant_internal.consumer_retry_limit() THEN 'failed' ELSE 'building' END,
   retry_after=CASE WHEN n<qdrant_internal.consumer_retry_limit()
     THEN clock_timestamp()+interval '1 second'*power(4,n-1) END,
   last_error=left(p_error->>'error',4096),updated_at=clock_timestamp()
 WHERE index_name=p_name;
END $$;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA qdrant_internal FROM PUBLIC;
