PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
BEGIN IMMEDIATE;
ALTER TABLE delegate_tasks ADD COLUMN auto_retry_exec_count INTEGER NOT NULL DEFAULT 0 CHECK (auto_retry_exec_count IN (0,1));
ALTER TABLE delegate_tasks ADD COLUMN auto_retry_review_count INTEGER NOT NULL DEFAULT 0 CHECK (auto_retry_review_count IN (0,1));
ALTER TABLE delegate_tasks ADD COLUMN retry_after REAL;
ALTER TABLE delegations ADD COLUMN dispatch_hold_json TEXT;
ALTER TABLE delegate_tasks ADD COLUMN cancel_target_json TEXT;
CREATE TABLE delegate_coordination (
  delegation_id TEXT NOT NULL REFERENCES delegations(id),
  trigger_id TEXT NOT NULL, trigger_kind TEXT NOT NULL CHECK (trigger_kind IN
    ('checkpoint','failure','escalation','convergence')),
  cause_key TEXT NOT NULL, cause_entries_json TEXT NOT NULL, gate_digest TEXT,
  event_seq INTEGER NOT NULL,
  plan_version INTEGER NOT NULL, epoch INTEGER NOT NULL,
  snapshot_json TEXT, snapshot_digest TEXT, invocation_id TEXT,
  charged INTEGER NOT NULL DEFAULT 0 CHECK (charged IN (0,1)),
  state TEXT NOT NULL CHECK (state IN
    ('queued','consulting','awaiting_approval','resolved','discarded','failed')),
  reason TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
  PRIMARY KEY (delegation_id,trigger_id),
  UNIQUE (delegation_id,invocation_id),
  FOREIGN KEY (delegation_id,event_seq) REFERENCES delegate_events(delegation_id,seq),
  FOREIGN KEY (delegation_id,plan_version) REFERENCES delegate_plans(delegation_id,version),
  FOREIGN KEY (delegation_id,invocation_id) REFERENCES delegate_invocations(delegation_id,id),
  CHECK (charged=0 OR invocation_id IS NOT NULL),
  CHECK (state NOT IN ('consulting','awaiting_approval') OR
    (snapshot_json IS NOT NULL AND snapshot_digest IS NOT NULL AND invocation_id IS NOT NULL))
);
CREATE UNIQUE INDEX delegate_one_open_coordination ON delegate_coordination(delegation_id)
  WHERE state IN ('queued','consulting','awaiting_approval');
CREATE UNIQUE INDEX delegate_unique_effective_cause ON delegate_coordination(delegation_id,cause_key)
  WHERE state IN ('queued','consulting','awaiting_approval','resolved') OR charged=1;
CREATE TABLE delegate_proposals (
  delegation_id TEXT NOT NULL, id TEXT NOT NULL, trigger_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('continue','append','reassign','finalize')),
  body_json TEXT NOT NULL, state TEXT NOT NULL CHECK
    (state IN ('queued','drafting','approved','rejected','discarded')),
  decision_json TEXT, applied_version INTEGER, created_at REAL NOT NULL,
  PRIMARY KEY (delegation_id,id),
  FOREIGN KEY (delegation_id,trigger_id) REFERENCES delegate_coordination(delegation_id,trigger_id),
  FOREIGN KEY (delegation_id,applied_version) REFERENCES delegate_plans(delegation_id,version)
);
CREATE TABLE delegate_edge_waivers (
  delegation_id TEXT NOT NULL, id TEXT NOT NULL,
  parent_task_id TEXT NOT NULL, child_task_id TEXT NOT NULL, plan_version INTEGER NOT NULL,
  parent_attempt INTEGER NOT NULL CHECK (parent_attempt >= 0), parent_state TEXT NOT NULL,
  missing_reason TEXT NOT NULL, impact TEXT NOT NULL,
  decided_by TEXT NOT NULL, decided_at REAL NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('active','consumed','voided')),
  consumed_attempt INTEGER,
  PRIMARY KEY (delegation_id,id),
  FOREIGN KEY (delegation_id,parent_task_id) REFERENCES delegate_tasks(delegation_id,id),
  FOREIGN KEY (delegation_id,child_task_id) REFERENCES delegate_tasks(delegation_id,id),
  FOREIGN KEY (delegation_id,plan_version) REFERENCES delegate_plans(delegation_id,version),
  FOREIGN KEY (delegation_id,child_task_id,consumed_attempt)
    REFERENCES delegate_attempts(delegation_id,task_id,attempt),
  CHECK (parent_task_id <> child_task_id),
  CHECK ((state='consumed') = (consumed_attempt IS NOT NULL))
);
CREATE UNIQUE INDEX delegate_one_active_waiver
  ON delegate_edge_waivers(delegation_id,parent_task_id,child_task_id) WHERE state='active';
INSERT INTO delegate_schema_versions VALUES (2,'collaboration');
COMMIT;
