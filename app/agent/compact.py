"""Token budget helpers: compact tool schemas and tool results before they reach the LLM.
The MCP server still returns the full typed objects; only the agent's view is trimmed."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone


_BOUNDS = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength", "pattern",
           "minItems", "maxItems")


def compact_schema(schema: dict) -> dict:
    """anyOf[X, null] -> type [X, null], drop titles/defaults. Saves ~40% of tool-spec tokens."""
    s = copy.deepcopy(schema)

    def walk(node):
        if isinstance(node, dict):
            if "anyOf" in node:
                opts = [o for o in node["anyOf"] if o.get("type") != "null"]
                nullable = len(opts) < len(node["anyOf"])
                if len(opts) == 1 and isinstance(opts[0].get("type"), str):
                    rest = {k: v for k, v in node.items() if k != "anyOf"}
                    merged = {**opts[0], **rest}
                    if nullable:  # keep null allowed: models send null for unused optionals, Groq validates strictly
                        merged["type"] = [opts[0]["type"], "null"]
                    node.clear()
                    node.update(merged)
            node.pop("title", None)
            node.pop("default", None)
            if "type" in node:
                # Groq rejects a whole tool call when one value breaks a bound (min_spice: 0 vs minimum 1),
                # failing the turn. The server validates every value anyway, so the agent's copy drops the bounds.
                for k in _BOUNDS:
                    node.pop(k, None)
            for v in list(node.values()):
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(s)
    return s


def _ist(ts: str | None) -> str | None:
    if not ts:
        return None
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return (dt.astimezone(timezone.utc) + timedelta(hours=5, minutes=30)).strftime("%H:%M IST")


def _dish(d: dict) -> dict:
    out = {"id": d["id"], "name": d["name"], "rest": d["restaurant_name"], "price": d["price"],
           "spice": d["spice_level"], "eta": d["eta_minutes"], "rating": d["rating"]}
    if not d.get("safe_for_you", True):
        out["UNSAFE"] = d.get("blocked_reason")
    return out


def _cart(c: dict) -> dict:
    multi = len(c.get("restaurants") or []) > 1
    return {"restaurant": c.get("restaurant_name"), "items": [
        {"id": i["dish_id"], "name": i["name"], "qty": i["quantity"], "line_total": i["line_total"],
         "spice": i["spice_level"], **({"rest": i.get("restaurant_name")} if multi else {})}
        for i in c.get("items", [])],
        "total": c.get("total"), "eta": c.get("eta_minutes"), "warnings": c.get("warnings") or None}


def _rest(r: dict) -> dict:
    out = {"id": r["id"], "name": r["name"], "cuisine": r["cuisine"], "rating": r["rating"], "eta": r["eta_minutes"],
           "open": r["is_open"], "cheapest_ok": r["cheapest_matching_price"],
           "ok_dishes": r["dishes_matching_your_profile"], "desc": r["description"]}
    return out


def _order(o: dict) -> dict:
    return {"order_id": o["order_id"], "status": o["status"], "restaurant": o["restaurant_name"],
            "items": [f"{i['quantity']} x {i['name']}" for i in o["items"]], "total": o["total"],
            "eta_minutes": o["eta_minutes"], "estimated_delivery": _ist(o.get("estimated_delivery_at")),
            "deliver_to": o["deliver_to"], "can_cancel": o["can_cancel"],
            "cancellation": o.get("cancellation_policy") or None, "message": o.get("message") or None,
            **({"other_orders": o["other_orders"]} if o.get("other_orders") else {})}


def for_llm(name: str, data: dict) -> dict:
    if name == "search_dishes":
        out = {"count": data["count"], "hidden_unsafe": data["hidden_unsafe_count"],
               "dishes": [_dish(d) for d in data["dishes"][:8]]}
        if data.get("note"):
            out["note"] = data["note"]
        return out
    if name == "search_restaurants":
        return {"city": data["city"], "restaurants": [_rest(r) for r in data["restaurants"][:8]]}
    if name == "get_menu":
        safe = [d for d in data["dishes"] if d["safe_for_you"]]
        unsafe = [f"{d['id']} {d['name']}: {d['blocked_reason']}" for d in data["dishes"] if not d["safe_for_you"]]
        return {"restaurant": _rest(data["restaurant"]), "safe_dishes": [_dish(d) for d in safe[:15]],
                "unsafe_count": len(unsafe), "note": data["note"]}
    if name in ("add_to_cart", "update_cart_item", "clear_cart"):
        return {"message": data["message"], "cart": _cart(data["cart"])}
    if name == "view_cart":
        return _cart(data)
    if name == "preview_order":
        return {"confirmation_id": data["confirmation_id"], "cart": _cart(data["cart"]),
                "deliver_to": data["deliver_to"], "requires_extra_confirmation": data["requires_extra_confirmation"],
                "extra_confirmation_reasons": data["extra_confirmation_reasons"] or None,
                "cancellation": data.get("cancellation_policy") or None,
                "instructions": data["instructions"]}
    if name in ("place_order", "track_order", "cancel_order"):
        return _order(data)
    return data
