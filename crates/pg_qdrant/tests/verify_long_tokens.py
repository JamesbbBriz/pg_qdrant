"""Long declared token matrices retain bounded native work and durable identity."""
import json


def run(sql, ready, ticket_from, checks):
    name = 'long_token_docs'
    contract = dict(kind='token_vectors', model_id='fixture-long-tokens', model_version='r1',
                    tokenizer='fixture-long-r1', dimensions=48, distance='dot', normalization='none',
                    storage_precision='float32', max_tokens=512, comparator='maxsim',
                    vector_field='tokens_vector', fingerprint_field='tokens_source',
                    incarnation_field='tokens_inc', model_id_field='tokens_model',
                    model_version_field='tokens_version')
    literal = lambda value: "'" + value.replace("'", "''") + "'"
    settings = dict(text=dict(fields=['body']), representations=dict(tokens=contract))
    sql('CREATE TABLE long_token_docs(id bigint PRIMARY KEY,body text NOT NULL,tokens_vector jsonb,'
        'tokens_source text,tokens_inc uuid,tokens_model text,tokens_version text)')
    sql("INSERT INTO long_token_docs(id,body) VALUES(1,'longtoken alpha'),"
        "(2,'longtoken alpha'),(3,'longtoken alpha')")
    sql('SELECT qdrant.create_index(' + literal(name) + ',' + literal(name) + ",'id'," +
        literal(json.dumps(settings)) + ')')
    ready(name)
    zero = [0] * 48
    unit = [1] + [0] * 47
    half = [.5] + [0] * 47
    documents = {'1': [zero] * 511 + [unit], '2': [zero] * 128 + [half], '3': [zero] * 128}
    query = dict(tokens=dict(model_id=contract['model_id'], model_version=contract['model_version'],
                             vector=[unit] * 48))

    def search(mode='maxsim', cap=16, ok=True):
        return sql("SELECT coalesce(jsonb_agg(jsonb_build_object('key',source_key,'score',score) "
                   "ORDER BY rank),'[]') FROM qdrant.search(" + literal(name) +
                   ",'longtoken'," + literal(mode) + ',3,' + literal(json.dumps(query)) + ',' +
                   literal(json.dumps(dict(candidate_limit=cap))) + ')', ok=ok)

    def output(request, vector, ok=True):
        values = dict(tokens_vector=json.dumps(vector, separators=(',', ':')),
                      tokens_source=request['source_fingerprint'], tokens_inc=request['incarnation'],
                      tokens_model=contract['model_id'], tokens_version=contract['model_version'])
        return sql('BEGIN; UPDATE long_token_docs SET ' +
                   ','.join(field + '=' + literal(value) for field, value in values.items()) +
                   ' WHERE id=' + request['key']['value'] + '; SELECT qdrant.track_changes(' +
                   literal(name) + '); COMMIT', ok=ok)

    def await_output(result):
        ticket = ticket_from(result)
        state = json.loads(sql('SELECT qdrant.await_changes(' + literal(ticket) + ',10000)'))
        assert state['committed'] and state['applied'] and state['durable'], state
        assert state['pending_events'] == 0 and not state['timed_out'], state

    def pending_inputs():
        return json.loads(sql('SELECT qdrant.encoding_inputs(' + literal(name) + ",'tokens')"))

    def fill():
        for request in pending_inputs():
            assert request['model'] == contract, request
            await_output(output(request, documents[request['key']['value']]))

    requests = {row['key']['value']: row for row in pending_inputs()}
    assert len(requests) == 3
    fill()

    def snapshot():
        return sql("SELECT jsonb_build_object('events',(SELECT count(*) FROM qdrant_internal.outbox "
                   "WHERE index_name='long_token_docs'),'revision',revision,'fingerprint',fingerprint,"
                   "'tokens',jsonb_array_length(t.tokens_vector)) FROM qdrant_internal.source_state s "
                   "JOIN long_token_docs t ON t.id=(s.tagged_key->>'value')::bigint "
                   "WHERE s.index_name='long_token_docs' AND t.id=1")

    def goldens():
        status = ready(name)
        assert status['representations']['tokens']['rows']['ready'] == 3, status
        assert sql('SELECT jsonb_agg(jsonb_array_length(tokens_vector) ORDER BY id) '
                   'FROM long_token_docs') == '[512, 129, 128]'
        # Every nonzero document token lies after position 128; truncating there
        # would produce three zero scores instead of this strict ordering.
        expected = {key: sum(max(sum(a*b for a, b in zip(q, d)) for d in document)
                             for q in query['tokens']['vector'])
                    for key, document in documents.items()}
        assert expected == {'1': 48.0, '2': 24.0, '3': 0.0}, expected
        for mode in ['maxsim', 'precision']:
            hits = json.loads(search(mode))
            assert [hit['key'] for hit in hits] == ['1', '2', '3'], (mode, hits)
            assert all(abs(hit['score'] - expected[hit['key']]) < .00001 for hit in hits), (mode, hits)

    goldens()
    before = snapshot()
    assert '22023' in output(requests['1'], [zero] * 512 + [unit], ok=False)
    assert snapshot() == before, '513-token failure changed the row, identity or outbox'
    explain = json.loads(sql("SELECT qdrant.explain_search('long_token_docs','longtoken','precision',3," +
                             literal(json.dumps(query)) + ",'{\"candidate_limit\":16}')"))
    assert explain['maxsim_contract']['scalar_work_upper_bound'] == 18874368, explain
    assert explain['maxsim_contract']['scalar_work_limit'] == 20000000, explain
    rejected = search('precision', cap=17, ok=False)
    assert '22023' in rejected and 'scalar-work budget' in rejected, rejected
    assert snapshot() == before
    checks += ['ordinary durable model UPDATEs retain 129/512-token width 48 matrices and native tail-token MaxSim goldens',
               '513-token UPDATE rolls back row identity and outbox; 512-token precision cap 16 passes and cap 17 fails the unchanged 20000000 work budget']

    # Generate large data inside PostgreSQL so the test's process argument stays
    # small. This valid declared matrix exceeds the independent 128 KiB IPC bound.
    oversized = "jsonb_build_object('tokens',jsonb_build_object('model_id','fixture-long-tokens'," \
                "'model_version','r1','vector',(SELECT jsonb_agg(to_jsonb(array_fill(" \
                "0.123456789::real,ARRAY[48]))) FROM generate_series(1,512))))"
    rejected = sql("SELECT * FROM qdrant.search('long_token_docs','longtoken','maxsim',3," + oversized + ')', ok=False)
    assert 'byte budget' in rejected, rejected
    pack = "jsonb_build_array(jsonb_build_object('body',repeat('x',491520-" \
           "octet_length(jsonb_build_object('body','')::text)-4{extra})))"
    assert sql('SELECT jsonb_array_length(qdrant_internal.pack_source_events(' + pack.format(extra='') + '))') == '1'
    rejected = sql('SELECT qdrant_internal.pack_source_events(' + pack.format(extra='+1') + ')', ok=False)
    assert '54000' in rejected and 'IPC budget' in rejected, rejected
    assert snapshot() == before
    checks.append('long-token declaration preserves 128 KiB search IPC rejection and exact 491520-byte event-pack boundary')

    await_output(sql("BEGIN; UPDATE long_token_docs SET body='longtoken alpha changed' WHERE id=1; "
                     "SELECT qdrant.track_changes('long_token_docs'); COMMIT"))
    assert '55000' in search(ok=False)
    stale = snapshot()
    assert '55000' in output(requests['1'], documents['1'], ok=False)
    assert snapshot() == stale, 'late model output changed source identity or outbox'
    fill()
    goldens()
    # Clear the output first: identical source content can legitimately make an
    # unchanged matching fingerprint ready again, which is not stale acceptance.
    await_output(sql("BEGIN; UPDATE long_token_docs SET tokens_vector=NULL WHERE id=1; "
                     "SELECT qdrant.track_changes('long_token_docs'); COMMIT"))
    await_output(sql("BEGIN; UPDATE long_token_docs SET body='longtoken alpha' WHERE id=1; "
                     "SELECT qdrant.track_changes('long_token_docs'); COMMIT"))
    fill()
    goldens()
    before_generation = ready(name)['generation']
    task = json.loads(sql("SELECT qdrant.rebuild_index('long_token_docs')"))['task_id']
    result = json.loads(sql('SELECT qdrant.await_task(' + literal(task) + ',60000)'))
    assert result['succeeded'], result
    assert ready(name)['generation'] != before_generation
    goldens()
    checks += ['long-token stale source and late model outputs fail closed before durable restoration',
               'real long-token shadow rebuild and replay preserve tail-token scores and representation readiness']
    return goldens
