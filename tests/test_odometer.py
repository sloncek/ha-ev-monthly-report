"""Synthetic telemetry regression tests; never use an installation's real history."""
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import asyncio
import sys

import pytest

from custom_components.energy_ledger.local import LocalLedgerClient, LedgerError
from custom_components.energy_ledger.backend.mileage_forecast import get_mileage_forecast
from custom_components.energy_ledger.odometer_history import reading_km, state_payload, statistics_payload


def dt(value):
    return datetime.fromisoformat(value)


def ledger(tmp_path):
    return LocalLedgerClient(tmp_path, {'timezone': 'Europe/Ljubljana', 'vehicle_name': 'Test EV'})


def statistic(month, value):
    return statistics_payload(month, [{'start': dt(month+'-31T23:00:00+01:00').timestamp(), 'state': value}],
                              'sensor.test_odometer', 'Europe/Ljubljana', now=dt('2026-01-02T00:00:00+00:00'))


@pytest.mark.parametrize('bad', ['unavailable', 'unknown', '', 'NaN', 'Infinity', '-1', '10000000.1', '1e1000000', None, True])
def test_invalid_odometer_values_are_not_zero_filled(bad):
    assert reading_km(bad, 'km') is None


def test_decimal_sensor_readings_and_units_are_preserved():
    observed = dt('2025-01-31T20:25:00+01:00')
    result = state_payload('12345.6', observed, 'sensor.test_odometer', 'Europe/Ljubljana', 'km')
    assert result['odometer_km'] == '12345.6'
    assert result['observed_at'] == observed.isoformat()
    assert result['provenance']['raw_state'] == '12345.6'
    assert reading_km('1.5', 'mi') == Decimal('2.4140160')
    assert reading_km('10', 'm') is None
    assert reading_km('10', None) is None
    assert state_payload('0', observed, 'sensor.test', 'Europe/Ljubljana', 'km')['odometer_km'] == '0'


def test_live_capture_uses_local_month_end_including_leap_year():
    assert state_payload('100.1', dt('2024-02-28T12:00:00+00:00'), 'sensor.test', 'Europe/Ljubljana', 'km') is None
    assert state_payload('100.1', dt('2024-02-29T12:00:00+00:00'), 'sensor.test', 'Europe/Ljubljana', 'km')
    assert state_payload('100.1', dt('2025-04-01T06:30:00+00:00'), 'sensor.test', 'America/Los_Angeles', 'km')
    assert state_payload('100.1', dt('2025-03-31T22:30:00+00:00'), 'sensor.test', 'Europe/Ljubljana', 'km') is None
    assert state_payload('100.1', datetime(2025, 1, 31), 'sensor.test', 'UTC', 'km') is None


def test_statistics_recovery_uses_last_valid_completed_local_day_bucket():
    rows = [
        {'start': dt('2025-10-30T23:00:00+01:00').timestamp(), 'state': 10000.1},
        {'start': dt('2025-10-31T20:00:00+01:00').timestamp(), 'state': 10025.6},
        {'start': dt('2025-10-31T23:00:00+01:00').timestamp(), 'state': 10026.7},
        {'start': dt('2025-11-01T00:00:00+01:00').timestamp(), 'state': 10099.9},
        {'start': dt('2025-10-31T22:00:00+01:00').timestamp(), 'state': None},
    ]
    result = statistics_payload('2025-10', rows, 'sensor.test', 'Europe/Ljubljana', now=dt('2025-11-02T00:00:00+00:00'))
    assert result['odometer_km'] == '10026.7'
    assert dt(result['observed_at']).astimezone(__import__('zoneinfo').ZoneInfo('Europe/Ljubljana')).strftime('%Y-%m-%d') == '2025-10-31'
    assert result['provenance']['period_end'] == '2025-10-31T23:00:00+00:00'
    assert result['provenance']['method'] == 'recorder-hourly-end-state'
    partial = statistics_payload('2025-10', rows, 'sensor.test', 'Europe/Ljubljana', now=dt('2025-10-31T23:30:00+01:00'))
    assert partial['odometer_km'] == '10025.6'
    assert statistics_payload('2025-10', rows[:1], 'sensor.test', 'Europe/Ljubljana') is None
    assert statistics_payload('2025-10', [], 'sensor.test', 'Europe/Ljubljana') is None
    assert statistics_payload('2025-10', rows, 'sensor.test', 'Europe/Ljubljana', unit='unknown') is None


