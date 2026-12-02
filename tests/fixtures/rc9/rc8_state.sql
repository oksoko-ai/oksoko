BEGIN TRANSACTION;
CREATE TABLE attempts (
    attempt_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    session_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    attempt_number INTEGER NOT NULL,
    pid INTEGER,
    pgid INTEGER,
    status TEXT NOT NULL,
    error_kind TEXT NOT NULL DEFAULT 'none',
    error_message TEXT,
    output_summary TEXT,
    log_path TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT
, process_start_id TEXT, completion_verified INTEGER NOT NULL DEFAULT 0, launch_authorized INTEGER NOT NULL DEFAULT 0, launch_acknowledged INTEGER NOT NULL DEFAULT 0);
INSERT INTO "attempts" VALUES('att-743026d1fa95','tsk-73849aa6ee2a','ses-7877059eeda5','fixture',1,5,5,'succeeded','none',NULL,NULL,'__LAB_ROOT__/state/state/logs/tsk-73849aa6ee2a-dir-att1-fixture.log','2026-11-28T16:35:00Z','2026-11-28T16:35:00Z','e3b03d22-d9b6-4918-860c-a438e0527bd1:26182237',1,1,1);
CREATE TABLE checkpoints (
    checkpoint_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    session_id TEXT NOT NULL,
    task_id TEXT,
    director_provider TEXT NOT NULL,
    workers_json TEXT NOT NULL,
    summary TEXT NOT NULL,
    completed_json TEXT NOT NULL,
    pending_json TEXT NOT NULL,
    decisions_json TEXT NOT NULL,
    test_evidence_json TEXT NOT NULL,
    failed_attempts_json TEXT NOT NULL,
    open_issues_json TEXT NOT NULL,
    next_step TEXT NOT NULL,
    git_snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL
, pending_publication INTEGER NOT NULL DEFAULT 0, publication_issue TEXT);
INSERT INTO "checkpoints" VALUES('cp-a4b3a6f2aec5','project-fa9fdce5cbd0','ses-7877059eeda5','tsk-73849aa6ee2a','fixture','[]','[fixture] completed: Oksoko Role: DIRECTOR (workspace=project, type=development, path=__PROJECT_DIR__)

User Goal:
Offline fixture','["Offline fixture"]','[]','["Completed in SOLO mode with director=fixture"]','[]','[]','[]','Ready for next task.','{"branch": null, "dirty_files": [], "head_sha": null, "is_dirty": false, "is_git_repo": false, "repo_root": null}','2026-11-28T16:35:00Z',0,NULL);
INSERT INTO "checkpoints" VALUES('cp-424c69a2901b','project-fa9fdce5cbd0','ses-04df068a20dd','tsk-90d5f9b6d507','fixture','[]','Task queued (paused_quota): No eligible agent available (all providers exhausted, reserved, disabled, incapable, unauthenticated, or disallowed).','[]','["Fixture DB_PASSWORD=[REDACTED]"]','["No eligible agent available (all providers exhausted, reserved, disabled, incapable, unauthenticated, or disallowed)."]','[]','[]','["No eligible agent available (all providers exhausted, reserved, disabled, incapable, unauthenticated, or disallowed)."]','Wait for quota reset or resolve agent eligibility, then run `oksoko resume`.','{"branch": null, "dirty_files": [], "head_sha": null, "is_dirty": false, "is_git_repo": false, "repo_root": null}','2026-11-28T16:35:00Z',0,NULL);
CREATE TABLE events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT,
    session_id TEXT,
    task_id TEXT,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
INSERT INTO "events" VALUES(1,'project-fa9fdce5cbd0',NULL,NULL,'project.registered','oksoko.core','{"allowed_providers": ["fixture"], "canonical_path": "__PROJECT_DIR__", "workspace_type": "development"}','2026-11-28T16:35:00Z');
INSERT INTO "events" VALUES(2,'project-fa9fdce5cbd0','ses-7877059eeda5',NULL,'session.director_started','fixture','{"fencing_token": 1, "mode": "solo", "owner_pid": 2}','2026-11-28T16:35:00Z');
INSERT INTO "events" VALUES(3,'project-fa9fdce5cbd0','ses-7877059eeda5','tsk-73849aa6ee2a','task.created','fixture','{"assigned_provider": "fixture", "idempotency_key": "complete", "mandatory": true, "mode": "solo", "permission_scope": "read_only", "priority": "normal", "role": "director"}','2026-11-28T16:35:00Z');
INSERT INTO "events" VALUES(4,'project-fa9fdce5cbd0','ses-7877059eeda5','tsk-73849aa6ee2a','task.transitioned','fixture','{"error_kind": "none", "from": "pending", "retry_count": 0, "to": "running"}','2026-11-28T16:35:00Z');
INSERT INTO "events" VALUES(5,'project-fa9fdce5cbd0','ses-7877059eeda5','tsk-73849aa6ee2a','task.transitioned','fixture','{"error_kind": "none", "from": "running", "retry_count": 0, "to": "running"}','2026-11-28T16:35:00Z');
INSERT INTO "events" VALUES(6,'project-fa9fdce5cbd0','ses-7877059eeda5','tsk-73849aa6ee2a','task.transitioned','fixture','{"error_kind": "none", "from": "running", "retry_count": 0, "to": "succeeded"}','2026-11-28T16:35:00Z');
INSERT INTO "events" VALUES(7,'project-fa9fdce5cbd0','ses-7877059eeda5','tsk-73849aa6ee2a','checkpoint.saved','fixture','{"checkpoint_id": "cp-a4b3a6f2aec5"}','2026-11-28T16:35:00Z');
INSERT INTO "events" VALUES(8,'project-fa9fdce5cbd0','ses-7877059eeda5',NULL,'session.closed','oksoko.core','{"status": "completed"}','2026-11-28T16:35:00Z');
INSERT INTO "events" VALUES(9,'project-fa9fdce5cbd0','ses-04df068a20dd',NULL,'session.director_started','fixture','{"fencing_token": 2, "mode": "solo", "owner_pid": 2}','2026-11-28T16:35:00Z');
INSERT INTO "events" VALUES(10,'project-fa9fdce5cbd0','ses-04df068a20dd','tsk-90d5f9b6d507','task.created','fixture','{"assigned_provider": "fixture", "idempotency_key": "masked", "mandatory": true, "mode": "solo", "permission_scope": "read_only", "priority": "normal", "role": "director"}','2026-11-28T16:35:00Z');
INSERT INTO "events" VALUES(11,'project-fa9fdce5cbd0','ses-04df068a20dd','tsk-90d5f9b6d507','task.transitioned','fixture','{"error_kind": "quota_exhausted", "from": "pending", "retry_count": 0, "to": "paused_quota"}','2026-11-28T16:35:00Z');
INSERT INTO "events" VALUES(12,'project-fa9fdce5cbd0','ses-04df068a20dd','tsk-90d5f9b6d507','checkpoint.saved','fixture','{"checkpoint_id": "cp-424c69a2901b", "next_step": "Wait for quota reset or resolve agent eligibility, then run `oksoko resume`."}','2026-11-28T16:35:00Z');
INSERT INTO "events" VALUES(13,'project-fa9fdce5cbd0','ses-04df068a20dd',NULL,'session.closed','oksoko.core','{"status": "paused_quota"}','2026-11-28T16:35:00Z');
CREATE TABLE leases (
    project_id TEXT PRIMARY KEY REFERENCES projects(project_id),
    session_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    fencing_token INTEGER NOT NULL,
    pid INTEGER,
    owner_pid INTEGER,
    owner_start_id TEXT,
    child_pid INTEGER,
    heartbeat_at TEXT,
    acquired_at TEXT NOT NULL,
    expires_at TEXT,
    active INTEGER NOT NULL DEFAULT 1
);
INSERT INTO "leases" VALUES('project-fa9fdce5cbd0','ses-04df068a20dd','fixture',2,2,2,'e3b03d22-d9b6-4918-860c-a438e0527bd1:26182206',NULL,'2026-11-28T16:35:00Z','2026-11-28T16:35:00Z','2026-11-28T17:35:00Z',0);
CREATE TABLE projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    canonical_path TEXT NOT NULL UNIQUE,
    workspace_type TEXT NOT NULL DEFAULT 'development',
    allowed_providers_json TEXT NOT NULL,
    auto_failover INTEGER NOT NULL DEFAULT 1,
    auto_resume INTEGER NOT NULL DEFAULT 0,
    routing_policy TEXT NOT NULL DEFAULT 'MAX_QUOTA',
    quota_reserves_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
, directory_identity TEXT);
INSERT INTO "projects" VALUES('project-fa9fdce5cbd0','project','__PROJECT_DIR__','development','["fixture"]',1,0,'MAX_QUOTA','{}','2026-11-28T16:35:00Z','2026-11-28T16:35:00Z','__DIRECTORY_IDENTITY__');
CREATE TABLE quota_snapshots (
    provider TEXT PRIMARY KEY,
    snapshot_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
INSERT INTO "quota_snapshots" VALUES('fixture','{"account_scope": "default", "auth_profile": null, "availability": "exhausted", "confidence": "high", "error_message": null, "model_scope": "default", "observed_at": "2026-11-28T16:35:00.767981+00:00", "ordinary_usage_allowed": null, "provider": "fixture", "provider_denied": null, "quota_model": "unknown", "quota_pool": "fixture:default", "retry_after_seconds": null, "source": "runtime_error_signal", "subscription_plan": null, "ttl_seconds": 300, "windows": []}','2026-11-28T16:35:00.769048+00:00');
CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    provider TEXT NOT NULL,
    role TEXT NOT NULL,
    mode TEXT NOT NULL,
    parent_session_id TEXT,
    delegation_depth INTEGER NOT NULL DEFAULT 0,
    fencing_token INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    pid INTEGER,
    owner_pid INTEGER,
    owner_start_id TEXT,
    child_pid INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
, permission_scope TEXT NOT NULL DEFAULT 'read_only');
INSERT INTO "sessions" VALUES('ses-7877059eeda5','project-fa9fdce5cbd0','fixture','director','solo',NULL,0,1,'completed',2,2,'e3b03d22-d9b6-4918-860c-a438e0527bd1:26182206',NULL,'2026-11-28T16:35:00Z','2026-11-28T16:35:00Z','read_only');
INSERT INTO "sessions" VALUES('ses-04df068a20dd','project-fa9fdce5cbd0','fixture','director','solo',NULL,0,2,'paused_quota',2,2,'e3b03d22-d9b6-4918-860c-a438e0527bd1:26182206',NULL,'2026-11-28T16:35:00Z','2026-11-28T16:35:00Z','read_only');
CREATE TABLE tasks (
    task_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    parent_task_id TEXT,
    director_provider TEXT NOT NULL,
    assigned_provider TEXT NOT NULL,
    role TEXT NOT NULL,
    mode TEXT NOT NULL,
    priority TEXT NOT NULL,
    permission_scope TEXT NOT NULL,
    description TEXT NOT NULL,
    acceptance_criteria TEXT NOT NULL DEFAULT '',
    working_dir TEXT NOT NULL,
    status TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    timeout_seconds INTEGER NOT NULL,
    retry_budget INTEGER NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    has_external_side_effects INTEGER NOT NULL DEFAULT 0,
    idempotent INTEGER NOT NULL DEFAULT 0,
    mandatory INTEGER NOT NULL DEFAULT 1,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    execution_spec_json TEXT,
    deliverable_path TEXT,
    next_retry_at TEXT,
    result_summary TEXT,
    error_kind TEXT NOT NULL DEFAULT 'none',
    error_message TEXT,
    worktree_path TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, idempotency_key)
);
INSERT INTO "tasks" VALUES('tsk-73849aa6ee2a','project-fa9fdce5cbd0','ses-7877059eeda5',NULL,'fixture','fixture','director','solo','normal','read_only','Offline fixture','','__PROJECT_DIR__','succeeded','complete',600,2,0,0,0,1,0,'{"allow_paid_api_fallback": false, "has_external_side_effects": false, "idempotent": false, "model": null, "subtasks": [], "version": 1, "working_dir": "__PROJECT_DIR__", "working_subdir": null}',NULL,NULL,'[fixture] completed: Oksoko Role: DIRECTOR (workspace=project, type=development, path=__PROJECT_DIR__)

User Goal:
Offline fixture','none',NULL,NULL,'2026-11-28T16:35:00Z','2026-11-28T16:35:00Z');
INSERT INTO "tasks" VALUES('tsk-90d5f9b6d507','project-fa9fdce5cbd0','ses-04df068a20dd',NULL,'fixture','fixture','director','solo','normal','read_only','Fixture DB_PASSWORD=[REDACTED]','','__PROJECT_DIR__','paused_quota','masked',600,2,0,0,0,1,0,'{"allow_paid_api_fallback": false, "has_external_side_effects": false, "idempotent": false, "model": null, "subtasks": [], "version": 1, "working_dir": "__PROJECT_DIR__", "working_subdir": null}',NULL,'2026-11-28T16:40:00Z',NULL,'quota_exhausted','No eligible agent available (all providers exhausted, reserved, disabled, incapable, unauthenticated, or disallowed).',NULL,'2026-11-28T16:35:00Z','2026-11-28T16:35:00Z');
CREATE TABLE team_key_claims (
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    idempotency_key TEXT NOT NULL,
    parent_task_id TEXT NOT NULL REFERENCES tasks(task_id),
    PRIMARY KEY (project_id, idempotency_key)
);
CREATE INDEX idx_tasks_project_status ON tasks(project_id, status);
CREATE INDEX idx_tasks_parent ON tasks(parent_task_id);
CREATE INDEX idx_events_project_id ON events(project_id, event_id DESC);
CREATE INDEX idx_checkpoints_project ON checkpoints(project_id, created_at DESC);
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('events',13);
COMMIT;
