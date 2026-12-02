"""Idempotent monthly Google Sheets mirror; never changes the source ledger."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
import re

FIELDS = (
    'month', 'status', 'odometer_km', 'monthly_distance_km', 'home_kwh',
    'reimbursement_rate', 'home_reimbursement_eur', 'public_gross_eur', 'other_gross_eur',
    'eligible_expenses_eur', 'monthly_eligible_eur', 'opening_balance_eur', 'requested_eur',
    'reported_eur', 'closing_balance_eur', 'pending_home_delta_eur', 'pending_delta_verified',
    'energy_complete', 'month_complete', 'source_quality', 'ready_to_report',
)
TEXT = {'month', 'status', 'source_quality'}
BOOLEAN = {'pending_delta_verified', 'energy_complete', 'month_complete', 'ready_to_report'}
MONTH = re.compile(r'^\d{4}-(0[1-9]|1[0-2])$')


class SheetsSyncError(ValueError):
    """Safe user-facing error without credentials or report contents."""


def spreadsheet_id(value):
    value = value.strip()
    if value.startswith('https://docs.google.com/spreadsheets/d/'):
        value = value.split('/d/', 1)[1].split('/')[0]
    if not re.fullmatch(r'[A-Za-z0-9_-]{20,}', value):
        raise SheetsSyncError('invalid_spreadsheet_id')
    return value


def column_name(index):
    result = ''
    while index:
        index, rest = divmod(index-1, 26)
        result = chr(65+rest)+result
    return result


def cell_value(cell):
    value = cell.get('effectiveValue', cell.get('userEnteredValue', {}))
    return next((value[k] for k in ('numberValue', 'boolValue', 'stringValue') if k in value), None)


def source_value(field, value):
    if value is None:
        return None
    if field in TEXT:
        if not isinstance(value, str):
            raise SheetsSyncError('invalid_text_value')
        return value
    if field in BOOLEAN:
        if not isinstance(value, bool):
            raise SheetsSyncError('invalid_boolean_value')
        return value
    try:
        if isinstance(value, bool):
            raise ValueError
        number = Decimal(str(value))
        if not number.is_finite():
            raise ValueError
        converted = float(number)
        if not math.isfinite(converted):
            raise ValueError
        return converted
    except (ValueError, InvalidOperation):
        raise SheetsSyncError('invalid_numeric_value') from None


def same_value(field, before, after):
    if field in TEXT:
        return before == after
    if field in BOOLEAN:
        return isinstance(before, bool) and before == after
    if before is None or isinstance(before, bool):
        return False
    try:
        return Decimal(str(before)) == Decimal(str(after))
    except (InvalidOperation, ValueError):
        return False


@dataclass
class SyncPlan:
    updates: list
    added: int
    updated: int
    unchanged: int
    required_rows: int


def plan_sync(months, rows, worksheet):
    """Plan only changed managed cells; reject duplicates before any write."""
    quoted = "'"+worksheet.replace("'", "''")+"'"
    header = rows[0] if rows else []
    names = [cell_value(c) for c in header]
    occupied = any(cell_value(c) is not None or c.get('userEnteredValue') for row in rows for c in row)
    updates = []
    if not occupied:
        names = list(FIELDS)
        updates.append({'range': f'{quoted}!A1:{column_name(len(FIELDS))}1', 'values': [names]})
    if any(names.count(field) != 1 for field in FIELDS):
        raise SheetsSyncError('missing_or_duplicate_headers')
    columns = {field: names.index(field) for field in FIELDS}
    month_index = columns['month']
    by_month = {}
    last_row = 1
    for number, row in enumerate(rows[1:], 2):
        if any(cell_value(c) is not None or c.get('userEnteredValue') for c in row):
            last_row = number
        key = cell_value(row[month_index]) if len(row) > month_index else None
        if key in (None, ''):
            continue
        if not isinstance(key, str) or not MONTH.fullmatch(key):
            raise SheetsSyncError('invalid_destination_month')
        if key in by_month:
            raise SheetsSyncError('duplicate_destination_month')
        by_month[key] = (number, row)
    incoming = {}
    for month in months:
        if not isinstance(month, dict) or not isinstance(month.get('month'), str) or not MONTH.fullmatch(month['month']):
            raise SheetsSyncError('invalid_source_month')
        if month['month'] in incoming:
            raise SheetsSyncError('duplicate_source_month')
        incoming[month['month']] = month
    added = changed = unchanged = 0
    for key, month in sorted(incoming.items()):
        existing = by_month.get(key)
        if existing:
            number, row = existing
        else:
            last_row += 1
            number, row = last_row, []
        row_updates = []
        for field in FIELDS:
            after = source_value(field, month.get(field))
            # Missing source history never erases a known destination or invents zero.
            if after is None:
                continue
            column = columns[field]
            cell = row[column] if len(row) > column else {}
            if same_value(field, cell_value(cell), after):
                continue
            if 'formulaValue' in cell.get('userEnteredValue', {}):
                raise SheetsSyncError('formula_in_managed_cell')
            row_updates.append({'range': f'{quoted}!{column_name(column+1)}{number}', 'values': [[after]]})
        updates.extend(row_updates)
        if not existing:
            added += 1
        elif row_updates:
            changed += 1
        else:
            unchanged += 1
    return SyncPlan(updates, added, changed, unchanged, last_row)


class GoogleSheetsWriter:
    """Use a private service-account file and the official Google API only."""
    def __init__(self, credentials_file, document, worksheet):
        self.credentials_file = Path(credentials_file)
        self.document = spreadsheet_id(document)
        self.worksheet = worksheet
        self.session = None

    def close(self):
        if self.session:
            self.session.close()
            self.session = None

    def _request(self, method, suffix='', **kwargs):
        if self.session is None:
            from google.oauth2 import service_account
            from google.auth.transport.requests import AuthorizedSession
            try:
                config = json.loads(self.credentials_file.read_text())
            except (OSError, ValueError):
                raise SheetsSyncError('credentials_file_unreadable') from None
            if config.get('type') != 'service_account' or config.get('token_uri') != 'https://oauth2.googleapis.com/token' or config.get('universe_domain', 'googleapis.com') != 'googleapis.com':
                raise SheetsSyncError('invalid_google_credentials')
            credentials = service_account.Credentials.from_service_account_info(
                config, scopes=['https://www.googleapis.com/auth/spreadsheets'])
            self.session = AuthorizedSession(credentials, refresh_timeout=20, max_refresh_attempts=1)
        url = f'https://sheets.googleapis.com/v4/spreadsheets/{self.document}{suffix}'
        response = self.session.request(method, url, timeout=20, allow_redirects=False, **kwargs)
        if response.status_code == 403:
            try:
                if any(d.get('reason') == 'SERVICE_DISABLED' for d in response.json().get('error', {}).get('details', [])):
                    raise SheetsSyncError('google_sheets_api_disabled')
            except (TypeError, KeyError):
                pass
        if response.status_code != 200:
            raise SheetsSyncError('google_permission_denied' if response.status_code in (401,403) else f'google_http_{response.status_code}')
        return response.json()

    def sync(self, months):
        metadata = self._request('GET', params={'fields': 'sheets.properties'})
        sheet = next((s['properties'] for s in metadata['sheets'] if s['properties']['title'] == self.worksheet), None)
        if sheet is None:
            raise SheetsSyncError('worksheet_not_found')
        grid = sheet['gridProperties']
        row_count, column_count = grid['rowCount'], grid['columnCount']
        # A dedicated monthly tab remains a small, bounded read.
        if row_count*column_count > 50000 or column_count < len(FIELDS):
            raise SheetsSyncError('worksheet_grid_or_columns_invalid')
        quoted = "'"+self.worksheet.replace("'", "''")+"'"
        read = self._request('GET', params={
            'ranges': f'{quoted}!A1:{column_name(column_count)}{row_count}', 'includeGridData': 'true',
            'fields': 'sheets(properties(sheetId),data(rowData(values(userEnteredValue,effectiveValue))))'})
        target = next((s for s in read.get('sheets', []) if s.get('properties', {}).get('sheetId') == sheet['sheetId']), None)
        if target is None:
            raise SheetsSyncError('worksheet_not_found')
        block = (target.get('data') or [{}])[0]
        rows = [r.get('values', []) for r in block.get('rowData', [])]
        plan = plan_sync(months, rows, self.worksheet)
        if plan.required_rows > row_count:
            self._request('POST', ':batchUpdate', json={'requests': [{'updateSheetProperties': {
                'properties': {'sheetId': sheet['sheetId'], 'gridProperties': {'rowCount': plan.required_rows}},
                'fields': 'gridProperties.rowCount'}}]})
        if plan.updates:
            self._request('POST', '/values:batchUpdate', json={'valueInputOption': 'RAW', 'data': plan.updates})
        return {'added': plan.added, 'updated': plan.updated, 'unchanged': plan.unchanged}
