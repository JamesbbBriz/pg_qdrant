-- Index reconfiguration (W-L07) and per-generation engine layout (W-Q13, W-V04, W-V05).
--
-- Settings are classified by their effect:
--   search  query-time parameters; applied in place (query_only)
--   engine  native layout: HNSW, quantization, datatype, memory placement;
--           requires a new generation built from the ledger (reindex). The
--           serving generation keeps answering until the atomic switch.
-- Text fields, representations and payload declarations still require
-- drop_index/create_index in this version.

CREATE FUNCTION qdrant_internal.validate_search_settings(p_search jsonb) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE SET search_path=pg_catalog,pg_temp AS $$
DECLARE k text; q jsonb;
BEGIN
 IF jsonb_typeof(p_search)<>'object' THEN
   RAISE EXCEPTION 'search settings must be an object' USING ERRCODE='22023';
 END IF;
 FOR k IN SELECT jsonb_object_keys(p_search) LOOP
   IF k NOT IN ('exact','hnsw_ef','acorn','quantization') THEN
     RAISE EXCEPTION 'Unknown search setting: %',k USING ERRCODE='22023';
   END IF;
 END LOOP;
 IF (p_search ? 'exact' AND jsonb_typeof(p_search->'exact')<>'boolean')
    OR (p_search ? 'acorn' AND jsonb_typeof(p_search->'acorn')<>'boolean')
    OR (p_search ? 'hnsw_ef' AND (jsonb_typeof(p_search->'hnsw_ef')<>'number'
        OR p_search->>'hnsw_ef' !~ '^[0-9]{1,6}$' OR (p_search->>'hnsw_ef')::integer NOT BETWEEN 1 AND 100000)) THEN
   RAISE EXCEPTION 'search requires boolean exact/acorn and hnsw_ef in 1..100000' USING ERRCODE='22023';
 END IF;
 q:=p_search->'quantization';
 IF q IS NOT NULL THEN
   IF jsonb_typeof(q)<>'object' OR EXISTS(SELECT 1 FROM jsonb_object_keys(q) x WHERE x NOT IN ('ignore','rescore','oversampling'))
      OR (q ? 'ignore' AND jsonb_typeof(q->'ignore')<>'boolean')
      OR (q ? 'rescore' AND jsonb_typeof(q->'rescore')<>'boolean')
      OR (q ? 'oversampling' AND (jsonb_typeof(q->'oversampling')<>'number'
          OR (q->>'oversampling')::numeric NOT BETWEEN 1 AND 16)) THEN
     RAISE EXCEPTION 'search.quantization accepts boolean ignore/rescore and oversampling in 1..16' USING ERRCODE='22023';
   END IF;
 END IF;
 RETURN p_search;
END $$;

