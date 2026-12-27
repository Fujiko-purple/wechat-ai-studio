"""字段模板、通用记录与分类合并/拆分的 world v8 迁移。

只在既有本地合成/审核过的库上由 schema_world.init 升级执行；全部 DDL 在
一个事务内应用，迁移结束时做 foreign_key_check。objects/proposals 采用
SQLite 官方推荐的新建-复制-删除-改名方式重建，保留原 id、版本与引用。
"""
from __future__ import annotations

DDL = r"""
-- v8.1 objects：加入固定通用记录类型 record，保留所有旧对象与版本。
CREATE TABLE objects_v8 (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    object_type  TEXT NOT NULL CHECK (
        object_type IN ('member', 'work', 'chapter', 'entity', 'meme', 'episode', 'record')
    ),
    scope_id     INTEGER NOT NULL REFERENCES scopes(id) ON DELETE RESTRICT,
    status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    version      INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    UNIQUE (id, object_type),
    UNIQUE (id, object_type, scope_id)
);
INSERT INTO objects_v8(id, object_type, scope_id, status, version, created_at, updated_at)
SELECT id, object_type, scope_id, status, version, created_at, updated_at FROM objects;
DROP TABLE objects;
ALTER TABLE objects_v8 RENAME TO objects;
CREATE INDEX idx_objects_scope_status
ON objects(scope_id, status, object_type);

-- v8.2 proposals：加入模板发布/停用、类合并/拆分动作；类型化 record 复用
-- create_object/update_object/archive_object，不增重复动作。
CREATE TABLE proposals_v8 (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id            TEXT REFERENCES curator_runs(run_id) ON DELETE RESTRICT,
    action_type       TEXT NOT NULL CHECK (
        action_type IN (
            'create_object', 'update_object', 'archive_object',
            'add_alias', 'remove_alias', 'add_link', 'remove_link',
            'add_source', 'merge_chapters', 'reorder_chapters',
            'publish_classification', 'retire_classification',
            'merge_classification', 'split_classification',
            'publish_field_template', 'retire_field_template'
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
INSERT INTO proposals_v8(id, run_id, action_type, target_object_id, base_version,
    idempotency_key, payload_json, diff_json, rationale, review_status,
    reviewed_by, review_note, created_at, reviewed_at)
SELECT id, run_id, action_type, target_object_id, base_version,
    idempotency_key, payload_json, diff_json, rationale, review_status,
    reviewed_by, review_note, created_at, reviewed_at FROM proposals;
DROP TABLE proposals;
ALTER TABLE proposals_v8 RENAME TO proposals;
CREATE INDEX idx_proposals_status_time
ON proposals(review_status, created_at);

-- v8.3 受审字段模板：稳定 template_id + 不可变版本。只属一个账号/群。
CREATE TABLE field_templates (
    template_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    account_scope_id  INTEGER NOT NULL REFERENCES accounts(scope_id) ON DELETE RESTRICT,
    group_scope_id    INTEGER NOT NULL REFERENCES groups(scope_id) ON DELETE RESTRICT,
    head_version      INTEGER NOT NULL DEFAULT 0 CHECK (head_version >= 0),
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    UNIQUE (template_id, account_scope_id, group_scope_id)
);
CREATE INDEX idx_field_templates_scope
ON field_templates(account_scope_id, group_scope_id, template_id);

CREATE TABLE field_template_versions (
    template_id           INTEGER NOT NULL REFERENCES field_templates(template_id) ON DELETE RESTRICT,
    version               INTEGER NOT NULL CHECK (version >= 1),
    definition_json       TEXT NOT NULL,
    status                TEXT NOT NULL CHECK (status IN ('active', 'retired')),
    action                TEXT NOT NULL CHECK (action IN ('publish', 'retire', 'restore')),
    previous_version      INTEGER,
    actor                 TEXT NOT NULL DEFAULT '',
    created_at            TEXT NOT NULL,
    reason                TEXT NOT NULL DEFAULT '',
    proposal_id           INTEGER REFERENCES proposals(id) ON DELETE RESTRICT,
    restore_from_version  INTEGER,
    PRIMARY KEY (template_id, version),
    CHECK (previous_version IS NULL OR previous_version < version)
);
CREATE INDEX idx_field_template_versions_proposal
ON field_template_versions(proposal_id);

-- v8.4 通用记录子表：对象身份/scope/版本仍在 objects，只绑定不可变模板版本。
CREATE TABLE records (
    object_id        INTEGER PRIMARY KEY,
    object_type      TEXT NOT NULL DEFAULT 'record' CHECK (object_type = 'record'),
    scope_id         INTEGER NOT NULL,
    template_id      INTEGER NOT NULL,
    template_version INTEGER NOT NULL,
    title            TEXT NOT NULL,
    summary          TEXT NOT NULL DEFAULT '',
    values_json      TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (object_id, object_type, scope_id)
        REFERENCES objects(id, object_type, scope_id) ON DELETE CASCADE,
    FOREIGN KEY (template_id, template_version)
        REFERENCES field_template_versions(template_id, version) ON DELETE RESTRICT
);
CREATE INDEX idx_records_scope
ON records(scope_id, object_id);
CREATE INDEX idx_records_template
ON records(template_id, template_version, object_id);

-- v8.5 分类结构调整血缘：合并/拆分保留来源与目标版本，不删除旧类或旧定义。
CREATE TABLE classification_lineage (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id      INTEGER NOT NULL REFERENCES proposals(id) ON DELETE RESTRICT,
    operation        TEXT NOT NULL CHECK (operation IN ('merge', 'split')),
    source_class_id  INTEGER NOT NULL REFERENCES semantic_classes(class_id) ON DELETE RESTRICT,
    source_version   INTEGER NOT NULL,
    role             TEXT NOT NULL CHECK (role IN ('merged_into', 'split_into')),
    target_class_id  INTEGER NOT NULL REFERENCES semantic_classes(class_id) ON DELETE RESTRICT,
    target_version   INTEGER NOT NULL,
    created_at       TEXT NOT NULL,
    UNIQUE (proposal_id, source_class_id, source_version, role, target_class_id, target_version)
);
CREATE INDEX idx_classification_lineage_source
ON classification_lineage(source_class_id, source_version);
CREATE INDEX idx_classification_lineage_target
ON classification_lineage(target_class_id, target_version);
"""
