import json
from datetime import datetime, timedelta, timezone

from datasette.app import Datasette
import pytest


@pytest.fixture
def datasette_instance(tmp_path):
    return Datasette(
        memory=True,
        metadata={
            "plugins": {
                "datasette-llm": {
                    "default_model": "echo",
                }
            }
        },
        config={
            "permissions": {
                "datasette-agent": {"id": "user"},
            }
        },
        internal=str(tmp_path / "internal.db"),
    )


@pytest.fixture
def cookies(datasette_instance):
    return {"ds_actor": datasette_instance.client.actor_cookie({"id": "user"})}


def assert_rendered_error_page(response, status, message):
    assert response.status_code == status
    assert "text/html" in response.headers.get("content-type", "")
    assert "<!DOCTYPE html>" in response.text
    assert message in response.text


@pytest.mark.asyncio
async def test_plugin_is_installed():
    datasette = Datasette(memory=True)
    response = await datasette.client.get("/-/plugins.json")
    assert response.status_code == 200
    installed_plugins = {p["name"] for p in response.json()}
    assert "datasette-agent" in installed_plugins


@pytest.mark.asyncio
async def test_system_prompt_documents_display_modes(datasette_instance):
    """The system prompt must steer the model toward the right `display`
    mode on sql_query — otherwise it'll default to `model` everywhere and
    the user never sees rendered tables."""
    from datasette_agent.agent import _build_system_prompt

    await datasette_instance.invoke_startup()
    prompt = await _build_system_prompt(datasette_instance, {"id": "user"})
    lowered = prompt.lower()
    # All three modes must be named so the model knows the menu.
    assert "display" in lowered
    assert '"model"' in lowered or "`model`" in lowered
    assert '"both"' in lowered or "`both`" in lowered
    assert '"user"' in lowered or "`user`" in lowered
    # And the prompt should mention show-me / table rendering as the
    # trigger for picking a non-default mode.
    assert "show" in lowered or "render" in lowered or "table" in lowered


@pytest.mark.asyncio
async def test_system_prompt_warns_against_repeating_rendered_tables(
    datasette_instance,
):
    """When a sql_query result is rendered to the user via `both` or
    `user`, the model must not also paste the rows back as a markdown
    table — that's redundant noise. The prompt has to call this out
    explicitly, otherwise models default to summarizing what they just
    showed."""
    from datasette_agent.agent import _build_system_prompt

    await datasette_instance.invoke_startup()
    prompt = await _build_system_prompt(datasette_instance, {"id": "user"})
    lowered = prompt.lower()
    # We don't pin exact wording — just that the prompt contains both
    # the "don't repeat" instruction and a reference to the rendered
    # table so the model can connect the two.
    assert "repeat" in lowered or "restate" in lowered or "duplicate" in lowered
    assert "table" in lowered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url,expected_link",
    [
        ("/", "](/sales/orders?region=west)"),
        ("/prefix/", "](/prefix/sales/orders?region=west)"),
    ],
)
async def test_system_prompt_shows_relative_markdown_link(
    tmp_path, base_url, expected_link
):
    """Models otherwise invent a hostname (https://datasette.local/...) when
    linking to pages on this instance. The prompt includes an example
    root-relative Markdown link that respects base_url."""
    from datasette_agent.agent import _build_system_prompt

    ds = Datasette(
        memory=True,
        settings={"base_url": base_url},
        internal=str(tmp_path / "internal.db"),
    )
    await ds.invoke_startup()
    prompt = await _build_system_prompt(ds, {"id": "user"})
    assert expected_link in prompt
    assert "root-relative" in prompt
    assert "hostname" in prompt


@pytest.mark.asyncio
async def test_system_prompt_does_not_change_with_schema_or_actor(tmp_path):
    """Any change to the system prompt invalidates the provider's prompt
    cache for the whole conversation, so it must not depend on the schema
    or on who is asking. The model finds tables with its tools instead."""
    from datasette_agent.agent import _build_system_prompt

    ds = Datasette(
        memory=True,
        metadata={"plugins": {"datasette-llm": {"default_model": "echo"}}},
        config={"permissions": {"datasette-agent": {"id": "user"}}},
        internal=str(tmp_path / "internal.db"),
    )
    db = ds.add_memory_database("mydatabase")
    await db.execute_write("CREATE TABLE before_table (id INTEGER PRIMARY KEY)")
    await ds.invoke_startup()

    before = await _build_system_prompt(ds, {"id": "user"})
    await db.execute_write("CREATE TABLE after_table (id INTEGER PRIMARY KEY)")
    assert await _build_system_prompt(ds, {"id": "user"}) == before
    assert await _build_system_prompt(ds, {"id": "other"}) == before
    assert "mydatabase" not in before
    assert "before_table" not in before
    assert "list_databases_and_tables" in before


@pytest.mark.asyncio
async def test_system_prompt_appends_custom_system_prompt(tmp_path):
    from datasette_agent.agent import _build_system_prompt

    plain = Datasette(memory=True, internal=str(tmp_path / "plain.db"))
    await plain.invoke_startup()
    default_prompt = await _build_system_prompt(plain, {"id": "user"})

    ds = Datasette(
        memory=True,
        config={
            "plugins": {
                "datasette-agent": {"system_prompt": "Always report revenue in USD."}
            }
        },
        internal=str(tmp_path / "internal.db"),
    )
    await ds.invoke_startup()
    prompt = await _build_system_prompt(ds, {"id": "user"})
    assert prompt == default_prompt + "\n\nAlways report revenue in USD."


@pytest.mark.asyncio
async def test_agent_permission_denied(datasette_instance):
    response = await datasette_instance.client.get("/-/agent")
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_agent_index(datasette_instance, cookies):
    response = await datasette_instance.client.get("/-/agent", cookies=cookies)
    assert response.status_code == 200
    assert "Datasette Agent" in response.text


@pytest.mark.asyncio
async def test_agent_index_shows_conversation_model(datasette_instance, cookies):
    from datasette_agent.schema import ensure_tables

    db = datasette_instance.get_internal_database()
    await ensure_tables(db)
    now = datetime(2026, 10, 31, tzinfo=timezone.utc).isoformat()
    for conversation_id, title, model_id in (
        ("with-model", "Has a model", "llama-server/unsloth/Qwen3.5-4B"),
        ("no-model", "Has no model", None),
    ):
        await db.execute_write(
            "INSERT INTO agent_conversations "
            "(id, actor_id, title, model_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [conversation_id, "user", title, model_id, now, now],
        )

    response = await datasette_instance.client.get("/-/agent", cookies=cookies)
    assert response.status_code == 200
    assert (
        '<span class="agent-conversation-model" title="Model used for this '
        'conversation">llama-server/unsloth/Qwen3.5-4B</span>'
    ) in response.text
    assert response.text.count('class="agent-conversation-model"') == 1


