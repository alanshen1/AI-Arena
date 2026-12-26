PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;
PRAGMA fullfsync = ON;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
BEGIN IMMEDIATE;
CREATE TABLE delegate_schema_versions (
  version INTEGER PRIMARY KEY, label TEXT NOT NULL UNIQUE
);

CREATE TABLE delegations (
  id TEXT PRIMARY KEY NOT NULL,
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  goal TEXT NOT NULL, cwd TEXT NOT NULL, run_dir TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL CHECK (status IN
    ('planning','awaiting_approval','running','needs_attention','stopping',
     'interrupted','reconciliation_required','canceling','canceled',
     'draining','synthesizing','done','failed')),
  phase TEXT NOT NULL CHECK (phase IN ('planning','execution','synthesis')),
  outcome TEXT CHECK (outcome IN ('complete','partial')),
  intent TEXT CHECK (intent IS NULL OR intent IN ('stop','cancel','drain')),
  reason TEXT, scope_json TEXT NOT NULL, roles_json TEXT NOT NULL,
  pattern TEXT NOT NULL DEFAULT 'auto' CHECK (pattern IN
    ('auto','pipeline','parallel','routing','supervisor','handoff',
     'group_chat','blackboard','magentic')),
  pattern_params_json TEXT,
  plan_version INTEGER NOT NULL DEFAULT 0 CHECK (typeof(plan_version)='integer' AND plan_version>=0), revision INTEGER NOT NULL DEFAULT 0,
  epoch INTEGER NOT NULL DEFAULT 1, last_seq INTEGER NOT NULL DEFAULT 0,
  call_limit INTEGER NOT NULL CHECK (typeof(call_limit) = 'integer' AND call_limit >= 3),
  used INTEGER NOT NULL DEFAULT 0, reserved INTEGER NOT NULL DEFAULT 0,
  scarce_limit INTEGER NOT NULL DEFAULT 0 CHECK (typeof(scarce_limit) = 'integer' AND scarce_limit >= 0),
  scarce_used INTEGER NOT NULL DEFAULT 0, scarce_reserved INTEGER NOT NULL DEFAULT 0,
  elapsed_ms INTEGER NOT NULL DEFAULT 0, frozen_inputs_json TEXT,
  final_artifact_id TEXT, error_json TEXT,
  FOREIGN KEY (id,final_artifact_id) REFERENCES delegate_artifacts(delegation_id,id) DEFERRABLE INITIALLY DEFERRED,
  CHECK (used >= 0 AND reserved >= 0 AND used + reserved <= call_limit),
  CHECK (scarce_used >= 0 AND scarce_reserved >= 0 AND scarce_used + scarce_reserved <= scarce_limit
     AND scarce_limit <= call_limit AND scarce_used <= used AND scarce_reserved <= reserved),
  CHECK ((status='done' AND outcome IS NOT NULL AND final_artifact_id IS NOT NULL)
      OR (status<>'done' AND outcome IS NULL)),
  CHECK ((pattern = 'group_chat') = (pattern_params_json IS NOT NULL))
) WITHOUT ROWID;
CREATE TRIGGER delegate_no_lower_limits
BEFORE UPDATE ON delegations
WHEN NEW.call_limit < OLD.call_limit OR NEW.scarce_limit < OLD.scarce_limit
BEGIN
  SELECT RAISE(ABORT, 'budget_limit_cannot_decrease');
END;
CREATE TRIGGER delegate_pattern_immutable
BEFORE UPDATE OF pattern, pattern_params_json ON delegations
WHEN NEW.pattern IS NOT OLD.pattern OR NEW.pattern_params_json IS NOT OLD.pattern_params_json
BEGIN
  SELECT RAISE(ABORT, 'pattern_is_immutable');
END;
CREATE TRIGGER delegate_no_row_replace
BEFORE INSERT ON delegations
WHEN EXISTS (SELECT 1 FROM delegations WHERE id = NEW.id OR run_dir = NEW.run_dir)
BEGIN
  SELECT RAISE(ABORT, 'delegation_row_cannot_be_replaced');
END;
CREATE TRIGGER delegate_identity_fixed
BEFORE UPDATE OF id,run_dir ON delegations
WHEN NEW.id IS NOT OLD.id OR NEW.run_dir IS NOT OLD.run_dir
BEGIN
  SELECT RAISE(ABORT, 'delegation_identity_is_fixed');
