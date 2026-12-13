"""Bounded source-batch retries, quarantine, retry_index and backlog visibility."""
import json
import os
import signal
import time


def run(sql, ready, ticket_from, checks):
    def status(index='out_docs'):
        return json.loads(sql("SELECT qdrant.index_status('"+index+"')"))

    def hits(q, index='out_docs'):
        return json.loads(sql("SELECT coalesce(jsonb_agg(source_key ORDER BY source_key::int),'[]') FROM qdrant.search('"+index+"','"+q+"','text',100)"))

    def poison(body):
        # Superuser-only fault: the capture trigger records the real row, then
        # the ledger body is replaced in the same transaction with one the
        # helper deterministically rejects (over its 65536-byte event bound).
        return ticket_from(sql(
            "BEGIN; UPDATE out_docs SET body='"+body+"' WHERE id=2; "
            "UPDATE qdrant_internal.source_state SET body=repeat('x',70000) "
            "WHERE index_name='out_docs' AND tagged_key->>'value'='2'; "
            "SELECT qdrant.track_changes('out_docs'); COMMIT"))

    def wait_failures(minimum, timeout=30):
        end = time.monotonic()+timeout
        while time.monotonic() < end:
            current = status()
            if current['consecutive_failures'] >= minimum:
                return current
            time.sleep(.02)
        raise AssertionError(current)

    for name in ['out_docs', 'out_other']:
        sql('CREATE TABLE '+name+'(id bigint PRIMARY KEY, body text NOT NULL)')
        sql("INSERT INTO "+name+" SELECT n,'outbox seed '||n FROM generate_series(1,3) n")
        sql("SELECT qdrant.create_index('"+name+"','"+name+"','id','{\"text\":{\"fields\":[\"body\"]}}')")
        ready(name)
    fresh = status()
    assert fresh['pending_events'] == 0 and fresh['oldest_pending_age_seconds'] is None, fresh
    assert fresh['outbox_events'] == 3 and fresh['consecutive_failures'] == 0, fresh
    assert fresh['retry_limit'] == 3 and fresh['next_retry_at'] is None, fresh

    # 1. A transient failure is retried with backoff in the same epoch and
    #    recovers once the batch can be applied; the index never quarantines.
    epoch = fresh['storage_epoch']
    ticket = poison('transient poison')
    first = wait_failures(1)
    assert first['state'] in ('building', 'dirty') and first['consecutive_failures'] < 3, first
    assert 'exceeds bounds' in first['last_error'], first
    sql("UPDATE out_docs SET body='transient repaired' WHERE id=2")
    result = json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',30000)"))
    assert result['durable'] and result['error'] is None, result
    recovered = ready('out_docs')
    assert recovered['consecutive_failures'] == 0 and recovered['last_error'] is None, recovered
    assert recovered['storage_epoch'] == epoch and recovered['next_retry_at'] is None, recovered
    assert hits('transient') == ['2']

    # 2. The same batch failing retry_limit times quarantines only this index.
    ticket = poison('quarantine poison')
    started = time.monotonic()
    result = json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',60000)"))
    waited = time.monotonic()-started
    assert result['error'] == 'consumer_failed' and not result['durable'] and not result['timed_out'], result
    assert result['consecutive_failures'] == 3 and 'exceeds bounds' in result['last_error'], result
    # Backoff is 1 s then 4 s: quarantine takes about five seconds, not the timeout.
    assert 4 <= waited < 30, waited
    failed = status()
    assert failed['state'] == 'failed' and not failed['engine_index_ready'], failed
    assert failed['consecutive_failures'] == 3 and failed['next_retry_at'] is None, failed
    assert failed['pending_events'] >= 1, failed
    assert json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',0)"))['error'] == 'consumer_failed'

    # Other indexes keep their delivery while this one is quarantined.
    other = ticket_from(sql("BEGIN; UPDATE out_other SET body='other delivered' WHERE id=1; "
                            "SELECT qdrant.track_changes('out_other'); COMMIT"))
    assert json.loads(sql("SELECT qdrant.await_changes('"+other+"',30000)"))['durable']
    assert hits('delivered', 'out_other') == ['1']

    # Writers are never throttled by the backlog; it is only reported.
    outbox_before = failed['outbox_events']
    sql("INSERT INTO out_docs SELECT n,'backlog '||n FROM generate_series(100,149) n")
    time.sleep(1.1)
    backlog = status()
    assert backlog['state'] == 'failed' and backlog['consecutive_failures'] == 3, backlog
    assert backlog['outbox_events'] == outbox_before+50, (outbox_before, backlog)
    assert backlog['pending_events'] >= failed['pending_events']+50, backlog
    assert backlog['oldest_pending_age_seconds'] >= 1, backlog
    assert sql("SELECT count(*) FROM out_docs") == '53'

    # Recovery is explicit and owner-only; a healthy index is left unchanged.
    assert '42501' in sql("SET ROLE pgq_writer; SELECT qdrant.retry_index('out_docs')", ok=False)
    untouched = json.loads(sql("SELECT qdrant.retry_index('out_other')"))
    assert not untouched['retried'] and untouched['state'] == 'ready', untouched
    # Without repair the batch fails again and is quarantined after the same bound.
    retried = json.loads(sql("SELECT qdrant.retry_index('out_docs')"))
    assert retried['retried'] and retried['previous_failures'] == 3, retried
    again = json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',60000)"))
    assert again['error'] == 'consumer_failed' and again['consecutive_failures'] == 3, again
    # Helper replacement within one supervisor keeps the quarantine.
    helper = json.loads(sql('SELECT qdrant_internal.p0_ping()'))
    os.kill(helper['engine_pid'], signal.SIGKILL)
    end = time.monotonic()+30
    while True:
        replaced = status()
        if replaced['engine_instance'] != helper['engine_instance'] and replaced['owner_status']['engine_ready']:
            break
        assert time.monotonic() < end, replaced
        time.sleep(.02)
    assert replaced['state'] == 'failed' and replaced['consecutive_failures'] == 3, replaced
    assert 'exceeds bounds' in replaced['last_error'], replaced
    # A fresh supervisor process is an explicit recovery: it clears the
    # quarantine. The repaired row is then delivered without retry_index.
    sql("UPDATE out_docs SET body='supervisor repaired' WHERE id=2")
    os.kill(helper['worker_pid'], signal.SIGTERM)
    end = time.monotonic()+30
    while sql('SELECT count(*) FROM pg_stat_activity WHERE pid='+str(helper['worker_pid'])) != '0':
        assert time.monotonic() < end, 'supervisor did not stop'
        time.sleep(.02)
    # await_changes returns at once on consumer_failed, so first wait until the
    # new supervisor's owner has rotated this consumer and cleared it.
    end = time.monotonic()+60
    while True:
        fresh = status()
        if (fresh['owner_status'].get('worker_pid') != helper['worker_pid']
                and fresh['state'] != 'failed' and fresh['consecutive_failures'] == 0):
            break
        assert time.monotonic() < end, fresh
        time.sleep(.05)
    result = json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',60000)"))
    assert result['durable'] and result['error'] is None, result
    restarted = ready('out_docs')
    assert restarted['consecutive_failures'] == 0 and hits('supervisor') == ['2'], restarted

    # retry_index after repairing the row: the failed epoch is replaced.
    ticket = poison('third poison')
    failed = json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',60000)"))
    assert failed['error'] == 'consumer_failed', failed
    failed = status()
    assert failed['state'] == 'failed', failed
    sql("UPDATE out_docs SET body='quarantine repaired' WHERE id=2")
    retried = json.loads(sql("SELECT qdrant.retry_index('out_docs')"))
    assert retried['retried'] and 'exceeds bounds' in retried['previous_error'], retried
    result = json.loads(sql("SELECT qdrant.await_changes('"+ticket+"',60000)"))
    assert result['durable'] and result['error'] is None, result
    healed = ready('out_docs')
    assert healed['storage_epoch'] != failed['storage_epoch'], 'retry_index must rotate the failed epoch'
    assert healed['consecutive_failures'] == 0 and healed['state'] == 'ready', healed
    assert healed['oldest_pending_age_seconds'] is None, healed
    assert hits('repaired') == ['2'] and len(hits('backlog')) == 50
    assert sql("SELECT count(*) FROM qdrant_internal.prior_epochs h JOIN qdrant_internal.index_catalog i "
               "USING(index_id) WHERE i.index_name='out_docs' AND h.storage_epoch='"+failed['storage_epoch']+"'") == '1'
    checks.append('bounded source retries: transient failure retried with backoff in the same epoch, '
                  'third consecutive failure quarantines only that index, await_changes reports consumer_failed '
                  'before its timeout, writers are not throttled while backlog age/size is reported, '
                  'quarantine survives helper replacement and is cleared by a fresh supervisor, '
                  'owner-only retry_index rotates the epoch and requarantines an unrepaired batch')

    def replay():
        ready('out_docs')
        assert hits('repaired') == ['2']
    return replay
