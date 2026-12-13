"""Named dense BYOV through source DML, real Edge writes and source rechecks."""
import json
import math
import uuid


def run(sql, ready, ticket_from, checks):
    contract = dict(kind='dense', model_id='fixture-model', model_version='r1',
                    tokenizer='fixture-tokenizer-r1', dimensions=2, distance='dot',
                    normalization='unit', storage_precision='float32', vector_field='embedding',
                    fingerprint_field='embedding_source', incarnation_field='embedding_incarnation',
                    model_id_field='embedding_model', model_version_field='embedding_version')
    settings = {'text': {'fields': ['body']}, 'representations': {'dense': contract},
                'payload': {'quantity': {'field': 'quantity', 'kind': 'integer'}}}
    second = dict(contract, model_version='r2', vector_field='embedding2',fingerprint_field='embedding_source2',
                  incarnation_field='embedding_incarnation2',model_id_field='embedding_model2',model_version_field='embedding_version2')
    settings['representations']['second']=second
    sql('CREATE TABLE model_docs(id bigint PRIMARY KEY,body text NOT NULL,embedding jsonb,'
        'embedding_source text,embedding_incarnation uuid,embedding_model text,embedding_version text,ignored text,'
        'embedding2 jsonb,embedding_source2 text,embedding_incarnation2 uuid,embedding_model2 text,embedding_version2 text,quantity bigint DEFAULT 0)')
    sql("INSERT INTO model_docs(id,body,ignored) VALUES(1,'blue whale','private unrelated value'),(2,'orange tree',NULL)")
    bad = json.loads(json.dumps(settings))
    bad['representations']['dense']['dimensions'] = 5000
    assert '0A000' in sql("SELECT qdrant.create_index('bad_model','model_docs','id','"+json.dumps(bad)+"')",ok=False)
    assert sql("SELECT count(*) FROM qdrant_internal.index_catalog WHERE index_name='bad_model'") == '0'
    assert sql("SELECT count(*) FROM pg_trigger WHERE tgrelid='model_docs'::regclass AND NOT tgisinternal") == '0'
    sql("SELECT qdrant.create_index('model_docs','model_docs','id','"+json.dumps(settings)+"')")
    ready('model_docs')
    requests = json.loads(sql("SELECT qdrant.encoding_inputs('model_docs','dense')"))
    assert len(requests) == 2 and all(r['model'] == contract for r in requests)
    assert all('ignored' not in r for r in requests)
    query = json.dumps({'dense': {'model_id': 'fixture-model', 'model_version': 'r1', 'vector': [1, 0]}})

    def semantic():
        return sql("SELECT coalesce(jsonb_agg(source_key ORDER BY rank),'[]') FROM qdrant.search('model_docs','model','semantic',10,'"+query+"')")

    assert '55000' in sql("SELECT * FROM qdrant.search('model_docs','model','semantic',10,'"+query+"')",ok=False)

    def write_output(request, vector, ok=True):
        return sql("BEGIN; UPDATE model_docs SET embedding='"+json.dumps(vector)+"',embedding_source='"+
                   request['source_fingerprint']+"',embedding_incarnation='"+request['incarnation']+
                   "',embedding_model='fixture-model',embedding_version='r1' WHERE id="+request['key']['value']+
                   "; SELECT qdrant.track_changes('model_docs'); COMMIT",ok=ok)

    for request in requests:
        vector = [1, 0] if request['key']['value'] == '1' else [0, 1]
        ticket = ticket_from(write_output(request, vector))
        assert json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',10000)"))['durable']
    assert semantic() == '["1", "2"]',semantic()
    status = json.loads(sql("SELECT qdrant.index_status('model_docs')"))['representations']['dense']
    assert status['contract']==contract and status['rows']['ready']==2,status
    assert sql("SELECT count(*) FROM qdrant_internal.representation_state WHERE index_name='model_docs' AND representation_fingerprint ~ '^[0-9a-f]{64}$'")=='2'
    assert sql("SELECT count(*) FROM qdrant_internal.outbox WHERE index_name='model_docs' AND projection::text LIKE '%private unrelated value%'")=='0'
    checks += ['declared dense contracts, failed registration rollback, encoding inputs and real Edge semantic SQL']
    before=json.loads(sql("SELECT qdrant.retrieve('model_docs','[\"1\"]')"))['items'][0]
    ticket=ticket_from(sql("BEGIN; UPDATE model_docs SET quantity=7 WHERE id=1; SELECT qdrant.track_changes('model_docs'); COMMIT"))
    assert json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',30000)"))['durable']
    after=json.loads(sql("SELECT qdrant.retrieve('model_docs','[\"1\"]')"))['items'][0]
    assert after['source_fingerprint']==before['source_fingerprint'] and after['payload_fingerprint']!=before['payload_fingerprint'] and after['attributes']['quantity']==7
    assert semantic()=='["1", "2"]'
    assert json.loads(sql("SELECT qdrant.index_status('model_docs')"))['representations']['dense']['rows']['ready']==2
    checks.append('payload-only source update preserves ready model output and actual native semantic results')

    def hybrid_goldens(q='blue'):
        branches=[]
        for mode, vectors in [('text','{}'),('semantic',query)]:
            branches.append(json.loads(sql("SELECT coalesce(jsonb_agg(jsonb_build_object('key',source_key,'score',score) ORDER BY rank),'[]') FROM qdrant.search('model_docs','"+q+"','"+mode+"',10,'"+vectors+"')")))
        for fusion in ['rrf','dbsf']:
            expected={}
            for branch in branches:
                values=[hit['score'] for hit in branch]
                mean=sum(values)/len(values) if values else 0
                variance=sum((v-mean)**2 for v in values)/(len(values)-1) if len(values)>1 else 0
                for rank,hit in enumerate(branch):
                    normalized=1/(rank+2) if fusion=='rrf' else (
                        .5+(hit['score']-mean)/(6*math.sqrt(variance)) if variance else .5)
                    expected[hit['key']]=expected.get(hit['key'],0)+normalized
            results=json.loads(sql("SELECT coalesce(jsonb_agg(jsonb_build_object('key',source_key,'score',score,'plan',provenance->>'plan') ORDER BY rank),'[]') FROM qdrant.search('model_docs','"+q+"','hybrid',10,'"+query+"','{\"fusion\":\""+fusion+"\"}')"))
            assert {hit['key'] for hit in results}==set(expected),(results,expected)
            for hit in results:
                assert abs(hit['score']-expected[hit['key']])<.00001,(fusion,hit,expected)
                assert hit['plan']=='hybrid_bm25_dense_'+fusion
            assert [hit['score'] for hit in results]==sorted([hit['score'] for hit in results],reverse=True)
        plan=json.loads(sql("SELECT qdrant.explain_search('model_docs','"+q+"','hybrid',10,'"+query+"')"))
        assert plan['fusion']=='rrf' and plan['fusion_contract']['rrf_k']==2
        assert plan['fusion_contract']['branches']==['bm25','dense'] and plan['fusion_contract']['candidate_limit_per_branch']==50

    for q in ['blue','orange','nolexicalmatch']:
        hybrid_goldens(q)
    bounded=json.loads(sql("SELECT jsonb_agg(jsonb_build_object('key',source_key,'score',score)) FROM qdrant.search('model_docs','blue','hybrid',1,'"+query+"','{\"candidate_limit\":1}')"))
    assert len(bounded)==1 and bounded[0]['key']=='1' and abs(bounded[0]['score']-1)<.00001,bounded
    assert '22023' in sql("SELECT * FROM qdrant.search('model_docs','blue','hybrid',10,'"+query+"','{\"fusion\":\"sum\"}')",ok=False)
    assert '22023' in sql("SELECT * FROM qdrant.search('model_docs','blue','text',10,'{}','{\"fusion\":\"rrf\"}')",ok=False)
    assert '22023' in sql("SELECT * FROM qdrant.search('model_docs','blue','hybrid')",ok=False)
    assert '42501' in sql("SET ROLE pgq_writer; SELECT * FROM qdrant.search('model_docs','blue','hybrid',10,'"+query+"')",ok=False)
    checks += ['native two-branch RRF/DBSF match independent score goldens, disjoint and empty lexical candidates',
               'hybrid provenance, bounded branches, invalid fusion and unauthorized admission']

    # A text-only update retains source model columns but removes their vector.
    old = next(r for r in requests if r['key']['value']=='1')
    ticket = ticket_from(sql("BEGIN; UPDATE model_docs SET body='purple whale' WHERE id=1; SELECT qdrant.track_changes('model_docs'); COMMIT"))
    assert json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',10000)"))['durable']
    status=json.loads(sql("SELECT qdrant.index_status('model_docs')"))['representations']['dense']['rows']
    assert status['stale']==1 and status['ready']==1,status
    assert '55000' in write_output(old,[1,0],ok=False)
    secondary=json.loads(sql("SELECT qdrant.encoding_inputs('model_docs','second')"))[0]
    ticket=ticket_from(sql("BEGIN; UPDATE model_docs SET embedding2='[0,1]',embedding_source2='"+
       secondary['source_fingerprint']+"',embedding_incarnation2='"+secondary['incarnation']+
       "',embedding_model2='fixture-model',embedding_version2='r2' WHERE id="+secondary['key']['value']+
       "; SELECT qdrant.track_changes('model_docs'); COMMIT"))
    assert json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',10000)"))['durable']
    assert sql("SELECT count(*) FROM qdrant_internal.representation_state WHERE index_name='model_docs' AND name='second' AND state='ready'")=='1'
    assert '55000' in sql("SELECT * FROM qdrant.search('model_docs','model','semantic',10,'"+query+"')",ok=False)
    assert '55000' in sql("SELECT * FROM qdrant.search('model_docs','model','hybrid',10,'"+query+"')",ok=False)
    # Inspect actual native candidates; SQL admission cannot hide a retained slot.
    native = "SELECT qdrant_internal.p1_search((SELECT jsonb_build_object('operation','source_search','index_id',i.index_id,'generation',i.generation,'storage_epoch',c.storage_epoch,'q','model','top_k',10,'representation_query',jsonb_build_object('representation','dense','model_id','fixture-model','model_version','r1','vector','[1,0]'::jsonb)) FROM qdrant_internal.index_catalog i JOIN qdrant_internal.consumer_state c USING(index_name) WHERE i.index_name='model_docs'),10000)"
    candidates=json.loads(sql(native))
    assert [h['payload']['source_key']['value'] for h in candidates]==['2'],candidates
    current=json.loads(sql("SELECT qdrant.encoding_inputs('model_docs','dense')"))[0]
    assert current['text']=='purple whale' and current['source_fingerprint']!=old['source_fingerprint']
    assert '22023' in write_output(current,[1,0,0],ok=False)
    assert '22023' in write_output(current,[2,0],ok=False)
    assert '22023' in write_output(current,[1e100,0],ok=False)
    wrong=query.replace('"r1"','"r2"')
    assert '22023' in sql("SELECT * FROM qdrant.search('model_docs','model','semantic',10,'"+wrong+"')",ok=False)
    ticket=ticket_from(write_output(current,[1,0]))
    assert json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',10000)"))['durable']
    assert semantic()=='["1", "2"]'
    checks += ['text changes mark dense stale, native vector removal, late/dimension/norm/range/model rejection',
               'independent named model output does not require unrelated stale slots to be ready']

    # DELETE/reuse must fence both old model completions and old native points.
    ticket=ticket_from(sql("BEGIN; DELETE FROM model_docs WHERE id=1; INSERT INTO model_docs(id,body) VALUES(1,'new whale'); SELECT qdrant.track_changes('model_docs'); COMMIT"))
    assert json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',10000)"))['durable']
    assert '55000' in write_output(current,[1,0],ok=False)
    current=json.loads(sql("SELECT qdrant.encoding_inputs('model_docs','dense')"))[0]
    assert current['incarnation']!=old['incarnation']
    ticket=ticket_from(write_output(current,[1,0]))
    assert json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',10000)"))['durable']
    assert semantic()=='["1", "2"]'
    checks += ['dense output incarnation fencing across DELETE/key reuse']

    # Failed model writes roll back the source and all representation metadata.
    revision=sql("SELECT revision FROM qdrant_internal.source_state WHERE index_name='model_docs' AND tagged_key->>'value'='1'")
    sql("BEGIN; UPDATE model_docs SET embedding=NULL WHERE id=1; ROLLBACK")
    assert sql("SELECT revision FROM qdrant_internal.source_state WHERE index_name='model_docs' AND tagged_key->>'value'='1'")==revision
    assert semantic()=='["1", "2"]'
    assert '42501' in sql("SET ROLE pgq_writer; SELECT qdrant.encoding_inputs('model_docs','dense')",ok=False)
    assert '42501' in sql("SET ROLE pgq_writer; SELECT * FROM qdrant.search('model_docs','model','semantic',10,'"+query+"')",ok=False)
    checks += ['dense rollback and unauthorized encoding/search rejection']

    # The declared maximum dimension must be usable across both IPC boundaries.
    wide=dict(contract,dimensions=4096)
    sql('CREATE TABLE wide_docs (LIKE model_docs INCLUDING ALL)')
    sql("INSERT INTO wide_docs(id,body) VALUES(1,'wide representation')")
    wide_slots={'dense':wide, **{metric:dict(wide,distance=metric) for metric in ['cosine','euclid','manhattan']}}
    sql("SELECT qdrant.create_index('wide_docs','wide_docs','id','"+json.dumps({'text':{'fields':['body']},'representations':wide_slots})+"')")
    ready('wide_docs')
    wide_request=json.loads(sql("SELECT qdrant.encoding_inputs('wide_docs','dense')"))[0]
    vector=json.dumps([0.015625]*4096)
    ticket=ticket_from(sql("BEGIN; UPDATE wide_docs SET embedding='"+vector+"',embedding_source='"+
        wide_request['source_fingerprint']+"',embedding_incarnation='"+wide_request['incarnation']+
        "',embedding_model='fixture-model',embedding_version='r1' WHERE id=1; SELECT qdrant.track_changes('wide_docs'); COMMIT"))
    assert json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',10000)"))['durable']
    wide_query=json.dumps({'dense':{'model_id':'fixture-model','model_version':'r1','vector':[0.015625]*4096}})
    assert len(wide_query)>16384
    assert sql("SELECT source_key FROM qdrant.search('wide_docs','wide','semantic',10,'"+wide_query+"')")=='1'
    for metric, expected in [('dense',1),('cosine',1),('euclid',0),('manhattan',0)]:
        metric_query=json.dumps({metric:{'model_id':'fixture-model','model_version':'r1','vector':[0.015625]*4096}})
        score=float(sql("SELECT score FROM qdrant.search('wide_docs','wide','semantic',10,'"+metric_query+"')"))
        assert abs(score-expected)<0.0001,(metric,score)
    sql("SELECT qdrant.drop_index('wide_docs')")
    checks += ['4096-dimensional model output and native query use bounded source/search IPC profiles',
               'native dot, cosine, Euclidean and Manhattan distances match declared dense schemas']

    verify_encoding_failures(sql, ready, ticket_from, checks, contract)

    def replayed():
        ready('model_docs')
        assert semantic()=='["1", "2"]'
        hybrid_goldens('whale')
    return replayed


