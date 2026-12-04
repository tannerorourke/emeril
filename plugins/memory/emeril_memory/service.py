"""Memory MCP service: the six memory tools over streamable HTTP on 127.0.0.1, embedder loaded once.
Also serves the hook routes (POST /hook/<event>, see hooks.py) and runs the summary thread (summary.py).

Used by: the emeril-memory systemd user unit (scripts/service.py install|start|stop|status), or by hand
  python3 -m emeril_memory.service        (cwd: the memory plugin directory)
Address: profile key engine_url; the service binds 127.0.0.1 on its port. Endpoint: <engine_url>/mcp
Requests are validated against memory.schema.json; responses are not (tests do that).
Writes hold the store lock; the read tools (UNLOCKED) do not, so a recall never waits on another call.
At start it writes the lines of <memory_dir>/inbox.md (the saves made while it was down) and renames the file.
Each call logs '<tool> <ms> ms' to stdout.
"""
import json
import time
from pathlib import Path
from urllib.parse import urlparse

import anyio
import mcp_types as types
import uvicorn
from mcp.server.lowlevel.server import Server

from emeril_memory import contract, hooks, peek, recall, schemas, sessions, summary, write
from emeril_memory.store import Store

HANDLERS = {
    "memory_open": lambda s, r: (sessions.open_session(s, r), None),
    "memory_recall": lambda s, r: (recall.recall(s, r), None),
    "memory_peek": lambda s, r: (peek.memory_peek(s, r), None),
    "memory_write": write.write,
    "memory_suppress": write.suppress,
    "memory_close": sessions.close,
}
UNLOCKED = {"memory_recall", "memory_peek"}
REQUESTS = {t: schemas.validator(f"{t}_request") for t in schemas.TOOLS}
DESCRIPTIONS = {
    "memory_recall": "Search the user's long-term memory with your own cue when the recalled block is empty or misses "
                     "what the task needs, and before asking the user for context. Returns labelled items.",
    "memory_peek": "Get the cheapest stored representation of a note by path (summary, gist, chunk) before reading "
                   "the whole file.",
    "memory_suppress": "Drop an item and label why: intrusive (off-topic), obstructive (reopens something settled), "
                       "outdated (was true, has ended), wrong (never true). The last two close a stored memory for good; "
                       "a note from a file is dropped for the session.",
    "memory_write": "Save one memory. Pass `note` with its text in the user's words, its kind, and who asserted it; "
                    "add the reason, the user's exact words as evidence, a scope, an end date, or the id it replaces "
                    "when they apply.",
    "memory_open": "Return the session prefix. The session hooks call this in Claude Code.",
    "memory_close": "Close a session and queue its summary. The session hooks call this in Claude Code.",
}
LISTING = types.ListToolsResult(tools=[
    types.Tool(name=t, description=DESCRIPTIONS[t], inputSchema=schemas.input_schema(t)) for t in schemas.TOOLS
])


def build(store):
    async def list_tools(ctx, params):
        return LISTING

    async def call_tool(ctx, params):
        name, args = params.name, params.arguments or {}
        errors = list(REQUESTS[name].iter_errors(args))
        # -- a malformed record is memory_write's own answer, not a protocol error
        if errors and not (name == "memory_write" and all(e.absolute_path and e.absolute_path[0] == "record"
                                                          for e in errors)):
            return types.CallToolResult(content=[types.TextContent(text="; ".join(e.message for e in errors))],
                                        isError=True)
        t0 = time.perf_counter()

        def run():
            if name in UNLOCKED:
                return HANDLERS[name](store, args)
            with store.lock:
                return HANDLERS[name](store, args)

        result, note = await anyio.to_thread.run_sync(run)
        print(f"{name} {(time.perf_counter() - t0) * 1000:.1f} ms", flush=True)
        return types.CallToolResult(content=[types.TextContent(text=note or json.dumps(result))],
                                    structuredContent=result)

    return Server("emeril-memory", version="0.1.0", instructions=contract.TEXT, on_list_tools=list_tools, on_call_tool=call_tool)


def main():
    store = Store()
    with store.lock:
        drained = write.drain_inbox(store, Path(store.prof["memory_dir"]) / "inbox.md")
    if drained:
        print(f"inbox: {drained} saved", flush=True)
    # -- warm the gist vectors and index pages so the first real recall is not the cold one
    recall.rank(store, "warm up")
    port = urlparse(store.prof["engine_url"]).port
    summary.start(store)
    app = build(store).streamable_http_app(stateless_http=True, json_response=True, host="127.0.0.1",
                                           custom_starlette_routes=hooks.routes(store))
    print(f"emeril-memory listening on 127.0.0.1:{port}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
