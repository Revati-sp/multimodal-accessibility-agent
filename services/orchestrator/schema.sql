-- Orchestrator task tables. Ramya owns these definitions.
-- Yukta owns database infrastructure and migration execution.
-- Apply this DDL in the orchestrator schema.

CREATE TABLE IF NOT EXISTS task (
    task_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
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

-- Write-intent rows. One idempotency key is one logical write.
-- The first INTENDED to DISPATCHED claim is compare-and-set.

CREATE TABLE IF NOT EXISTS write_intent (
    idempotency_key TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    plan_version INTEGER NOT NULL,
    action TEXT NOT NULL,
    application TEXT NOT NULL,
    arguments JSONB NOT NULL,
    arguments_digest TEXT NOT NULL,
    status TEXT NOT NULL,
    external_id TEXT,
    created_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS write_intent_history (
    idempotency_key TEXT NOT NULL REFERENCES write_intent (idempotency_key),
    position INTEGER NOT NULL,
    status TEXT NOT NULL,
    route TEXT,
    at TIMESTAMPTZ NOT NULL,
    evidence JSONB NOT NULL,
    PRIMARY KEY (idempotency_key, position)
);

-- Approval grants for ApprovalChecker. used_by_key is the one logical write
-- allowed to consume the grant. A different key cannot claim it.

CREATE TABLE IF NOT EXISTS approval_grant (
    approval_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    plan_version INTEGER NOT NULL,
    action TEXT NOT NULL,
    arguments_digest TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    used_by_key TEXT
);

CREATE INDEX IF NOT EXISTS approval_grant_step
    ON approval_grant (task_id, step_id, plan_version);
