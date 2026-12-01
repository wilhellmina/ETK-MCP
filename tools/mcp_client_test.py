"""Start the server over stdio like an MCP client would, list its tools and call a few.

    uv run python tools/mcp_client_test.py
"""

import asyncio
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main() -> None:
    params = StdioServerParameters(command=sys.executable, args=["-m", "etk_mcp.server"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as s:
            init = await s.initialize()
            print("server:", init.server_info.name)
            tools = await s.list_tools()
            print("tools:", ", ".join(t.name for t in tools.tools))
            calls = [
                ("decode_vin", {"vin": "WBAAV51060FZ00217", "lang": "ja"}),
                ("fluid_capacities", {"series": "E46", "query": "330i"}),
                ("get_diagram", {"btnr": "11_2201", "mospid": 47644, "lang": "ja"}),
                ("part_info", {"part_number": "11427512300"}),
                ("get_diagram_image", {"btnr": "11_2201"}),
                ("sql_query", {"query": "DELETE FROM w_teil"}),
            ]
            for name, args in calls:
                r = await s.call_tool(name, args)
                print(f"\n===== {name} {args} error={r.is_error}")
                for c in r.content:
                    if c.type == "text":
                        print(c.text[:1500])
                    else:
                        print(f"<{c.type} {getattr(c, 'mime_type', '')} {len(getattr(c, 'data', ''))} b64 chars>")


sys.stdout.reconfigure(encoding="utf-8")
asyncio.run(main())
