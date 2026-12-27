"""分类发布正式表的 v7 迁移；不复制知识正文，也不以工作区草案为权威。"""
from __future__ import annotations

DDL = r"""
CREATE TABLE semantic_classes (
    class_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_scope_id  INTEGER NOT NULL REFERENCES accounts(scope_id) ON DELETE RESTRICT,
    group_scope_id    INTEGER NOT NULL REFERENCES groups(scope_id) ON DELETE RESTRICT,
    head_version      INTEGER NOT NULL DEFAULT 0 CHECK (head_version >= 0),
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    UNIQUE (class_id, account_scope_id, group_scope_id)
);
CREATE INDEX idx_semantic_classes_scope
ON semantic_classes(account_scope_id, group_scope_id, class_id);

CREATE TABLE semantic_class_versions (
    class_id             INTEGER NOT NULL REFERENCES semantic_classes(class_id) ON DELETE RESTRICT,
    version              INTEGER NOT NULL CHECK (version >= 1),
    definition_json      TEXT NOT NULL,
    status               TEXT NOT NULL CHECK (status IN ('active', 'retired')),
    action               TEXT NOT NULL CHECK (action IN ('publish', 'retire', 'restore', 'merge', 'split')),
    previous_version     INTEGER,
    actor                TEXT NOT NULL DEFAULT '',
    created_at           TEXT NOT NULL,
    reason               TEXT NOT NULL DEFAULT '',
    proposal_id          INTEGER REFERENCES proposals(id) ON DELETE RESTRICT,
    restore_from_version INTEGER,
    PRIMARY KEY (class_id, version),
    CHECK (previous_version IS NULL OR previous_version < version)
);
CREATE INDEX idx_semantic_class_versions_proposal
ON semantic_class_versions(proposal_id);

CREATE TABLE classification_settings (
    account_scope_id  INTEGER NOT NULL REFERENCES accounts(scope_id) ON DELETE RESTRICT,
    group_scope_id    INTEGER NOT NULL REFERENCES groups(scope_id) ON DELETE RESTRICT,
    epoch             INTEGER NOT NULL CHECK (epoch >= 1),
    enabled           INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    actor             TEXT NOT NULL DEFAULT '',
    reason            TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    class_id          INTEGER,
    class_version     INTEGER,
    proposal_id       INTEGER REFERENCES proposals(id) ON DELETE RESTRICT,
    PRIMARY KEY (account_scope_id, group_scope_id, epoch)
);

CREATE TABLE proposals_v7 (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id            TEXT REFERENCES curator_runs(run_id) ON DELETE RESTRICT,
    action_type       TEXT NOT NULL CHECK (
        action_type IN (
            'create_object', 'update_object', 'archive_object',
            'add_alias', 'remove_alias', 'add_link', 'remove_link',
            'add_source', 'merge_chapters', 'reorder_chapters',
            'publish_classification', 'retire_classification'
        )
    ),
    target_object_id  INTEGER REFERENCES objects(id) ON DELETE RESTRICT,
    base_version      INTEGER,
    idempotency_key   TEXT NOT NULL UNIQUE,
    payload_json      TEXT NOT NULL,
    diff_json         TEXT NOT NULL DEFAULT '{}',
    rationale         TEXT NOT NULL DEFAULT '',
    review_status     TEXT NOT NULL DEFAULT 'pending'
        CHECK (review_status IN ('pending', 'approved', 'rejected', 'conflict', 'reverted')),
    reviewed_by       TEXT NOT NULL DEFAULT '',
    review_note       TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    reviewed_at       TEXT
);
INSERT INTO proposals_v7(id, run_id, action_type, target_object_id, base_version,
    idempotency_key, payload_json, diff_json, rationale, review_status,
    reviewed_by, review_note, created_at, reviewed_at)
SELECT id, run_id, action_type, target_object_id, base_version,
    idempotency_key, payload_json, diff_json, rationale, review_status,
    reviewed_by, review_note, created_at, reviewed_at FROM proposals;
DROP TABLE proposals;
ALTER TABLE proposals_v7 RENAME TO proposals;
CREATE INDEX idx_proposals_status_time
ON proposals(review_status, created_at);
"""
