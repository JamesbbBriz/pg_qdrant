"""configure_index: query-only search settings and engine-layout reindex."""
import json


def run(sql, ready, ticket_from, checks):
    contract = dict(kind='dense', model_id='conf-model', model_version='r1',
                    tokenizer='conf-tokenizer', dimensions=4, distance='cosine',
                    normalization='none', storage_precision='float32', vector_field='embedding',
                    fingerprint_field='embedding_source', incarnation_field='embedding_incarnation',
                    model_id_field='embedding_model', model_version_field='embedding_version')
    settings = {'text': {'fields': ['body']}, 'representations': {'dense': contract},
                'search': {'exact': True}}
    sql('CREATE TABLE conf_docs(id bigint PRIMARY KEY,body text NOT NULL,embedding jsonb,'
        'embedding_source text,embedding_incarnation uuid,embedding_model text,embedding_version text)')
    sql("INSERT INTO conf_docs(id,body) SELECT n,'configurable search '||n FROM generate_series(1,40) n")
    bad = dict(settings, engine={'vectors': {'missing': {'datatype': 'float16'}}})
    assert '22023' in sql("SELECT qdrant.create_index('conf_bad','conf_docs','id','"+json.dumps(bad)+"')", ok=False)
    sql("SELECT qdrant.create_index('conf_docs','conf_docs','id','"+json.dumps(settings)+"')")
    ready('conf_docs')
    for request in json.loads(sql("SELECT qdrant.encoding_inputs('conf_docs','dense',100)")):
        n = int(request['key']['value'])
        vector = [1.0, n / 40.0, 0.5, (n % 7) / 7.0]
        sql("UPDATE conf_docs SET embedding='"+json.dumps(vector)+"',embedding_source='"+request['source_fingerprint']+
            "',embedding_incarnation='"+request['incarnation']+"',embedding_model='conf-model',embedding_version='r1' WHERE id="+str(n))
    ready('conf_docs')
    query = json.dumps({'dense': {'model_id': 'conf-model', 'model_version': 'r1', 'vector': [1.0, 1.0, 0.5, 0.0]}})

    def semantic():
        return json.loads(sql("SELECT coalesce(jsonb_agg(source_key ORDER BY rank),'[]') FROM qdrant.search('conf_docs','search','semantic',5,'"+query+"')"))

    def text():
        return json.loads(sql("SELECT coalesce(jsonb_agg(source_key ORDER BY rank),'[]') FROM qdrant.search('conf_docs','configurable','text',5)"))

    exact_semantic, exact_text = semantic(), text()
    assert len(exact_semantic) == 5 and len(exact_text) == 5

    # Query-only: applied in place, no new generation.
    generation = sql("SELECT generation_no FROM qdrant_internal.index_catalog WHERE index_name='conf_docs'")
    result = json.loads(sql("SELECT qdrant.configure_index('conf_docs','{\"search\":{\"exact\":false,\"hnsw_ef\":64,\"quantization\":{\"rescore\":true,\"oversampling\":2}}}')"))
    assert result['classification'] == 'query_only' and result['task_id'] is None, result
    assert sql("SELECT generation_no FROM qdrant_internal.index_catalog WHERE index_name='conf_docs'") == generation
    assert json.loads(sql("SELECT qdrant.index_status('conf_docs')"))['search_settings']['hnsw_ef'] == 64
    # Below the indexing threshold approximate search scans exactly, so results match.
    assert semantic() == exact_semantic and text() == exact_text
    unchanged = json.loads(sql("SELECT qdrant.configure_index('conf_docs','{\"search\":{\"exact\":false,\"hnsw_ef\":64,\"quantization\":{\"rescore\":true,\"oversampling\":2}}}')"))
    assert unchanged['classification'] == 'unchanged', unchanged

    # Engine layout: rebuild into a new generation, serving continues, atomic switch.
    engine = {'payload_memory': 'cached', 'vectors': {'dense': {
        'hnsw_config': {'m': 8, 'ef_construct': 64},
        'quantization_config': {'scalar': {'type': 'int8', 'quantile': 0.99, 'always_ram': True}},
        'datatype': 'float16', 'memory': 'cached'}}}
    result = json.loads(sql("SELECT qdrant.configure_index('conf_docs','"+json.dumps({'engine': engine})+"')"))
    assert result['classification'] == 'reindex' and result['task_id'], result
    assert semantic() == exact_semantic
    task = json.loads(sql("SELECT qdrant.await_task('"+result['task_id']+"',60000)"))
    assert task['succeeded'], task
    status = ready('conf_docs')
    assert status['engine_config'] == engine, status['engine_config']
    assert int(sql("SELECT generation_no FROM qdrant_internal.index_catalog WHERE index_name='conf_docs'")) > int(generation)
    assert json.loads(sql("SELECT settings->'engine' FROM qdrant_internal.index_catalog WHERE index_name='conf_docs'")) == engine
    assert text() == exact_text
    # float16 storage and int8 quantization keep this small fixture's ranking.
    assert semantic()[:3] == exact_semantic[:3], (semantic(), exact_semantic)
    # Writes after the switch land in the reconfigured generation.
    ticket = ticket_from(sql("BEGIN; UPDATE conf_docs SET body='reconfigured layout' WHERE id=3; SELECT qdrant.track_changes('conf_docs'); COMMIT"))
    assert json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',30000)"))['durable']
    assert json.loads(sql("SELECT coalesce(jsonb_agg(source_key),'[]') FROM qdrant.search('conf_docs','reconfigured','text',5)")) == ['3']
    # The float16 slot refuses model outputs outside its storage range.
    stale = [r for r in json.loads(sql("SELECT qdrant.encoding_inputs('conf_docs','dense',100)")) if r['key']['value'] in (3, '3')]
    assert len(stale) == 1, stale

    def output(vector):
        return ("UPDATE conf_docs SET embedding='"+json.dumps(vector)+"',embedding_source='"+stale[0]['source_fingerprint']+
                "',embedding_incarnation='"+stale[0]['incarnation']+"',embedding_model='conf-model',embedding_version='r1' WHERE id=3")
    assert '22023' in sql(output([70000.0, 1.0, 0.0, 0.0]), ok=False)
    sql(output([1.0, 0.1, 0.5, 0.0]))
    ready('conf_docs')
    # Replay compares against the post-write state of the reconfigured generation.
    final_text = text()
    assert '3' not in final_text and len(final_text) == 5, final_text

    # Rejections.
    for change, code in [({'engine': {'vectors': {'dense': {'datatype': 'float64'}}}}, '22023'),
                         ({'engine': {'vectors': {'dense': {'quantization_config': {'scalar': {'type': 'int4'}}}}}}, '22023'),
                         ({'engine': {'vectors': {'dense': {'datatype': 'uint8'}}}}, '0A000'),
                         ({'engine': {'vectors': {'dense': {'hnsw_config': {'ef_construct': 1}}}}}, '22023'),
                         ({'search': {'hnsw_ef': 0}}, '22023'),
                         ({'search': {'unknown': 1}}, '22023'),
                         ({'text': {'fields': ['other']}}, '0A000'),
                         ({'bogus': {}}, '22023')]:
        assert code in sql("SELECT qdrant.configure_index('conf_docs','"+json.dumps(change)+"')", ok=False), change
    assert '42501' in sql("SET ROLE pgq_writer; SELECT qdrant.configure_index('conf_docs','{}')", ok=False)
    checks.append('configure_index: query-only search settings in place; engine HNSW/quantization/datatype/memory reindex with serving continuity and atomic switch; invalid layouts rejected')

    def replay():
        assert text() == final_text
    return replay
