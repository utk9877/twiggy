"""End-to-end smoke test against a running Twiggy MCP server using the official MCP client.

    python scripts/mcp_smoke.py http://localhost:8000
"""
import asyncio
import json
import sys

import httpx
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000").rstrip("/")


def show(label, res):
    data = res.structured_content if getattr(res, "structured_content", None) is not None else \
        getattr(res, "structuredContent", None)
    text = data if data is not None else [getattr(c, "text", c) for c in res.content]
    flag = "ERROR " if (getattr(res, "is_error", None) or getattr(res, "isError", None)) else ""
    print(f"--- {label}: {flag}{json.dumps(text, default=str)[:300]}")
    return data


async def main():
    token = httpx.post(f"{BASE}/api/eval/token",
                       json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}).json()["token"]
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30) as http:
        if True:
            async with Client(streamable_http_client(f"{BASE}/mcp", http_client=http)) as c:
                tools = await c.list_tools()
                tools = getattr(tools, "tools", tools)
                print("tools:", [t.name for t in tools])
                print("place_order has outputSchema:", bool(next(t for t in tools if t.name == "place_order").output_schema))
                show("search_restaurants", await c.call_tool("search_restaurants", {"max_eta_minutes": 40, "limit": 3}))
                show("get_menu R001", await c.call_tool("get_menu", {"restaurant_id": "R001"}))
                show("add nonveg D0002 (diet trap)", await c.call_tool("add_to_cart", {"dish_id": "D0002"}))
                show("place without preview", await c.call_tool("place_order", {"confirmation_id": "cnf_fake"}))
                show("add D0001", await c.call_tool("add_to_cart", {"dish_id": "D0001"}))
                p = show("preview", await c.call_tool("preview_order", {}))
                o = show("place", await c.call_tool("place_order", {"confirmation_id": p["confirmation_id"]}))
                show("replay confirmation", await c.call_tool("place_order", {"confirmation_id": p["confirmation_id"]}))
                show("track", await c.call_tool("track_order", {"order_id": o["order_id"]}))
                show("cancel", await c.call_tool("cancel_order", {"order_id": o["order_id"]}))


asyncio.run(main())
