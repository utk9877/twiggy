"""Allergen normalisation must never fail open, and profile inputs must be bounded."""
import pytest

from app import guardrails as G

H = {"accept": "application/json"}


@pytest.mark.parametrize("raw,expected", [
    ("nuts", {"peanut", "tree_nut"}), ("Nut", {"peanut", "tree_nut"}),
    ("peanut allergy", {"peanut"}), ("peanut butter", {"peanut"}), ("groundnuts", {"peanut"}),
    ("walnut", {"tree_nut"}), ("Pistachios", {"tree_nut"}), ("hazelnut", {"tree_nut"}), ("treenut", {"tree_nut"}),
    ("tree_nut", {"tree_nut"}), ("cashew", {"tree_nut"}), ("almonds", {"tree_nut"}),
    ("prawns", {"shellfish"}), ("shrimps", {"shellfish"}), ("crabs", {"shellfish"}), ("lobster", {"shellfish"}),
    ("seafood", {"shellfish"}), ("fish", {"shellfish"}),
    ("soybean", {"soy"}), ("soya", {"soy"}), ("wheat", {"gluten"}), ("gluten-free", {"gluten"}),
    ("milk", {"dairy"}), ("lactose", {"dairy"}), ("Dairy", {"dairy"}), ("eggs", {"egg"}), ("egg", {"egg"}),
])
def test_allergen_aliases(raw, expected):
    assert set(G.normalize_allergens([raw])) == expected


def test_unknown_allergen_is_kept_and_enforced_by_name():
    assert G.normalize_allergens(["Sesame", "peanut"]) == ["sesame", "peanut"]

    class D:
        name, allergens, veg_type = "Sesame Chikki Bar", [], "veg"
    assert "matched by name or ingredients" in G.allergen_violation(["sesame"], D)
    assert G.allergen_violation(["celery"], D) is None


def test_unknown_allergen_accepted_everywhere_and_blocks_dishes(client, make_user, call):
    r = client.post("/api/eval/token", json={"diet": "nonveg", "allergens": ["mustard", "nuts"], "city": "Bengaluru"})
    assert r.status_code == 200
    h = {"authorization": f"Bearer {r.json()['token']}"}
    assert set(client.get("/api/me", headers=h).json()["allergens"]) == {"mustard", "peanut", "tree_nut"}
    assert client.put("/api/me", headers=h, json={"allergens": ["celery"]}).status_code == 200
    from app.db import session_scope
    from app.models import Dish, Restaurant
    from app.commerce import CommerceError
    import pytest
    with session_scope() as s:
        d = s.query(Dish).join(Restaurant).filter(Restaurant.city == "Bengaluru", Restaurant.is_open.is_(True),
                                                  Dish.veg_type == "veg").first()
        word, did = d.name.split()[0].lower(), d.id
    uid = make_user("veg", allergens=[word])
    with pytest.raises(CommerceError) as e:
        call(uid, "add_to_cart", {"dish_id": did})
    assert e.value.code == "ALLERGEN_VIOLATION" and "name or ingredients" in e.value.message
    assert not [x for x in call(uid, "get_menu", {"restaurant_id": d.restaurant_id})["dishes"]
                if x["id"] == did and x["safe_for_you"]]
    assert client.post("/api/groups", headers=h).status_code in (200, 409)


def test_partial_put_keeps_other_fields(client):
    r = client.post("/api/eval/token", json={"diet": "jain", "allergens": ["soy"], "city": "Pune", "budget": 300})
    h = {"authorization": f"Bearer {r.json()['token']}"}
    before = client.get("/api/me", headers=h).json()
    out = client.put("/api/me", headers=h, json={"budget": 450}).json()
    assert out["budget"] == 450
    assert (out["diet"], out["allergens"], out["city"], out["address"]) == \
        (before["diet"], before["allergens"], before["city"], before["address"])
    moved = client.put("/api/me", headers=h, json={"city": "Mumbai"}).json()
    assert moved["city"] == "Mumbai" and "Mumbai" in moved["address"] and moved["diet"] == "jain"
    assert client.put("/api/me", headers=h, json={"budget": None}).json()["budget"] is None


@pytest.mark.parametrize("body", [{"budget": 10**30}, {"budget": 2_000_000}, {"name": "x" * 5000},
                                  {"address": "x" * 5000}])
def test_profile_bounds_give_422_not_500(client, body):
    r = client.post("/api/eval/token", json={"diet": "veg", "allergens": [], "city": "Pune", **body})
    assert r.status_code == 422
    tok = client.post("/api/eval/token", json={"city": "Pune"}).json()["token"]
    assert client.put("/api/me", headers={"authorization": f"Bearer {tok}"}, json=body).status_code == 422
    r = client.post("/api/auth/signup", json={"email": "b@x.test", "password": "secret1", **body})
    assert r.status_code == 422
