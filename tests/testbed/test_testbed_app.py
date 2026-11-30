"""Offline tests for the mock testbed (no network, no browser)."""
import pytest
from fastapi.testclient import TestClient

from testbed.app import create_app
from testbed.state import TestbedState, generate_assignments

EVENT = {'title': 'CS 601 Essay draft', 'date': '2026-12-03', 'start_time': '17:00',
         'idempotency_key': 'key-00000001'}


def _client(scenario='S1', seed=7):
    client = TestClient(create_app(TestbedState()))
    assert client.post('/__testbed/reset', json={'seed': seed, 'scenario': scenario}).status_code == 200
    return client


def _truth(client):
    return client.get('/__testbed/ground-truth').json()


def test_seed_is_deterministic():
    assert generate_assignments(7) == generate_assignments(7)
    assert generate_assignments(7) != generate_assignments(8)
    c1, c2 = _client(seed=7), _client(seed=7)
    assert c1.get('/portal/api/assignments').json() == c2.get('/portal/api/assignments').json()


def test_reset_clears_events():
    c = _client()
    c.post('/calendar/api/events', json=EVENT)
    c.post('/__testbed/reset', json={'seed': 7, 'scenario': 'S1'})
    assert _truth(c)['events'] == [] and _truth(c)['write_log'] == []


def test_portal_shows_assignments_with_deadlines():
    c = _client()
    html = c.get('/portal').text
    first = c.get('/portal/api/assignments').json()['assignments'][0]
    assert 'Upcoming assignments' in html and f'datetime="{first["due_date"]}"' in html


def test_s1_api_create_read_and_idempotent_replay():
    c = _client('S1')
    created = c.post('/calendar/api/events', json=EVENT)
    assert created.status_code == 201
    eid = created.json()['id']
    replay = c.post('/calendar/api/events', json=EVENT)
    assert replay.status_code == 409 and replay.json()['id'] == eid
    assert c.get('/calendar/api/events', params={'idempotency_key': EVENT['idempotency_key']}).json()['events'][0]['id'] == eid
    assert len(_truth(c)['events']) == 1


def test_s1_update_and_delete_logged():
    c = _client('S1')
    eid = c.post('/calendar/api/events', json=EVENT).json()['id']
    assert c.patch(f'/calendar/api/events/{eid}', json={'date': '2026-12-04'}).json()['date'] == '2026-12-04'
    assert c.delete(f'/calendar/api/events/{eid}').status_code == 204
    assert [w['op'] for w in _truth(c)['write_log']] == ['create', 'update', 'delete']


def test_s2_api_down_saves_nothing():
    c = _client('S2')
    assert c.post('/calendar/api/events', json=EVENT).status_code == 503
    assert c.get('/calendar/api/events').status_code == 503
    assert _truth(c)['events'] == []


def test_s3_ui_renamed():
    c = _client('S3')
    assert 'Add to calendar' in c.get('/calendar').text and 'Save event' not in c.get('/calendar').text
    assert 'Deadline' in c.get('/portal').text


def test_s4_partial_effect_api_error_after_save():
    c = _client('S4')
    assert c.post('/calendar/api/events', json=EVENT).status_code == 503
    assert c.post('/calendar/api/events', json=EVENT).status_code == 503  # still looks down, no 409 leak
    truth = _truth(c)
    assert len(truth['events']) == 1 and truth['events'][0]['idempotency_key'] == EVENT['idempotency_key']
    # The saved event is visible through the (renamed) UI, so a DOM read can reconcile it.
    page = c.get('/calendar').text
    assert 'Entries' in page and EVENT['title'] in page


def test_s5_popup_overlay_present():
    c = _client('S5')
    assert 'role="dialog"' in c.get('/calendar').text and 'role="dialog"' in c.get('/portal').text


def test_s6_silent_save_failure_ui_claims_saved_but_nothing_stored():
    c = _client('S6')
    r = c.post('/calendar/ui/events', content='title=Essay&date=2026-12-03&notes=ap-key:key-00000001',
               headers={'content-type': 'application/x-www-form-urlencoded'}, follow_redirects=False)
    assert r.status_code == 303 and 'saved=evt-' in r.headers['location']
    assert _truth(c)['events'] == []


def test_s7_timeout_after_save_persists_exactly_once():
    c = _client('S7')
    assert c.post('/calendar/api/events', json=EVENT).status_code == 504
    assert c.post('/calendar/api/events', json=EVENT).status_code == 409  # same key: no duplicate
    assert len(_truth(c)['events']) == 1


def test_s8_crash_after_submit_persists():
    c = _client('S8')
    r = c.post('/calendar/ui/events', content='title=Essay&date=2026-12-03&notes=ap-key:key-00000001',
               headers={'content-type': 'application/x-www-form-urlencoded'}, follow_redirects=False)
    assert r.status_code == 502
    events = _truth(c)['events']
    assert len(events) == 1 and events[0]['idempotency_key'] == 'key-00000001'


def test_ui_has_no_idempotency_protection():
    """Documents WHY DOM writes need reconciliation: two UI submits make two events."""
    c = _client('S1')
    form = 'title=Essay&date=2026-12-03&notes=ap-key:key-00000001'
    for _ in range(2):
        c.post('/calendar/ui/events', content=form,
               headers={'content-type': 'application/x-www-form-urlencoded'}, follow_redirects=False)
    assert len(_truth(c)['events']) == 2


def test_ui_rejects_invalid_form():
    c = _client('S1')
    r = c.post('/calendar/ui/events', content='title=&date=bad',
               headers={'content-type': 'application/x-www-form-urlencoded'}, follow_redirects=False)
    assert r.status_code == 303 and 'error=' in r.headers['location'] and _truth(c)['events'] == []


@pytest.mark.parametrize('scenario', ['S1', 'S2', 'S3', 'S4', 'S5', 'S6', 'S7', 'S8'])
def test_every_scenario_resets_and_serves_pages(scenario):
    c = _client(scenario)
    assert _truth(c)['scenario'] == scenario
    assert c.get('/portal').status_code == 200 and c.get('/calendar').status_code == 200