END;
CREATE TRIGGER delegate_initial_pointer
BEFORE INSERT ON delegations
WHEN NEW.plan_version <> 0
BEGIN
  SELECT RAISE(ABORT, 'initial_plan_version_must_be_zero');
END;

CREATE TABLE delegate_plans (
  delegation_id TEXT NOT NULL REFERENCES delegations(id),
  version INTEGER NOT NULL CHECK (typeof(version)='integer' AND version > 0),
  body_json TEXT NOT NULL, scope_json TEXT NOT NULL, digest TEXT NOT NULL,
  review_mode TEXT NOT NULL CHECK (review_mode IN ('strict','writes_only','off')),
  pattern TEXT NOT NULL DEFAULT 'auto' CHECK (pattern IN
    ('auto','pipeline','parallel','routing','supervisor','handoff',
     'group_chat','blackboard','magentic')),
  state TEXT NOT NULL CHECK (state IN ('draft','approved','rejected','superseded')),
  approved_by TEXT, approved_at REAL, created_at REAL NOT NULL,
  PRIMARY KEY (delegation_id, version),
  CHECK ((approved_by IS NULL) = (approved_at IS NULL)),
  CHECK (state='superseded' OR ((state='approved') = (approved_at IS NOT NULL)))
) WITHOUT ROWID;
CREATE TRIGGER delegate_plan_pattern_matches
BEFORE INSERT ON delegate_plans
WHEN NEW.pattern <> 'auto'
 AND (NEW.pattern IS NOT (SELECT pattern FROM delegations WHERE id = NEW.delegation_id)
      OR EXISTS (SELECT 1 FROM delegate_plans
                  WHERE delegation_id = NEW.delegation_id
                    AND pattern = 'auto'
                    AND approved_at IS NOT NULL))
BEGIN
  SELECT RAISE(ABORT, 'plan_pattern_mismatch');
END;
CREATE TRIGGER delegate_plan_pattern_frozen
BEFORE UPDATE OF pattern ON delegate_plans
WHEN NEW.pattern IS NOT OLD.pattern
BEGIN
  SELECT RAISE(ABORT, 'plan_pattern_is_frozen');
END;

-- Draft previews always allocate a new version. Protect both partial unique indexes.
CREATE TRIGGER delegate_plan_insert_guard
BEFORE INSERT ON delegate_plans
WHEN NEW.state NOT IN ('draft','approved')
  OR EXISTS (SELECT 1 FROM delegate_plans WHERE delegation_id=NEW.delegation_id
              AND (version>=NEW.version OR state='draft' OR NEW.state='approved'))
BEGIN
  SELECT RAISE(ABORT, 'plan_insert_conflict');
END;

CREATE TRIGGER delegate_plan_history_fixed
BEFORE UPDATE ON delegate_plans
WHEN NEW.delegation_id IS NOT OLD.delegation_id OR NEW.version IS NOT OLD.version
  OR NEW.body_json IS NOT OLD.body_json OR NEW.scope_json IS NOT OLD.scope_json
  OR NEW.digest IS NOT OLD.digest OR NEW.review_mode IS NOT OLD.review_mode
  OR NEW.created_at IS NOT OLD.created_at
  OR ((NEW.approved_at IS NOT OLD.approved_at OR NEW.approved_by IS NOT OLD.approved_by)
      AND NOT (OLD.state='draft' AND NEW.state='approved'))
BEGIN
  SELECT RAISE(ABORT, 'plan_history_is_fixed');
END;

CREATE TRIGGER delegate_plan_transition
BEFORE UPDATE OF state ON delegate_plans
WHEN NEW.state IS NOT OLD.state
 AND NOT ((OLD.state='draft' AND NEW.state IN ('approved','rejected','superseded'))
       OR (OLD.state='approved' AND NEW.state='superseded'
           AND EXISTS (SELECT 1 FROM delegate_plans WHERE delegation_id=OLD.delegation_id
                        AND version>OLD.version AND state='draft')))
BEGIN
  SELECT RAISE(ABORT, 'invalid_plan_transition');
END;

