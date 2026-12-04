-- Private paper integration journal. Account scope is supplied by trusted service code.
CREATE TABLE IF NOT EXISTS integration_orders (
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    client_id TEXT NOT NULL,
    intent TEXT NOT NULL,
    digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('not_sent','submitting','unknown','accepted','partial','filled','cancelled','rejected')),
    snapshot TEXT,
    sequence BIGINT NOT NULL DEFAULT -1,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (provider, account, client_id)
);
CREATE INDEX IF NOT EXISTS integration_orders_pending
ON integration_orders (provider, account, state);
CREATE TABLE IF NOT EXISTS integration_cursors (
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    sequence BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (provider, account)
);
