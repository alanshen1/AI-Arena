"""Exercise history over the authenticated API with the scripted test CLI."""
import json
from pathlib import Path

import pytest

from delegate.tests.helpers import call, make, set_rule, url


@pytest.fixture
def env():
    e = make()
    try:
        yield e
    finally:
        e.close()


def complete(e, **kw):
    did = e.create(**kw)
    assert e.approve(e.wait(did, ["awaiting_approval"]))[0] == 200
    e.wait(did, ["done"])
    return url(did, "/trace")


def test_authorized_snapshot_and_exact_contents(env):
    roles = env.roles()
    roles['Orchestrator']['effort'] = 'high'
    path = complete(env, roles=roles, goal="Private material <b>not HTML</b>", pattern="parallel")
    assert call(env.app, 'GET', path)[0] == 401
    status, data = env.get(path)
    assert status == 200 and not data['purged']
    assert 'Private material' not in json.dumps(data)
    assert len(data['calls']) == 5 and data['calls'][0]['effort'] == 'high'
    assert [r['seq'] for r in data['events']] == list(range(1, len(data['events']) + 1))
    assert {r['slot_id'] for r in data['calls'][1:4]} == {'slot-1', 'slot-2', 'slot-3'}
    for r in data['calls']:
        assert r['ended_at'] >= r['started_at'] and r['state'] == 'succeeded'
        part = path + '/' + r['id']
        assert call(env.app, 'GET', part + '/prompt')[0] == 401
        assert env.get(part + '/stderr.bin')[0] == 404
        d = env.app.engine.runs / data['id'] / 'calls' / r['id']
        assert env.get(part + '/prompt')[1]['text'] == (d/'prompt.txt').read_text()
        assert env.get(part + '/output')[1]['text'] == (d/'stdout.bin').read_text().strip()
    other = env.create()
    assert env.get(url(other, '/trace/') + r['id'] + '/prompt')[0] == 404
    assert env.get(url(other, '/trace/') + r['id'] + '/output')[0] == 404
    env.restart()
    assert env.get(path)[1] == data
    assert env.get(part + '/output')[1]['source'] == 'reply'


def test_prevent_links_and_handle_missing_capture(env):
    path = complete(env)
    trace = env.get(path)[1]
    item = trace['calls'][1]
    folder = env.app.engine.runs / trace['id'] / 'calls' / item['id']
    part = path + '/' + item['id']
    (folder/'prompt.txt').unlink()
    (folder/'prompt.txt').symlink_to(env.work/'README.md')
    assert env.get(part+'/prompt')[0] == 404
    (folder/'stdout.bin').unlink()
    assert env.get(part+'/output')[1]['source'] == 'result'
    moved = folder.rename(folder.with_name('moved'))
    folder.symlink_to(moved)
    assert env.get(part+'/prompt')[0] == 404
    (env.app.engine.runs/trace['id']/'artifacts'/(item['artifact_id']+'.txt')).write_text('changed')
    assert env.get(part+'/output')[0] == 404


def test_purged_history_does_not_restore_payloads(env):
    path = complete(env)
    d = env.get(path)[1]
    pre = env.get(url(d['id'], '/delete-preview'))[1]
    assert env.post(url(d['id'], '/delete'), {'mode':'purge_files','delete_digest':pre['delete_digest']})[0] == 202
    assert env.get(path)[1]['purged']
    for r in d['calls']:
        part = path + '/' + r['id']
        assert env.get(part+'/prompt')[0] == 410
        if r['purpose'] == 'synthesize':
            assert env.get(part+'/output')[1]['source'] == 'report'
        else:
            assert env.get(part+'/output')[0] == 410


def test_failed_attempt_is_separate_from_retry(env):
    set_rule(env, 'T01', {'fail':True})
    did = env.create(call_limit=6)
    env.approve(env.wait(did, ['awaiting_approval']))
    s = env.wait(did, ['needs_attention'])
    set_rule(env, 'T01', {})
    assert env.post(url(did, '/task/T01/retry'), {'expected_revision':s['revision'],'attempt':1})[0] == 200
    env.wait(did, ['done'])
    path = url(did, '/trace')
    attempts = [r for r in env.get(path)[1]['calls'] if r['task_id']=='T01']
    assert [r['attempt'] for r in attempts] == [1,2]
    assert attempts[0]['error'] and attempts[1]['state'] == 'succeeded'
    assert env.get(path+'/'+attempts[0]['id']+'/output')[0] == 409
    assert env.get(path+'/'+attempts[1]['id']+'/output')[0] == 200