-- Shape-checks engine overrides against the published Edge serde formats and
-- returns a normalized object, so equal layouts compare equal. The helper
-- deserializes the same values into Edge types before creating a shard.
CREATE FUNCTION qdrant_internal.validate_engine_config(p_name text,p_engine jsonb) RETURNS jsonb
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,pg_temp AS $$
DECLARE slot record; kind text; v jsonb; out_vectors jsonb:='{}'; result jsonb:='{}'; k text; q jsonb; qk text;
BEGIN
 IF jsonb_typeof(p_engine)<>'object'
    OR EXISTS(SELECT 1 FROM jsonb_object_keys(p_engine) x WHERE x NOT IN ('vectors','payload_memory')) THEN
   RAISE EXCEPTION 'engine accepts only vectors and payload_memory' USING ERRCODE='22023';
 END IF;
 IF p_engine ? 'payload_memory' THEN
   IF p_engine->>'payload_memory' NOT IN ('cold','cached') OR jsonb_typeof(p_engine->'payload_memory')<>'string' THEN
     RAISE EXCEPTION 'payload_memory must be cold or cached' USING ERRCODE='22023';
   END IF;
   result:=jsonb_build_object('payload_memory',p_engine->'payload_memory');
 END IF;
 IF p_engine ? 'vectors' THEN
   IF jsonb_typeof(p_engine->'vectors')<>'object' THEN
     RAISE EXCEPTION 'engine.vectors must be an object' USING ERRCODE='22023';
   END IF;
   FOR slot IN SELECT * FROM jsonb_each(p_engine->'vectors') LOOP
     SELECT contract->>'kind' INTO kind FROM qdrant_internal.representation_catalog
       WHERE index_name=p_name AND name=slot.key;
     IF kind IS NULL THEN
       RAISE EXCEPTION 'engine.vectors names an undeclared representation: %',slot.key USING ERRCODE='22023';
     END IF;
     v:=slot.value;
     IF jsonb_typeof(v)<>'object' OR EXISTS(SELECT 1 FROM jsonb_object_keys(v) x
          WHERE x NOT IN ('hnsw_config','quantization_config','datatype','memory')) THEN
       RAISE EXCEPTION 'engine.vectors.% accepts hnsw_config, quantization_config, datatype and memory',slot.key
         USING ERRCODE='22023';
     END IF;
     IF kind='learned_sparse' AND v-'memory'<>'{}'::jsonb THEN
       RAISE EXCEPTION 'Sparse representation % accepts only memory placement',slot.key USING ERRCODE='0A000';
     END IF;
     IF v ? 'memory' AND (jsonb_typeof(v->'memory')<>'string' OR v->>'memory' NOT IN ('cold','cached','pinned')) THEN
       RAISE EXCEPTION 'memory must be cold, cached or pinned' USING ERRCODE='22023';
     END IF;
     IF v->>'datatype'='uint8' THEN
       -- Edge stores uint8 by truncating each float32 component; representation
       -- contracts admit arbitrary float32 values, so the result would be wrong.
       RAISE EXCEPTION 'uint8 storage needs an integer 0..255 value contract, which is not supported'
         USING ERRCODE='0A000';
     END IF;
     IF v ? 'datatype' AND (jsonb_typeof(v->'datatype')<>'string' OR v->>'datatype' NOT IN ('float32','float16')) THEN
       RAISE EXCEPTION 'datatype must be float32 or float16' USING ERRCODE='22023';
     END IF;
     IF v ? 'hnsw_config' THEN
       IF jsonb_typeof(v->'hnsw_config')<>'object' THEN
         RAISE EXCEPTION 'hnsw_config must be an object' USING ERRCODE='22023';
       END IF;
       FOR k IN SELECT jsonb_object_keys(v->'hnsw_config') LOOP
         IF k NOT IN ('m','ef_construct','full_scan_threshold','max_indexing_threads','payload_m')
            OR jsonb_typeof(v->'hnsw_config'->k)<>'number' OR v->'hnsw_config'->>k !~ '^[0-9]{1,9}$'
            OR (k IN ('m','payload_m') AND (v->'hnsw_config'->>k)::integer>128)
            OR (k='ef_construct' AND (v->'hnsw_config'->>k)::integer NOT BETWEEN 4 AND 4096)
            OR (k='max_indexing_threads' AND (v->'hnsw_config'->>k)::integer>16) THEN
           RAISE EXCEPTION 'Invalid hnsw_config.%: integer m/payload_m<=128, ef_construct 4..4096, max_indexing_threads<=16',k
             USING ERRCODE='22023';
         END IF;
       END LOOP;
     END IF;
     IF v ? 'quantization_config' THEN
       q:=v->'quantization_config';
       IF jsonb_typeof(q)<>'object' OR (SELECT count(*) FROM jsonb_object_keys(q))<>1 THEN
         RAISE EXCEPTION 'quantization_config needs exactly one of scalar, product, binary' USING ERRCODE='22023';
       END IF;
       qk:=(SELECT x FROM jsonb_object_keys(q) x);
       IF jsonb_typeof(q->qk)<>'object'
          OR (q->qk ? 'always_ram' AND jsonb_typeof(q->qk->'always_ram')<>'boolean')
          OR (qk='scalar' AND (q->'scalar'->>'type' IS DISTINCT FROM 'int8'
              OR EXISTS(SELECT 1 FROM jsonb_object_keys(q->'scalar') x WHERE x NOT IN ('type','quantile','always_ram'))
              OR (q->'scalar' ? 'quantile' AND (jsonb_typeof(q->'scalar'->'quantile')<>'number'
                  OR (q->'scalar'->>'quantile')::numeric NOT BETWEEN 0.5 AND 1))))
          OR (qk='product' AND (q->'product'->>'compression' NOT IN ('x4','x8','x16','x32','x64')
              OR q->'product'->>'compression' IS NULL
              OR EXISTS(SELECT 1 FROM jsonb_object_keys(q->'product') x WHERE x NOT IN ('compression','always_ram'))))
          OR (qk='binary' AND (EXISTS(SELECT 1 FROM jsonb_object_keys(q->'binary') x WHERE x NOT IN ('always_ram','encoding'))
              OR (q->'binary' ? 'encoding' AND q->'binary'->>'encoding' NOT IN ('one_bit','two_bits','one_and_half_bits'))))
          OR qk NOT IN ('scalar','product','binary') THEN
         RAISE EXCEPTION 'Unsupported quantization_config for %',slot.key USING ERRCODE='22023';
       END IF;
     END IF;
     IF v<>'{}'::jsonb THEN out_vectors:=out_vectors||jsonb_build_object(slot.key,v); END IF;
   END LOOP;
 END IF;
 IF out_vectors<>'{}'::jsonb THEN result:=result||jsonb_build_object('vectors',out_vectors); END IF;
 RETURN result;
