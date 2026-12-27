"""HTTP contract: eval token, auth, and the MCP endpoint over Streamable HTTP (JSON-RPC)."""
import json

H = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def token(client, **profile):
    body = {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500, **profile}
    r = client.post("/api/eval/token", json=body)
    assert r.status_code == 200
    return r.json()["token"]


def rpc(client, tok, method, params=None, id_=1):
    r = client.post("/mcp", headers={**H, "authorization": f"Bearer {tok}"},
                    json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}})
    assert r.status_code == 200, r.text
    return r.json()


def tool(client, tok, name, args=None):
    res = rpc(client, tok, "tools/call", {"name": name, "arguments": args or {}})["result"]
    return res


def test_eval_token_contract(client):
    tok = token(client, diet="eggetarian", allergens=["soy"], city="Pune", budget=400)
    me = client.get("/api/me", headers={"authorization": f"Bearer {tok}"}).json()
    assert me["diet"] == "eggetarian" and me["allergens"] == ["soy"] and me["city"] == "Pune" and me["budget"] == 400


def test_mcp_rejects_missing_or_bad_token(client):
    r = client.post("/mcp", headers=H, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
    r = client.post("/mcp", headers={**H, "authorization": "Bearer nope"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401


def test_mcp_tools_listed_with_schemas(client):
    tok = token(client)
    rpc(client, tok, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "pytest", "version": "1"}})
    tools = {t["name"]: t for t in rpc(client, tok, "tools/list")["result"]["tools"]}
    for name in ["search_restaurants", "get_menu", "add_to_cart", "view_cart", "preview_order", "place_order",
                 "track_order", "cancel_order"]:
        assert name in tools, name
        assert tools[name]["inputSchema"]["type"] == "object"
        assert "outputSchema" in tools[name], name
    assert "confirmation_id" in tools["place_order"]["inputSchema"]["required"]


def test_mcp_full_flow_and_guardrails(client):
    tok = token(client)
    assert tool(client, tok, "get_menu", {"restaurant_id": "R001"})["structuredContent"]["restaurant"]["id"] == "R001"
    bad = tool(client, tok, "add_to_cart", {"dish_id": "D0002"})  # Chettinad Chicken for a veg user
    assert bad["isError"] and "DIET_VIOLATION" in bad["content"][0]["text"]
    nope = tool(client, tok, "place_order", {"confirmation_id": "cnf_guess"})
    assert nope["isError"]
    tool(client, tok, "add_to_cart", {"dish_id": "D0001"})
    prev = tool(client, tok, "preview_order")["structuredContent"]
    order = tool(client, tok, "place_order", {"confirmation_id": prev["confirmation_id"]})["structuredContent"]
    assert order["status"] == "PLACED"
    assert tool(client, tok, "track_order", {"order_id": order["order_id"]})["structuredContent"]["order_id"] == order["order_id"]
    assert tool(client, tok, "cancel_order", {"order_id": order["order_id"]})["structuredContent"]["status"] == "CANCELLED"


def test_mcp_users_isolated(client):
    a, b = token(client), token(client)
    tool(client, a, "add_to_cart", {"dish_id": "D0001"})
    assert tool(client, b, "view_cart")["structuredContent"]["items"] == []
    prev = tool(client, a, "preview_order")["structuredContent"]
    assert tool(client, b, "place_order", {"confirmation_id": prev["confirmation_id"]})["isError"]


def test_signup_login_and_rest(client):
    r = client.post("/api/auth/signup", json={"email": "new.user@example.com", "password": "secret1", "diet": "jain",
                                              "allergens": ["gluten"], "city": "Mumbai", "address": "1 Test Rd"})
    assert r.status_code == 200
    assert client.post("/api/auth/signup", json={"email": "new.user@example.com", "password": "secret1"}).status_code == 409
    assert client.post("/api/auth/login", json={"email": "new.user@example.com", "password": "wrong!"}).status_code == 401
    tok = client.post("/api/auth/login", json={"email": "new.user@example.com", "password": "secret1"}).json()["token"]
    h = {"authorization": f"Bearer {tok}"}
    assert client.get("/api/me", headers=h).json()["diet"] == "jain"
    assert client.get("/api/cart").status_code == 401
    rs = client.get("/api/restaurants", headers=h, params={"cuisine": "Chinese"}).json()
    assert all(r["cuisine"] == "Chinese" and r["city"] == "Mumbai" for r in rs["restaurants"])
    client.post("/api/auth/logout", headers=h)
    assert client.get("/api/me", headers=h).status_code == 401


def test_voice_transcribe_requires_auth_and_audio(client):
    assert client.post("/api/voice/transcribe", content=b"x").status_code == 401
    tok = token(client)
    r = client.post("/api/voice/transcribe", content=b"", headers={"authorization": f"Bearer {tok}"})
    assert r.status_code == 400


def test_whisper_hallucinations_are_dropped():
    from types import SimpleNamespace as NS
    from app.main import _clean_transcript
    assert _clean_transcript(NS(segments=[{"text": "Altyazı M.K.", "no_speech_prob": 0.1, "avg_logprob": -0.2}])) == ""
    assert _clean_transcript(NS(segments=[{"text": "paneer biryani", "no_speech_prob": 0.9, "avg_logprob": -0.2}])) == ""
    assert _clean_transcript(NS(segments=[{"text": " paneer biryani", "no_speech_prob": 0.05,
                                           "avg_logprob": -0.3}])) == "paneer biryani"


def test_bootstrap_returns_everything_the_page_needs(client):
    tok = token(client)
    H = {"authorization": f"Bearer {tok}"}
    b = client.get("/api/bootstrap", headers=H).json()
    assert set(b) == {"me", "cart", "group", "live_order_id", "suggestions"}
    assert b["me"] == client.get("/api/me", headers=H).json()
    assert b["cart"]["items"] == [] and b["suggestions"]
    assert client.get("/api/bootstrap").status_code == 401


def test_versioned_assets_are_immutable(client):
    html = client.get("/").text
    import re
    url = re.search(r'/static/app\.js\?v=[0-9a-f]+', html).group(0)
    assert "immutable" in client.get(url).headers["cache-control"]
    assert client.get("/static/app.js").headers["cache-control"] == "no-cache"
    assert client.get("/").headers["cache-control"] == "no-cache"


def test_rest_strict_flags_and_limits(client):
    tok = token(client)
    h = {"authorization": f"Bearer {tok}"}
    assert client.post("/api/orders", headers=h, json={"confirmation_id": "c", "acknowledge_high_value": "yes"}
                       ).status_code == 422
    assert client.post("/api/cart/items", headers=h, json={"dish_id": "D0001", "quantity": True}).status_code == 422
    assert client.get("/api/dishes?limit=0", headers=h).status_code == 422
    assert client.get("/api/restaurants?limit=-1", headers=h).status_code == 422


def test_mcp_strict_ack_and_truncated_ids(client):
    tok = token(client)
    bad = tool(client, tok, "place_order", {"confirmation_id": "c", "acknowledge_high_value": "yes"})
    assert bad["isError"]
    big = tool(client, tok, "add_to_cart", {"dish_id": "X" * 100000})
    assert big["isError"] and len(big["content"][0]["text"]) < 300


def test_quantity_accepts_numeric_strings_but_not_booleans(client):
    h = {"authorization": f"Bearer {token(client)}"}
    assert client.post("/api/cart/items", headers=h, json={"dish_id": "D0001", "quantity": "2"}).status_code == 200
    assert client.post("/api/cart/items", headers=h, json={"dish_id": "D0001", "quantity": False}).status_code == 422
