-- Bounded outbox retention (W-L05).
--
-- The outbox is both the delivery log and the key set a rebuild reads, so the
-- newest event for every key is always retained. An older event is removed
-- only when the serving epoch has acknowledged it, a newer event for the same
-- key exists, and no generation build for the index is active.
--
-- Tickets verify exact membership. A ticket whose events were all acknowledged
-- by the serving epoch, last acknowledgement older than
-- qdrant.ticket_retention_seconds (default 3600), is first marked expired, so
-- await_changes reports 22023 from then on. Its events are then detached in
-- bounded batches and the empty ticket is deleted.
--
-- A pass holds a SHARE lock on the index catalog row. Delivery, ACK and
-- generation dispatch lock that row with SKIP LOCKED, so no source batch for
-- the index can be dispatched or acknowledged during the pass, and a batch
-- already in flight leaves the consumer 'dirty', which skips compaction.
-- The idle path never waits on a row held by a management transaction.

CREATE TABLE qdrant_internal.outbox_compaction (
 index_name text PRIMARY KEY REFERENCES qdrant_internal.index_catalog ON DELETE CASCADE,
 compacted_at timestamptz NOT NULL,
 removed_events bigint NOT NULL DEFAULT 0,
 expired_tickets bigint NOT NULL DEFAULT 0,
 last_error text
);
CREATE INDEX outbox_by_key ON qdrant_internal.outbox(index_name,tagged_key,event_id);

CREATE FUNCTION qdrant_internal.compact_outbox(p_name text,p_limit integer DEFAULT 5000,
 p_skip_locked boolean DEFAULT false) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE c qdrant_internal.consumer_state%ROWTYPE; retention interval; removed bigint:=0; expired bigint:=0;
        detached bigint:=0; budget bigint; reason text;
BEGIN
 IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 100000 THEN
   RAISE EXCEPTION 'limit must be 1..100000' USING ERRCODE='22023';
 END IF;
 IF p_skip_locked THEN
   PERFORM 1 FROM qdrant_internal.index_catalog WHERE index_name=p_name FOR SHARE SKIP LOCKED;
 ELSE
   PERFORM 1 FROM qdrant_internal.index_catalog WHERE index_name=p_name FOR SHARE;
 END IF;
 IF NOT FOUND THEN
   RETURN jsonb_build_object('index_name',p_name,'compacted',false,'reason','index_busy');
 END IF;
 SELECT * INTO c FROM qdrant_internal.consumer_state WHERE index_name=p_name;
 IF NOT FOUND OR c.state<>'ready' THEN
   reason:='index_not_ready';
 ELSIF EXISTS(SELECT 1 FROM qdrant_internal.generation_reservations r
     JOIN qdrant_internal.index_catalog i USING(index_id)
     WHERE i.index_name=p_name AND r.state IN ('building','catching_up','dirty')) THEN
   reason:='generation_build_active';
 END IF;
 IF reason IS NOT NULL THEN
   -- Record the attempt so the idle rotation moves on to other indexes.
   INSERT INTO qdrant_internal.outbox_compaction AS oc(index_name,compacted_at,last_error)
   VALUES(p_name,clock_timestamp(),reason)
   ON CONFLICT(index_name) DO UPDATE SET compacted_at=excluded.compacted_at,last_error=excluded.last_error;
   RETURN jsonb_build_object('index_name',p_name,'compacted',false,'reason',reason);
 END IF;
 retention:=coalesce(nullif(current_setting('qdrant.ticket_retention_seconds',true),''),'3600')::integer
   * interval '1 second';
 -- 1. Mark tickets whose events were all acknowledged by this epoch, measured
 --    from the last acknowledgement.
 UPDATE qdrant_internal.change_tickets t SET expired_at=clock_timestamp()
 WHERE t.ticket_id IN (
   SELECT t2.ticket_id FROM qdrant_internal.change_tickets t2
   WHERE t2.index_name=p_name AND t2.expired_at IS NULL
     AND NOT EXISTS(SELECT 1 FROM qdrant_internal.outbox e LEFT JOIN qdrant_internal.event_ack a USING(event_id)
       WHERE e.ticket_id=t2.ticket_id AND (a.event_id IS NULL OR a.storage_epoch<>c.storage_epoch))
     AND coalesce((SELECT max(a.flushed_at) FROM qdrant_internal.outbox e JOIN qdrant_internal.event_ack a USING(event_id)
       WHERE e.ticket_id=t2.ticket_id),t2.created_at)<clock_timestamp()-retention
   ORDER BY t2.created_at LIMIT 100 FOR UPDATE SKIP LOCKED);
 -- 2. Detach a bounded number of events from expired tickets.
 WITH members AS (
   SELECT e.event_id FROM qdrant_internal.outbox e JOIN qdrant_internal.change_tickets t USING(ticket_id)
   WHERE t.index_name=p_name AND t.expired_at IS NOT NULL
   ORDER BY e.event_id LIMIT p_limit FOR UPDATE OF e SKIP LOCKED
 )
 UPDATE qdrant_internal.outbox e SET ticket_id=NULL FROM members m WHERE e.event_id=m.event_id;
 GET DIAGNOSTICS detached=ROW_COUNT;
 -- 3. Delete expired tickets that no longer own any event.
 DELETE FROM qdrant_internal.change_tickets t
 WHERE t.index_name=p_name AND t.expired_at IS NOT NULL
   AND NOT EXISTS(SELECT 1 FROM qdrant_internal.outbox e WHERE e.ticket_id=t.ticket_id);
 GET DIAGNOSTICS expired=ROW_COUNT;
 -- 4. Remove acknowledged, superseded, unticketed events within the remaining budget.
 budget:=greatest(p_limit-detached,1);
 WITH victims AS (
   SELECT e.event_id FROM qdrant_internal.outbox e JOIN qdrant_internal.event_ack a USING(event_id)
   WHERE e.index_name=p_name AND e.ticket_id IS NULL AND a.storage_epoch=c.storage_epoch
     AND EXISTS(SELECT 1 FROM qdrant_internal.outbox newer
       WHERE newer.index_name=e.index_name AND newer.tagged_key=e.tagged_key AND newer.event_id>e.event_id)
   ORDER BY e.event_id LIMIT budget FOR UPDATE OF e SKIP LOCKED
 )
 DELETE FROM qdrant_internal.outbox e USING victims v WHERE e.event_id=v.event_id;
 GET DIAGNOSTICS removed=ROW_COUNT;
 INSERT INTO qdrant_internal.outbox_compaction AS oc(index_name,compacted_at,removed_events,expired_tickets)
 VALUES(p_name,clock_timestamp(),removed,expired)
 ON CONFLICT(index_name) DO UPDATE SET compacted_at=excluded.compacted_at,
   removed_events=oc.removed_events+excluded.removed_events,
   expired_tickets=oc.expired_tickets+excluded.expired_tickets,last_error=NULL;
 RETURN jsonb_build_object('index_name',p_name,'compacted',true,'removed_events',removed,'expired_tickets',expired,
   'detached_events',detached,
   'retained_events',(SELECT count(*) FROM qdrant_internal.outbox WHERE index_name=p_name));