def verify_encoding_failures(sql, ready, ticket_from, checks, contract):
    """Encoder failure reports are version-fenced, excluded and owner-retryable."""
    sql('CREATE TABLE failure_docs(id bigint PRIMARY KEY,body text NOT NULL,embedding jsonb,'
        'embedding_source text,embedding_incarnation uuid,embedding_model text,embedding_version text)')
    sql("INSERT INTO failure_docs(id,body) VALUES(1,'alpha failure'),(2,'beta failure')")
    sql("SELECT qdrant.create_index('failure_docs','failure_docs','id','" +
        json.dumps({'text': {'fields': ['body']}, 'representations': {'dense': contract}}) + "')")
    ready('failure_docs')
    query = json.dumps({'dense': {'model_id': 'fixture-model', 'model_version': 'r1', 'vector': [1, 0]}})

    def inputs():
        return {r['key']['value']: r for r in
                json.loads(sql("SELECT qdrant.encoding_inputs('failure_docs','dense')"))}

    def rows():
        return json.loads(sql("SELECT qdrant.index_status('failure_docs')"))['representations']['dense']

    def report(request, error='model timeout', ok=True, role=None):
        prefix = 'SET ROLE ' + role + '; ' if role else ''
        return sql(prefix + "SELECT qdrant.report_encoding_failure('failure_docs','dense','" +
                   json.dumps(request['key']) + "','" + request['incarnation'] + "','" +
                   request['source_fingerprint'] + "','" + error + "')", ok=ok)

    def commit(statement):
        ticket = ticket_from(sql('BEGIN; ' + statement + "; SELECT qdrant.track_changes('failure_docs'); COMMIT"))
        assert json.loads(sql("SELECT qdrant.await_changes('" + ticket + "',10000)"))['durable']

    def write_output(request, vector):
        commit("UPDATE failure_docs SET embedding='" + json.dumps(vector) + "',embedding_source='" +
               request['source_fingerprint'] + "',embedding_incarnation='" + request['incarnation'] +
               "',embedding_model='fixture-model',embedding_version='r1' WHERE id=" + request['key']['value'])

    requests = inputs()
    assert set(requests) == {'1', '2'}, requests
    first = requests['1']
    reported = json.loads(report(first))
    assert reported['state'] == 'failed' and reported['previous_state'] == 'missing', reported
    status = rows()
    assert status['rows'] == {'ready': 0, 'stale': 0, 'missing': 1, 'failed': 1}, status
    failure = status['last_failure']
    assert failure['error'] == 'model timeout' and failure['key'] == first['key'], failure
    assert failure['incarnation'] == first['incarnation'] and failure['failed_at'], failure
    assert set(inputs()) == {'2'}
    # A repeated report for the same version refreshes the reason.
    report(first, 'gpu out of memory')
    assert rows()['last_failure']['error'] == 'gpu out of memory'
    # The reason is bounded before any state change.
    assert '22023' in report(first, 'x' * 1025, ok=False)
    assert '22023' in report(first, '', ok=False)
    report(first, 'y' * 1024)
    assert rows()['last_failure']['error'] == 'y' * 1024
    checks.append('encoder failure report marks the exact slot failed, bounds the reason and leaves encoding inputs')

    write_output(requests['2'], [0, 1])
    status = rows()
    assert status['rows'] == {'ready': 1, 'stale': 0, 'missing': 0, 'failed': 1}, status
    assert '55000' in sql("SELECT * FROM qdrant.search('failure_docs','failure','semantic',10,'" + query + "')", ok=False)
    assert '55000' in sql("SELECT * FROM qdrant.search('failure_docs','failure','hybrid',10,'" + query + "')", ok=False)
    # A ready slot cannot be overwritten by a failure report.
    assert '55000' in report(requests['2'], ok=False)
    # Same-version recapture (identical text, new revision) keeps the reported failure.
    revision = "SELECT revision FROM qdrant_internal.source_state WHERE index_name='failure_docs' AND tagged_key->>'value'='1'"
    before = int(sql(revision))
    commit("UPDATE failure_docs SET body=body WHERE id=1")
    assert int(sql(revision)) == before + 1
    assert rows()['rows']['failed'] == 1 and rows()['last_failure']['error'] == 'y' * 1024
    checks.append('failed slots keep semantic and hybrid admission closed and survive same-version recapture')

    sql('GRANT SELECT ON failure_docs TO pgq_writer')
    assert '42501' in report(first, role='pgq_writer', ok=False)
    assert '42501' in sql("SET ROLE pgq_writer; SELECT qdrant.retry_encoding_failures('failure_docs','dense')", ok=False)
    assert '42501' in sql("SET ROLE pgq_writer; SELECT qdrant.encoding_inputs('failure_docs','dense')", ok=False)
    sql('REVOKE SELECT ON failure_docs FROM pgq_writer')
    assert rows()['rows']['failed'] == 1
    # Owner-domain access alone is not enough: reporting needs the same UPDATE
    # privilege on every declared output column as delivering an output.
    sql('CREATE ROLE pgq_encoder_owner NOLOGIN')
    sql('CREATE TABLE failure_cols(id bigint PRIMARY KEY,body text NOT NULL,embedding jsonb,'
        'embedding_source text,embedding_incarnation uuid,embedding_model text,embedding_version text)')
    sql("INSERT INTO failure_cols(id,body) VALUES(1,'column failure')")
    sql('ALTER TABLE failure_cols OWNER TO pgq_encoder_owner')
    sql("SET ROLE pgq_encoder_owner; SELECT qdrant.create_index('failure_cols','failure_cols','id','" +
        json.dumps({'text': {'fields': ['body']}, 'representations': {'dense': contract}}) + "')")
    ready('failure_cols')
    sql('REVOKE UPDATE ON failure_cols FROM pgq_encoder_owner; '
        'GRANT UPDATE(body,embedding,embedding_source,embedding_incarnation,embedding_model) ON failure_cols TO pgq_encoder_owner')
    column_request = json.loads(sql("SELECT qdrant.encoding_inputs('failure_cols','dense')"))[0]

    def column_report(ok=False):
        return sql("SET ROLE pgq_encoder_owner; SELECT qdrant.report_encoding_failure('failure_cols','dense','" +
                   json.dumps(column_request['key']) + "','" + column_request['incarnation'] + "','" +
                   column_request['source_fingerprint'] + "','column check')", ok=ok)
    denied = column_report()
    assert '42501' in denied and 'Model output column UPDATE required' in denied, denied
    denied = sql("SET ROLE pgq_encoder_owner; SELECT qdrant.encoding_inputs('failure_cols','dense')", ok=False)
    assert '42501' in denied and 'Model output column UPDATE required' in denied, denied
    sql('GRANT UPDATE(embedding_version) ON failure_cols TO pgq_encoder_owner')
    assert json.loads(column_report(ok=True).splitlines()[-1])['state'] == 'failed'
    sql("SELECT qdrant.drop_index('failure_cols')")
    sql('DROP TABLE failure_cols; DROP ROLE pgq_encoder_owner')

    retried = json.loads(sql("SELECT qdrant.retry_encoding_failures('failure_docs','dense')"))
    assert retried['reset'] == 1, retried
    status = rows()
    assert status['rows'] == {'ready': 1, 'stale': 1, 'missing': 0, 'failed': 0}, status
    assert status['last_failure'] is None, status
    again = inputs()
    assert set(again) == {'1'} and again['1']['source_fingerprint'] == first['source_fingerprint']
    assert json.loads(sql("SELECT qdrant.retry_encoding_failures('failure_docs','dense')"))['reset'] == 0
    assert '22023' in sql("SELECT qdrant.retry_encoding_failures('failure_docs','absent')", ok=False)
    checks.append('unauthorized failure report/retry rejected; owner retry re-admits current failed slots')

    # A body change resets the failure; the old version's report is stale.
    report(first)
    commit("UPDATE failure_docs SET body='alpha changed' WHERE id=1")
    status = rows()
    assert status['rows']['failed'] == 0 and status['last_failure'] is None, status
    assert '55000' in report(first, ok=False)
    current = inputs()['1']
    assert current['source_fingerprint'] != first['source_fingerprint']
    assert '55000' in report(dict(current, incarnation=str(uuid.uuid4())), ok=False)
    report(current, 'transient failure')
    assert rows()['rows']['failed'] == 1
    # A valid output for the failed version still completes the slot.
    write_output(current, [1, 0])
    status = rows()
    assert status['rows'] == {'ready': 2, 'stale': 0, 'missing': 0, 'failed': 0}, status
    assert status['last_failure'] is None, status
    assert sql("SELECT coalesce(jsonb_agg(source_key ORDER BY rank),'[]') FROM qdrant.search("
               "'failure_docs','failure','semantic',10,'" + query + "')") == '["1", "2"]'
    assert '55000' in report(current, ok=False)
    checks.append('text change resets failure and fences stale reports; valid output after failure becomes ready')

    # DELETE/key reuse also resets a reported failure and fences the old incarnation.
    commit("UPDATE failure_docs SET body='gamma failure' WHERE id=2")
    target = inputs()['2']
    report(target)
    commit("DELETE FROM failure_docs WHERE id=2; INSERT INTO failure_docs(id,body) VALUES(2,'gamma failure')")
    assert rows()['rows']['failed'] == 0
    assert '55000' in report(target, ok=False)
    reused = inputs()['2']
    assert reused['incarnation'] != target['incarnation']
    assert reused['source_fingerprint'] == target['source_fingerprint']
    checks.append('DELETE/key reuse resets a failed slot and rejects the old incarnation report')
    sql("SELECT qdrant.drop_index('failure_docs')")
    sql('DROP TABLE failure_docs')