@pytest.mark.asyncio
async def test_agent_index_paginates_own_conversations(datasette_instance, cookies):
    from datasette_agent.schema import ensure_tables
    from datasette_agent.views import AGENT_INDEX_PAGE_SIZE

    db = datasette_instance.get_internal_database()
    await ensure_tables(db)
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    count = AGENT_INDEX_PAGE_SIZE + 2
    for index in range(count):
        timestamp = (start + timedelta(minutes=index)).isoformat()
        await db.execute_write(
            "INSERT INTO agent_conversations (id, actor_id, title, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                f"test-{index:03d}",
                "user",
                f"Conversation {index:03d}",
                timestamp,
                timestamp,
            ],
        )
    await db.execute_write(
        "INSERT INTO agent_conversations (id, actor_id, title, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            "other-user",
            "someone-else",
            "Private conversation",
            start.isoformat(),
            start.isoformat(),
        ],
    )

    first = await datasette_instance.client.get("/-/agent", cookies=cookies)
    assert first.status_code == 200
    assert first.text.count('class="agent-conversation-row"') == AGENT_INDEX_PAGE_SIZE
    assert f"Conversation {count - 1:03d}" in first.text
    assert "Conversation 002" in first.text
    assert "Conversation 001" not in first.text
    assert "Private conversation" not in first.text
    assert 'href="/-/agent?page=2"' in first.text

    second = await datasette_instance.client.get("/-/agent?page=2", cookies=cookies)
    assert second.status_code == 200
    assert second.text.count('class="agent-conversation-row"') == 2
    assert "Conversation 001" in second.text
    assert "Conversation 000" in second.text
    assert 'href="/-/agent?page=1"' in second.text

    out_of_range = await datasette_instance.client.get(
        "/-/agent?page=999", cookies=cookies
    )
    assert "Page 2 of 2" in out_of_range.text
    invalid = await datasette_instance.client.get(
        "/-/agent?page=invalid", cookies=cookies
    )
    assert "Page 1 of 2" in invalid.text


@pytest.mark.asyncio
async def test_agent_index_searches_own_conversation_titles(
    datasette_instance, cookies
):
    from datasette_agent.schema import ensure_tables
    from datasette_agent.views import AGENT_INDEX_PAGE_SIZE

    db = datasette_instance.get_internal_database()
    await ensure_tables(db)
    start = datetime(2026, 10, 31, tzinfo=timezone.utc)
    for index in range(AGENT_INDEX_PAGE_SIZE + 2):
        timestamp = (start + timedelta(minutes=index)).isoformat()
        await db.execute_write(
            "INSERT INTO agent_conversations (id, actor_id, title, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                f"owl-{index:03d}",
                "user",
                f"Owl sighting {index:03d}",
                timestamp,
                timestamp,
            ],
        )
    for conversation_id, actor_id, title in (
        ("fox", "user", "Fox sighting"),
        ("percent", "user", "100% complete"),
        ("underscore", "user", "snake_case"),
        ("private", "someone-else", "Private Owl sighting"),
    ):
        await db.execute_write(
            "INSERT INTO agent_conversations (id, actor_id, title, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [conversation_id, actor_id, title, start.isoformat(), start.isoformat()],
        )

    first = await datasette_instance.client.get("/-/agent?q=oWl", cookies=cookies)
    assert first.status_code == 200
    assert first.text.count('class="agent-conversation-row"') == AGENT_INDEX_PAGE_SIZE
    assert f"{AGENT_INDEX_PAGE_SIZE + 2} matching" in first.text
    assert 'href="/-/agent?q=oWl&amp;page=2"' in first.text
    assert 'value="oWl"' in first.text
    assert 'placeholder="Search conversation titles"' in first.text
    assert "Fox sighting" not in first.text
    assert "Private Owl sighting" not in first.text

    second = await datasette_instance.client.get(
        "/-/agent?q=oWl&page=2", cookies=cookies
    )
    assert second.text.count('class="agent-conversation-row"') == 2
    assert 'href="/-/agent?q=oWl&amp;page=1"' in second.text

    percent = await datasette_instance.client.get("/-/agent?q=%25", cookies=cookies)
    assert percent.text.count('class="agent-conversation-row"') == 1
    assert "100% complete" in percent.text
    underscore = await datasette_instance.client.get("/-/agent?q=_", cookies=cookies)
    assert underscore.text.count('class="agent-conversation-row"') == 1
    assert "snake_case" in underscore.text

    missing = await datasette_instance.client.get("/-/agent?q=missing", cookies=cookies)
    assert "0 matching" in missing.text
    assert "No conversation titles match" in missing.text
    assert 'value="missing"' in missing.text


@pytest.mark.asyncio
async def test_agent_patterns(datasette_instance):
    # Sample content only, so it needs view-instance, like /-/patterns,
    # not the datasette-agent permission
    response = await datasette_instance.client.get("/-/patterns/agent")
    assert response.status_code == 200
    assert "Wide conversation header" in response.text
    assert "Narrow conversation header" in response.text
    assert "Close panel" in response.text
    assert 'data-open="true"' in response.text

    markdown = await datasette_instance.client.get("/-/patterns/agent/markdown")
    assert markdown.status_code == 200
    assert "Sample content for the Export menu" in markdown.text


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/-/patterns/agent", "/-/patterns/agent/markdown"])
async def test_agent_patterns_require_view_instance(tmp_path, path):
    ds = Datasette(
        memory=True,
        config={
            "allow": {"id": "root"},
            "permissions": {"datasette-agent": True},
        },
        internal=str(tmp_path / "internal.db"),
    )
    assert (await ds.client.get(path)).status_code == 403
    root = {"ds_actor": ds.client.actor_cookie({"id": "root"})}
    assert (await ds.client.get(path, cookies=root)).status_code == 200


@pytest.mark.asyncio
async def test_menu_link_added_for_users_with_permission(datasette_instance, cookies):
    """An authenticated user with datasette-agent must see a link to
    /-/agent in Datasette's top-right menu dropdown."""
    response = await datasette_instance.client.get("/-/plugins", cookies=cookies)
    assert response.status_code == 200
    assert 'href="/-/agent"' in response.text
    assert "Datasette Agent" in response.text