CREATE TRIGGER delegate_plan_approval_guard
BEFORE UPDATE OF state ON delegate_plans
WHEN NEW.state='approved' AND OLD.state='draft'
 AND (NEW.version <= (SELECT plan_version FROM delegations WHERE id=NEW.delegation_id)
   OR EXISTS (SELECT 1 FROM delegate_plans WHERE delegation_id=NEW.delegation_id
               AND (state='approved' OR version>NEW.version))
   OR (NEW.pattern<>'auto' AND
        (NEW.pattern IS NOT (SELECT pattern FROM delegations WHERE id=NEW.delegation_id)
         OR EXISTS (SELECT 1 FROM delegate_plans WHERE delegation_id=NEW.delegation_id
                     AND pattern='auto' AND approved_at IS NOT NULL))))
BEGIN
  SELECT RAISE(ABORT, 'invalid_plan_approval');
END;

CREATE TRIGGER delegate_plan_pointer_guard
BEFORE UPDATE OF plan_version ON delegations
WHEN NEW.plan_version IS NOT OLD.plan_version
 AND (NEW.plan_version<=OLD.plan_version OR NOT EXISTS
      (SELECT 1 FROM delegate_plans WHERE delegation_id=OLD.id
        AND version=NEW.plan_version AND state='approved'))
BEGIN
  SELECT RAISE(ABORT, 'invalid_plan_pointer');
END;
CREATE TRIGGER delegate_first_plan_pointer
AFTER INSERT ON delegate_plans WHEN NEW.state='approved'
BEGIN
  UPDATE delegations SET plan_version=NEW.version WHERE id=NEW.delegation_id;
END;
CREATE TRIGGER delegate_approved_plan_pointer
AFTER UPDATE OF state ON delegate_plans
WHEN NEW.state='approved' AND OLD.state='draft'
BEGIN
  UPDATE delegations SET plan_version=NEW.version WHERE id=NEW.delegation_id;
END;

CREATE TABLE delegate_tasks (
  delegation_id TEXT NOT NULL, id TEXT NOT NULL, introduced_version INTEGER NOT NULL,
  idx INTEGER NOT NULL, spec_json TEXT NOT NULL, slot_id TEXT NOT NULL,
  spec_version INTEGER NOT NULL CHECK (spec_version >= introduced_version),
  must_review INTEGER NOT NULL CHECK (must_review IN (0,1)),
  status TEXT NOT NULL CHECK (status IN
    ('pending','running','awaiting_review','reviewing','redo','done','failed','blocked','skipped','canceled')),
  verdict TEXT CHECK (verdict IN ('passed','not_reviewed','unverified','unapproved')),
  attempt INTEGER NOT NULL DEFAULT 0 CHECK (attempt >= 0),
  accepted_attempt INTEGER, redo_count INTEGER NOT NULL DEFAULT 0 CHECK (redo_count IN (0,1)),
  resume_approval_required INTEGER NOT NULL DEFAULT 0 CHECK (resume_approval_required IN (0,1)),
  blockers_json TEXT NOT NULL DEFAULT '[]', reason TEXT,
  PRIMARY KEY (delegation_id, id), UNIQUE (delegation_id, idx),
  FOREIGN KEY (delegation_id, introduced_version) REFERENCES delegate_plans(delegation_id, version),
  FOREIGN KEY (delegation_id,spec_version) REFERENCES delegate_plans(delegation_id,version),
  CHECK (status IN ('pending','blocked','skipped','canceled') OR attempt >= 1),
  CHECK (resume_approval_required = 0 OR status = 'pending'),
  FOREIGN KEY (delegation_id, id, accepted_attempt)
    REFERENCES delegate_attempts(delegation_id, task_id, attempt) DEFERRABLE INITIALLY DEFERRED,
  CHECK ((status='done') = (verdict IS NOT NULL)),
  CHECK (verdict IS NULL OR verdict <> 'not_reviewed' OR must_review=0),
  CHECK ((accepted_attempt IS NOT NULL) =
         (status='done' AND verdict IN ('passed','not_reviewed'))),
  CHECK (accepted_attempt IS NULL OR accepted_attempt=attempt)
);

