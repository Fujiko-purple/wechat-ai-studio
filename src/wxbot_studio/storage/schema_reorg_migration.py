"""world v9：把重组变更集纳入正式迁移，并扩展 proposals 的固定动作白名单。"""
from __future__ import annotations

from .schema_reorg import REORG_DDL

PROPOSALS_V9 = r"""
CREATE TABLE proposals_v9 (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id            TEXT REFERENCES curator_runs(run_id) ON DELETE RESTRICT,
    action_type       TEXT NOT NULL CHECK (
        action_type IN (
            'create_object', 'update_object', 'archive_object',
            'add_alias', 'remove_alias', 'add_link', 'remove_link',
            'add_source', 'merge_chapters', 'reorder_chapters',
            'publish_classification', 'retire_classification',
            'merge_classification', 'split_classification',
            'publish_field_template', 'retire_field_template',
            'apply_reorganization', 'revert_reorganization'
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
INSERT INTO proposals_v9(id, run_id, action_type, target_object_id, base_version,
    idempotency_key, payload_json, diff_json, rationale, review_status,
    reviewed_by, review_note, created_at, reviewed_at)
SELECT id, run_id, action_type, target_object_id, base_version,
    idempotency_key, payload_json, diff_json, rationale, review_status,
    reviewed_by, review_note, created_at, reviewed_at FROM proposals;
DROP TABLE proposals;
ALTER TABLE proposals_v9 RENAME TO proposals;
CREATE INDEX idx_proposals_status_time
ON proposals(review_status, created_at);
"""
DDL = PROPOSALS_V9 + "\n" + REORG_DDL
TABLES = ("reorg_schema_meta", "reorg_changesets", "reorg_created_objects", "reorg_redirects",
          "reorg_changeset_objects", "reorg_changeset_relations", "reorg_source_ranges")
