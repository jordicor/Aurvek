"""Synthetic chat data and tool definitions shared by provider and application tests."""

from integrations.applications.http_tools import HTTPToolConfig


SCHEMA = """
CREATE TABLE CONVERSATIONS(id INTEGER PRIMARY KEY, user_id INTEGER, role_id INTEGER,
    active_extension_id INTEGER, is_incognito INTEGER DEFAULT 0, last_activity TEXT);
CREATE TABLE PROMPTS(id INTEGER PRIMARY KEY, prompt TEXT, disable_web_search INTEGER,
    force_web_search INTEGER, extensions_enabled INTEGER, extensions_auto_advance INTEGER,
    extensions_free_selection INTEGER, gransabio_enabled INTEGER, gransabio_config TEXT,
    watchdog_config TEXT);
CREATE TABLE USER_DETAILS(user_id INTEGER PRIMARY KEY, current_prompt_id INTEGER,
    current_alter_ego_id INTEGER, web_search_enabled INTEGER, web_search_mode TEXT);
CREATE TABLE USERS(id INTEGER PRIMARY KEY, user_info TEXT);
CREATE TABLE PROMPT_EXTENSIONS(id INTEGER PRIMARY KEY, prompt_id INTEGER, name TEXT, prompt_text TEXT);
CREATE TABLE MESSAGES(id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL, message TEXT NOT NULL, type TEXT NOT NULL, input_tokens_used INTEGER,
    output_tokens_used INTEGER, date TEXT, llm_id INTEGER, citations_json TEXT);
INSERT INTO PROMPTS VALUES (10, 'You manage saved work.', 1, 0, 0, 0, 1, 0, NULL, NULL);
INSERT INTO USER_DETAILS VALUES (1, 10, NULL, 0, 'none');
INSERT INTO USERS VALUES (1, '');
"""


async def _resolved(value):
    return value


class SyntheticUser:
    id = 1
    can_generate_images = False

    @property
    def is_admin(self):
        return _resolved(False)

    @property
    def is_user(self):
        return _resolved(True)


def configuration(**changes):
    return HTTPToolConfig.model_validate({"name": "app_http_lookup", "description": "Look up a synthetic record",
        "url": "https://93.184.216.34/records", "assistant_ids": ["coach"], "enabled": True,
        "arguments_schema": {"type": "object", "properties": {"record": {"type": "string", "maxLength": 30}},
                             "required": ["record"], "additionalProperties": False}, **changes})