CREATE TABLE delegate_attempts (
  delegation_id TEXT NOT NULL, task_id TEXT NOT NULL,
  attempt INTEGER NOT NULL CHECK (attempt >= 1),
  state TEXT NOT NULL CHECK (state IN
    ('claimed','running','succeeded','failed','interrupted','canceled')),
  input_manifest_json TEXT NOT NULL, baseline_hash TEXT, summary TEXT,
  artifact_id TEXT, diff_artifact_id TEXT, created_at REAL NOT NULL, ended_at REAL,
  PRIMARY KEY (delegation_id, task_id, attempt),
  FOREIGN KEY (delegation_id,artifact_id) REFERENCES delegate_artifacts(delegation_id,id) DEFERRABLE INITIALLY DEFERRED,
  FOREIGN KEY (delegation_id,diff_artifact_id) REFERENCES delegate_artifacts(delegation_id,id) DEFERRABLE INITIALLY DEFERRED,
  FOREIGN KEY (delegation_id,task_id) REFERENCES delegate_tasks(delegation_id,id)
);

CREATE TABLE delegate_invocations (
  id TEXT PRIMARY KEY NOT NULL, delegation_id TEXT NOT NULL REFERENCES delegations(id),
  epoch INTEGER NOT NULL, plan_version INTEGER, task_id TEXT, attempt INTEGER,
  role TEXT NOT NULL CHECK (role IN ('Orchestrator','Subagents','Coordinator','Synthesizer')),
  state TEXT NOT NULL CHECK (state IN
    ('reserved','starting','running','collecting','succeeded','failed','canceled','interrupted','unknown')),
  purpose TEXT NOT NULL CHECK (purpose IN ('plan','repair','coordinate','execute','review','synthesize')),
  slot_id TEXT, cancel_requested_at REAL, cancel_sent_at REAL, clearance_json TEXT,
  cost_class TEXT NOT NULL CHECK (cost_class IN ('standard','scarce')),
  launch_state TEXT NOT NULL DEFAULT 'pending' CHECK (launch_state IN
      ('pending','permitted','started','not_started','uncertain')),
  tool TEXT NOT NULL, requested_model TEXT, actual_model TEXT,
  effort TEXT, session TEXT, scope_hash TEXT NOT NULL, process_identity_json TEXT,
  started_at REAL, ended_at REAL, exit_code INTEGER, error_json TEXT,
  result_json TEXT, log_artifact_id TEXT, usage_json TEXT,
  UNIQUE (delegation_id, id),
  CHECK ((role='Subagents') = (slot_id IS NOT NULL)),
  CHECK ((role='Orchestrator' AND purpose IN ('plan','repair','coordinate'))
      OR (role='Subagents' AND purpose='execute') OR (role='Coordinator' AND purpose='review')
      OR (role='Synthesizer' AND purpose='synthesize')),
  CHECK (purpose <> 'coordinate' OR plan_version IS NOT NULL),
  CHECK (state <> 'unknown' OR launch_state IN ('uncertain','started')),
  CHECK (state <> 'running' OR launch_state='started'),
  CHECK (state NOT IN ('reserved','starting') OR launch_state IN ('pending','permitted')),
  CHECK (state NOT IN ('collecting','succeeded') OR launch_state='started'),
  CHECK (state NOT IN ('failed','canceled','interrupted') OR launch_state IN ('not_started','started','uncertain')),
  FOREIGN KEY (delegation_id,log_artifact_id) REFERENCES delegate_artifacts(delegation_id,id) DEFERRABLE INITIALLY DEFERRED,
  FOREIGN KEY (delegation_id, plan_version) REFERENCES delegate_plans(delegation_id, version),
  FOREIGN KEY (delegation_id, task_id, attempt)
    REFERENCES delegate_attempts(delegation_id, task_id, attempt),
  CHECK ((role IN ('Subagents','Coordinator') AND task_id IS NOT NULL AND attempt IS NOT NULL
          AND plan_version IS NOT NULL)
      OR (role IN ('Orchestrator','Synthesizer') AND task_id IS NULL AND attempt IS NULL))
);
CREATE UNIQUE INDEX delegate_one_execution
  ON delegate_invocations(delegation_id,task_id,attempt) WHERE role='Subagents';
CREATE INDEX delegate_calls_by_attempt
  ON delegate_invocations(delegation_id,task_id,attempt,started_at);

