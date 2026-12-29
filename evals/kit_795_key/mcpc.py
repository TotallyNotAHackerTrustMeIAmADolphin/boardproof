"""Call Boardproof's tools in process, as an MCP client does."""
import asyncio
import json
import logging

from mcp import Client

from boardproof import server

logging.disable(logging.INFO)

def run(steps):
    """steps(call) is an async function; call(tool, **args) returns the answer and refuses a failed one."""
    async def main():
        async with Client(server.build_server()) as client:
            for name in ("schematic", "routing", "placement", "verification"):
                await client.call_tool("load_toolset", {"name": name})
            async def call(tool, may_fail=False, **args):
                res = await client.call_tool(tool, args)
                out = res.structured_content
                if out is None:
                    text = "".join(c.text for c in res.content if hasattr(c, "text"))
                    try:
                        out = json.loads(text)
                    except ValueError:
                        out = {"text": text}
                if isinstance(out, dict) and set(out) == {"result"}:
                    out = out["result"]
                bad = res.is_error or (isinstance(out, dict) and (out.get("ok") is False or out.get("error") or out.get("status") in ("blocked", "refused", "error")))
                if bad and not may_fail:
                    raise SystemExit(f"{tool} failed: {json.dumps(out)[:2000]}")
                return out
            return await steps(call)
    return asyncio.run(main())
