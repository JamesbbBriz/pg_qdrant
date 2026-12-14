CREATE FUNCTION qdrant_internal.actor_oid() RETURNS oid LANGUAGE sql STABLE
SET search_path=pg_catalog,pg_temp AS $$
 SELECT oid FROM pg_roles WHERE rolname=coalesce(nullif(current_setting('role'),'none'),session_user)
$$;

CREATE FUNCTION qdrant_internal.require_index(p_name text, p_owner boolean DEFAULT false)
RETURNS void LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE i qdrant_internal.index_catalog%ROWTYPE; actor oid;
BEGIN
 SELECT * INTO STRICT i FROM qdrant_internal.index_catalog WHERE index_name=p_name;
 actor:=qdrant_internal.actor_oid();
 IF NOT pg_has_role(actor,i.owner_oid,'USAGE') THEN
   RAISE EXCEPTION 'Index owner access required' USING ERRCODE='42501';
 END IF;
 IF NOT p_owner AND (NOT has_table_privilege(actor,i.source_oid,'SELECT')
     OR NOT has_column_privilege(actor,i.source_oid,i.key_field,'SELECT')
     OR NOT has_column_privilege(actor,i.source_oid,i.text_field,'SELECT')) THEN
   RAISE EXCEPTION 'Source and indexed column SELECT required' USING ERRCODE='42501';
 END IF;
 IF NOT p_owner THEN PERFORM qdrant_internal.require_payload_select(p_name,actor); END IF;
END $$;