CREATE TABLE delegate_artifacts (
  delegation_id TEXT NOT NULL REFERENCES delegations(id), id TEXT NOT NULL,
  invocation_id TEXT, kind TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'sealed' CHECK (state IN ('streaming','sealed','abandoned')),
  relative_path TEXT NOT NULL,
  sha256 TEXT, bytes INTEGER NOT NULL DEFAULT 0 CHECK (bytes >= 0),
  published_bytes INTEGER NOT NULL DEFAULT 0 CHECK (published_bytes >= 0),
  manifest_json TEXT NOT NULL, purged_at REAL, created_at REAL NOT NULL,
  PRIMARY KEY (delegation_id,id), UNIQUE (delegation_id,relative_path),
  FOREIGN KEY (delegation_id,invocation_id) REFERENCES delegate_invocations(delegation_id,id),
  CHECK ((state='streaming' AND sha256 IS NULL AND purged_at IS NULL)
      OR (state='abandoned' AND sha256 IS NULL)
      OR (state='sealed' AND sha256 IS NOT NULL AND bytes = published_bytes))
);

CREATE TABLE delegate_commands (
  actor TEXT NOT NULL, request_key TEXT NOT NULL, request_hash TEXT NOT NULL,
  delegation_id TEXT REFERENCES delegations(id) ON DELETE SET NULL, action TEXT NOT NULL,
  expected_revision INTEGER, status_code INTEGER NOT NULL, response_json TEXT NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY (actor,request_key)
);

CREATE TABLE delegate_events (
  delegation_id TEXT NOT NULL REFERENCES delegations(id), seq INTEGER NOT NULL CHECK (seq>0),
  epoch INTEGER NOT NULL, kind TEXT NOT NULL, payload_json TEXT NOT NULL,
  created_at REAL NOT NULL, PRIMARY KEY (delegation_id,seq)
);

CREATE UNIQUE INDEX delegate_one_approved_plan ON delegate_plans(delegation_id) WHERE state='approved';
CREATE UNIQUE INDEX delegate_one_draft_plan ON delegate_plans(delegation_id) WHERE state='draft';
CREATE UNIQUE INDEX delegate_one_active_slot
  ON delegate_invocations(delegation_id,slot_id)
  WHERE role='Subagents' AND state IN ('reserved','starting','running','collecting','unknown');
CREATE UNIQUE INDEX delegate_one_active_review
  ON delegate_invocations(delegation_id,task_id,attempt)
  WHERE role='Coordinator' AND state IN ('reserved','starting','running','collecting','unknown');
CREATE UNIQUE INDEX delegate_one_active_singleton
  ON delegate_invocations(delegation_id,role)
  WHERE role IN ('Orchestrator','Synthesizer') AND state IN ('reserved','starting','running','collecting','unknown');

CREATE TABLE delegate_capabilities (
  tool TEXT NOT NULL, version TEXT NOT NULL, exe_fingerprint TEXT NOT NULL,
  flags_hash TEXT NOT NULL, config_fingerprint TEXT NOT NULL, access TEXT NOT NULL,
  model_scope_hash TEXT NOT NULL,
  method TEXT NOT NULL CHECK (method IN ('bundled','local_check','model_probe')),
  state TEXT NOT NULL CHECK (state IN ('verified','failed','stale')),
  verified_at REAL NOT NULL, evidence_ref TEXT,
  PRIMARY KEY (tool,version,exe_fingerprint,flags_hash,config_fingerprint,access,model_scope_hash)
);

