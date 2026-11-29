-- Orchestrator task tables. Ramya owns these definitions.
-- Yukta owns database infrastructure and migration execution.
-- Apply this DDL in the orchestrator schema.

CREATE TABLE IF NOT EXISTS task (
    task_id TEXT PRIMARY KEY,
    instruction TEXT NOT NULL,
    status TEXT NOT NULL,
    current_plan_version INTEGER NOT NULL,
    awaiting_step_id TEXT
);

CREATE TABLE IF NOT EXISTS plan_version (
    task_id TEXT NOT NULL REFERENCES task (task_id),
    version INTEGER NOT NULL,
    goal TEXT NOT NULL,
    PRIMARY KEY (task_id, version)
);

CREATE TABLE IF NOT EXISTS step (
    task_id TEXT NOT NULL,
    plan_version INTEGER NOT NULL,
    step_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    action TEXT NOT NULL,
    application TEXT NOT NULL,
    arguments JSONB NOT NULL,
    risk_tier TEXT NOT NULL,
    status TEXT NOT NULL,
    PRIMARY KEY (task_id, plan_version, step_id),
    FOREIGN KEY (task_id, plan_version) REFERENCES plan_version (task_id, version)
);

CREATE TABLE IF NOT EXISTS step_dependency (
    task_id TEXT NOT NULL,
    plan_version INTEGER NOT NULL,
    step_id TEXT NOT NULL,
    depends_on TEXT NOT NULL,
    position INTEGER NOT NULL,
    PRIMARY KEY (task_id, plan_version, step_id, depends_on),
    FOREIGN KEY (task_id, plan_version, step_id)
        REFERENCES step (task_id, plan_version, step_id)
);

CREATE TABLE IF NOT EXISTS journal (
    task_id TEXT NOT NULL REFERENCES task (task_id),
    position INTEGER NOT NULL,
    entry JSONB NOT NULL,
    PRIMARY KEY (task_id, position)
);

CREATE TABLE IF NOT EXISTS approval (
    task_id TEXT NOT NULL REFERENCES task (task_id),
    step_id TEXT NOT NULL,
    plan_version INTEGER NOT NULL,
    user_id TEXT NOT NULL,
    action TEXT NOT NULL,
    arguments TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    approved BOOLEAN NOT NULL,
    PRIMARY KEY (task_id, step_id, plan_version)
);

CREATE TABLE IF NOT EXISTS approval_request (
    task_id TEXT NOT NULL REFERENCES task (task_id),
    step_id TEXT NOT NULL,
    plan_version INTEGER NOT NULL,
    PRIMARY KEY (task_id, step_id, plan_version)
);

CREATE TABLE IF NOT EXISTS step_attempt (
    task_id TEXT NOT NULL REFERENCES task (task_id),
    step_id TEXT NOT NULL,
    plan_version INTEGER NOT NULL,
    attempts INTEGER NOT NULL,
    PRIMARY KEY (task_id, step_id, plan_version)
);
