"""Adversarial transaction, delivery and identity cases against the installed product.

Assertions target ledger rows (outbox, source_state, change_tickets, event_ack,
consumer_state), native Edge points with their payload incarnation/fingerprint/
revision, and authorized search results, not only counts.
"""
import hashlib
import json
import os
import signal
import subprocess
import time

PSQL = ['psql', '-X', '-A', '-t', '-q', '-v', 'ON_ERROR_STOP=1', '-v', 'VERBOSITY=verbose']
TEXT = '{"text":{"fields":["body"]}}'


def run(sql, ready, ticket_from, checks, spawn, finish, wait_session):
    def keys(q, index='adv_docs'):
        found = json.loads(sql("SELECT coalesce(jsonb_agg(source_key),'[]') FROM qdrant.search('" + index + "','" + q + "','text',100)"))
        return sorted(found, key=int)

    def native(q, index='adv_docs'):
        # Native candidates before the SQL source recheck can hide stale points.
        request = ("(SELECT jsonb_build_object('operation','source_search','index_id',i.index_id,'generation',i.generation,"
                   "'storage_epoch',c.storage_epoch,'q','" + q + "','top_k',1000) FROM qdrant_internal.index_catalog i "
                   "JOIN qdrant_internal.consumer_state c USING(index_name) WHERE i.index_name='" + index + "')")
        return json.loads(sql('SELECT qdrant_internal.p1_search(' + request + ',30000)'))

    def durable(ticket, timeout=60000):
        result = json.loads(sql("SELECT qdrant.await_changes('" + ticket + "'," + str(timeout) + ")"))
        assert result['durable'] and result['pending_events'] == 0, result
        return result

    def status(index):
        return json.loads(sql("SELECT qdrant.index_status('" + index + "')"))

    def tracked(statements, index='adv_docs'):
        return ticket_from(sql('BEGIN; ' + statements + "; SELECT qdrant.track_changes('" + index + "'); COMMIT"))

    def helper_idle():
        # Stop the helper only while idle; an in-flight apply or generation
        # build would otherwise occupy the single engine slot.
        end = time.monotonic() + 30
        while time.monotonic() < end:
            idle = json.loads(sql('SELECT qdrant_internal.p0_ping()'))
            if idle.get('active') is None and sql("SELECT count(*) FROM qdrant_internal.generation_reservations "
                                                  "WHERE state IN ('building','catching_up','dirty')") == '0':
                return idle['engine_pid']
            time.sleep(.02)
        raise AssertionError(idle)

    sql('CREATE TABLE adv_gate(name text PRIMARY KEY)')

    def gate_wait(name):
        # READ COMMITTED: each loop statement sees newly committed gate rows.
        return ("DO $$BEGIN WHILE NOT EXISTS(SELECT 1 FROM adv_gate WHERE name='" + name +
                "') LOOP PERFORM pg_sleep(0.02); END LOOP; END$$")

    def open_gate(name):
        sql("INSERT INTO adv_gate VALUES('" + name + "') ON CONFLICT DO NOTHING")

    # ---------------------------------------------------------------- 1. trigger errors
    sql('CREATE TABLE adv_docs(id bigint PRIMARY KEY, body text NOT NULL)')
    sql("INSERT INTO adv_docs VALUES(1,'adversarial seed one'),(2,'adversarial seed two')")
    sql("SELECT qdrant.create_index('adv_docs','adv_docs','id','" + TEXT + "')")
    ready('adv_docs')
    # The rejection message reports whether the capture trigger had already
    # written its outbox event inside the failing statement or transaction.
    sql("CREATE FUNCTION adv_reject() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN "
        "IF NEW.body LIKE '%'||TG_ARGV[0]||'%' THEN RAISE EXCEPTION 'adversarial % rejection captured=% clean=%',TG_ARGV[0],"
        "(SELECT count(*) FROM qdrant_internal.outbox o WHERE o.index_name='adv_docs' AND o.projection->>'body'=NEW.body),"
        "(SELECT count(*) FROM qdrant_internal.outbox o WHERE o.index_name='adv_docs' AND o.projection->>'body' LIKE '%clean%'); "
        "END IF; RETURN NEW; END$$")
    sql("CREATE FUNCTION adv_reject_statement() RETURNS trigger LANGUAGE plpgsql AS $$BEGIN "
        "IF EXISTS(SELECT 1 FROM adv_new_rows WHERE body LIKE '%statementpoison%') THEN "
        "RAISE EXCEPTION 'adversarial statementpoison rejection captured=%',(SELECT count(*) FROM qdrant_internal.outbox o "
        "JOIN adv_new_rows n ON o.index_name='adv_docs' AND o.projection->>'body'=n.body); END IF; RETURN NULL; END$$")
    sql("CREATE TRIGGER aa_before BEFORE INSERT OR UPDATE ON adv_docs FOR EACH ROW EXECUTE FUNCTION adv_reject('beforepoison')")
    sql("CREATE TRIGGER zz_fail AFTER INSERT OR UPDATE ON adv_docs FOR EACH ROW EXECUTE FUNCTION adv_reject('afterpoison')")
    # AFTER ROW triggers fire in name order: zz_fail must run after the capture trigger.
    after_row = json.loads(sql("SELECT jsonb_agg(tgname::text ORDER BY tgname) FROM pg_trigger WHERE tgrelid='adv_docs'::regclass "
                               "AND NOT tgisinternal AND tgtype & 1 = 1 AND tgtype & 2 = 0"))
    assert 'qdrant_p1_rows' in after_row and after_row.index('qdrant_p1_rows') < after_row.index('zz_fail'), after_row
    sql("CREATE TRIGGER zz_statement AFTER INSERT ON adv_docs REFERENCING NEW TABLE AS adv_new_rows "
        "FOR EACH STATEMENT EXECUTE FUNCTION adv_reject_statement()")
    sql("CREATE CONSTRAINT TRIGGER zz_deferred AFTER INSERT OR UPDATE ON adv_docs DEFERRABLE INITIALLY DEFERRED "
        "FOR EACH ROW EXECUTE FUNCTION adv_reject('deferredpoison')")
    assert status('adv_docs')['capture_state'] == 'capturing', 'user triggers must not invalidate capture'
    seed_one = sql("SELECT jsonb_build_object('revision',revision,'fingerprint',fingerprint,'incarnation',incarnation) "
                   "FROM qdrant_internal.source_state WHERE index_name='adv_docs' AND tagged_key->>'value'='1'")
    tickets_before = sql("SELECT count(*) FROM qdrant_internal.change_tickets WHERE index_name='adv_docs'")
    events_before = sql("SELECT count(*) FROM qdrant_internal.outbox WHERE index_name='adv_docs'")

    def rejected(statement, label, captured, clean=None):
        err = sql(statement, ok=False)
        expected = 'adversarial ' + label + ' rejection captured=' + captured + ('' if clean is None else ' clean=' + clean)
        assert 'P0001' in err and expected in err, err

    rejected("BEGIN; INSERT INTO adv_docs VALUES(11,'beforepoison poison eleven'); SELECT qdrant.track_changes('adv_docs'); COMMIT",
             'beforepoison', '0')
    rejected("UPDATE adv_docs SET body='beforepoison poison one' WHERE id=1", 'beforepoison', '0')
    # A multi-row statement: the clean first row was captured before the second row failed.
    rejected("INSERT INTO adv_docs VALUES(10,'clean row ten'),(11,'afterpoison poison eleven')", 'afterpoison', '1', '1')
    rejected("UPDATE adv_docs SET body='afterpoison poison one' WHERE id=1", 'afterpoison', '1', '0')
    rejected("INSERT INTO adv_docs VALUES(12,'statementpoison poison twelve'),(16,'statement clean sixteen')",
             'statementpoison', '2')
    copy = subprocess.run(PSQL + ['-c', 'COPY adv_docs(id,body) FROM STDIN'], text=True, capture_output=True,
                          input='14\tcopy clean fourteen\n15\tafterpoison poison copy\n', timeout=30)
    assert copy.returncode != 0 and 'afterpoison rejection captured=1 clean=1' in copy.stderr, copy.stderr
    # The deferred constraint trigger fails at COMMIT, after the ticket sealed the event.
    deferred = spawn("BEGIN; INSERT INTO adv_docs VALUES(13,'deferredpoison poison thirteen'); "
                     "SELECT qdrant.track_changes('adv_docs'); COMMIT", 'pgq_adv_deferred')
    out, err = deferred.communicate(timeout=30)
    assert deferred.returncode != 0 and 'deferredpoison rejection captured=1' in err, (out, err)
    ghost = ticket_from(out)
    unknown = sql("SELECT qdrant.await_changes('" + ghost + "',100)", ok=False)
    assert '22023' in unknown and 'Unknown or uncommitted ticket' in unknown, unknown
    # A trapped trigger error rolls back only its subtransaction's capture.
    kept = tracked("DO $$BEGIN BEGIN INSERT INTO adv_docs VALUES(21,'afterpoison poison twentyone'); "
                   "EXCEPTION WHEN raise_exception THEN NULL; END; END$$; "
                   "INSERT INTO adv_docs VALUES(20,'savepointkept survivor')")
    assert sql("SELECT sealed_events FROM qdrant_internal.change_tickets WHERE ticket_id='" + kept + "'") == '1'
    assert sql("SELECT jsonb_agg(tagged_key->>'value') FROM qdrant_internal.outbox WHERE ticket_id='" + kept + "'") == '["20"]'
    durable(kept)

    assert sql("SELECT count(*) FROM qdrant_internal.outbox WHERE index_name='adv_docs' "
               "AND (projection->>'body' LIKE '%poison%' OR tagged_key->>'value' IN ('10','11','12','13','14','15','16','21'))") == '0'
    assert sql("SELECT count(*) FROM qdrant_internal.source_state WHERE index_name='adv_docs' "
               "AND (body LIKE '%poison%' OR tagged_key->>'value' IN ('10','11','12','13','14','15','16','21'))") == '0'
    assert sql("SELECT count(*) FROM qdrant_internal.change_tickets WHERE index_name='adv_docs'") == str(int(tickets_before) + 1)
    assert sql("SELECT count(*) FROM qdrant_internal.outbox WHERE index_name='adv_docs'") == str(int(events_before) + 1)
    assert sql("SELECT count(*) FROM adv_docs") == '3'
    assert sql("SELECT jsonb_build_object('revision',revision,'fingerprint',fingerprint,'incarnation',incarnation) "
               "FROM qdrant_internal.source_state WHERE index_name='adv_docs' AND tagged_key->>'value'='1'") == seed_one
    after_failures = ready('adv_docs')
    assert after_failures['state'] == 'ready' and after_failures['capture_state'] == 'capturing', after_failures
    valid = tracked("INSERT INTO adv_docs VALUES(30,'triggervalid thirty'); UPDATE adv_docs SET body='triggervalid one' WHERE id=1")
    durable(valid)
    assert keys('triggervalid') == ['1', '30'] and keys('savepointkept') == ['20']
    assert native('poison') == [], 'rolled-back trigger-failure writes must never reach Edge'
    assert keys('seed') == ['2']
    checks.append('BEFORE/AFTER ROW, AFTER STATEMENT, COPY and deferred constraint trigger errors roll back capture, '
                  'tickets and source rows; trapped subtransaction errors keep only surviving writes; index stays ready')

    # ------------------------------------------------------- 2. duplicate / stale receipts
    def binding():
        return json.loads(sql("SELECT jsonb_build_object('index_id',i.index_id,'generation',i.generation,"
                              "'storage_epoch',c.storage_epoch,'consumer_id',c.consumer_id) FROM qdrant_internal.index_catalog i "
                              "JOIN qdrant_internal.consumer_state c USING(index_name) WHERE i.index_name='adv_docs'"))

    def acked_ticketed():
        # Ticketed events are retained by idle compaction for the whole retention window.
        return json.loads(sql("SELECT coalesce(jsonb_agg(e.event_id ORDER BY e.event_id),'[]') FROM qdrant_internal.outbox e "
                              "JOIN qdrant_internal.event_ack a USING(event_id) JOIN qdrant_internal.consumer_state c "
                              "USING(index_name) WHERE e.index_name='adv_docs' AND e.ticket_id IS NOT NULL "
                              "AND a.storage_epoch=c.storage_epoch"))

    def snapshot(events):
        return sql("SELECT jsonb_build_object('consumer',(SELECT to_jsonb(c) FROM qdrant_internal.consumer_state c "
                   "WHERE index_name='adv_docs'),'acks',(SELECT coalesce(jsonb_agg(to_jsonb(a) ORDER BY a.event_id),'[]') "
                   "FROM qdrant_internal.event_ack a WHERE a.event_id=ANY('{" + ','.join(map(str, events)) + "}'::bigint[])))")

    def receipt(bound, events):
        batch = dict(bound, task_id=None, retire=False, events=[{'event_id': event} for event in events])
        sql("SELECT qdrant_internal.ack_batch('" + json.dumps(batch) + "'::jsonb)")

    current = binding()
    acked = acked_ticketed()
    assert len(acked) >= 2, acked
    before = snapshot(acked)
    receipt(current, acked)
    assert snapshot(acked) == before, 'a duplicate receipt for a ready consumer must be a no-op'
    assert keys('triggervalid') == ['1', '30']

    previous = current
    old_status = ready('adv_docs')
    os.kill(json.loads(sql('SELECT qdrant_internal.p0_ping()'))['engine_pid'], signal.SIGKILL)
    end = time.monotonic() + 60
    while time.monotonic() < end:
        new_status = ready('adv_docs')
        if new_status['storage_epoch'] != old_status['storage_epoch']:
            break
        time.sleep(.05)
    assert new_status['storage_epoch'] != old_status['storage_epoch'], new_status
    current = binding()
    assert current['storage_epoch'] != previous['storage_epoch'] and current['consumer_id'] != previous['consumer_id']
    assert acked_ticketed() == acked, 'replacement must re-acknowledge retained ticketed events under the new epoch'
    before = snapshot(acked)
    receipt(previous, acked)
    assert snapshot(acked) == before, 'a previous-epoch receipt must be discarded'

    pid = helper_idle()
    os.kill(pid, signal.SIGSTOP)
    try:
        window = tracked("UPDATE adv_docs SET body='duplicatewindow thirty' WHERE id=30")
        end = time.monotonic() + 10
        while time.monotonic() < end:
            active = (json.loads(sql('SELECT qdrant_internal.p0_ping()')).get('active') or {}).get('operation')
            if active == 'source_apply' and sql("SELECT state FROM qdrant_internal.consumer_state WHERE index_name='adv_docs'") == 'dirty':
                break
            time.sleep(.01)
        else:
            raise AssertionError('in-flight adv_docs batch was not dispatched')
        pending = int(sql("SELECT event_id FROM qdrant_internal.outbox WHERE ticket_id='" + window + "'"))
        before = snapshot(acked + [pending])
        assert json.loads(before)['consumer']['state'] == 'dirty'
        assert all(a['event_id'] != pending for a in json.loads(before)['acks'])
        receipt(current, acked)
        assert snapshot(acked + [pending]) == before, 'a duplicate receipt must not recompute state under an in-flight batch'
        receipt(previous, [pending])
        assert snapshot(acked + [pending]) == before, 'a previous-epoch receipt cannot acknowledge a new in-flight event'
        receipt(dict(current, generation='00000000-0000-4000-8000-000000000000'), [pending])
        assert snapshot(acked + [pending]) == before, 'a wrong-generation receipt cannot acknowledge an event'
        assert not json.loads(sql("SELECT qdrant.await_changes('" + window + "',100)"))['durable']
    finally:
        os.kill(pid, signal.SIGCONT)
    durable(window)
    assert sql("SELECT storage_epoch::text FROM qdrant_internal.event_ack WHERE event_id=" + str(pending)) == current['storage_epoch']
    assert json.loads(sql('SELECT qdrant_internal.p0_ping()'))['engine_pid'] == pid
    assert keys('duplicatewindow') == ['30'] and keys('triggervalid') == ['1']
    checks.append('duplicate receipts are no-ops for ready and in-flight consumers; previous-epoch and wrong-generation '
                  'receipts are discarded; the genuine in-flight receipt still acknowledges exactly')

    # ------------------------------------------------ 3. concurrent DDL during backfill
    def backfill_ddl(name, ddl):
        sql('CREATE TABLE ' + name + '(id bigint PRIMARY KEY, body text NOT NULL)')
        sql("INSERT INTO " + name + " SELECT n,'adversarial backfill '||n FROM generate_series(1,96) n")
        # Row 40 belongs to the second 32-row scan batch: the first batch
        # commits, the second retries with NOWAIT without advancing its cursor.
        holder = spawn('BEGIN; SELECT id FROM ' + name + ' WHERE id=40 FOR UPDATE; ' + gate_wait(name) + '; COMMIT',
                       'pgq_adv_hold_' + name)
        ddl_process = None
        try:
            wait_session('pgq_adv_hold_' + name, "wait_event='PgSleep'")
            sql("SELECT qdrant.create_index('" + name + "','" + name + "','id','" + TEXT + "')")
            progress = "SELECT backfill_cursor='32' AND NOT backfill_done FROM qdrant_internal.index_catalog WHERE index_name='" + name + "'"
            end = time.monotonic() + 30
            while time.monotonic() < end and sql(progress) != 't':
                time.sleep(.02)
            assert sql(progress) == 't', status(name)
            assert sql("SELECT count(*) FROM qdrant_internal.source_state WHERE index_name='" + name + "'") == '32'
            assert not status(name)['engine_index_ready']
            identity = sql("SELECT incarnation::text||':'||point_id FROM qdrant_internal.source_state "
                           "WHERE index_name='" + name + "' AND tagged_key->>'value'='5'")
            # AccessExclusive DDL queues behind the held row lock; the
            # supervisor's NOWAIT scan must not wait behind the queued DDL.
            ddl_process = spawn(ddl, 'pgq_adv_ddl_' + name)
            wait_session('pgq_adv_ddl_' + name, "wait_event_type='Lock'")
            other = tracked("UPDATE adv_docs SET body='ddlwindow " + name + "' WHERE id=2")
            durable(other, 4000)
            assert holder.poll() is None and ddl_process.poll() is None, 'unrelated delivery must not wait for queued DDL'
            assert sql(progress) == 't'
        finally:
            open_gate(name)
        finish(holder)
        output = finish(ddl_process)
        assert keys('ddlwindow') == ['2']
        return identity, output

    # ALTER TABLE invalidates capture persistently: degraded, search 55000.
    backfill_ddl('adv_ddl_add', 'ALTER TABLE adv_ddl_add ADD COLUMN note text')
    degraded = status('adv_ddl_add')
    assert degraded['state'] == 'degraded' and degraded['capture_state'] == 'degraded' and degraded['source_exists'], degraded
    assert '55000' in sql("SELECT * FROM qdrant.search('adv_ddl_add','adversarial')", ok=False)
    sql("INSERT INTO adv_ddl_add VALUES(200,'adversarial degradedwrite 200',NULL)")
    assert sql("SELECT count(*) FROM qdrant_internal.outbox WHERE index_name='adv_ddl_add' AND tagged_key->>'value'='200'") == '0'
    assert sql("SELECT count(*)||':'||bool_or(i.backfill_done) FROM qdrant_internal.source_state s JOIN qdrant_internal.index_catalog i "
               "USING(index_name) WHERE index_name='adv_ddl_add'") == '32:false', 'a degraded backfill must stop'
    sql("SELECT qdrant.drop_index('adv_ddl_add')")
    sql("SELECT qdrant.create_index('adv_ddl_add','adv_ddl_add','id','" + TEXT + "')")
    rebuilt = ready('adv_ddl_add')
    assert rebuilt['live_source_keys'] == 97, rebuilt
    assert keys('degradedwrite', 'adv_ddl_add') == ['200']
    sql("SELECT qdrant.drop_index('adv_ddl_add')")

    # Changing the indexed column type degrades capture; re-registration rejects the source.
    backfill_ddl('adv_ddl_type', 'ALTER TABLE adv_ddl_type ALTER COLUMN body TYPE varchar(200)')
    degraded = status('adv_ddl_type')
    assert degraded['state'] == 'degraded' and degraded['capture_state'] == 'degraded', degraded
    assert '55000' in sql("SELECT * FROM qdrant.search('adv_ddl_type','adversarial')", ok=False)
    sql("SELECT qdrant.drop_index('adv_ddl_type')")
    assert '0A000' in sql("SELECT qdrant.create_index('adv_ddl_type','adv_ddl_type','id','" + TEXT + "')", ok=False)

    # TRUNCATE is captured as tombstones; the paused cursor then completes
    # without reviving truncated rows or overwriting newer identities.
    # The ticket keeps these events out of idle outbox compaction.
    old_five, output = backfill_ddl('adv_ddl_truncate', "BEGIN; TRUNCATE adv_ddl_truncate; INSERT INTO adv_ddl_truncate "
                                    "VALUES(5,'adversarial reborn five'),(70,'adversarial reborn seventy'); "
                                    "SELECT qdrant.track_changes('adv_ddl_truncate'); COMMIT")
    truncate_ticket = ticket_from(output)
    assert sql("SELECT sealed_events FROM qdrant_internal.change_tickets WHERE ticket_id='" + truncate_ticket + "'") == '34'
    durable(truncate_ticket)
    truncated = ready('adv_ddl_truncate')
    assert truncated['state'] == 'ready' and truncated['live_source_keys'] == 2, truncated
    live = json.loads(sql("SELECT jsonb_object_agg(tagged_key->>'value',jsonb_build_object('point_id',point_id,"
                          "'incarnation',incarnation,'revision',revision,'fingerprint',fingerprint)) FROM qdrant_internal.source_state "
                          "WHERE index_name='adv_ddl_truncate' AND NOT tombstone"))
    assert set(live) == {'5', '70'}, live
    assert live['5']['incarnation'] + ':' + str(live['5']['point_id']) != old_five
    assert sql("SELECT count(*) FROM qdrant_internal.source_state WHERE index_name='adv_ddl_truncate' AND tombstone") == '31'
    assert sql("SELECT count(*) FROM qdrant_internal.outbox WHERE index_name='adv_ddl_truncate' AND origin='truncate'") == '32'
    assert sql("SELECT count(*) FROM qdrant_internal.outbox WHERE index_name='adv_ddl_truncate' "
               "AND tagged_key->>'value'='70' AND origin='backfill'") == '0'
    assert native('backfill', 'adv_ddl_truncate') == [], 'truncated backfill points must be deleted natively'
    reborn = native('reborn', 'adv_ddl_truncate')
    assert sorted((hit['payload']['source_key']['value'], hit['id'], hit['payload']['incarnation']) for hit in reborn) == \
        sorted((key, live[key]['point_id'], live[key]['incarnation']) for key in live), reborn
    assert keys('reborn', 'adv_ddl_truncate') == ['5', '70']
    sql("SELECT qdrant.drop_index('adv_ddl_truncate')")

    # DROP TABLE leaves a fail-closed index with source_exists=false.
    backfill_ddl('adv_ddl_drop', 'DROP TABLE adv_ddl_drop')
    dropped = status('adv_ddl_drop')
    assert not dropped['source_exists'] and dropped['state'] == 'degraded', dropped
    sql("SELECT * FROM qdrant.search('adv_ddl_drop','adversarial')", ok=False)
    sql("SELECT qdrant.drop_index('adv_ddl_drop')")
    sql('DROP TABLE adv_ddl_add, adv_ddl_type, adv_ddl_truncate')
    ready('adv_docs')
    checks.append('ALTER ADD COLUMN, ALTER COLUMN TYPE, TRUNCATE and DROP TABLE queued against a paused online backfill: '
                  'NOWAIT scan never blocks unrelated delivery; ALTER degrades persistently, TRUNCATE tombstones without '
                  'reviving rows, DROP reports source_exists=false')

    # ------------------------------------------- 4. adversarial event order for one key
    sql("INSERT INTO adv_docs VALUES(501,'keyorder origin 501')")
    ready('adv_docs')
    origin_point = sql("SELECT point_id FROM qdrant_internal.source_state WHERE index_name='adv_docs' AND tagged_key->>'value'='501'")
    assert [str(hit['id']) for hit in native('origin')] == [origin_point]
    pid = helper_idle()
    os.kill(pid, signal.SIGSTOP)
    try:
        # The slow transaction allocates the lowest event ID but commits last.
        slow = spawn("BEGIN; INSERT INTO adv_docs VALUES(502,'keyorder slowfirst 502'); SELECT qdrant.track_changes('adv_docs'); "
                     + gate_wait('keyorder') + "; UPDATE adv_docs SET body='keyorder slowfinal '||id WHERE id IN (500,501); "
                     "SELECT qdrant.track_changes('adv_docs'); COMMIT", 'pgq_adv_keyorder_slow')
        wait_session('pgq_adv_keyorder_slow', "wait_event='PgSleep'")
        fast_first = tracked("INSERT INTO adv_docs VALUES(500,'keyorder fastinsert 500'); "
                             "UPDATE adv_docs SET body='keyorder fastupdate 500' WHERE id=500; "
                             "DELETE FROM adv_docs WHERE id IN (500,501)")
        fast_second = tracked("INSERT INTO adv_docs VALUES(500,'keyorder fastreinsert 500'),(501,'keyorder reborn 501')")
        timed = json.loads(sql("SELECT qdrant.await_changes('" + fast_first + "',100)"))
        assert not timed['durable'] and timed['pending_events'] > 0, timed
        # The inversion is exercised only if a batch of the later event IDs is
        # in flight before the transaction holding the lowest ID commits.
        end = time.monotonic() + 10
        while time.monotonic() < end:
            active = (json.loads(sql('SELECT qdrant_internal.p0_ping()')).get('active') or {}).get('operation')
            if active == 'source_apply' and sql("SELECT state FROM qdrant_internal.consumer_state WHERE index_name='adv_docs'") == 'dirty':
                break
            time.sleep(.01)
        else:
            raise AssertionError('no adv_docs batch was in flight before the slow transaction committed')
        assert slow.poll() is None
    finally:
        # SIGCONT must run even if releasing or finishing the slow session fails.
        try:
            open_gate('keyorder')
            slow_tickets = [line for line in finish(slow).splitlines() if len(line) == 36 and line.count('-') == 4]
        finally:
            os.kill(pid, signal.SIGCONT)
    assert len(slow_tickets) == 2, slow_tickets
    for ticket in [fast_first, fast_second] + slow_tickets:
        durable(ticket)
    ready('adv_docs')
    slow_first_event = int(sql("SELECT min(event_id) FROM qdrant_internal.outbox WHERE ticket_id='" + slow_tickets[0] + "'"))
    fast_events = int(sql("SELECT min(event_id) FROM qdrant_internal.outbox WHERE ticket_id='" + fast_first + "'"))
    assert slow_first_event < fast_events, 'the later-committing transaction must hold the earlier event ID'

    state = json.loads(sql("SELECT jsonb_object_agg(tagged_key->>'value',jsonb_build_object('point_id',point_id,"
                           "'incarnation',incarnation,'revision',revision,'fingerprint',fingerprint,'tombstone',tombstone,'body',body)) "
                           "FROM qdrant_internal.source_state WHERE index_name='adv_docs' AND tagged_key->>'value' IN ('500','501','502')"))
    history = json.loads(sql("SELECT jsonb_agg(jsonb_build_object('operation',operation,'revision',revision,'point_id',point_id,"
                             "'incarnation',incarnation) ORDER BY event_id) FROM qdrant_internal.outbox "
                             "WHERE index_name='adv_docs' AND tagged_key->>'value'='500'"))
    assert [event['operation'] for event in history] == ['upsert', 'upsert', 'delete', 'upsert', 'upsert'], history
    assert [event['revision'] for event in history] == [1, 2, 3, 4, 5], history
    obsolete = {event['point_id'] for event in history[:3]}
    assert len(obsolete) == 1 and len({event['incarnation'] for event in history[:3]}) == 1
    assert {event['point_id'] for event in history[3:]} == {state['500']['point_id']}
    assert {event['incarnation'] for event in history[3:]} == {state['500']['incarnation']}
    assert state['500']['point_id'] not in obsolete and history[0]['incarnation'] != state['500']['incarnation']
    assert state['501']['point_id'] != int(origin_point) and state['501']['revision'] == 4
    for key in ['500', '501']:
        row = state[key]
        assert not row['tombstone'] and row['body'] == 'keyorder slowfinal ' + key, row
        assert row['fingerprint'] == hashlib.sha256(row['body'].encode()).hexdigest()
    assert state['500']['revision'] == 5
    points = native('keyorder')
    by_key = {}
    for hit in points:
        by_key.setdefault(hit['payload']['source_key']['value'], []).append(hit)
    assert set(by_key) == {'500', '501', '502'}, points
    for key, hits in by_key.items():
        assert len(hits) == 1, (key, hits)
        payload = hits[0]['payload']
        assert hits[0]['id'] == state[key]['point_id'], (key, hits, state[key])
        assert payload['incarnation'] == state[key]['incarnation'] and payload['fingerprint'] == state[key]['fingerprint']
        assert int(payload['revision']) == state[key]['revision'], (key, payload, state[key])
    native_ids = {hit['id'] for hit in points}
    assert not native_ids & (obsolete | {int(origin_point)}), 'obsolete incarnation points must be deleted natively'
    for stale in ['fastinsert', 'fastupdate', 'fastreinsert', 'origin', 'reborn']:
        assert native(stale) == [], stale
    assert keys('slowfinal') == ['500', '501'] and keys('slowfirst') == ['502']
    checks.append('insert/update/delete/reinsert/update of one key across commit-inverted transactions with the helper '
                  'stopped: exactly the current incarnation point remains with matching incarnation, fingerprint and revision')

    def replay():
        assert keys('slowfinal') == ['500', '501'] and keys('duplicatewindow') == ['30']
        assert keys('savepointkept') == ['20'] and native('poison') == []
    return replay
