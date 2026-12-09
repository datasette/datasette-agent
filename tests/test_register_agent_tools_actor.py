"""The register_agent_tools hook can receive the current actor.

Implementations that accept an ``actor`` argument receive the actor the
tools are being assembled for (or None when there is no actor, for
example ``datasette agent tools``). Implementations that only accept
``datasette`` keep working unchanged.
"""

import json

import pytest
from datasette import hookimpl
from datasette.app import Datasette
from datasette.plugins import pm

from datasette_agent.tools import AgentTool, get_agent_tools, get_agent_tools_by_plugin


@pytest.fixture
def datasette_instance(tmp_path):
    return Datasette(
        memory=True,
        metadata={"plugins": {"datasette-llm": {"default_model": "echo"}}},
        config={
            "permissions": {
                "datasette-agent": {"id": ["user", "other"]},
                "datasette-agent-background": {"id": "user"},
            }
        },
        internal=str(tmp_path / "internal.db"),
    )


def _whoami_tool(actor_id):
    async def whoami(datasette, actor):
        return json.dumps({"registered_for": actor_id, "called_by": actor["id"]})

    return AgentTool(
        name="whoami_{}".format(actor_id),
        description="Per-actor tool",
        input_schema={"type": "object", "properties": {}},
        fn=whoami,
    )


@pytest.fixture
def actor_plugin():
    """A plugin whose tools depend on the actor."""
    calls = []

    class ActorPlugin:
        __name__ = "ActorPlugin"

        @hookimpl
        def register_agent_tools(self, datasette, actor):
            calls.append(actor)
            if actor and actor.get("id"):
                return [_whoami_tool(actor["id"])]
            return []

    pm.register(ActorPlugin(), name="test-actor-plugin")
    try:
        yield calls
    finally:
        pm.unregister(name="test-actor-plugin")


@pytest.fixture
def legacy_plugin():
    """A plugin written before the actor argument existed."""

    class LegacyPlugin:
        __name__ = "LegacyPlugin"

        @hookimpl
        def register_agent_tools(self, datasette):
            async def legacy(datasette, actor):
                return "legacy"

            return [
                AgentTool(
                    name="legacy_tool",
                    description="Legacy",
                    input_schema={"type": "object", "properties": {}},
                    fn=legacy,
                )
            ]

    pm.register(LegacyPlugin(), name="test-legacy-plugin")
    try:
        yield
    finally:
        pm.unregister(name="test-legacy-plugin")


@pytest.fixture
def async_actor_plugin():
    calls = []

    class AsyncActorPlugin:
        __name__ = "AsyncActorPlugin"

        @hookimpl
        def register_agent_tools(self, datasette, actor):
            async def inner():
                calls.append(actor)
                return [_whoami_tool("async-" + actor["id"])] if actor else []

            return inner

    pm.register(AsyncActorPlugin(), name="test-async-actor-plugin")
    try:
        yield calls
    finally:
        pm.unregister(name="test-async-actor-plugin")


@pytest.mark.asyncio
async def test_get_agent_tools_passes_actor(datasette_instance, actor_plugin):
    tools = await get_agent_tools(datasette_instance, actor={"id": "user"})
    assert actor_plugin == [{"id": "user"}]
    names = {t.name for t in tools}
    assert "whoami_user" in names
    # Built-in tools are still there
    assert "list_databases_and_tables" in names


@pytest.mark.asyncio
async def test_get_agent_tools_actor_defaults_to_none(
    datasette_instance, actor_plugin
):
    tools = await get_agent_tools(datasette_instance)
    assert actor_plugin == [None]
    assert not any(t.name.startswith("whoami_") for t in tools)


@pytest.mark.asyncio
async def test_different_actors_get_different_tools(datasette_instance, actor_plugin):
    user_tools = {
        t.name for t in await get_agent_tools(datasette_instance, actor={"id": "user"})
    }
    other_tools = {
        t.name
        for t in await get_agent_tools(datasette_instance, actor={"id": "other"})
    }
    assert "whoami_user" in user_tools
    assert "whoami_other" not in user_tools
    assert "whoami_other" in other_tools
    assert "whoami_user" not in other_tools


@pytest.mark.asyncio
async def test_legacy_implementation_still_works(
    datasette_instance, legacy_plugin, actor_plugin
):
    names = {
        t.name for t in await get_agent_tools(datasette_instance, actor={"id": "user"})
    }
    assert "legacy_tool" in names
    assert "whoami_user" in names


@pytest.mark.asyncio
async def test_awaitable_implementation_receives_actor(
    datasette_instance, async_actor_plugin
):
    names = {
        t.name for t in await get_agent_tools(datasette_instance, actor={"id": "user"})
    }
    assert async_actor_plugin == [{"id": "user"}]
    assert "whoami_async-user" in names


@pytest.mark.asyncio
async def test_get_agent_tools_by_plugin_passes_actor(
    datasette_instance, actor_plugin, legacy_plugin
):
    grouped = await get_agent_tools_by_plugin(datasette_instance, actor={"id": "user"})
    assert [t.name for t in grouped["test-actor-plugin"]] == ["whoami_user"]
    assert [t.name for t in grouped["test-legacy-plugin"]] == ["legacy_tool"]
    assert actor_plugin == [{"id": "user"}]


@pytest.mark.asyncio
async def test_get_agent_tools_by_plugin_actor_defaults_to_none(
    datasette_instance, actor_plugin, legacy_plugin
):
    grouped = await get_agent_tools_by_plugin(datasette_instance)
    assert "test-actor-plugin" not in grouped
    assert "test-legacy-plugin" in grouped
    assert actor_plugin == [None]


def _parse_sse(text):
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


@pytest.mark.asyncio
async def test_chat_turn_passes_actor(datasette_instance, actor_plugin):
    ds = datasette_instance
    cookies = {"ds_actor": ds.client.actor_cookie({"id": "user"})}
    resp = await ds.client.post(
        "/-/agent/api/conversations",
        content=json.dumps({}),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    conversation_id = resp.json()["conversation_id"]
    response = await ds.client.post(
        "/-/agent/{}/stream".format(conversation_id),
        content=json.dumps(
            {
                "message": json.dumps(
                    {"tool_calls": [{"name": "whoami_user", "arguments": {}}]}
                )
            }
        ),
        headers={"Content-Type": "application/json"},
        cookies=cookies,
    )
    assert response.status_code == 200
    events = _parse_sse(response.text)
    assert {"id": "user"} in [
        {"id": a["id"]} for a in actor_plugin if a
    ], actor_plugin
    results = [e["data"] for e in events if e["event"] == "tool_result"]
    assert len(results) == 1
    output = results[0]["output"]
    assert json.loads(output) == {"registered_for": "user", "called_by": "user"}


@pytest.mark.asyncio
async def test_background_agent_passes_actor(datasette_instance, actor_plugin):
    from datasette_agent.api import start_background_agent

    ds = datasette_instance
    await ds.invoke_startup()
    agent_id = await start_background_agent(ds, {"id": "user"}, "Say hello")
    assert {"id": "user"} in actor_plugin
    task = ds._background_agent_tasks.get(agent_id)
    if task is not None:
        task.cancel()


@pytest.mark.asyncio
async def test_cli_chat_passes_actor(datasette_instance, actor_plugin, capsys):
    from datasette_agent.cli_chat import run_chat

    await run_chat(
        datasette_instance, initial_prompt="hello", actor={"id": "cli-user"}
    )
    assert {"id": "cli-user"} in actor_plugin