@pytest.mark.asyncio
async def test_menu_link_hidden_without_permission(datasette_instance):
    """A user without datasette-agent must not see the menu entry — no
    point linking them to a 403."""
    response = await datasette_instance.client.get("/-/plugins")
    assert response.status_code == 200
    assert 'href="/-/agent"' not in response.text


@pytest.mark.asyncio
async def test_homepage_action_added_for_users_with_permission(
    datasette_instance, cookies
):
    """An authenticated user with datasette-agent must see a link to
    /-/agent in the homepage action menu."""
    response = await datasette_instance.client.get("/", cookies=cookies)
    assert response.status_code == 200
    assert 'href="/-/agent"' in response.text


@pytest.mark.asyncio
async def test_homepage_action_hidden_without_permission(datasette_instance):
    response = await datasette_instance.client.get("/")
    assert response.status_code == 200
    assert 'href="/-/agent"' not in response.text


@pytest.mark.asyncio
async def test_jump_section_script_added_for_users_with_permission(
    datasette_instance, cookies
):
    from datasette_agent import __version__

    response = await datasette_instance.client.get("/", cookies=cookies)
    assert response.status_code == 200
    assert '"/-/static-plugins/datasette-agent/agent-jump.js"' in response.text
    assert "window.datasetteAgentJumpConfig = " in response.text
    assert f'"pluginVersion": "{__version__}"' in response.text
    assert '"createConversationUrl": "/-/agent/api/conversations"' in response.text
    assert '"modelsUrl": "/-/agent/api/models"' in response.text
    assert '"conversationBaseUrl": "/-/agent/"' in response.text
    assert '"referencesUrl": "/-/agent/api/references"' in response.text
    assert (
        '"referencesModuleUrl": "/-/static-plugins/datasette-agent/references.js"'
        in response.text
    )
    # agent.css styles the # reference picker in the Jump to menu
    assert '"/-/static-plugins/datasette-agent/agent.css"' in response.text

    script_response = await datasette_instance.client.get(
        "/-/static-plugins/datasette-agent/agent-jump.js"
    )
    assert script_response.status_code == 200
    assert "makeJumpSections" in script_response.text
    assert "version: pluginVersion" in script_response.text
    assert "datasette-agent-jump-start" in script_response.text
    assert "datasette-agent-jump-hint" in script_response.text
    assert "datasette-agent-jump-model" in script_response.text
    assert "fetch(modelsUrl)" in script_response.text
    assert "Press Enter to start. Shift+Enter adds a new line." in script_response.text
    assert 'event.key === "Enter" && !event.shiftKey' in script_response.text
    assert "import(config.referencesModuleUrl)" in script_response.text
    assert "attachReferencePicker" in script_response.text
    assert "agent_pending_references" in script_response.text


@pytest.mark.asyncio
async def test_homepage_section_added_for_users_with_permission(
    datasette_instance, cookies
):
    response = await datasette_instance.client.get("/", cookies=cookies)
    assert response.status_code == 200
    assert (
        '<script type="module" src="/-/static-plugins/datasette-agent/agent-homepage.js"'
        in response.text
    )
    assert '"/-/static-plugins/datasette-agent/agent.css"' in response.text
    assert '"referencesUrl": "/-/agent/api/references"' in response.text

    script_response = await datasette_instance.client.get(
        "/-/static-plugins/datasette-agent/agent-homepage.js"
    )
    assert script_response.status_code == 200
    assert "makeHomepageSections" in script_response.text
    assert 'title: "Datasette Agent"' in script_response.text
    assert "attachReferencePicker" in script_response.text
    assert "agent_pending_references" in script_response.text

    # Only on the homepage
    database_response = await datasette_instance.client.get(
        "/-/agent", cookies=cookies
    )
    assert "agent-homepage.js" not in database_response.text


@pytest.mark.asyncio
async def test_homepage_section_hidden_without_permission(datasette_instance):
    response = await datasette_instance.client.get("/")
    assert response.status_code == 200
    assert "agent-homepage.js" not in response.text
    assert "datasette-agent/agent.css" not in response.text


@pytest.mark.asyncio
async def test_jump_section_script_hidden_without_permission(datasette_instance):
    response = await datasette_instance.client.get("/")
    assert response.status_code == 200
    assert "agent-jump.js" not in response.text
    assert "datasetteAgentJumpConfig" not in response.text
    assert "datasette-agent/agent.css" not in response.text
    assert "<script>None</script>" not in response.text


