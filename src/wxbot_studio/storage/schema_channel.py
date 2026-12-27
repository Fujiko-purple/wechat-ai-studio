"""Independent, explicitly enabled rehearsal controls and durable simulated receipts."""

DDL = """
CREATE TABLE channel_sessions (
 group_scope_id INTEGER PRIMARY KEY REFERENCES groups(scope_id),
 account_scope_id INTEGER NOT NULL REFERENCES accounts(scope_id), binding TEXT NOT NULL,
 revision INTEGER NOT NULL, mode TEXT NOT NULL CHECK(mode IN ('stopped','receive','rehearse')),
 state TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', fault TEXT NOT NULL DEFAULT 'normal',
 model_limit INTEGER NOT NULL DEFAULT 0, calls INTEGER NOT NULL DEFAULT 0,
 expires_ms INTEGER NOT NULL DEFAULT 0, started_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL,
 owner TEXT NOT NULL DEFAULT '', lease_until_ms INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE runtime_payloads (
 turn_id INTEGER PRIMARY KEY REFERENCES runtime_turns(id), trace_id TEXT NOT NULL,
 parts_json TEXT NOT NULL, created_ms INTEGER NOT NULL, binding TEXT NOT NULL, policy_basis TEXT NOT NULL
);
CREATE TABLE simulated_peer_receipts (
 delivery_key TEXT PRIMARY KEY, content_digest TEXT NOT NULL,
 outcome TEXT NOT NULL CHECK(outcome IN ('simulated','declined')),
 accepted_ms INTEGER NOT NULL
);
"""
