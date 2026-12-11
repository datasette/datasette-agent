from pluggy import HookspecMarker

hookspec = HookspecMarker("datasette")


@hookspec
def register_agent_tools(datasette, actor):
    """Return a list of AgentTool instances, or an awaitable function returning that list

    actor is the actor the tools are being assembled for, or None when
    there is no actor (for example ``datasette agent tools``).
    Implementations that do not need it can omit the argument."""


@hookspec
def register_agent_reference_types(datasette):
    "Return a list of ReferenceType instances, or an awaitable function returning that list"
