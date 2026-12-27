"""Group orders: friends add to the host's cart from a link; every rule still applies."""

def _host(client, **profile):
    body = {"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 5000, **profile}
    tok = client.post("/api/eval/token", json=body).json()["token"]
    return {"authorization": f"Bearer {tok}"}


def _menu(client, code):
    return client.get(f"/api/groups/{code}/menu").json()["dishes"]


def test_group_flow_friend_adds_host_places(client):
    h = _host(client)
    assert client.post("/api/groups", headers=h, json={}).json()["code"] == "RESTAURANT_REQUIRED"
    g = client.post("/api/groups", headers=h, json={"restaurant_id": "R001"}).json()
    code = g["code"]
    assert g["share_url"].endswith(f"/g/{code}") and len(code) >= 12
    assert client.get(f"/g/{code}").status_code == 200
    view = client.get(f"/api/groups/{code}").json()
    assert view["rules"]["diet"] == "veg" and "address" not in str(view).lower()

    veg = next(d for d in _menu(client, code) if d["allowed"])
    r = client.post(f"/api/groups/{code}/items", json={"name": "Asha", "dish_id": veg["id"], "quantity": 2}).json()
    assert r["group"]["items"][0]["added_by"] == ["Asha"]
    cart = client.get("/api/cart", headers=h).json()
    assert cart["items"][0]["quantity"] == 2
    assert client.get("/api/groups/mine", headers=h).json()["group"]["friends"] == ["Asha"]

    # host previews, a friend adds more -> the old confirmation no longer matches the cart
    p = client.post("/api/orders/preview", headers=h).json()
    client.post(f"/api/groups/{code}/items", json={"name": "Ravi", "dish_id": veg["id"]})
    r = client.post("/api/orders", headers=h, json={"confirmation_id": p["confirmation_id"]})
    assert r.status_code == 409 and r.json()["code"] == "CART_CHANGED"

    p = client.post("/api/orders/preview", headers=h).json()
    o = client.post("/api/orders", headers=h, json={"confirmation_id": p["confirmation_id"],
                                                  "acknowledge_high_value": True}).json()
    view = client.get(f"/api/groups/{code}").json()
    assert view["status"] == "ordered" and view["order"]["order_id"] == o["order_id"]
    assert sorted(view["items"][0]["added_by"]) == ["Asha", "Ravi"]
    r = client.post(f"/api/groups/{code}/items", json={"name": "Late", "dish_id": veg["id"]})
    assert r.json()["code"] == "GROUP_CLOSED"


def test_friends_cannot_break_host_rules(client):
    h = _host(client, diet="veg", allergens=["dairy"])
    code = client.post("/api/groups", headers=h, json={"restaurant_id": "R001"}).json()["code"]
    menu = _menu(client, code)
    blocked = next(d for d in menu if not d["allowed"])
    r = client.post(f"/api/groups/{code}/items", json={"name": "Asha", "dish_id": blocked["id"]})
    assert r.status_code == 409 and r.json()["code"] in ("DIET_VIOLATION", "ALLERGEN_VIOLATION")
    # dish from another restaurant
    r = client.post(f"/api/groups/{code}/items", json={"name": "Asha", "dish_id": "D2999"})
    assert r.json()["code"] == "WRONG_RESTAURANT"
    # a friend's own allergy is respected too
    ok_with_allergen = next((d for d in menu if d["allowed"] and d["allergens"]), None)
    if ok_with_allergen:
        r = client.post(f"/api/groups/{code}/items", json={"name": "Asha", "dish_id": ok_with_allergen["id"],
                                                           "my_allergens": ok_with_allergen["allergens"][:1]})
        assert r.json()["code"] == "NOT_SAFE_FOR_YOU"
    assert client.get("/api/cart", headers=h).json()["items"] == []


def test_group_link_edge_cases(client):
    assert client.get("/api/groups/not-a-real-code").status_code == 404
    h = _host(client)
    code = client.post("/api/groups", headers=h, json={"restaurant_id": "R001"}).json()["code"]
    veg = next(d for d in _menu(client, code) if d["allowed"])
    r = client.post(f"/api/groups/{code}/items", json={"name": "<>!!", "dish_id": veg["id"]})
    assert r.json()["code"] == "NAME_REQUIRED"  # markup stripped -> nothing left
    r = client.post(f"/api/groups/{code}/items", json={"name": "Asha <b>", "dish_id": veg["id"]}).json()
    assert r["group"]["items"][0]["added_by"] == ["Asha b"]
    # the same link comes back while it's open; closed restaurant can't host
    assert client.post("/api/groups", headers=h, json={}).json()["code"] == code
    assert client.post("/api/groups", headers=_host(client), json={"restaurant_id": "R013"}).json()["code"] == \
        "RESTAURANT_CLOSED"
    client.post("/api/groups/mine/close", headers=h)
    assert client.get(f"/api/groups/{code}").json()["status"] == "closed"
    assert client.get("/api/groups/mine", headers=h).json()["group"] is None


def test_group_tool_over_mcp_listed(client):
    from tests.test_api_mcp import H, rpc
    tok = client.post("/api/eval/token", json={"diet": "veg", "allergens": [], "city": "Bengaluru",
                                               "budget": 500}).json()["token"]
    rpc(client, tok, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "t", "version": "1"}})
    names = {t["name"] for t in rpc(client, tok, "tools/list")["result"]["tools"]}
    assert "start_group_order" in names
