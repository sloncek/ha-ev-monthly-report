"""Optional HA-managed scheduler for the Google Sheets mirror."""
import asyncio
from datetime import datetime, timezone
import time

from .sheets_sync import GoogleSheetsWriter, SheetsSyncError


class SheetsController:
    def __init__(self, hass, coordinator):
        self.hass = hass
        self.coordinator = coordinator
        self.enabled = bool(coordinator.config.get('google_sheets_enabled'))
        self.status = {'state': 'waiting' if self.enabled else 'disabled', 'last_success': None}
        self.writer = None
        self.task = None
        self.last_attempt = -901
        self.lock = asyncio.Lock()
        self.stopped = False

    def schedule(self):
        if self.enabled and not self.stopped and (self.task is None or self.task.done()) and time.monotonic()-self.last_attempt >= 900:
            self.task = self.hass.async_create_background_task(self.sync(), 'energy_ledger_google_sheets')

    async def sync(self):
        async with self.lock:
            if not self.enabled or self.stopped:
                return dict(self.status)
            self.last_attempt = time.monotonic()
            self.status.update(state='running', last_attempt=datetime.now(timezone.utc).isoformat())
            try:
                if self.writer is None:
                    config = self.coordinator.config
                    self.writer = GoogleSheetsWriter(config['google_sheets_credentials_file'],
                                                    config['google_sheets_spreadsheet_id'],
                                                    config.get('google_sheets_worksheet', 'HA Sync'))
                history = await self.coordinator.request('GET', '/api/v1/register/history')
                result = await self.hass.async_add_executor_job(self.writer.sync, history['months'])
                self.status.update(state='success', last_success=datetime.now(timezone.utc).isoformat(), error=None, **result)
            except SheetsSyncError as exc:
                self.status.update(state='error', error=str(exc))
            except Exception:
                # Never expose credential contents, request headers or private API responses.
                self.status.update(state='error', error='google_sync_failed')
            self.coordinator.async_update_listeners()
            return dict(self.status)

    async def stop(self):
        self.stopped = True
        if self.task and not self.task.done():
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        if self.writer:
            await self.hass.async_add_executor_job(self.writer.close)