def freeze(client, month):
    client.request('POST', f'/api/v1/months/{month}/home-usage', json={
        'energy_wh': 10000, 'source': 'synthetic', 'quality': 'complete', 'detail': {'month_complete': True}})
    client.request('POST', f'/api/v1/months/{month}/reported', json={
        'amount_eur': '2.50', 'idempotency_key': 'synthetic-report-'+month})


def snapshots(db):
    with db.connect() as conn:
        return dict(conn.execute('SELECT year_month,snapshot_json FROM ev_register_month WHERE snapshot_json IS NOT NULL'))


def test_recovery_corrects_stale_baseline_and_missing_reported_mileage_without_rewriting_finances(tmp_path):
    client = ledger(tmp_path)
    db = client.app.state.ledger_db
    client.request('POST', '/api/v1/months/2025-09/reimbursement-rate', json={'rate_eur_per_kwh': '0.25'})
    with db.transaction() as conn:
        conn.execute("INSERT INTO ev_register_month(year_month,odometer_km,observed_at,odometer_source,updated_at) VALUES('2025-09',10000,'2025-09-30T20:00:00+02:00','ha_entity','synthetic')")
        conn.execute("INSERT INTO ev_register_month(year_month,odometer_km,observed_at,odometer_source,updated_at) VALUES('2025-10',10100,'2025-10-20T08:00:00+02:00','kia_ha_received','synthetic')")
    freeze(client, '2025-10')
    freeze(client, '2025-11')
    original = snapshots(db)
    before = {m: client.request('GET', f'/api/v1/months/{m}/register') for m in ['2025-10', '2025-11']}
    october = statistic('2025-10', 10500.4)
    november = statistics_payload('2025-11', [{'start': dt('2025-11-30T23:00:00+01:00').timestamp(), 'state': 11650.5}],
                                  'sensor.test_odometer', 'Europe/Ljubljana', now=dt('2025-12-02T00:00:00+00:00'))
    for month, payload in [('2025-10', october), ('2025-11', november)]:
        after = client.request('POST', f'/api/v1/months/{month}/odometer', json=payload)
        for field in ['status', 'home_kwh', 'reimbursement_rate', 'home_reimbursement_eur', 'requested_eur', 'reported_eur', 'closing_balance_eur', 'expenses']:
            assert after[field] == before[month][field]
    result = client.request('GET', '/api/v1/months/2025-11/register')
    assert result['odometer_km'] == 11650.5
    assert result['monthly_distance_km'] == 1150.1
    assert result['odometer_source'] == 'ha_recorder_statistics'
    assert snapshots(db) == original
    assert json.loads(original['2025-11'])['register']['odometer_km'] is None
    assert db.verify_audit_chain()['ok'] is True
    with db.connect() as conn:
        audit_count = conn.execute('SELECT count(*) FROM audit_event').fetchone()[0]
    client.request('POST', '/api/v1/months/2025-11/odometer', json=november)
    with db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM audit_event').fetchone()[0] == audit_count
    assert snapshots(db) == original
    # Manual mileage corrections are independent of locked financial changes.
    corrected = client.request('POST', '/api/v1/months/2025-11/odometer', json={**november, 'source': 'manual'})
    assert corrected['odometer_source'] == 'manual'
    assert snapshots(db) == original
    with pytest.raises(LedgerError):
        client.request('POST', '/api/v1/months/2025-11/reimbursement-rate', json={'rate_eur_per_kwh': '0.30'})


