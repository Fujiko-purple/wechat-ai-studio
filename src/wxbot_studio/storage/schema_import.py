"""Append-only copies of the original knowledge records, independent of curated objects."""

DDL = """
CREATE TABLE real_import_runs (
 id TEXT PRIMARY KEY, source_system TEXT NOT NULL, source_origin TEXT NOT NULL,
 source_digest TEXT NOT NULL, created_at TEXT NOT NULL, report_json TEXT NOT NULL
);
CREATE TABLE legacy_knowledge_snapshots (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 source_system TEXT NOT NULL, source_pk TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision>=1),
 source_hash TEXT NOT NULL, scope_id INTEGER NOT NULL REFERENCES scopes(id),
 category TEXT NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL,
 tags TEXT NOT NULL, source TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
 present INTEGER NOT NULL CHECK(present IN (0,1)), raw_json TEXT NOT NULL,
 target_object_id INTEGER REFERENCES objects(id), target_version INTEGER,
 mapping_status TEXT NOT NULL, mapping_difference TEXT NOT NULL,
 batch_id TEXT NOT NULL REFERENCES real_import_runs(id), observed_at TEXT NOT NULL,
 UNIQUE(source_system,source_pk,revision)
);
CREATE INDEX idx_legacy_knowledge_scope ON legacy_knowledge_snapshots(scope_id,category,id);
CREATE INDEX idx_legacy_knowledge_latest ON legacy_knowledge_snapshots(source_system,source_pk,revision DESC);
"""
