REVOKE ALL ON SCHEMA public FROM PUBLIC;

-- Row-level security is used below wherever a table holds people's data. Postgres itself
-- hides other people's rows: the service names the user at the start of each transaction
-- with set_config('app.user_id', ...). If a developer forgets a WHERE clause, or a model
-- talks a tool into asking for someone else's order, the query finds nothing.

-- ---------------------------------------------------------------- auth service
CREATE SCHEMA auth;

CREATE TABLE auth.users (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email         text NOT NULL UNIQUE CHECK (email = lower(email)),
    password_hash text NOT NULL,
    tier          text NOT NULL DEFAULT 'free' CHECK (tier IN ('free', 'pro')),
    disabled      boolean NOT NULL DEFAULT false,
    created_at    timestamptz NOT NULL DEFAULT now()
);

-- Only a hash of each refresh token is stored: a stolen backup logs nobody in.
CREATE TABLE auth.refresh_tokens (
    token_hash bytea PRIMARY KEY,
    family_id  uuid NOT NULL,          -- all tokens descended from one login
    user_id    uuid NOT NULL REFERENCES auth.users ON DELETE CASCADE,
    expires_at timestamptz NOT NULL,
    used_at    timestamptz,
    revoked_at timestamptz
);
CREATE INDEX ON auth.refresh_tokens (family_id);
CREATE INDEX ON auth.refresh_tokens (user_id);

GRANT USAGE ON SCHEMA auth TO auth_svc;
GRANT SELECT, INSERT, UPDATE ON auth.users, auth.refresh_tokens TO auth_svc;

-- ------------------------------------------------- orchestrator (the lead agent)
CREATE SCHEMA agents;

CREATE TABLE agents.conversations (
    id         uuid PRIMARY KEY,
    user_id    uuid NOT NULL,
    title      text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (id, user_id)
);
CREATE INDEX ON agents.conversations (user_id, updated_at DESC);

-- One row per question the person asks. The agents' working notes (tool calls and
-- tool results) live in the checkpoint tables below and are pruned; this is the record.
CREATE TABLE agents.tasks (
    id              uuid PRIMARY KEY,
    conversation_id uuid NOT NULL,
    user_id         uuid NOT NULL,
    status          text NOT NULL CHECK (status IN (
                        'queued', 'running', 'waiting_approval', 'done',
                        'failed', 'blocked', 'cancelled', 'expired')),
    question        text NOT NULL,      -- after the input guardrail
    answer          text,               -- after the output guardrail
    pending         jsonb,              -- the proposal the person is asked to approve
    cost_usd        numeric(12, 6) NOT NULL DEFAULT 0,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (conversation_id, user_id)
        REFERENCES agents.conversations (id, user_id) ON DELETE CASCADE
);
CREATE INDEX ON agents.tasks (conversation_id, created_at);
-- At most one unfinished task per conversation: two runs on one memory would tangle it.
CREATE UNIQUE INDEX one_open_task ON agents.tasks (conversation_id)
    WHERE status IN ('queued', 'running', 'waiting_approval');

GRANT USAGE ON SCHEMA agents TO orchestrator_svc;
GRANT SELECT, INSERT, UPDATE, DELETE ON agents.conversations TO orchestrator_svc;
GRANT SELECT, INSERT, UPDATE ON agents.tasks TO orchestrator_svc;

ALTER TABLE agents.conversations ENABLE ROW LEVEL SECURITY;
ALTER TABLE agents.tasks         ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_rows ON agents.conversations TO orchestrator_svc
    USING (user_id = NULLIF(current_setting('app.user_id', true), '')::uuid);
CREATE POLICY own_rows ON agents.tasks TO orchestrator_svc
    USING (user_id = NULLIF(current_setting('app.user_id', true), '')::uuid);

-- Agent memory: LangGraph's checkpoint tables. Each agent that keeps memory gets a schema
-- of its own, where it may create its tables and touch nothing else. The contents are
-- encrypted by the agent before they get here (see agents/memory.py).
CREATE SCHEMA lead_memory AUTHORIZATION orchestrator_svc;
CREATE SCHEMA orders_memory AUTHORIZATION orders_agent_svc;

-- ------------------------------------------------- orders-tools (the MCP server)
CREATE SCHEMA orders;

CREATE TABLE orders.orders (
    id            integer PRIMARY KEY,
    user_id       uuid NOT NULL,
    item          text NOT NULL,
    total_cents   integer NOT NULL CHECK (total_cents >= 0),
    currency      text NOT NULL DEFAULT 'USD',
    status        text NOT NULL CHECK (status IN ('processing', 'shipped', 'delivered', 'refunded')),
    card_last4    text NOT NULL CHECK (card_last4 ~ '^[0-9]{4}$'),
    ordered_at    timestamptz NOT NULL,
    delivered_at  timestamptz
);
CREATE INDEX ON orders.orders (user_id, ordered_at DESC);
CREATE SEQUENCE orders.order_numbers START 1000;
-- Only the sequence is used by the demo seeding; a real shop would fill these from elsewhere.

-- The proposal ID is unique, so one approval can pay out at most once, however often
-- the call is repeated, retried, or replayed.
CREATE TABLE orders.refunds (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    proposal_id  text NOT NULL UNIQUE,
    order_id     integer NOT NULL REFERENCES orders.orders,
    user_id      uuid NOT NULL,
    amount_cents integer NOT NULL CHECK (amount_cents > 0),
    reason       text NOT NULL,
    task_id      uuid NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON orders.refunds (user_id, created_at DESC);

GRANT USAGE ON SCHEMA orders TO orders_tools_svc;
GRANT SELECT, INSERT, UPDATE ON orders.orders TO orders_tools_svc;
GRANT SELECT, INSERT ON orders.refunds TO orders_tools_svc;
GRANT USAGE ON SEQUENCE orders.order_numbers TO orders_tools_svc;

ALTER TABLE orders.orders  ENABLE ROW LEVEL SECURITY;
ALTER TABLE orders.refunds ENABLE ROW LEVEL SECURITY;
CREATE POLICY own_rows ON orders.orders TO orders_tools_svc
    USING (user_id = NULLIF(current_setting('app.user_id', true), '')::uuid);
CREATE POLICY own_rows ON orders.refunds TO orders_tools_svc
    USING (user_id = NULLIF(current_setting('app.user_id', true), '')::uuid);

-- --------------------------------------------------------------- audit service
CREATE SCHEMA audit;

-- Who did what, for whom, and how it went; never the words themselves.
CREATE TABLE audit.events (
    event_id   uuid PRIMARY KEY,
    at         timestamptz NOT NULL,
    request_id text NOT NULL,
    actor      text NOT NULL,        -- the service or agent that acted
    action     text NOT NULL,        -- task.created, tool.called, refund.executed...
    user_id    uuid,
    task_id    uuid,
    target     text,                 -- the tool, agent or model it acted on
    outcome    text NOT NULL,        -- ok, denied, withheld, failed...
    detail     jsonb NOT NULL DEFAULT '{}',
    cost_usd   numeric(12, 6),
    latency_ms integer
);
CREATE INDEX ON audit.events (task_id, at);
CREATE INDEX ON audit.events (user_id, at DESC);
CREATE INDEX ON audit.events (at);

-- Insert only. Even a hijacked audit service cannot rewrite or erase history.
GRANT USAGE ON SCHEMA audit TO audit_svc;
GRANT INSERT ON audit.events TO audit_svc;