def test_manual_readings_are_not_overwritten_and_automatic_readings_are_monotonic(tmp_path):
    client = ledger(tmp_path)
    manual = {'odometer_km': '10000.2', 'observed_at': '2025-01-31T12:00:00+01:00', 'source': 'manual'}
    client.request('POST', '/api/v1/months/2025-01/odometer', json=manual)
    result = client.request('POST', '/api/v1/months/2025-01/odometer', json=statistic('2025-01', 10099.9))
    assert result['odometer_km'] == 10000.2
    assert result['odometer_source'] == 'manual'
    auto = {'odometer_km': '10000.1', 'observed_at': '2025-02-28T12:00:00+01:00', 'source': 'ha_entity'}
    with pytest.raises(LedgerError):
        client.request('POST', '/api/v1/months/2025-02/odometer', json=auto)
    auto['odometer_km'] = '11000.3'
    client.request('POST', '/api/v1/months/2025-02/odometer', json=auto)
    result = client.request('POST', '/api/v1/months/2025-02/odometer', json={**auto, 'odometer_km': '11000.1', 'observed_at': '2025-02-28T11:00:00+01:00'})
    assert result['odometer_km'] == 11000.3
    with pytest.raises(LedgerError):
        client.request('POST', '/api/v1/months/2025-01/odometer', json={**manual, 'odometer_km': '12000.2'})
    with pytest.raises(LedgerError):
        client.request('POST', '/api/v1/months/2025-03/odometer', json={**auto, 'observed_at': '2025-03-20T12:00:00+01:00'})


def test_forecast_uses_recovered_decimal_readings_and_excludes_mid_month_values(tmp_path):
    client = ledger(tmp_path)
    for month, day, value in [('2025-01',31,'10000.1'),('2025-02',28,'10500.3'),('2025-03',31,'11000.6'),('2025-04',30,'11500.9')]:
        client.request('POST', f'/api/v1/months/{month}/odometer', json={
            'odometer_km': value, 'observed_at': f'{month}-{day}T21:00:00+02:00', 'source': 'ha_entity'})
    result = get_mileage_forecast(client.app.state.ledger_db, '2025-04', 'Europe/Ljubljana',
                                  {'allowance_km': 20000, 'contract_end_month': '2025-12'}, dt('2025-05-02T00:00:00+02:00'))
    assert result['anchor_odometer_km'] == 11500.9
    assert result['historical_months'] == 3
    assert result['history_comparison'][0]['actual_distance_km'] == 500.2


def test_upgrade_from_previous_schema_preserves_original_readings(tmp_path):
    from custom_components.energy_ledger.backend.db import Database
    import shutil
    old_migrations = tmp_path/'old-migrations'
    old_migrations.mkdir()
    for migration in (Path(__file__).parents[1]/'custom_components/energy_ledger/backend/migrations').glob('*.sql'):
        if int(migration.name[:3]) <= 7:
            shutil.copyfile(migration, old_migrations/migration.name)
    db = Database(tmp_path/'ledger.sqlite3', old_migrations, 'Europe/Ljubljana')
    db.migrate()
    with db.transaction() as conn:
        conn.execute("INSERT INTO ev_register_month(year_month,odometer_km,odometer_source,updated_at) VALUES('2025-01',10000,'legacy_manual','synthetic')")
    client = ledger(tmp_path)
    assert client.request('GET', '/api/v1/months/2025-01/register')['odometer_km'] == 10000
    assert client.app.state.ledger_db.migration_status()['ok']


def test_ha_statistics_adapter_reads_configured_statistic_and_preserves_units(monkeypatch):
    from types import ModuleType
    from custom_components.energy_ledger.odometer_history import async_sync_odometer_month
    calls, posts = [], []
    recorder = ModuleType('homeassistant.components.recorder')
    statistics = ModuleType('homeassistant.components.recorder.statistics')
    class Recorder:
        async def async_add_executor_job(self, job):
            return job()
    recorder.get_instance = lambda hass: Recorder()
    def metadata(hass, *, statistic_ids):
        calls.append(statistic_ids)
        return {'sensor.test_odometer': (1, {'unit_of_measurement': 'mi'})}
    def period(hass, start, end, ids, period, units, types):
        assert ids == {'sensor.test_odometer'}
        assert period == 'hour' and types == {'state'} and units is None
        return {'sensor.test_odometer': [{'start': dt('2025-01-31T23:00:00+01:00').timestamp(), 'state': 10000.5}]}
    statistics.get_metadata = metadata
    statistics.statistics_during_period = period
    monkeypatch.setitem(sys.modules, 'homeassistant.components.recorder', recorder)
    monkeypatch.setitem(sys.modules, 'homeassistant.components.recorder.statistics', statistics)
    async def request(method, path, **kwargs):
        posts.append((method, path, kwargs['json']))
    hass = SimpleNamespace(config=SimpleNamespace(time_zone='Europe/Ljubljana'))
    coordinator = SimpleNamespace(config={'odometer_entity': 'sensor.test_odometer'}, request=request)
    asyncio.run(async_sync_odometer_month(hass, coordinator, '2025-01'))
    assert calls == [{'sensor.test_odometer'}]
    assert posts[0][:2] == ('POST', '/api/v1/months/2025-01/odometer')
    assert posts[0][2]['odometer_km'] == str(Decimal('10000.5')*Decimal('1.609344'))
    statistics.get_metadata = lambda *a, **k: {}
    asyncio.run(async_sync_odometer_month(hass, coordinator, '2025-01'))
    assert len(posts) == 1


