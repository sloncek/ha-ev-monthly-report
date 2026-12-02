# Google Sheets synchronization

Starting with 0.4.6, Energy Ledger can synchronize directly from Home Assistant to a dedicated Google Sheets data tab. No n8n workflow or additional server/container is required. This is optional and disabled by default.

## Connect Google once

1. Use a Google Cloud service account and enable **Google Sheets API** in its project. An existing service-account JSON file can be reused; do not generate or publish a new key unnecessarily.
2. Share only the intended spreadsheet with the service account's `client_email`, with **Editor** permission.
3. Keep the private JSON file inside your HA configuration directory, for example `/config/energy_ledger_google.json`. Restrict access to the file and include it only in private HA backups. Never paste the private key into an issue, workflow export or this repository.
4. Create a dedicated, small tab such as **HA Sync**, with at least 21 columns. Leave it empty to initialize the header automatically, or use these exact headers (order may differ):

```text
month,status,odometer_km,monthly_distance_km,home_kwh,reimbursement_rate,home_reimbursement_eur,public_gross_eur,other_gross_eur,eligible_expenses_eur,monthly_eligible_eur,opening_balance_eur,requested_eur,reported_eur,closing_balance_eur,pending_home_delta_eur,pending_delta_verified,energy_complete,month_complete,source_quality,ready_to_report
```

5. In **Settings → Devices & services → Energy Ledger → Configure**, enable Google Sheets synchronization and enter the spreadsheet ID/URL, exact tab name and private JSON file path.

Synchronization runs after startup and then approximately every 15 minutes. It runs in the background, so a Google error does not prevent local reporting. Use **Sync now** in the report panel or the `sync sheets` button entity to retry immediately. The panel and `sheets sync status` sensor show the last successful synchronization and added/updated/unchanged row counts.

## Add, compare, update

The stable key is `month` (`YYYY-MM`). Each run reads the actual destination cells:

- A missing month is added after existing populated rows.
- An existing month with identical values produces no writes.
- A changed month updates only the changed managed cells.
- Missing source values leave existing destination values intact; they are not replaced with fabricated zeros.
- Duplicate month keys, missing/duplicate headers, or a changed managed cell containing a formula stop the run with a visible error instead of choosing an arbitrary row or overwriting a formula.

All writes use Google Sheets `RAW` mode. Only the listed monthly summary fields are exported. Credentials, invoice evidence, expense notes, private entity identifiers and audit records are excluded. The source ledger and reported financial snapshots are never modified by synchronization.

Reads are bounded to 50,000 cells. Use a dedicated monthly data tab rather than a large transaction sheet. Notes or additional columns outside the managed headers are not changed. Formatting, comments and validation are preserved because the integration writes only cell values.

## Existing formatted trackers

Do not select a formatted report tab with merged headings, multiple header rows or projected future rows as the raw destination. Synchronize into **HA Sync** and reference that data from the report using the month key. Only explicitly chosen input/output columns should be linked. Keep forecast fallbacks, manually maintained details and calculated formulas outside the managed data tab. A missing source month should retain its original report/forecast value, not turn into zero.

## Troubleshooting

- **Google Sheets API disabled:** enable Google Sheets API in the service account's project, wait for propagation, then retry. Enabling the API in a different project does not fix that key.
- **Google permission denied:** verify spreadsheet sharing with the correct service-account email, and the spreadsheet ID.
- **Credential file unreadable:** verify the private file path as seen from inside HA, file permissions and JSON validity.
- **Worksheet not found:** use the exact visible tab name. Names such as `Sheet1` are not assumed.
- **Missing/duplicate headers or duplicate month:** correct the data tab before retrying. No arbitrary duplicate is overwritten.

A HACS update installs the code; Google API enablement and spreadsheet sharing are still required. Google credentials and spreadsheet-specific configuration remain private to each installation.
