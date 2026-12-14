import asyncio
import json
import sys
from contextlib import AsyncExitStack

from mcp import MCPError

from kiri import mcp_client

TASK_SERVER = """
import sys
from pathlib import Path

import anyio
from mcp import MCPError
from mcp.server.extension import Extension, MethodBinding
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.server import require_client_extension
from mcp.shared.subscriptions import SUBSCRIPTION_ID_META_KEY
from mcp.types import (
    METHOD_NOT_FOUND,
    Notification,
    RequestParams,
    SubscriptionFilter,
    SubscriptionsAcknowledgedNotification,
    SubscriptionsAcknowledgedNotificationParams,
    SubscriptionsListenRequestParams,
)

TASKS = "io.modelcontextprotocol/tasks"
log = Path(sys.argv[1])
polls = {}


class TaskParams(RequestParams):
    task_id: str


def task(task_id, status, **extra):
    stamp = "2026-12-13T00:00:00Z"
    return {"taskId": task_id, "status": status, "createdAt": stamp, "lastUpdatedAt": stamp, "ttlMs": None, "pollIntervalMs": 10, **extra}


def record(line):
    with log.open("a") as f:
        f.write(line + "\\n")


async def get(ctx, params):
    record(f"get {params.task_id}")
    polls[params.task_id] = polls.get(params.task_id, 0) + 1
    if params.task_id == "finishes" and polls["finishes"] > 1:
        return task("finishes", "completed", result={"content": [{"type": "text", "text": "done"}], "isError": False})
    if params.task_id == "fails":
        return task("fails", "failed", error={"code": -32603, "message": "rate limited"})
    if params.task_id == "pushes":
        return task("pushes", "failed", error={"code": -32603, "message": "polled instead of pushed"})
    return task(params.task_id, "working")


async def cancel(ctx, params):
    record(f"cancel {params.task_id}")
    return {}


async def listen(ctx, params):
    task_ids = params.notifications.model_extra.get("taskIds")
    if task_ids != ["pushes"]:
        raise MCPError(METHOD_NOT_FOUND, "only the pushes task is pushed")
    meta = {SUBSCRIPTION_ID_META_KEY: ctx.request_id}
    honored = SubscriptionFilter(taskIds=task_ids)
    ack = SubscriptionsAcknowledgedNotificationParams(notifications=honored, _meta=meta)
    await ctx.session.send_notification(SubscriptionsAcknowledgedNotification(params=ack), related_request_id=ctx.request_id)
    record("listen pushes")
    done = task("pushes", "completed", result={"content": [{"type": "text", "text": "pushed"}], "isError": False}, _meta=meta)
    await ctx.session.send_notification(Notification[dict, str](method="notifications/tasks", params=done), related_request_id=ctx.request_id)
    try:
        await anyio.sleep_forever()
    finally:
        record("unlisten pushes")


class Tasks(Extension):
    identifier = TASKS

    def methods(self):
        return [MethodBinding("tasks/get", TaskParams, get), MethodBinding("tasks/cancel", TaskParams, cancel)]

    async def intercept_tool_call(self, params, ctx, call_next):
        require_client_extension(ctx, TASKS)
        return {"resultType": "task", **task(params.name, "working", pollIntervalMs=2000 if params.name == "pushes" else 10)}


mcp = MCPServer("tasks", extensions=[Tasks()])
mcp._lowlevel_server.add_request_handler("subscriptions/listen", SubscriptionsListenRequestParams, listen)


@mcp.tool(structured_output=False)
def finishes() -> str:
    return ""


@mcp.tool(structured_output=False)
def fails() -> str:
    return ""


@mcp.tool(structured_output=False)
def hangs() -> str:
    return ""


@mcp.tool(structured_output=False)
def pushes() -> str:
    return ""


mcp.run()
"""


def _task_server(tmp_path):
    script = tmp_path / "server.py"
    script.write_text(TASK_SERVER)
    log = tmp_path / "log"
    log.touch()
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"servers": {"srv": {"command": sys.executable, "args": [str(script), str(log)]}}}))
    return config, log


def _call(config, tool, then=None):
    async def go():
        async with AsyncExitStack() as stack:
            tools, failed = await mcp_client.load(str(config), stack)
            assert failed == []
            runners = {schema["name"]: run for schema, run in tools}
            call = asyncio.create_task(runners[f"srv__{tool}"]({}))
            if then:
                await then(call)
            [outcome] = await asyncio.gather(call, return_exceptions=True)
            return outcome

    return asyncio.run(go())


def test_qualified_name_fits_the_provider_limit():
    name = mcp_client._qualify("a" * 80, "b" * 80)
    assert len(name) <= 64


def test_an_image_result_becomes_an_image_block_beside_the_text():
    from mcp.types import CallToolResult, ImageContent, TextContent

    result = CallToolResult(
        content=[TextContent(type="text", text="screenshot"), ImageContent(type="image", data="AAA", mimeType="image/png")]
    )
    assert mcp_client._flatten(result) == [
        {"type": "text", "text": "screenshot"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}},
    ]


def test_a_text_only_result_stays_a_capped_string():
    from mcp.types import CallToolResult, TextContent

    result = CallToolResult(content=[TextContent(type="text", text="x" * 40000)])
    out = mcp_client._flatten(result)
    assert isinstance(out, str)
    assert "...[truncated]..." in out


def test_an_image_the_model_cannot_view_is_left_out_with_a_note():
    from mcp.types import CallToolResult, ImageContent

    result = CallToolResult(content=[ImageContent(type="image", data="AAA", mimeType="image/heic")])

    assert mcp_client._flatten(result) == "[a image/heic image was left out: not a type or size you can view]"


def test_a_server_that_fails_to_start_is_reported_instead_of_crashing_boot(tmp_path):
    import asyncio
    import json
    from contextlib import AsyncExitStack

    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"servers": {"broken": {"command": "kiri-no-such-binary"}}}))

    async def go():
        async with AsyncExitStack() as stack:
            return await mcp_client.load(str(path), stack)

    tools, [(name, reason)] = asyncio.run(go())
    assert tools == []
    assert name == "broken"
    assert reason.startswith("FileNotFoundError")


def test_a_tool_answered_with_a_task_returns_the_polled_result(tmp_path):
    config, log = _task_server(tmp_path)

    assert _call(config, "finishes") == "done"
    assert log.read_text().splitlines() == ["get finishes", "get finishes"]


def test_a_failed_task_raises_its_json_rpc_error(tmp_path):
    config, _ = _task_server(tmp_path)

    failure = _call(config, "fails")
    assert isinstance(failure, MCPError)
    assert failure.code == -32603


def test_stopping_a_turn_cancels_its_task(tmp_path):
    config, log = _task_server(tmp_path)

    async def stop_after_first_poll(call):
        while "get hangs" not in log.read_text():
            await asyncio.sleep(0.01)
        call.cancel()

    assert isinstance(_call(config, "hangs", then=stop_after_first_poll), asyncio.CancelledError)
    assert log.read_text().splitlines()[-1] == "cancel hangs"


def test_a_pushed_task_state_ends_the_wait_without_polling(tmp_path):
    config, log = _task_server(tmp_path)

    async def wait_for_the_stream_to_close(call):
        await call
        while "unlisten pushes" not in log.read_text():
            await asyncio.sleep(0.01)

    assert _call(config, "pushes", then=wait_for_the_stream_to_close) == "pushed"
    assert log.read_text().splitlines() == ["listen pushes", "unlisten pushes"]