def test_live_listener_captures_decimal_event_state_and_unsubscribes(monkeypatch):
    from importlib.util import module_from_spec, spec_from_file_location
    from types import ModuleType
    core, event_module = ModuleType('homeassistant.core'), ModuleType('homeassistant.helpers.event')
    core.callback = lambda function: function
    captured, posts, tasks, stopped = [], [], [], []
    def track(hass, entity_ids, callback):
        assert entity_ids == ['sensor.test_odometer']
        captured.append(callback)
        return lambda: stopped.append(True)
    event_module.async_track_state_change_event = track
    monkeypatch.setitem(sys.modules, 'homeassistant.core', core)
    monkeypatch.setitem(sys.modules, 'homeassistant.helpers.event', event_module)
    spec = spec_from_file_location('custom_components.energy_ledger._odometer_listener_test',
                                  Path(__file__).parents[1]/'custom_components/energy_ledger/odometer_sync.py')
    module = module_from_spec(spec); spec.loader.exec_module(module)
    state = SimpleNamespace(state='12345.6', last_updated=dt('2025-01-31T20:00:00+01:00'), attributes={'unit_of_measurement': 'km'})
    async def request(method, path, **kwargs):
        posts.append((path, kwargs['json']))
    async def run():
        hass = SimpleNamespace(config=SimpleNamespace(time_zone='Europe/Ljubljana'),
                               states=SimpleNamespace(get=lambda entity: state),
                               async_create_task=lambda coro: tasks.append(asyncio.create_task(coro)))
        coordinator = SimpleNamespace(config={'odometer_entity': 'sensor.test_odometer'}, request=request)
        unsubscribe = await module.async_register_odometer(hass, coordinator, None)
        changed = SimpleNamespace(state='12346.7', last_updated=dt('2025-01-31T21:00:00+01:00'), attributes={'unit_of_measurement': 'km'})
        captured[0](SimpleNamespace(data={'new_state': changed}))
        await asyncio.gather(*tasks)
        unsubscribe()
    asyncio.run(run())
    assert [payload['odometer_km'] for _,payload in posts] == ['12345.6', '12346.7']
    assert stopped == [True]


def test_recovery_schedule_includes_previous_month_baseline_after_restart():
    from custom_components.energy_ledger.odometer_history import recovery_months
    assert recovery_months('2025-12', '2025-12') == ('2025-10', '2025-11', '2025-12')
    assert recovery_months('2026-01', '2026-01') == ('2025-11', '2025-12', '2026-01')


def test_missing_adjacent_month_is_not_a_monthly_distance(tmp_path):
    client = ledger(tmp_path)
    for month, value in [('2025-01','10000.1'),('2025-03','11000.3')]:
        client.request('POST', f'/api/v1/months/{month}/odometer', json={
            'odometer_km': value, 'observed_at': month+'-31T12:00:00+01:00', 'source': 'manual'})
    result = client.request('GET', '/api/v1/months/2025-03/register')
    assert result['monthly_distance_km'] is None


def test_reviewed_legacy_readings_take_priority_over_backfill(tmp_path):
    client = ledger(tmp_path)
    db = client.app.state.ledger_db
    with db.transaction() as conn:
        conn.execute("INSERT INTO ev_register_month(year_month,odometer_km,odometer_source,updated_at,source_sha256) VALUES('2025-01',10000,'legacy_manual','synthetic',?)", ('a'*64,))
    result = client.request('POST', '/api/v1/months/2025-01/odometer', json=statistic('2025-01', 10099.9))
    assert result['odometer_km'] == 10000
    assert result['odometer_source'] == 'legacy_manual'
