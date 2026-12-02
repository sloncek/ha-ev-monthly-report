-- Mileage telemetry is separate from immutable reimbursement snapshots.
CREATE TABLE ev_odometer_observation (
 year_month TEXT PRIMARY KEY REFERENCES ev_register_month(year_month),
 odometer_km TEXT NOT NULL,
 observed_at TEXT NOT NULL,
 source TEXT NOT NULL,
 provenance_json TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