CREATE TABLE delegate_probes (
  id TEXT PRIMARY KEY NOT NULL,
  actor TEXT NOT NULL, access TEXT NOT NULL, grant_json TEXT NOT NULL, model_scope_hash TEXT NOT NULL, cancel_requested_at REAL,
  tool TEXT NOT NULL, requested_model TEXT, actual_model TEXT, effort TEXT,
  state TEXT NOT NULL CHECK (state IN
    ('starting','running','collecting','succeeded','failed','canceled','interrupted','unknown')),
  launch_state TEXT NOT NULL DEFAULT 'pending' CHECK (launch_state IN
    ('pending','permitted','started','not_started','uncertain')),
  process_identity_json TEXT, clearance_json TEXT, log_path TEXT,
  started_at REAL, ended_at REAL, exit_code INTEGER, error_json TEXT,
  created_at REAL NOT NULL,
  CHECK (state <> 'unknown' OR launch_state IN ('uncertain','started')),
  CHECK (state <> 'running' OR launch_state='started'),
  CHECK (state <> 'starting' OR launch_state IN ('pending','permitted')),
  CHECK (state NOT IN ('collecting','succeeded') OR launch_state='started'),
  CHECK (state NOT IN ('failed','canceled','interrupted') OR launch_state IN ('not_started','started','uncertain'))
);
CREATE UNIQUE INDEX delegate_one_active_probe ON delegate_probes(tool,access)
  WHERE state IN ('starting','running','collecting','unknown');

CREATE TABLE delegate_quota_snapshots (
  tool TEXT NOT NULL, config_fingerprint TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('never','ok','partial','failed')),
  windows_json TEXT, observed_at REAL, attempted_at REAL, error_code TEXT,
  last_read_id TEXT,
  PRIMARY KEY (tool,config_fingerprint),
  CHECK (state NOT IN ('ok','partial') OR (windows_json IS NOT NULL AND observed_at IS NOT NULL)),
  CHECK ((windows_json IS NULL) = (observed_at IS NULL)),
  CHECK (state <> 'failed' OR error_code IS NOT NULL)
);

CREATE TABLE delegate_quota_reads (
  id TEXT PRIMARY KEY NOT NULL, tool TEXT NOT NULL, config_fingerprint TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN
    ('starting','running','succeeded','failed','interrupted','unknown')),
  launch_state TEXT NOT NULL DEFAULT 'pending' CHECK (launch_state IN
    ('pending','permitted','started','not_started','uncertain')),
  created_at REAL NOT NULL, ended_at REAL, process_identity_json TEXT, clearance_json TEXT,
  error_code TEXT,
  CHECK ((state='starting' AND launch_state IN ('pending','permitted'))
      OR (state IN ('running','succeeded') AND launch_state='started')
      OR (state='unknown' AND launch_state IN ('uncertain','started'))
      OR (state IN ('failed','interrupted') AND launch_state IN ('not_started','started','uncertain'))),
  CHECK ((state IN ('succeeded','failed','interrupted')) = (ended_at IS NOT NULL))
);
CREATE UNIQUE INDEX delegate_one_quota_read ON delegate_quota_reads(tool)
  WHERE state IN ('starting','running','unknown');

CREATE TABLE delegate_deletions (
  id TEXT PRIMARY KEY NOT NULL, delegation_id TEXT NOT NULL,
  actor TEXT NOT NULL, request_key TEXT NOT NULL,
  mode TEXT NOT NULL CHECK (mode IN ('purge_files','delete_all')),
  targets_json TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('pending_files','done')),
  error_json TEXT, created_at REAL NOT NULL, finished_at REAL,
  UNIQUE (actor,request_key),
  CHECK ((state='done') = (finished_at IS NOT NULL))
);
CREATE UNIQUE INDEX delegate_one_pending_deletion ON delegate_deletions(delegation_id)
  WHERE state='pending_files';
CREATE TRIGGER delegate_plan_delete_guard
BEFORE DELETE ON delegate_plans
WHEN NOT EXISTS (
  SELECT 1 FROM delegate_deletions x JOIN delegations d ON d.id=x.delegation_id
   WHERE d.id=OLD.delegation_id AND d.status IN ('done','failed','canceled')
     AND x.mode='delete_all' AND x.state='pending_files')
BEGIN
  SELECT RAISE(ABORT, 'plan_delete_requires_delete_all');
END;
CREATE TRIGGER delegate_delete_guard
BEFORE DELETE ON delegations
WHEN OLD.status NOT IN ('done','failed','canceled') OR NOT EXISTS (
  SELECT 1 FROM delegate_deletions x
   WHERE x.delegation_id=OLD.id AND x.mode='delete_all' AND x.state='pending_files')
BEGIN
  SELECT RAISE(ABORT, 'delegation_delete_requires_delete_all');
END;

INSERT INTO delegate_schema_versions VALUES (1,'readonly');
COMMIT;