CREATE FUNCTION qdrant.create_index(index_name text, source regclass, key_field name, settings jsonb)
RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE owner_id oid; result jsonb;
BEGIN
 IF settings IS NULL OR jsonb_typeof(settings)<>'object'
    OR settings #> '{text,fields}' IS NULL
    OR jsonb_typeof(settings #> '{text,fields}')<>'array' THEN
   RAISE EXCEPTION 'text.fields array required' USING ERRCODE='22023';
 END IF;
 IF jsonb_array_length(settings #> '{text,fields}')<>1
    OR jsonb_typeof(settings #> '{text,fields,0}')<>'string'
    OR settings-ARRAY['representations','payload','engine','search']<>jsonb_build_object('text',jsonb_build_object('fields',settings #> '{text,fields}')) THEN
   RAISE EXCEPTION 'This implementation admits one text field and declared dense representations'
     USING ERRCODE='0A000';
 END IF;
 SELECT relowner INTO owner_id FROM pg_class WHERE oid=source;
 IF owner_id IS NULL OR NOT pg_has_role(qdrant_internal.actor_oid(),owner_id,'USAGE') THEN
   RAISE EXCEPTION 'Source owner access required' USING ERRCODE='42501';
 END IF;
 result:=qdrant_internal.p1_register(index_name,source,key_field::text,settings #>> '{text,fields,0}');
 PERFORM qdrant_internal.register_payload(index_name,coalesce(settings->'payload','{}'));
 PERFORM qdrant_internal.register_representations(index_name,coalesce(settings->'representations','{}'));
 -- Every declared guard was just installed or strictly matched/reused.
 -- A remaining guard belongs to an omitted or unknown old representation.
 IF EXISTS (SELECT 1 FROM pg_trigger t WHERE t.tgrelid=source::oid
       AND t.tgfoid='qdrant_internal.model_output_guard()'::regprocedure
       AND NOT EXISTS (SELECT 1 FROM qdrant_internal.representation_catalog r
         WHERE r.index_name=create_index.index_name AND t.tgname='qdrant_model_'||r.name)) THEN
   RAISE EXCEPTION 'Orphan model output triggers require explicit representation recovery'
     USING ERRCODE='55000';
 END IF;
 PERFORM qdrant_internal.validate_search_settings(coalesce(settings->'search','{}'));
 UPDATE qdrant_internal.index_catalog i SET settings=create_index.settings,
   engine_config=qdrant_internal.validate_engine_config(create_index.index_name,coalesce(create_index.settings->'engine','{}'))
 WHERE i.index_name=create_index.index_name;
 PERFORM qdrant_internal.p1_start_consumer();
 RETURN result;
END $$;

-- Capture precedes the bounded scan; row locks serialize snapshots with writes.
CREATE FUNCTION qdrant_internal.backfill_step(p_name text) RETURNS void
LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog,pg_temp AS $$
DECLARE i qdrant_internal.index_catalog%ROWTYPE; row_data record; n integer:=0;
BEGIN
 SELECT * INTO STRICT i FROM qdrant_internal.index_catalog WHERE index_name=p_name FOR NO KEY UPDATE;
 IF i.backfill_done THEN RETURN; END IF;
 IF qdrant_internal.p1_index_status(p_name)->>'capture_state'<>'capturing' THEN
   RETURN;
 END IF;
 -- A long source transaction or concurrent DDL cannot block the supervisor or
 -- crash the shared background worker. Lock the source first and recheck
 -- capture_state under ROW SHARE so concurrent ALTER/DROP stops backfill cleanly.
 BEGIN
 EXECUTE format('LOCK TABLE ONLY %s IN ROW SHARE MODE NOWAIT',i.source_oid::regclass);
 IF qdrant_internal.p1_index_status(p_name)->>'capture_state'<>'capturing' THEN
   RETURN;
 END IF;
 FOR row_data IN EXECUTE format(
   'SELECT t.%I::text AS key,t.%I AS body,qdrant_internal.model_projection($2,t) AS models,qdrant_internal.payload_projection($2,t) AS payload FROM ONLY %s t WHERE ($1 IS NULL OR %I > $1::%s) ORDER BY %I LIMIT 32 FOR UPDATE NOWAIT',
   i.key_field,i.text_field,i.source_oid::regclass,i.key_field,i.key_type::regtype,i.key_field)
   USING i.backfill_cursor,i.index_name LOOP
   IF NOT EXISTS (SELECT 1 FROM qdrant_internal.source_state WHERE index_name=p_name
                  AND tagged_key->>'value'=row_data.key) THEN
     PERFORM qdrant_internal.p1_record(p_name,'upsert',row_data.key,row_data.body,'backfill',row_data.models,row_data.payload);
   END IF;
   UPDATE qdrant_internal.index_catalog SET backfill_cursor=row_data.key WHERE index_name=p_name;
   n:=n+1;
 END LOOP;
 IF n<32 THEN UPDATE qdrant_internal.index_catalog SET backfill_done=true WHERE index_name=p_name; END IF;
 EXCEPTION WHEN lock_not_available OR undefined_table THEN
   RETURN;
 END;
END $$;

CREATE FUNCTION qdrant.track_changes(index_name text) RETURNS uuid
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 PERFORM qdrant_internal.require_index(index_name,true);
 RETURN qdrant_internal.p1_track(index_name);
END $$;

CREATE FUNCTION qdrant_internal.ticket_status(p_ticket uuid) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE t qdrant_internal.change_tickets%ROWTYPE; c qdrant_internal.consumer_state%ROWTYPE;
        pending integer; total integer; reason text; ready boolean;
BEGIN
 SELECT * INTO t FROM qdrant_internal.change_tickets WHERE ticket_id=p_ticket;
 IF NOT FOUND THEN RAISE EXCEPTION 'Unknown or uncommitted ticket' USING ERRCODE='22023'; END IF;
 PERFORM qdrant_internal.require_index(t.index_name);
 IF t.expired_at IS NOT NULL THEN
   RAISE EXCEPTION 'Ticket expired after retention' USING ERRCODE='22023';
 END IF;
 IF t.source_xid=pg_current_xact_id_if_assigned() THEN
   RAISE EXCEPTION 'Cannot await own uncommitted transaction' USING ERRCODE='55000';
 END IF;
 SELECT * INTO c FROM qdrant_internal.consumer_state WHERE index_name=t.index_name;
 SELECT count(*),count(*) FILTER(WHERE a.event_id IS NULL OR a.generation<>t.generation
       OR a.storage_epoch IS DISTINCT FROM c.storage_epoch OR a.consumer_id IS DISTINCT FROM c.consumer_id)
 INTO total,pending FROM qdrant_internal.outbox e LEFT JOIN qdrant_internal.event_ack a USING(event_id)
 WHERE e.ticket_id=p_ticket;
 IF total<>t.sealed_events THEN RAISE EXCEPTION 'Ticket membership mismatch' USING ERRCODE='XX001'; END IF;
 ready:=c.state='ready' AND c.generation=t.generation AND qdrant_internal.p1_service_ready(c.engine_instance)
        AND qdrant_internal.p1_index_status(t.index_name)->>'capture_state'='capturing';
 reason:=CASE WHEN c.generation<>t.generation THEN 'generation_invalidated'
              WHEN c.state='failed' THEN 'consumer_failed'
              WHEN NOT coalesce(ready,false) THEN coalesce(c.last_error,'index_not_ready') END;
 RETURN jsonb_build_object('ticket',p_ticket,'committed',true,'applied',pending=0 AND coalesce(ready,false),
   'durable',pending=0 AND coalesce(ready,false),'pending_events',pending,'timed_out',false,
   'error',reason,'generation',t.generation,'last_error',c.last_error,
   'consecutive_failures',coalesce(c.failure_count,0));
END $$;

CREATE FUNCTION qdrant.index_status(p_index_name text) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE result jsonb; owner_status jsonb; c qdrant_internal.consumer_state%ROWTYPE;
        pending bigint; oldest timestamptz;
BEGIN
 PERFORM qdrant_internal.require_index(p_index_name,true);
 owner_status:=qdrant_internal.p1_start_consumer();
 SELECT * INTO c FROM qdrant_internal.consumer_state WHERE index_name=p_index_name;
 result:=qdrant_internal.p1_index_status(p_index_name);
 -- Backlog visibility only. PostgreSQL is the source of truth: no backlog
 -- size or age ever rejects or slows source DML. Callers that need admission
 -- use track_changes/await_changes with a timeout.
 SELECT count(*),min(e.captured_at) INTO pending,oldest FROM qdrant_internal.outbox e
   LEFT JOIN qdrant_internal.event_ack a USING(event_id) WHERE e.index_name=p_index_name
   AND (a.event_id IS NULL OR a.storage_epoch IS DISTINCT FROM c.storage_epoch);
 RETURN result || jsonb_build_object('state',CASE WHEN result->>'capture_state'<>'capturing'
   OR NOT (owner_status->>'engine_ready')::boolean OR c.engine_instance IS DISTINCT FROM owner_status->>'engine_instance'
   THEN 'degraded' ELSE coalesce(c.state,'registered') END,
   'backfill_done',(SELECT backfill_done FROM qdrant_internal.index_catalog WHERE index_name=p_index_name),
   'storage_epoch',c.storage_epoch,'consumer_id',c.consumer_id,'engine_instance',c.engine_instance,'last_error',c.last_error,
   'owner_status',owner_status,'representations',qdrant_internal.representation_summary(p_index_name),
   'engine_config',(SELECT engine_config FROM qdrant_internal.index_catalog WHERE index_name=p_index_name),
   'search_settings',(SELECT coalesce(settings->'search','{}') FROM qdrant_internal.index_catalog WHERE index_name=p_index_name),
   'engine_index_ready',c.state='ready' AND result->>'capture_state'='capturing'
      AND (owner_status->>'engine_ready')::boolean AND c.engine_instance=owner_status->>'engine_instance',
   'pending_events',pending,
   'oldest_pending_age_seconds',round(extract(epoch FROM clock_timestamp()-oldest)::numeric,3),
   'outbox_events',(SELECT count(*) FROM qdrant_internal.outbox WHERE index_name=p_index_name),
   'consecutive_failures',coalesce(c.failure_count,0),
   'retry_limit',qdrant_internal.consumer_retry_limit(),
   'next_retry_at',c.retry_after);
END $$;

CREATE FUNCTION qdrant.await_changes(ticket uuid, timeout_ms integer DEFAULT 5000) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE result jsonb; deadline timestamptz;
BEGIN
 IF timeout_ms IS NULL OR timeout_ms NOT BETWEEN 0 AND 120000 THEN
   RAISE EXCEPTION 'timeout_ms must be 0..120000' USING ERRCODE='22023';
 END IF;
 IF current_setting('transaction_isolation')<>'read committed' THEN
   RAISE EXCEPTION 'await_changes requires a fresh READ COMMITTED transaction' USING ERRCODE='25001';
 END IF;
 result:=qdrant_internal.ticket_status(ticket);
 PERFORM qdrant_internal.p1_start_consumer();
 deadline:=clock_timestamp()+timeout_ms*interval '1 millisecond';
 LOOP
   result:=qdrant_internal.ticket_status(ticket);
   -- A quarantined consumer will not progress without qdrant.retry_index:
   -- report it now rather than waiting out the timeout.
   IF (result->>'durable')::boolean OR result->>'error' IN ('generation_invalidated','consumer_failed') THEN
     RETURN result;
   END IF;
   IF clock_timestamp()>=deadline THEN RETURN result || jsonb_build_object('timed_out',true); END IF;
   PERFORM pg_sleep(0.01);
 END LOOP;
END $$;

CREATE FUNCTION qdrant.drop_index(p_index_name text) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 PERFORM qdrant_internal.require_index(p_index_name,true);
 RETURN qdrant_internal.queue_index_drop(p_index_name);
END $$;

-- Owner-only release of a quarantined source consumer. Like owner
-- replacement it rotates the storage epoch and consumer identity: the failed
-- epoch is never trusted again (it is kept in prior_epochs for drop cleanup)
-- and every retained event is replayed into a fresh shard with a fresh retry
-- budget. It does not repair the cause: a batch that still fails is
-- quarantined again after the same bound.
CREATE FUNCTION qdrant.retry_index(p_index_name text) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE c qdrant_internal.consumer_state%ROWTYPE;
BEGIN
 PERFORM qdrant_internal.require_index(p_index_name,true);
 PERFORM 1 FROM qdrant_internal.index_catalog WHERE index_name=p_index_name FOR NO KEY UPDATE NOWAIT;
 SELECT * INTO c FROM qdrant_internal.consumer_state WHERE index_name=p_index_name FOR UPDATE;
 IF NOT FOUND OR c.state<>'failed' THEN
   RETURN jsonb_build_object('index_name',p_index_name,'retried',false,'state',c.state,
     'consecutive_failures',coalesce(c.failure_count,0));
 END IF;
 UPDATE qdrant_internal.consumer_state SET storage_epoch=gen_random_uuid(),consumer_id=gen_random_uuid(),
   state='building',failure_count=0,failure_event=NULL,retry_after=NULL,last_error=NULL,
   updated_at=clock_timestamp() WHERE index_name=p_index_name;
 PERFORM qdrant_internal.p1_start_consumer();
 RETURN jsonb_build_object('index_name',p_index_name,'retried',true,'state','building',
   'previous_error',c.last_error,'previous_failures',c.failure_count);
END $$;

REVOKE ALL ON ALL TABLES IN SCHEMA qdrant_internal FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA qdrant_internal FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA qdrant_internal FROM PUBLIC;
GRANT EXECUTE ON FUNCTION qdrant.create_index(text,regclass,name,jsonb),qdrant.index_status(text),
 qdrant.drop_index(text),qdrant.track_changes(text),qdrant.await_changes(uuid,integer),
 qdrant.retry_index(text) TO PUBLIC;
