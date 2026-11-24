"""Bounded outbox retention keeps the newest event per key and rebuilds intact."""
import json


def run(sql, ready, ticket_from, checks, spawn, finish, wait_session):
    sql('CREATE TABLE comp_docs(id bigint PRIMARY KEY, body text NOT NULL)')
    sql("INSERT INTO comp_docs SELECT n,'compaction seed '||n FROM generate_series(1,20) n")
    sql("SELECT qdrant.create_index('comp_docs','comp_docs','id','{\"text\":{\"fields\":[\"body\"]}}')")
    ready('comp_docs')
    tickets = []
    for round_ in range(5):
        tickets.append(ticket_from(sql("BEGIN; UPDATE comp_docs SET body='compaction round "+str(round_)+
                                       " '||id; SELECT qdrant.track_changes('comp_docs'); COMMIT")))
    sql("UPDATE comp_docs SET body='untracked final '||id WHERE id<=10")
    ready('comp_docs')
    for ticket in tickets:
        assert json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',30000)"))['durable']
    before = int(sql("SELECT count(*) FROM qdrant_internal.outbox WHERE index_name='comp_docs'"))
    assert before == 20 + 5 * 20 + 10, before

    def hits(q):
        return json.loads(sql("SELECT coalesce(jsonb_agg(source_key ORDER BY source_key::int),'[]') FROM qdrant.search('comp_docs','"+q+"','text',50)"))

    expected_final, expected_round = hits('untracked'), hits('round')
    assert len(expected_final) == 10 and len(expected_round) == 10

    # Within retention, ticketed events stay; only untracked superseded rows go.
    result = json.loads(sql("SELECT qdrant.compact_index('comp_docs')"))
    assert result['compacted'] and result['expired_tickets'] == 0, result
    # The 20 untracked backfill events are superseded; ticketed rounds stay.
    assert result['removed_events'] == 20, result
    assert json.loads(sql("SELECT qdrant.await_changes('"+tickets[0]+"',1000)"))['durable']

    # Past retention: tickets expire and only the newest event per key remains.
    result = json.loads(sql("SET qdrant.ticket_retention_seconds=0; SELECT qdrant.compact_index('comp_docs')").splitlines()[-1])
    assert result['expired_tickets'] == 5 and result['retained_events'] == 20, result
    assert sql("SELECT count(DISTINCT tagged_key) FROM qdrant_internal.outbox WHERE index_name='comp_docs'") == '20'
    assert '22023' in sql("SELECT qdrant.await_changes('"+tickets[0]+"',100)", ok=False)
    assert hits('untracked') == expected_final and hits('round') == expected_round

    # A rebuild after compaction still covers every key.
    task = json.loads(sql("SELECT qdrant.rebuild_index('comp_docs')"))['task_id']
    result = json.loads(sql("SELECT qdrant.await_task('"+task+"',60000)"))
    assert result['succeeded'], (result, sql('SELECT qdrant_internal.p0_ping()'),
        sql("SELECT jsonb_agg(jsonb_build_object('index',i.index_name,'state',r.state,'error',r.last_error,'updated',r.updated_at)) FROM qdrant_internal.generation_reservations r JOIN qdrant_internal.index_catalog i USING(index_id) WHERE r.state NOT IN ('succeeded')"))
    ready('comp_docs')
    assert hits('untracked') == expected_final and hits('round') == expected_round
    assert hits('compaction') == [str(n) for n in range(11, 21)]
    # New writes after compaction are delivered normally.
    ticket = ticket_from(sql("BEGIN; DELETE FROM comp_docs WHERE id=1; SELECT qdrant.track_changes('comp_docs'); COMMIT"))
    assert json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',30000)"))['durable']
    assert '1' not in hits('untracked')
    assert '42501' in sql("SET ROLE pgq_writer; SELECT qdrant.compact_index('comp_docs')", ok=False)

    # Idle compaction never waits on an index held by an open drop transaction.
    sql('CREATE TABLE comp_lock(id bigint PRIMARY KEY, body text NOT NULL)')
    sql("INSERT INTO comp_lock VALUES(1,'held index')")
    sql("SELECT qdrant.create_index('comp_lock','comp_lock','id','{\"text\":{\"fields\":[\"body\"]}}')")
    ready('comp_lock')
    sql("DELETE FROM qdrant_internal.outbox_compaction WHERE index_name='comp_lock'")
    holder = spawn("BEGIN; SELECT qdrant.drop_index('comp_lock'); SELECT pg_sleep(6); ROLLBACK", 'pgq_compaction_drop_hold')
    wait_session('pgq_compaction_drop_hold', "wait_event='PgSleep'")
    ticket = ticket_from(sql("BEGIN; UPDATE comp_docs SET body='held delivery' WHERE id=2; SELECT qdrant.track_changes('comp_docs'); COMMIT"))
    assert json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',4000)"))['durable']
    assert holder.poll() is None, 'delivery must complete while the drop transaction is still open'
    finish(holder)
    ready('comp_lock')
    assert json.loads(sql("SELECT qdrant.compact_index('comp_lock')"))['compacted']
    sql("SELECT qdrant.drop_index('comp_lock')")
    checks.append('outbox compaction: acked superseded events removed, newest event per key retained, ticket expiry after retention, rebuild after compaction intact, idle pass skips an index held by an open drop transaction')

    def replay():
        assert hits('round') == expected_round
    return replay
