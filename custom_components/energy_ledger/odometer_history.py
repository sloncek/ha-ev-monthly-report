"""Recover measured month-end odometer states from HA's durable statistics."""
import calendar
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from .monthly_usage import month_bounds


def reading_km(value, unit):
    """Keep decimal kilometres and reject unknown units or invalid telemetry."""
    try:
        reading = Decimal(str(value))
        if not reading.is_finite() or not 0 <= reading <= 10000000:
            return None
        if unit == 'mi':
            reading *= Decimal('1.609344')
        elif unit != 'km':
            return None
        if not reading.is_finite() or not 0 <= reading <= 10000000:
            return None
        return reading
    except (InvalidOperation, ValueError, TypeError):
        return None


def state_payload(value, observed, entity_id, timezone_name, unit):
    km = reading_km(value, unit)
    if km is None or observed is None or observed.tzinfo is None:
        return None
    local = observed.astimezone(ZoneInfo(timezone_name))
    if local.day != calendar.monthrange(local.year, local.month)[1]:
        return None
    return {'odometer_km': str(km), 'observed_at': observed.isoformat(), 'source': 'ha_entity',
            'provenance': {'entity_id': entity_id, 'raw_state': str(value), 'unit': unit,
                           'method': 'entity-month-end-observation'}}


def statistics_payload(month, rows, statistic, timezone_name, unit='km', now=None):
    start, end = month_bounds(month, timezone_name)
    local_end = end.astimezone(ZoneInfo(timezone_name))
    last_day = (local_end - timedelta(days=1)).astimezone(timezone.utc)
    now = now or datetime.now(timezone.utc)
    candidates = []
    for row in rows:
        try:
            bucket = datetime.fromtimestamp(float(row['start']), timezone.utc)
            km = reading_km(row.get('state'), unit)
            # Only completed last-local-day hours, never a fabricated zero, interpolation or mid-month value.
            if km is not None and last_day <= bucket and bucket + timedelta(hours=1) <= min(end, now):
                candidates.append((bucket, km, row['state']))
        except (ValueError, TypeError, KeyError, OverflowError):
            continue
    if not candidates:
        return None
    bucket, km, raw = max(candidates, key=lambda item: item[0])
    bucket_end = bucket + timedelta(hours=1)
    return {'odometer_km': str(km), 'observed_at': (bucket_end-timedelta(microseconds=1)).isoformat(),
            'source': 'ha_recorder_statistics',
            'provenance': {'statistic_id': statistic, 'period_start': bucket.isoformat(),
                           'period_end': bucket_end.isoformat(), 'raw_state': str(raw), 'unit': unit,
                           'method': 'recorder-hourly-end-state'}}


def recovery_months(selected_month, current_month):
    """Include both the prior completed month and its distance baseline."""
    def previous(month):
        return (datetime.strptime(month, '%Y-%m')-timedelta(days=1)).strftime('%Y-%m')
    prior = previous(current_month)
    return tuple(dict.fromkeys((previous(prior), previous(selected_month), selected_month, prior, current_month)))


async def async_sync_odometer_month(hass, coordinator, month):
    statistic = coordinator.config.get('odometer_entity', '').strip()
    if not statistic:
        return
    timezone_name = coordinator.config.get('timezone', hass.config.time_zone)
    _, end = month_bounds(month, timezone_name)
    start = (end.astimezone(ZoneInfo(timezone_name))-timedelta(days=1)).astimezone(timezone.utc)
    if datetime.now(timezone.utc) < start:
        return
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import get_metadata, statistics_during_period

    def read_history():
        metadata = get_metadata(hass, statistic_ids={statistic}).get(statistic)
        if not metadata:
            return None
        unit = metadata[1].get('unit_of_measurement')
        if unit not in {'km', 'mi'}:
            return None
        result = statistics_during_period(hass, start, end, {statistic}, 'hour', None, {'state'})
        return statistics_payload(month, result.get(statistic, []), statistic, timezone_name, unit)

    payload = await get_instance(hass).async_add_executor_job(read_history)
    if payload is not None:
        await coordinator.request('POST', f'/api/v1/months/{month}/odometer', json=payload)