END $$;

-- float16 storage keeps every component within +-65504. A slot stored as
-- float16 by the serving or an active building generation admits only
-- vectors in that range; larger values would be stored as infinity.
CREATE FUNCTION qdrant_internal.float16_slot(p_name text,p_slot text) RETURNS boolean
LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
 SELECT EXISTS(SELECT 1 FROM qdrant_internal.index_catalog i WHERE i.index_name=p_name
   AND (i.engine_config->'vectors'->p_slot->>'datatype'='float16'
     OR EXISTS(SELECT 1 FROM qdrant_internal.generation_reservations r WHERE r.index_id=i.index_id
       AND r.state IN ('building','catching_up','dirty')
       AND r.engine_config->'vectors'->p_slot->>'datatype'='float16')))
$$;

CREATE FUNCTION qdrant_internal.vector_max_abs(p_vector jsonb) RETURNS double precision
LANGUAGE sql IMMUTABLE SET search_path=pg_catalog,pg_temp AS $$
 SELECT max(abs((x #>> '{}')::double precision))
 FROM jsonb_path_query(p_vector,'strict $.** ? (@.type() == "number")') x
$$;

CREATE FUNCTION qdrant_internal.check_storage_range(p_name text,p_slot text,p_vector jsonb) RETURNS void
LANGUAGE plpgsql STABLE SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 IF p_vector IS NOT NULL AND p_vector<>'null'::jsonb AND qdrant_internal.float16_slot(p_name,p_slot)
    AND qdrant_internal.vector_max_abs(p_vector)>65504 THEN
   RAISE EXCEPTION 'Vector component exceeds the float16 storage range of %: 65504',p_slot USING ERRCODE='22023';
 END IF;
END $$;

CREATE FUNCTION qdrant.configure_index(p_index_name text,p_settings jsonb) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE i qdrant_internal.index_catalog%ROWTYPE; k text; new_settings jsonb; engine jsonb; n bigint; t uuid;
        pending qdrant_internal.generation_reservations%ROWTYPE; slot record;
BEGIN
 PERFORM qdrant_internal.require_index(p_index_name,true);
 IF p_settings IS NULL OR jsonb_typeof(p_settings)<>'object' THEN
   RAISE EXCEPTION 'settings must be an object' USING ERRCODE='22023';
 END IF;
 SELECT * INTO STRICT i FROM qdrant_internal.index_catalog WHERE index_name=p_index_name FOR NO KEY UPDATE NOWAIT;
 FOR k IN SELECT jsonb_object_keys(p_settings) LOOP
   IF k NOT IN ('engine','search','text','representations','payload') THEN
     RAISE EXCEPTION 'Unknown index setting: %',k USING ERRCODE='22023';
   END IF;
   IF k IN ('text','representations','payload')
      AND p_settings->k IS DISTINCT FROM coalesce(i.settings->k,CASE WHEN k='text' THEN NULL ELSE '{}'::jsonb END) THEN
     RAISE EXCEPTION 'Changing % requires drop_index and create_index in this version',k USING ERRCODE='0A000';
   END IF;
 END LOOP;
 new_settings:=i.settings;
 IF p_settings ? 'search' THEN
   new_settings:=jsonb_set(new_settings,'{search}',qdrant_internal.validate_search_settings(p_settings->'search'));
 END IF;
 UPDATE qdrant_internal.index_catalog SET settings=new_settings WHERE index_id=i.index_id;
 IF p_settings ? 'engine' THEN
   engine:=qdrant_internal.validate_engine_config(p_index_name,p_settings->'engine');
 END IF;
 SELECT * INTO pending FROM qdrant_internal.generation_reservations WHERE index_id=i.index_id
   AND state IN ('building','catching_up','dirty') ORDER BY generation_no DESC LIMIT 1;
 IF engine IS NOT NULL AND pending.task_id IS NOT NULL THEN
   -- A build will replace the serving layout at its switch. Report it rather
   -- than claiming the requested layout is unchanged.
   IF engine=coalesce(pending.engine_config,i.engine_config) THEN
     RETURN jsonb_build_object('index_name',p_index_name,'classification','reindex_pending',
       'task_id',pending.task_id,'reserved_generation',pending.generation_no,'engine_config',engine,
       'search_settings',coalesce(new_settings->'search','{}'),'serving_until_switch',true,'automatic_switch',true);
   END IF;
   RAISE EXCEPTION 'An index build is already active; cancel task % first',pending.task_id USING ERRCODE='55006';
 END IF;
 IF engine IS NULL OR engine=i.engine_config THEN
   RETURN jsonb_build_object('index_name',p_index_name,
     'classification',CASE WHEN new_settings=i.settings THEN 'unchanged' ELSE 'query_only' END,
     'search_settings',coalesce(new_settings->'search','{}'),'engine_config',i.engine_config,'task_id',NULL);
 END IF;
 -- Engine layout change: build a complete new generation from the ledger and
 -- switch atomically. Preconditions mirror rebuild_index.
 IF qdrant_internal.p1_index_status(p_index_name)->>'capture_state'<>'capturing' OR NOT i.backfill_done
    OR NOT EXISTS(SELECT 1 FROM qdrant_internal.consumer_state c WHERE c.index_name=p_index_name AND c.state='ready'
      AND c.generation=i.generation AND qdrant_internal.p1_service_ready(c.engine_instance)) THEN
   RAISE EXCEPTION 'Reindex requires a trusted ready source generation' USING ERRCODE='55000';
 END IF;
 IF EXISTS(SELECT 1 FROM qdrant_internal.generation_reservations WHERE index_id=i.index_id
     AND state IN ('building','catching_up','dirty')) THEN
   RAISE EXCEPTION 'An index build is already active' USING ERRCODE='55006';
 END IF;
 FOR slot IN SELECT s.key FROM jsonb_each(coalesce(engine->'vectors','{}')) s
     WHERE s.value->>'datatype'='float16' LOOP
   IF EXISTS(SELECT 1 FROM qdrant_internal.representation_state r WHERE r.index_name=p_index_name
       AND r.name=slot.key AND r.state='ready' AND qdrant_internal.vector_max_abs(r.vector)>65504) THEN
     RAISE EXCEPTION 'Stored vectors of % exceed the float16 range 65504',slot.key USING ERRCODE='22023';
   END IF;
 END LOOP;
 SELECT greatest(i.generation_no,coalesce(max(generation_no),i.generation_no))+1 INTO n
   FROM qdrant_internal.generation_reservations WHERE index_id=i.index_id;
 INSERT INTO qdrant_internal.generation_reservations(index_id,generation_no,state,requested_by,source_generation,engine_config)
 VALUES(i.index_id,n,'building',qdrant_internal.actor_oid(),i.generation,engine) RETURNING task_id INTO t;
 RETURN jsonb_build_object('index_name',p_index_name,'classification','reindex','task_id',t,
   'reserved_generation',n,'engine_config',engine,'search_settings',coalesce(new_settings->'search','{}'),
   'serving_until_switch',true,'automatic_switch',true);
END $$;

REVOKE ALL ON FUNCTION qdrant_internal.validate_search_settings(jsonb),
  qdrant_internal.validate_engine_config(text,jsonb),qdrant_internal.float16_slot(text,text),
  qdrant_internal.vector_max_abs(jsonb),qdrant_internal.check_storage_range(text,text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION qdrant.configure_index(text,jsonb) TO PUBLIC;
