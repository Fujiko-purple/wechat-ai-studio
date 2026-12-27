"""Media tables included by the world schema migration."""

DDL = """
CREATE TABLE media_assets(
 id TEXT PRIMARY KEY, account_scope_id INTEGER NOT NULL REFERENCES accounts(scope_id),
 digest TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('image','sticker')),
 block TEXT NOT NULL CHECK(block IN ('self','group')), name TEXT NOT NULL,
 tags_json TEXT NOT NULL, description TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
 version INTEGER NOT NULL DEFAULT 1, mime TEXT NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL,
 frames INTEGER NOT NULL, data BLOB NOT NULL, origin TEXT NOT NULL, legacy_count INTEGER NOT NULL DEFAULT 0,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 UNIQUE(account_scope_id,digest,kind,block)
);
CREATE TABLE media_preferences(
 account_scope_id INTEGER PRIMARY KEY REFERENCES accounts(scope_id), version INTEGER NOT NULL,
 settings_json TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE media_message_refs(
 account_scope_id INTEGER NOT NULL REFERENCES accounts(scope_id),
 group_scope_id INTEGER NOT NULL REFERENCES groups(scope_id), msg_uid TEXT NOT NULL REFERENCES messages(msg_uid),
 asset_id TEXT NOT NULL REFERENCES media_assets(id), created_at TEXT NOT NULL,
 PRIMARY KEY(account_scope_id,group_scope_id,msg_uid,asset_id)
) WITHOUT ROWID;
CREATE TABLE media_simulations(
 account_scope_id INTEGER NOT NULL REFERENCES accounts(scope_id), operation_id TEXT NOT NULL,
 asset_id TEXT NOT NULL REFERENCES media_assets(id), created_at TEXT NOT NULL,
 PRIMARY KEY(account_scope_id,operation_id)
) WITHOUT ROWID;
"""
