"""Capture the configured odometer, including fractional kilometre states."""
import logging
from zoneinfo import ZoneInfo

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_change_event

from .odometer_history import state_payload

_LOGGER = logging.getLogger(__name__)


async def async_register_odometer(hass, coordinator, entry):
    entity_id = coordinator.config.get('odometer_entity', '').strip()
    if not entity_id:
        return lambda: None

    async def send(state):
        if state is None:
            return
        payload = state_payload(state.state, state.last_updated, entity_id,
                                coordinator.config.get('timezone', hass.config.time_zone),
                                state.attributes.get('unit_of_measurement'))
        if payload is None:
            return
        month = state.last_updated.astimezone(ZoneInfo(
            coordinator.config.get('timezone', hass.config.time_zone))).strftime('%Y-%m')
        try:
            await coordinator.request('POST', f'/api/v1/months/{month}/odometer', json=payload)
        except Exception as exc:
            _LOGGER.warning('HA odometer sync deferred: %s', type(exc).__name__)

    @callback
    def changed(event):
        hass.async_create_task(send(event.data.get('new_state')))

    unsubscribe = async_track_state_change_event(hass, [entity_id], changed)
    await send(hass.states.get(entity_id))
    return unsubscribe
