PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
BEGIN IMMEDIATE;
ALTER TABLE delegate_tasks ADD COLUMN check_progress_json TEXT;
ALTER TABLE delegations ADD COLUMN accepted_write_head_json TEXT;
CREATE TABLE delegate_applications (
  delegation_id TEXT NOT NULL REFERENCES delegations(id), id TEXT NOT NULL,
  candidate_id TEXT NOT NULL, baseline_hash TEXT NOT NULL, approval_hash TEXT NOT NULL,
  actor TEXT NOT NULL, state TEXT NOT NULL CHECK (state IN
    ('approved','applying','applied','conflict','reconciliation_required','restoring','restored','failed')),
  journal_json TEXT NOT NULL, application_revision INTEGER NOT NULL DEFAULT 1 CHECK (application_revision>0), created_at REAL NOT NULL, updated_at REAL NOT NULL,
  PRIMARY KEY (delegation_id,id),
  FOREIGN KEY (delegation_id,candidate_id) REFERENCES delegate_artifacts(delegation_id,id)
);
CREATE UNIQUE INDEX delegate_one_active_application ON delegate_applications(delegation_id)
  WHERE state IN ('approved','applying','reconciliation_required','restoring');
CREATE TABLE delegate_check_runs (
  delegation_id TEXT NOT NULL REFERENCES delegations(id), id TEXT NOT NULL,
  task_id TEXT NOT NULL, attempt INTEGER NOT NULL, plan_version INTEGER NOT NULL,
  epoch INTEGER NOT NULL, check_id TEXT NOT NULL, check_digest TEXT NOT NULL,
  target TEXT NOT NULL CHECK (target IN ('candidate','baseline')),
  run_seq INTEGER NOT NULL CHECK (run_seq >= 1), snapshot_hash TEXT NOT NULL,
  environment_hash TEXT NOT NULL, protection_json TEXT,
  state TEXT NOT NULL CHECK (state IN
    ('starting','running','finished','canceled','interrupted','unknown')),
  launch_state TEXT NOT NULL DEFAULT 'pending' CHECK (launch_state IN
    ('pending','permitted','started','not_started','uncertain')),
  result TEXT CHECK (result IN ('passed','failed','timeout','error','inconclusive')),
  exit_code INTEGER, protected_changed INTEGER CHECK (protected_changed IN (0,1)),
  process_identity_json TEXT, clearance_json TEXT, log_artifact_id TEXT, error_json TEXT,
  created_at REAL NOT NULL, started_at REAL, ended_at REAL,
  PRIMARY KEY (delegation_id,id),
  UNIQUE (delegation_id,task_id,attempt,check_id,target,run_seq),
  FOREIGN KEY (delegation_id,task_id,attempt)
    REFERENCES delegate_attempts(delegation_id,task_id,attempt),
  FOREIGN KEY (delegation_id,plan_version) REFERENCES delegate_plans(delegation_id,version),
  FOREIGN KEY (delegation_id,log_artifact_id) REFERENCES delegate_artifacts(delegation_id,id) DEFERRABLE INITIALLY DEFERRED,
  CHECK ((state='finished') = (result IS NOT NULL)),
  CHECK (result IS NULL OR result NOT IN ('passed','failed','inconclusive') OR exit_code IS NOT NULL),
  CHECK (result IS NULL OR result <> 'passed' OR (protected_changed IS NOT NULL AND protected_changed=0 AND protection_json IS NOT NULL)),
  CHECK (result IS NULL OR result <> 'inconclusive' OR (protection_json IS NOT NULL AND (protected_changed IS NULL OR protected_changed=1))),
  CHECK (state <> 'starting' OR launch_state IN ('pending','permitted')),
  CHECK (state <> 'running' OR launch_state='started'),
  CHECK (state <> 'unknown' OR launch_state IN ('started','uncertain')),
  CHECK (state <> 'finished' OR launch_state='started' OR (result='error' AND launch_state='not_started')),
  CHECK (state NOT IN ('canceled','interrupted') OR launch_state IN ('not_started','started','uncertain'))
);
CREATE UNIQUE INDEX delegate_one_active_check ON delegate_check_runs((1))
  WHERE state IN ('starting','running','unknown');
CREATE INDEX delegate_check_baselines
  ON delegate_check_runs(delegation_id,check_digest,environment_hash,snapshot_hash)
  WHERE target='baseline' AND state='finished';
CREATE TABLE delegate_check_acceptances (
  delegation_id TEXT NOT NULL, id TEXT NOT NULL,
  task_id TEXT NOT NULL, attempt INTEGER NOT NULL, check_id TEXT NOT NULL,
  candidate_run_id TEXT NOT NULL, baseline_run_id TEXT NOT NULL,
  reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
  decided_by TEXT NOT NULL, decided_at REAL NOT NULL,
  PRIMARY KEY (delegation_id,id),
  UNIQUE (delegation_id,candidate_run_id),
  FOREIGN KEY (delegation_id,task_id,attempt)
    REFERENCES delegate_attempts(delegation_id,task_id,attempt),
  FOREIGN KEY (delegation_id,candidate_run_id) REFERENCES delegate_check_runs(delegation_id,id),
  FOREIGN KEY (delegation_id,baseline_run_id) REFERENCES delegate_check_runs(delegation_id,id),
  CHECK (candidate_run_id <> baseline_run_id)
);
INSERT INTO delegate_schema_versions VALUES (3,'application');
COMMIT;