@pytest.mark.asyncio
async def test_create_conversation(datasette_instance, cookies):
    response = await datasette_instance.client.post(
        "/-/agent/api/conversations",
        content=json.dumps({"message": "hello"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    assert response.status_code == 200
    data = response.json()
    assert "conversation_id" in data
    assert len(data["conversation_id"]) == 26


@pytest.mark.asyncio
async def test_conversation_page(datasette_instance, cookies):
    # Create a conversation first
    resp = await datasette_instance.client.post(
        "/-/agent/api/conversations",
        content=json.dumps({"message": "hello"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    conversation_id = resp.json()["conversation_id"]

    # Load conversation page
    response = await datasette_instance.client.get(
        f"/-/agent/{conversation_id}", cookies=cookies
    )
    assert response.status_code == 200
    assert "Chat" in response.text


@pytest.mark.asyncio
async def test_conversation_page_skips_whitespace_only_assistant_text(
    datasette_instance, cookies
):
    """Models often emit a "\\n\\n" text part right before a batch of tool
    calls. That must not render as an empty assistant bubble (which would
    otherwise get a copy button with nothing to copy)."""
    from datasette_agent.messages import insert_message
    from datasette_agent.schema import ensure_tables
    from datetime import datetime, timezone

    db = datasette_instance.get_internal_database()
    await ensure_tables(db)
    now = datetime.now(timezone.utc).isoformat()
    conversation_id = "01WSCONVAAAAAAAAAAAAAAAAAA"
    await db.execute_write(
        "INSERT INTO agent_conversations (id, actor_id, title, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [conversation_id, "user", "Whitespace", now, now],
    )
    for msg in [
        {"role": "user", "parts": [{"type": "text", "text": "hi"}]},
        {
            "role": "assistant",
            "parts": [
                {"type": "text", "text": "\n\n"},
                {
                    "type": "tool_call",
                    "name": "sql_query",
                    "arguments": {"sql": "select 1"},
                    "tool_call_id": "call_1",
                },
            ],
        },
        {"role": "assistant", "parts": [{"type": "text", "text": "Real answer"}]},
    ]:
        await insert_message(db, conversation_id, msg)

    response = await datasette_instance.client.get(
        f"/-/agent/{conversation_id}", cookies=cookies
    )
    assert response.status_code == 200
    assert response.text.count('class="agent-message agent-message-assistant"') == 1
    assert "Real answer" in response.text


@pytest.mark.asyncio
async def test_conversation_page_shows_chat_form_for_user_chat(
    datasette_instance, cookies
):
    """A normal user-owned conversation must render the chat input + send
    button so the user can keep typing."""
    resp = await datasette_instance.client.post(
        "/-/agent/api/conversations",
        content=json.dumps({"message": "hello"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    conversation_id = resp.json()["conversation_id"]

    response = await datasette_instance.client.get(
        f"/-/agent/{conversation_id}", cookies=cookies
    )
    assert response.status_code == 200
    assert 'id="chat-form"' in response.text
    assert 'id="message-input"' in response.text
    assert 'id="send-btn"' in response.text


@pytest.mark.asyncio
async def test_conversation_page_hides_chat_form_for_background_agent(
    datasette_instance, cookies
):
    """A conversation owned by a background agent must not render the chat
    form — the user can't type to an autonomous agent."""
    db = datasette_instance.get_internal_database()
    from datasette_agent.schema import ensure_tables

    await ensure_tables(db)

    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    conversation_id = "01BGCONVAAAAAAAAAAAAAAAAAA"
    agent_id = "01BGAGENTAAAAAAAAAAAAAAAAA"
    await db.execute_write(
        "INSERT INTO agent_conversations (id, actor_id, title, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [conversation_id, "user", "Background: x", now, now],
    )
    await db.execute_write(
        "INSERT INTO agent_background_agents "
        "(id, conversation_id, actor_id, goal, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [agent_id, conversation_id, "user", "g", "running", now, now],
    )

    response = await datasette_instance.client.get(
        f"/-/agent/{conversation_id}", cookies=cookies
    )
    assert response.status_code == 200
    assert 'id="chat-form"' not in response.text
    assert 'id="message-input"' not in response.text
    assert 'id="send-btn"' not in response.text


async def _insert_background_conversation(
    datasette_instance,
    conversation_id,
    agent_id,
    status="running",
    actor_id="user",
    n_messages=0,
):
    from datasette_agent.schema import ensure_tables
    from datetime import datetime, timezone

    db = datasette_instance.get_internal_database()
    await ensure_tables(db)
    # Trigger Datasette startup (and our reconcile hook) first so the row
    # we're about to insert doesn't get flipped to error.
    await datasette_instance.invoke_startup()
    now = datetime.now(timezone.utc).isoformat()
    await db.execute_write(
        "INSERT INTO agent_conversations (id, actor_id, title, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [conversation_id, actor_id, "Background: x", now, now],
    )
    await db.execute_write(
        "INSERT INTO agent_background_agents "
        "(id, conversation_id, actor_id, goal, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [agent_id, conversation_id, actor_id, "g", status, now, now],
    )
    for i in range(n_messages):
        await db.execute_write(
            "INSERT INTO agent_messages "
            "(conversation_id, role, message_json, created_at) "
            "VALUES (?, ?, ?, ?)",
            [
                conversation_id,
                "user" if i == 0 else "assistant",
                json.dumps(
                    {
                        "role": "user" if i == 0 else "assistant",
                        "parts": [{"type": "text", "text": f"m{i}"}],
                    }
                ),
                now,
            ],
        )


@pytest.mark.asyncio
async def test_conversation_poll_returns_status_and_count(datasette_instance, cookies):
    """The poll endpoint is the heartbeat the conversation page uses to
    decide when to reload — it must report current background-agent
    status and message count."""
    await _insert_background_conversation(
        datasette_instance,
        "01POLLCONVAAAAAAAAAAAAAAAA",
        "01POLLAGENTAAAAAAAAAAAAAAA",
        status="running",
        n_messages=3,
    )

    response = await datasette_instance.client.get(
        "/-/agent/01POLLCONVAAAAAAAAAAAAAAAA/poll",
        cookies=cookies,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["agent_status"] == "running"
    assert data["message_count"] == 3


@pytest.mark.asyncio
async def test_conversation_poll_user_chat_has_null_agent_status(
    datasette_instance, cookies
):
    """For a normal user chat (no linked background agent), agent_status
    is null so the client knows there's nothing to poll for."""
    resp = await datasette_instance.client.post(
        "/-/agent/api/conversations",
        content=json.dumps({"message": "hello"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    conversation_id = resp.json()["conversation_id"]

    response = await datasette_instance.client.get(
        f"/-/agent/{conversation_id}/poll",
        cookies=cookies,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["agent_status"] is None
    assert data["message_count"] >= 0


@pytest.mark.asyncio
async def test_conversation_poll_requires_permission(datasette_instance):
    await _insert_background_conversation(
        datasette_instance,
        "01POLLAUTHCONVAAAAAAAAAAAA",
        "01POLLAUTHAGENTAAAAAAAAAAA",
    )
    response = await datasette_instance.client.get(
        "/-/agent/01POLLAUTHCONVAAAAAAAAAAAA/poll"
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_conversation_poll_not_found(datasette_instance, cookies):
    response = await datasette_instance.client.get(
        "/-/agent/01POLLNOPECONVAAAAAAAAAAAA/poll",
        cookies=cookies,
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_background_conversation_page_includes_poll_url(
    datasette_instance, cookies
):
    """The conversation page for a background agent must expose the poll
    URL as a data attribute so the client knows to live-refresh."""
    await _insert_background_conversation(
        datasette_instance,
        "01POLLPAGECONVAAAAAAAAAAAA",
        "01POLLPAGEAGENTAAAAAAAAAAA",
        status="running",
    )

    response = await datasette_instance.client.get(
        "/-/agent/01POLLPAGECONVAAAAAAAAAAAA",
        cookies=cookies,
    )
    assert response.status_code == 200
    assert "/-/agent/01POLLPAGECONVAAAAAAAAAAAA/poll" in response.text
    assert "data-poll-url=" in response.text


@pytest.mark.asyncio
async def test_user_conversation_page_does_not_include_poll_url(
    datasette_instance, cookies
):
    """User-chat conversation pages stream via SSE on send — they should
    NOT advertise a poll URL since there is no autonomous loop to track."""
    resp = await datasette_instance.client.post(
        "/-/agent/api/conversations",
        content=json.dumps({"message": "hello"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    conversation_id = resp.json()["conversation_id"]

    response = await datasette_instance.client.get(
        f"/-/agent/{conversation_id}",
        cookies=cookies,
    )
    assert response.status_code == 200
    assert "data-poll-url=" not in response.text


@pytest.mark.asyncio
async def test_conversation_not_found(datasette_instance, cookies):
    response = await datasette_instance.client.get(
        "/-/agent/01234567890123456789012345", cookies=cookies
    )
    assert_rendered_error_page(response, 404, "Conversation not found")


@pytest.mark.asyncio
async def test_conversation_actor_scoping(datasette_instance, cookies):
    ds = datasette_instance

    # Create conversation as "user"
    resp = await ds.client.post(
        "/-/agent/api/conversations",
        content=json.dumps({"message": "hello"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    conversation_id = resp.json()["conversation_id"]

    # Same user can access it
    response = await ds.client.get(f"/-/agent/{conversation_id}", cookies=cookies)
    assert response.status_code == 200

    other_cookies = {"ds_actor": ds.client.actor_cookie({"id": "other"})}
    response = await ds.client.get(f"/-/agent/{conversation_id}", cookies=other_cookies)
    assert_rendered_error_page(response, 403, "Forbidden")


@pytest.mark.asyncio
async def test_stream_endpoint(datasette_instance, cookies):
    ds = datasette_instance

    # Create conversation
    resp = await ds.client.post(
        "/-/agent/api/conversations",
        content=json.dumps({"message": "hello"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    conversation_id = resp.json()["conversation_id"]

    # Send a message to the stream endpoint
    response = await ds.client.post(
        f"/-/agent/{conversation_id}/stream",
        content=json.dumps({"message": "What databases are available?"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    assert response.status_code == 200
    assert "text/event-stream" in response.headers.get("content-type", "")

    # Parse SSE events
    events = _parse_sse(response.text)
    event_types = [e["event"] for e in events]

    # Should have at least some text chunks and a done event
    assert "done" in event_types


@pytest.mark.asyncio
async def test_stream_endpoint_headers(datasette_instance, cookies):
    ds = datasette_instance

    # Create conversation
    resp = await ds.client.post(
        "/-/agent/api/conversations",
        content=json.dumps({"message": "hello"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    conversation_id = resp.json()["conversation_id"]

    # Send a message to the stream endpoint
    response = await ds.client.post(
        f"/-/agent/{conversation_id}/stream",
        content=json.dumps({"message": "hello"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    assert response.status_code == 200
    assert "text/event-stream" in response.headers.get("content-type", "")
    # Content-Encoding: none is needed for SSE streaming on Fly.io
    assert response.headers.get("content-encoding") == "none"
    # The view sends no-cache; newer Datasette replaces Cache-Control on
    # responses for signed-in actors with "private, no-store". Either
    # stops proxies and browsers caching the stream.
    assert response.headers.get("cache-control") in ("no-cache", "private, no-store")


@pytest.mark.asyncio
async def test_messages_persisted(datasette_instance, cookies):
    ds = datasette_instance

    # Create conversation
    resp = await ds.client.post(
        "/-/agent/api/conversations",
        content=json.dumps({"message": "hello"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    conversation_id = resp.json()["conversation_id"]

    # Send a message
    await ds.client.post(
        f"/-/agent/{conversation_id}/stream",
        content=json.dumps({"message": "Hi there"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )

    # Check messages were saved (one row per MessageDict)
    db = ds.get_internal_database()
    messages = (
        await db.execute(
            "SELECT role, message_json FROM agent_messages WHERE conversation_id = ? ORDER BY id",
            [conversation_id],
        )
    ).rows
    assert len(messages) >= 2  # At least user + assistant
    assert messages[0]["role"] == "user"
    first = json.loads(messages[0]["message_json"])
    user_text = "".join(p["text"] for p in first["parts"] if p.get("type") == "text")
    assert user_text == "Hi there"


@pytest.mark.asyncio
async def test_reasoning_streams_and_persists(tmp_path):
    """Reasoning tokens from the model should stream via SSE as
    'reasoning_chunk' events and persist as role='reasoning' rows."""
    ds = Datasette(
        memory=True,
        metadata={
            "plugins": {
                "datasette-llm": {
                    "default_model": {
                        "model": "echo",
                        "options": {"thinking": True},
                    }
                }
            }
        },
        config={"permissions": {"datasette-agent": {"id": "user"}}},
        internal=str(tmp_path / "internal.db"),
    )
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "user"})}

    resp = await ds.client.post(
        "/-/agent/api/conversations",
        content=json.dumps({"message": "hi"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    conversation_id = resp.json()["conversation_id"]

    response = await ds.client.post(
        f"/-/agent/{conversation_id}/stream",
        content=json.dumps({"message": "Explain it"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    assert response.status_code == 200

    events = _parse_sse(response.text)
    reasoning = [e for e in events if e["event"] == "reasoning_chunk"]
    assert reasoning, "expected at least one reasoning_chunk SSE event"
    # echo with thinking=True emits two reasoning chunks + one text chunk
    joined = "".join(e["data"]["content"] for e in reasoning)
    assert "First I consider" in joined
    assert "then I decide" in joined

    db = ds.get_internal_database()
    rows = (
        await db.execute(
            "SELECT role, message_json FROM agent_messages "
            "WHERE conversation_id = ? ORDER BY id",
            [conversation_id],
        )
    ).rows
    # Reasoning lives as a ReasoningPart inside an assistant MessageDict
    reasoning_text = ""
    for row in rows:
        if row["role"] != "assistant":
            continue
        msg = json.loads(row["message_json"])
        for part in msg.get("parts", []):
            if part.get("type") == "reasoning":
                reasoning_text += part.get("text", "")
    assert "First I consider" in reasoning_text
    assert "then I decide" in reasoning_text


@pytest.mark.asyncio
async def test_system_prompt_is_first_message(datasette_instance, cookies, monkeypatch):
    """Adapters such as OpenAI build requests from prompt.messages alone,
    so the system prompt must be in that list on every turn, not just
    on prompt.system. See #25."""
    import llm_echo

    from datasette_agent.agent import _build_system_prompt

    seen = []
    original_execute = llm_echo.EchoAsync.execute

    async def recording_execute(self, prompt, *args, **kwargs):
        seen.append(prompt.messages)
        async for chunk in original_execute(self, prompt, *args, **kwargs):
            yield chunk

    monkeypatch.setattr(llm_echo.EchoAsync, "execute", recording_execute)
    ds = datasette_instance
    expected = await _build_system_prompt(ds, {"id": "user"})

    resp = await ds.client.post(
        "/-/agent/api/conversations",
        content=json.dumps({"message": "hi"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    conversation_id = resp.json()["conversation_id"]
    for message in ("First question", "Second question"):
        response = await ds.client.post(
            f"/-/agent/{conversation_id}/stream",
            content=json.dumps({"message": message}),
            headers={"Content-Type": "application/json"},
            cookies=cookies,
        )
        assert response.status_code == 200

    assert len(seen) >= 2
    for messages in seen:
        assert messages[0].role == "system"
        assert messages[0].parts[0].text == expected
        assert [m.role for m in messages].count("system") == 1


@pytest.mark.asyncio
async def test_user_message_sent_to_model_once(
    datasette_instance, cookies, monkeypatch
):
    """llm appends prompt text to messages= as another user message, so
    the history must be the only place the user's message is passed."""
    import llm_echo

    seen = []
    original_execute = llm_echo.EchoAsync.execute

    async def recording_execute(self, prompt, *args, **kwargs):
        seen.append(
            [
                "".join(getattr(part, "text", "") for part in message.parts)
                for message in prompt.messages
                if message.role == "user"
            ]
        )
        async for chunk in original_execute(self, prompt, *args, **kwargs):
            yield chunk

    monkeypatch.setattr(llm_echo.EchoAsync, "execute", recording_execute)
    ds = datasette_instance
    resp = await ds.client.post(
        "/-/agent/api/conversations",
        content=json.dumps({"message": "hi"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    conversation_id = resp.json()["conversation_id"]
    # The first turn calls a tool, so it makes two model calls.
    first = json.dumps(
        {
            "prompt": "First question",
            "tool_calls": [{"name": "list_databases_and_tables", "arguments": {}}],
        }
    )
    for message in (first, "Second question"):
        response = await ds.client.post(
            f"/-/agent/{conversation_id}/stream",
            content=json.dumps({"message": message}),
            headers={"Content-Type": "application/json"},
            cookies=cookies,
        )
        assert response.status_code == 200

    assert seen == [[first], [first], [first, "Second question"]]


async def _stream_fake_events(tmp_path, monkeypatch, stream_events):
    """Run an agent turn against a fake model that yields stream_events,
    returning the parsed SSE events."""
    from datasette_agent.agent import run_agent
    from datasette_agent.schema import ensure_tables

    ds = Datasette(
        memory=True,
        config={"permissions": {"datasette-agent": {"id": "user"}}},
        internal=str(tmp_path / "internal.db"),
    )
    await ds.invoke_startup()
    db = ds.get_internal_database()
    await ensure_tables(db)
    conversation_id = "test-fake-events"
    now = "2026-05-19T00:00:00+00:00"
    await db.execute_write(
        "INSERT INTO agent_conversations (id, actor_id, title, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [conversation_id, "user", None, now, now],
    )

    class FakeResponse:
        async def astream_events(self):
            for event in stream_events:
                yield event

        def to_dict(self):
            return {
                "model": "fake",
                "id": "fake-response",
                "prompt": {},
                "messages": [
                    {
                        "role": "assistant",
                        "parts": [{"type": "text", "text": "final answer"}],
                    }
                ],
            }

    class FakeChain:
        async def responses(self):
            yield FakeResponse()

    class FakeModel:
        model_id = "fake"

        def chain(self, *args, **kwargs):
            return FakeChain()

    class FakeLLM:
        def __init__(self, datasette):
            pass

        async def model(self, model_id=None, purpose=None, actor=None):
            return FakeModel()

    monkeypatch.setattr("datasette_agent.models.LLM", FakeLLM)
    turn = run_agent(ds, {"id": "user"}, conversation_id, "hello")
    return _parse_sse("".join([chunk async for chunk in turn.events()]))


@pytest.mark.asyncio
async def test_empty_reasoning_chunks_are_not_streamed(tmp_path, monkeypatch):
    from llm.parts import StreamEvent

    events = await _stream_fake_events(
        tmp_path,
        monkeypatch,
        [
            StreamEvent(type="reasoning", chunk=""),
            StreamEvent(type="reasoning", chunk="visible reasoning"),
            StreamEvent(type="text", chunk="final answer"),
        ],
    )
    reasoning = [event for event in events if event["event"] == "reasoning_chunk"]
    assert reasoning == [
        {"event": "reasoning_chunk", "data": {"content": "visible reasoning"}}
    ]


@pytest.mark.asyncio
async def test_reasoning_chunks_include_part_index(tmp_path, monkeypatch):
    # Back-to-back reasoning parts need distinct part values so the page
    # can render each one in its own Thinking block
    from llm.parts import StreamEvent

    events = await _stream_fake_events(
        tmp_path,
        monkeypatch,
        [
            StreamEvent(type="reasoning", chunk="First item", part_index=0),
            StreamEvent(type="reasoning", chunk=" continued", part_index=0),
            StreamEvent(type="reasoning", chunk="Second item", part_index=1),
            StreamEvent(type="text", chunk="final answer", part_index=2),
        ],
    )
    reasoning = [event["data"] for event in events if event["event"] == "reasoning_chunk"]
    assert reasoning == [
        {"content": "First item", "part": 0},
        {"content": " continued", "part": 0},
        {"content": "Second item", "part": 1},
    ]


@pytest.mark.asyncio
async def test_tool_call_arguments_stream_before_tool_call(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from llm.parts import StreamEvent

    from datasette_agent.agent import run_agent
    from datasette_agent.schema import ensure_tables

    ds = Datasette(
        memory=True,
        config={"permissions": {"datasette-agent": {"id": "user"}}},
        internal=str(tmp_path / "internal.db"),
    )
    await ds.invoke_startup()
    db = ds.get_internal_database()
    await ensure_tables(db)
    conversation_id = "test-tool-args-stream"
    now = "2026-05-19T00:00:00+00:00"
    await db.execute_write(
        "INSERT INTO agent_conversations (id, actor_id, title, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [conversation_id, "user", None, now, now],
    )

    class FakeResponse:
        async def astream_events(self):
            yield StreamEvent(
                type="tool_call_name",
                chunk="app_create",
                tool_call_id="call_1",
            )
            yield StreamEvent(
                type="tool_call_args",
                chunk='{"name":"Demo",',
                tool_call_id="call_1",
            )
            yield StreamEvent(
                type="tool_call_args",
                chunk='"html":"<p>hello</p>"}',
                tool_call_id="call_1",
            )

        def to_dict(self):
            return {
                "model": "fake",
                "id": "fake-response",
                "prompt": {},
                "messages": [
                    {
                        "role": "assistant",
                        "parts": [
                            {
                                "type": "tool_call",
                                "name": "app_create",
                                "arguments": {
                                    "name": "Demo",
                                    "html": "<p>hello</p>",
                                },
                                "tool_call_id": "call_1",
                            }
                        ],
                    }
                ],
            }

    class FakeChain:
        def __init__(self, before_call, after_call):
            self.before_call = before_call
            self.after_call = after_call

        async def responses(self):
            yield FakeResponse()
            tool_call = SimpleNamespace(
                name="app_create",
                arguments={"name": "Demo", "html": "<p>hello</p>"},
                tool_call_id="call_1",
            )
            tool_result = SimpleNamespace(
                name="app_create",
                output='{"status":"ok"}',
                tool_call_id="call_1",
            )
            await self.before_call(None, tool_call)
            await self.after_call(None, tool_call, tool_result)

    class FakeModel:
        model_id = "fake"

        def chain(self, *args, **kwargs):
            return FakeChain(kwargs["before_call"], kwargs["after_call"])

    class FakeLLM:
        def __init__(self, datasette):
            pass

        async def model(self, model_id=None, purpose=None, actor=None):
            return FakeModel()

    monkeypatch.setattr("datasette_agent.models.LLM", FakeLLM)
    turn = run_agent(ds, {"id": "user"}, conversation_id, "hello")

    events = _parse_sse("".join([chunk async for chunk in turn.events()]))
    event_types = [event["event"] for event in events]
    assert event_types.index("tool_call_start") < event_types.index("tool_call")
    chunks = [
        event["data"]["chunk"]
        for event in events
        if event["event"] == "tool_call_args_chunk"
    ]
    assert chunks == ['{"name":"Demo",', '"html":"<p>hello</p>"}']


@pytest.mark.asyncio
async def test_conversation_title_auto_set(datasette_instance, cookies):
    ds = datasette_instance

    # Create conversation
    resp = await ds.client.post(
        "/-/agent/api/conversations",
        content=json.dumps({"message": "hello"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    conversation_id = resp.json()["conversation_id"]

    # Send a message
    await ds.client.post(
        f"/-/agent/{conversation_id}/stream",
        content=json.dumps({"message": "What tables exist?"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )

    # Check title was set
    db = ds.get_internal_database()
    row = (
        await db.execute(
            "SELECT title FROM agent_conversations WHERE id = ?",
            [conversation_id],
        )
    ).first()
    assert row["title"] == "What tables exist?"


@pytest.mark.asyncio
async def test_agent_index_shows_conversations(datasette_instance, cookies):
    ds = datasette_instance

    # Create a conversation and send a message to set title
    resp = await ds.client.post(
        "/-/agent/api/conversations",
        content=json.dumps({"message": "hello"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    conversation_id = resp.json()["conversation_id"]
    await ds.client.post(
        f"/-/agent/{conversation_id}/stream",
        content=json.dumps({"message": "Test conversation"}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )

    # Check index page
    response = await ds.client.get("/-/agent", cookies=cookies)
    assert response.status_code == 200
    assert "Test conversation" in response.text


@pytest.mark.asyncio
async def test_default_tools_registered(datasette_instance):
    from datasette_agent.tools import get_agent_tools

    tools = await get_agent_tools(datasette_instance)
    tool_names = {t.name for t in tools}
    assert "list_databases_and_tables" in tool_names
    assert "describe_table" in tool_names
    assert "sql_query" in tool_names


@pytest.mark.asyncio
async def test_describe_table_handles_foreign_keys(datasette_instance):
    from datasette_agent.sql_tools import _describe_table

    db = datasette_instance.add_memory_database("describe_fk_test_db")
    await db.execute_write("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    await db.execute_write(
        "CREATE TABLE repos (id INTEGER PRIMARY KEY, owner INTEGER REFERENCES users(id), name TEXT)"
    )
    await datasette_instance.client.get("/-/plugins.json")

    result = json.loads(
        await _describe_table(
            datasette_instance,
            {"id": "user"},
            "describe_fk_test_db",
            "repos",
        )
    )

    assert result["foreign_keys"] == [
        {"column": "owner", "other_table": "users", "other_column": "id"}
    ]


@pytest.mark.asyncio
async def test_describe_table_tool(tmp_path):
    import sqlite3

    from datasette_agent.sql_tools import _describe_table

    db_path = str(tmp_path / "test.db")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute(
        "CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, author_id INTEGER REFERENCES authors(id))"
    )
    conn.close()

    ds = Datasette([db_path])
    await ds.invoke_startup()
    result = json.loads(await _describe_table(ds, {"id": "test"}, "test", "books"))
    assert result["table"] == "books"
    assert any(c["name"] == "title" for c in result["columns"])
    assert len(result["foreign_keys"]) == 1
    assert result["foreign_keys"][0]["column"] == "author_id"
    assert result["foreign_keys"][0]["other_table"] == "authors"

    bad_db = json.loads(await _describe_table(ds, {"id": "test"}, "nope", "books"))
    assert bad_db == {
        "error": "Database 'nope' not found",
        "available_databases": ["test"],
    }

    bad_table = json.loads(await _describe_table(ds, {"id": "test"}, "test", "nope"))
    assert bad_table["error"] == "Table 'nope' not found in database 'test'"
    assert set(bad_table["available_tables"]) == {"authors", "books"}


@pytest.mark.asyncio
async def test_list_databases_and_tables_shape(tmp_path):
    import sqlite3

    from datasette_agent.sql_tools import _list_databases_and_tables

    db_path = str(tmp_path / "alpha.db")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE one (id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE two (id INTEGER PRIMARY KEY)")
    conn.close()

    ds = Datasette([db_path])
    await ds.invoke_startup()
    result = json.loads(await _list_databases_and_tables(ds, {"id": "test"}))
    assert result == {
        "databases": [{"database_name": "alpha", "table_names": ["one", "two"]}]
    }


@pytest.mark.asyncio
async def test_sql_query_unknown_database(tmp_path):
    import sqlite3

    from datasette_agent.sql_tools import _sql_query

    db_path = str(tmp_path / "test.db")
    sqlite3.connect(db_path).close()

    ds = Datasette([db_path])
    await ds.invoke_startup()
    result = json.loads(await _sql_query(ds, {"id": "test"}, "nope", "select 1"))
    assert result == {
        "error": "Database 'nope' not found",
        "available_databases": ["test"],
    }


def test_agent_tools_command():
    from click.testing import CliRunner
    from datasette.cli import cli

    runner = CliRunner()
    result = runner.invoke(cli, ["agent", "tools"])
    assert result.exit_code == 0
    # Should list the default tools with descriptions
    assert "list_databases_and_tables" in result.output
    assert "describe_table" in result.output
    assert "sql_query" in result.output
    # Should show plugin grouping
    assert "agent:" in result.output


def test_agent_tools_command_descriptions():
    from click.testing import CliRunner
    from datasette.cli import cli

    runner = CliRunner()
    result = runner.invoke(cli, ["agent", "tools"])
    assert result.exit_code == 0
    # Should include tool descriptions
    assert "Execute a read-only SQL query" in result.output


def test_agent_tools_command_json():
    from click.testing import CliRunner
    from datasette.cli import cli

    runner = CliRunner()
    result = runner.invoke(cli, ["agent", "tools", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert isinstance(data, list)
    tool_names = {t["name"] for t in data}
    assert "list_databases_and_tables" in tool_names
    assert "describe_table" in tool_names
    assert "sql_query" in tool_names
    # Each tool should have name, description, input_schema, plugin
    for tool in data:
        assert "name" in tool
        assert "description" in tool
        assert "input_schema" in tool
        assert "plugin" in tool
    # Check plugin name
    assert all(t["plugin"] == "agent" for t in data)


def test_chat_command_with_prompt(tmp_path):
    import sqlite3

    from click.testing import CliRunner
    from datasette.cli import cli

    # Create a test database
    db_path = str(tmp_path / "test.db")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE dogs (name TEXT, age INTEGER)")
    conn.execute("INSERT INTO dogs VALUES ('Cleo', 5)")
    conn.close()

    runner = CliRunner()
    # -p sends one prompt, then we send empty input to exit the loop
    result = runner.invoke(cli, ["agent", "chat", db_path, "-m", "echo", "-p", "hello"])
    assert result.exit_code == 0
    # echo model echoes back the prompt, so "hello" should appear in output
    assert "hello" in result.output


def test_chat_command_interactive(tmp_path):
    from click.testing import CliRunner
    from datasette.cli import cli

    runner = CliRunner()
    # Type a message then empty line to quit
    result = runner.invoke(
        cli, ["agent", "chat", ":memory:", "-m", "echo"], input="hi there\n\n"
    )
    assert result.exit_code == 0
    # echo model echoes the input
    assert "hi there" in result.output


def test_chat_command_shows_tool_calls(tmp_path):
    import sqlite3

    from click.testing import CliRunner
    from datasette.cli import cli

    db_path = str(tmp_path / "test.db")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE dogs (name TEXT)")
    conn.close()

    runner = CliRunner()
    result = runner.invoke(
        cli, ["agent", "chat", db_path, "-m", "echo", "-p", "list tables"]
    )
    assert result.exit_code == 0


def test_chat_command_root_option_uses_root_actor(monkeypatch):
    from click.testing import CliRunner
    from datasette.cli import cli

    captured = {}

    async def fake_run_chat(
        datasette, initial_prompt=None, actor=None, auto_approve=False
    ):
        captured["root_enabled"] = datasette.root_enabled
        captured["initial_prompt"] = initial_prompt
        captured["actor"] = actor
        captured["auto_approve"] = auto_approve

    monkeypatch.setattr("datasette_agent.cli_chat.run_chat", fake_run_chat)

    runner = CliRunner()
    result = runner.invoke(cli, ["agent", "chat", ":memory:", "--root"])
    assert result.exit_code == 0
    assert captured == {
        "root_enabled": True,
        "initial_prompt": None,
        "actor": {"id": "root"},
        "auto_approve": False,
    }


def test_chat_command_yes_option_auto_approves_without_root(monkeypatch):
    from click.testing import CliRunner
    from datasette.cli import cli

    captured = {}

    async def fake_run_chat(
        datasette, initial_prompt=None, actor=None, auto_approve=False
    ):
        captured["root_enabled"] = datasette.root_enabled
        captured["actor"] = actor
        captured["auto_approve"] = auto_approve

    monkeypatch.setattr("datasette_agent.cli_chat.run_chat", fake_run_chat)

    runner = CliRunner()
    result = runner.invoke(cli, ["agent", "chat", ":memory:", "--yes"])
    assert result.exit_code == 0
    assert captured == {
        "root_enabled": False,
        "actor": {"id": "cli"},
        "auto_approve": True,
    }


def test_chat_command_unsafe_combines_root_and_yes(monkeypatch):
    from click.testing import CliRunner
    from datasette.cli import cli

    captured = {}

    async def fake_run_chat(
        datasette, initial_prompt=None, actor=None, auto_approve=False
    ):
        captured["root_enabled"] = datasette.root_enabled
        captured["actor"] = actor
        captured["auto_approve"] = auto_approve

    monkeypatch.setattr("datasette_agent.cli_chat.run_chat", fake_run_chat)

    runner = CliRunner()
    result = runner.invoke(cli, ["agent", "chat", ":memory:", "--unsafe"])
    assert result.exit_code == 0
    assert captured == {
        "root_enabled": True,
        "actor": {"id": "root"},
        "auto_approve": True,
    }


def test_chat_command_unsafe_can_execute_write_sql(tmp_path):
    import sqlite3

    from click.testing import CliRunner
    from datasette.cli import cli

    db_path = str(tmp_path / "content.db")
    sqlite3.connect(db_path).close()
    prompt = json.dumps(
        {
            "tool_calls": [
                {
                    "name": "execute_write_sql",
                    "arguments": {
                        "database": "content",
                        "statements": [
                            {
                                "sql": (
                                    "CREATE TABLE possums "
                                    "(id INTEGER PRIMARY KEY, name TEXT)"
                                )
                            }
                        ],
                    },
                }
            ]
        }
    )

    runner = CliRunner()
    result = runner.invoke(
        cli, ["agent", "chat", db_path, "-m", "echo", "--unsafe", "-p", prompt]
    )

    assert result.exit_code == 0
    conn = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    finally:
        conn.close()
    assert "possums" in tables


@pytest.mark.asyncio
async def test_terminal_question_displays_raw_html_without_text(monkeypatch, capsys):
    from datasette_agent.cli_chat import _ask_user_in_terminal

    monkeypatch.setattr("builtins.input", lambda prompt: "y")

    answer = await _ask_user_in_terminal(
        {
            "question_type": "boolean",
            "prompt": "Approve?",
            "html": "<table><tr><td>Ugly but visible</td></tr></table>",
            "text": None,
        }
    )

    assert answer is True
    assert (
        "<table><tr><td>Ugly but visible</td></tr></table>" in capsys.readouterr().out
    )


def _parse_sse(text):
    """Parse SSE text into a list of {event, data} dicts."""
    events = []
    current_event = None
    for line in text.split("\n"):
        if line.startswith("event: "):
            current_event = line[7:]
        elif line.startswith("data: ") and current_event:
            try:
                data = json.loads(line[6:])
            except json.JSONDecodeError:
                data = line[6:]
            events.append({"event": current_event, "data": data})
            current_event = None
    return events