END $$;

-- Called from the idle dispatch path. Never raises and never waits on a row
-- lock: the supervisor treats a dispatch error as fatal, and compaction is
-- only an optimization. Tries a few due indexes so one busy index cannot
-- starve the others.
CREATE FUNCTION qdrant_internal.compact_due() RETURNS void
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE target text; result jsonb;
BEGIN
 FOR target IN SELECT i.index_name FROM qdrant_internal.index_catalog i
   LEFT JOIN qdrant_internal.outbox_compaction oc USING(index_name)
   WHERE oc.compacted_at IS NULL OR oc.compacted_at<clock_timestamp()-interval '60 seconds'
   ORDER BY oc.compacted_at NULLS FIRST,i.index_id LIMIT 4 LOOP
   BEGIN
     result:=qdrant_internal.compact_outbox(target,5000,true);
   EXCEPTION WHEN OTHERS THEN
     BEGIN
       -- The catalog row may be locked or dropped meanwhile; then record nothing.
       INSERT INTO qdrant_internal.outbox_compaction AS oc(index_name,compacted_at,last_error)
       SELECT i.index_name,clock_timestamp(),left(SQLERRM,1024) FROM qdrant_internal.index_catalog i
       WHERE i.index_name=target FOR SHARE SKIP LOCKED
       ON CONFLICT(index_name) DO UPDATE SET compacted_at=excluded.compacted_at,last_error=excluded.last_error;
     EXCEPTION WHEN OTHERS THEN NULL;
     END;
     result:=NULL;
   END;
   IF coalesce((result->>'compacted')::boolean,false) THEN RETURN; END IF;
 END LOOP;
END $$;

CREATE FUNCTION qdrant.compact_index(p_index_name text,p_limit integer DEFAULT 5000) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 PERFORM qdrant_internal.require_index(p_index_name,true);
 RETURN qdrant_internal.compact_outbox(p_index_name,p_limit);
END $$;

-- Wrap the dispatch chain (generations -> retirements -> abandoned): compact
-- only when no delivery, build, retirement or abandoned-storage work exists.
ALTER FUNCTION qdrant_internal.next_batch(text) RENAME TO next_delivery_batch;
CREATE FUNCTION qdrant_internal.next_batch(p_instance text) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE result jsonb;
BEGIN
 result:=qdrant_internal.next_delivery_batch(p_instance);
 IF result IS NULL THEN PERFORM qdrant_internal.compact_due(); END IF;
 RETURN result;
END $$;

REVOKE ALL ON TABLE qdrant_internal.outbox_compaction FROM PUBLIC;
REVOKE ALL ON FUNCTION qdrant_internal.compact_outbox(text,integer,boolean),qdrant_internal.compact_due(),
  qdrant_internal.next_batch(text),qdrant_internal.next_delivery_batch(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION qdrant.compact_index(text,integer) TO PUBLIC;
