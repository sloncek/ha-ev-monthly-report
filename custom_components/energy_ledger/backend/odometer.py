"""Measured mileage overlays; reimbursement snapshots are never rewritten."""
import json
from decimal import Decimal


def readings(conn):
    result = {row['year_month']: dict(row) for row in conn.execute(
        'SELECT year_month,odometer_km,observed_at,odometer_source,source_sha256 '
        'FROM ev_register_month WHERE odometer_km IS NOT NULL')}
    for row in conn.execute('SELECT * FROM ev_odometer_observation'):
        result[row['year_month']] = {
            'year_month': row['year_month'], 'odometer_km': Decimal(row['odometer_km']),
            'observed_at': row['observed_at'], 'odometer_source': row['source'],
            'source_sha256': None, 'provenance': json.loads(row['provenance_json']),
        }
    return result


def mileage(conn, month, total_kwh=None):
    all_readings = readings(conn)
    row = all_readings.get(month, {})
    year, number = map(int, month.split('-'))
    previous = f'{year - (number == 1):04d}-{12 if number == 1 else number - 1:02d}'
    odo, before = row.get('odometer_km'), all_readings.get(previous, {}).get('odometer_km')
    distance = None if odo is None or before is None else Decimal(str(odo)) - Decimal(str(before))
    # Imported inconsistent history is unknown mileage, never a negative trip.
    if distance is not None and distance < 0:
        distance = None
    consumption = None if total_kwh is None or distance is None or distance == 0 else Decimal(str(total_kwh)) * 100 / distance
    return {'odometer_km': None if odo is None else float(odo),
            'monthly_distance_km': None if distance is None else float(distance),
            'consumption_kwh_per_100km': None if consumption is None else float(consumption),
            'odometer_observed_at': row.get('observed_at'),
            'odometer_source': row.get('odometer_source'),
            'odometer_provenance': row.get('provenance', {})}
