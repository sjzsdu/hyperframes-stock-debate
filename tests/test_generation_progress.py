"""Durable generation timing and honest, type-specific estimates."""
import sqlite3
from stocktalk.platform.store import Store


def create(store, key='one', type_id='debate'):
    return store.create(key, {'stock': '000001', 'type_id': type_id, 'model': 'test'}, {})[0]


def test_progress_survives_reopen_and_terminal_updates(tmp_path):
    store = Store(tmp_path)
    task_id = create(store)
    assert store.get(task_id)['started_at'] is None
    task = store.claim()
    assert task['started_at'] and task['stage_started_at']
    store.stage(task_id, 'tts')
    reopened = Store(tmp_path)
    assert reopened.get(task_id)['stage'] == 'tts'
    assert reopened.list({})[0]['started_at'] == task['started_at']
    reopened.fail(task_id, {'message': 'failed'})
    terminal = reopened.get(task_id)
    assert terminal['finished_at']
    reopened.stage(task_id, 'render')
    assert reopened.get(task_id)['stage_started_at'] == terminal['stage_started_at']
    assert reopened.get(task_id)['stage'] == 'failed'


def test_estimate_needs_three_matching_real_completions(tmp_path):
    store = Store(tmp_path)
    task_id = create(store)
    assert store.get(task_id)['duration_reference'] is None
    for i, seconds in enumerate([60, 120, 180]):
        previous = create(store, str(i))
        with store.connection() as db:
            db.execute("UPDATE task SET status='succeeded',started_at='2026-01-01T00:00:00Z',finished_at=datetime('2026-01-01',?) WHERE id=?", (f'+{seconds} seconds', previous))
        if i < 2:
            assert store.get(task_id)['duration_reference'] is None
    other = create(store, 'other', 'monologue')
    assert store.get(other)['duration_reference'] is None
    assert store.get(task_id)['duration_reference'] == {'samples': 3, 'low_seconds': 60, 'high_seconds': 180}


def test_upgrade_existing_database_preserves_tasks(tmp_path):
    store = Store(tmp_path)
    task_id = create(store)
    with sqlite3.connect(store.path) as db:
        for column in ['started_at', 'stage_started_at', 'finished_at']:
            db.execute(f'ALTER TABLE task DROP COLUMN {column}')
        db.execute('PRAGMA user_version=2')
    upgraded = Store(tmp_path)
    assert upgraded.get(task_id)['status'] == 'queued'
    assert upgraded.get(task_id)['started_at'] is None
    assert upgraded.claim()['started_at']


def test_queue_position_and_stage_timer_only_change_on_transition(tmp_path):
    store = Store(tmp_path)
    first = create(store, 'first')
    second = create(store, 'second')
    with store.connection() as db:
        db.execute("UPDATE task SET created_at='2026-01-01T00:00:00Z' WHERE id=?", (first,))
        db.execute("UPDATE task SET created_at='2026-01-01T00:00:01Z' WHERE id=?", (second,))
    assert store.get(first)['queue_ahead'] == 0
    assert store.get(second)['queue_ahead'] == 1
    assert store.claim()['id'] == first
    store.stage(first, 'tts')
    with store.connection() as db:
        db.execute("UPDATE task SET stage_started_at='2026-01-01T00:01:00Z' WHERE id=?", (first,))
    store.stage(first, 'tts')
    assert store.get(first)['stage_started_at'] == '2026-01-01T00:01:00Z'
    assert store.get(second)['queue_ahead'] == 1
    store.complete(first, {}, tmp_path / 'empty-artifacts')
    assert store.get(first)['finished_at']
    assert store.get(second)['queue_ahead'] == 0
