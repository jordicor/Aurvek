"""Operator HTTP registrations and durable mutation receipts."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS APPLICATION_HTTP_TOOLS (
 app_id TEXT NOT NULL REFERENCES EMBED_APPS(app_id), name TEXT NOT NULL,
 config_json TEXT NOT NULL, PRIMARY KEY(app_id,name)
);
CREATE TABLE IF NOT EXISTS APPLICATION_HTTP_OPERATIONS (
 app_id TEXT NOT NULL, subject TEXT NOT NULL, operation_id TEXT NOT NULL,
 request_hash TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('pending','succeeded','ambiguous')),
 result_json TEXT, created_at INTEGER NOT NULL,
 PRIMARY KEY(app_id,subject,operation_id),
 FOREIGN KEY(app_id,subject) REFERENCES EMBED_MEMBERSHIPS(app_id,subject)
);
CREATE TABLE IF NOT EXISTS APPLICATION_HTTP_TOOL_HISTORY (
 app_id TEXT NOT NULL, subject TEXT NOT NULL, operation_id TEXT NOT NULL,
 context_id TEXT NOT NULL, conversation_id INTEGER NOT NULL REFERENCES CONVERSATIONS(id) ON DELETE CASCADE,
 tool_name TEXT NOT NULL, state TEXT NOT NULL, result_json TEXT, created_at INTEGER NOT NULL,
 PRIMARY KEY(app_id,subject,operation_id)
);
CREATE INDEX IF NOT EXISTS idx_application_http_tool_history_conversation
 ON APPLICATION_HTTP_TOOL_HISTORY(app_id,subject,context_id,conversation_id,created_at);
"""
