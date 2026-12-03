"""Historical mileage corrections must never rewrite financial records."""
import calendar
from datetime import datetime

import pytest

from custom_components.energy_ledger.local import LocalLedgerClient, LedgerError
from custom_components.energy_ledger.backend.mileage_forecast import get_mileage_forecast


def client(path):
    return LocalLedgerClient(path, {'timezone': 'Europe/Ljubljana', 'vehicle_name': 'Test EV'})


def reading(ledger, month, value, **extra):
    year, number = map(int, month.split('-'))
    return ledger.request('POST', f'/api/v1/months/{month}/odometer', json={
        'odometer_km': value,
        'observed_at': f'{month}-{calendar.monthrange(year, number)[1]}T20:00:00+01:00',
        'source': 'manual', **extra})


def financial_tables(db):
    with db.connect() as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                  if r[0] not in {'ev_odometer_observation', 'audit_event', 'sqlite_sequence'}]
        return {name: [tuple(r) for r in conn.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
                for name in tables}


def seed(ledger):
    # Synthetic historical fixture: exact requested baseline and reimbursement.
    ledger.request('POST', '/api/v1/months/2026-07/reimbursement-rate', json={'rate_eur_per_kwh': '0.22'})
    for month, odo in [('2026-07', 34000), ('2026-08', 35000), ('2026-09', 36296), ('2026-10', 37196)]:
        reading(ledger, month, odo)
    for month in ['2026-09', '2026-10', '2026-11']:
        ledger.request('POST', f'/api/v1/months/{month}/home-usage', json={
            'energy_wh': 456620, 'source': 'synthetic', 'quality': 'complete',
            'detail': {'month_complete': True}})
        ledger.request('POST', f'/api/v1/months/{month}/reported', json={
            'amount_eur': '116.41', 'idempotency_key': 'synthetic-report-'+month})
    ledger.request('POST', '/api/v1/months/2026-12/home-usage', json={
        'energy_wh': 28720, 'source': 'synthetic', 'quality': 'partial', 'detail': {'month_complete': False}})


def test_reported_mileage_correction_persists_without_any_financial_writes(tmp_path):
    ledger = client(tmp_path)
    seed(ledger)
    db = ledger.app.state.ledger_db
    before = financial_tables(db)
    december = ledger.request('GET', '/api/v1/months/2026-12/register')
    missing = ledger.request('GET', '/api/v1/months/2026-11/register')
    assert missing['odometer_km'] is None
    assert missing['monthly_distance_km'] is None
    assert missing['consumption_kwh_per_100km'] is None
    added = reading(ledger, '2026-11', '39000.5')
    assert added['status'] == 'REPORTED'
    assert added['monthly_distance_km'] == 1804.5
    assert added['reported_eur'] == '116.41'
    assert added['home_kwh'] == '456.620'
    assert added['consumption_kwh_per_100km'] == pytest.approx(456.620 * 100 / 1804.5)
    corrected = reading(ledger, '2026-11', '39100.5')
    assert corrected['monthly_distance_km'] == 1904.5
    assert corrected['consumption_kwh_per_100km'] == pytest.approx(456.620 * 100 / 1904.5)
    # Read through a fresh engine/SQLite connection, as after a restart/reload.
    reopened = client(tmp_path)
    assert reopened.request('GET', '/api/v1/months/2026-11/register') == corrected
    history = reopened.request('GET', '/api/v1/register/history')['months']
    assert next(m for m in history if m['month'] == '2026-11') == corrected
    forecast = get_mileage_forecast(reopened.app.state.ledger_db, '2026-11', 'Europe/Ljubljana',
                                   now=datetime.fromisoformat('2026-12-03T12:00:00+01:00'))
    assert forecast['anchor_odometer_km'] == 39100.5
    november = next(m for m in forecast['history_comparison'] if m['month'] == '2026-11')
    assert november['actual_distance_km'] == corrected['monthly_distance_km']
    assert forecast['available']
    assert reopened.request('GET', '/api/v1/months/2026-12/register') == december
    assert financial_tables(db) == before
    assert db.verify_audit_chain()['ok']
    # Automatic recovery must not undo an explicit historical correction.
    assert reading(ledger, '2026-11', '39200', source='ha_entity')['odometer_km'] == 39100.5
    for action, payload in [('reported', {'amount_eur': '1.00', 'idempotency_key': 'changed-report'}),
                            ('reimbursement-rate', {'rate_eur_per_kwh': '0.30'}),
                            ('expenses', {'date': '2026-11-30', 'kind': 'OTHER', 'provider': 'test',
                                          'gross_eur': '1.00', 'eligible': True, 'idempotency_key': 'new-expense'})]:
        with pytest.raises(LedgerError):
            ledger.request('POST', f'/api/v1/months/2026-11/{action}', json=payload)
    assert financial_tables(db) == before


def test_correcting_previous_month_recalculates_both_adjacent_distances(tmp_path):
    ledger = client(tmp_path)
    seed(ledger)
    reading(ledger, '2026-11', '39000')
    db = ledger.app.state.ledger_db
    before = financial_tables(db)
    reading(ledger, '2026-10', '37500')
    assert ledger.request('GET', '/api/v1/months/2026-10/register')['monthly_distance_km'] == 1204
    november = ledger.request('GET', '/api/v1/months/2026-11/register')
    assert november['monthly_distance_km'] == 1500
    assert november['consumption_kwh_per_100km'] == pytest.approx(456.620 * 100 / 1500)
    assert financial_tables(db) == before
    for month, value in [('2026-10', '36000'), ('2026-10', '40000'), ('2026-11', '-1'),
                         ('2026-11', 'NaN'), ('2026-11', 'Infinity'), ('2026-11', '10000001')]:
        with pytest.raises(LedgerError):
            reading(ledger, month, value)
    for timestamp in ['2026-11-20T20:00:00+01:00', '2026-10-31T20:00:00+01:00',
                      '2026-11-30T20:00:00', 'invalid', '2099-11-30T20:00:00+01:00']:
        with pytest.raises(LedgerError):
            reading(ledger, '2026-11', '39000', observed_at=timestamp)
    assert financial_tables(db) == before


def test_missing_previous_reading_and_zero_distance_have_unknown_efficiency(tmp_path):
    ledger = client(tmp_path)
    assert reading(ledger, '2026-09', '10000')['monthly_distance_km'] is None
    assert reading(ledger, '2026-11', '11000')['monthly_distance_km'] is None
    assert reading(ledger, '2026-10', '10000')['monthly_distance_km'] == 0
    assert ledger.request('GET', '/api/v1/months/2026-10/register')['consumption_kwh_per_100km'] is None


def test_inconsistent_legacy_distance_is_not_displayed_as_negative(tmp_path):
    ledger = client(tmp_path)
    db = ledger.app.state.ledger_db
    with db.transaction() as conn:
        for month, odo in [('2026-09', 10000), ('2026-10', 9000)]:
            conn.execute('INSERT INTO ev_register_month(year_month,odometer_km,updated_at) VALUES(?,?,?)',
                         (month, odo, 'synthetic'))
    result = ledger.request('GET', '/api/v1/months/2026-10/register')
    assert result['monthly_distance_km'] is None
    assert result['consumption_kwh_per_100km'] is None
