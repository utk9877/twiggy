"""Group orders: friends add dishes to the host's cart from a shared link.

Design: a friend's dish goes into the *host's* cart through commerce.add_to_cart, so every existing
rule still applies unchanged: the host's diet and allergens, closed restaurants, quantity limits.
The host's cart may also hold dishes from other restaurants; the group page shows only the group's. Only the host can preview and place the order, and because the confirmation id
is bound to a cart fingerprint, a friend adding a dish after the host's preview voids that preview
(CART_CHANGED). Friends can optionally state their own allergens/diet, which are checked too.

Friend names are shown only in the web UI; they never reach the LLM (they are untrusted text)."""
from __future__ import annotations

import re
import secrets
import threading
from collections import defaultdict
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import commerce as C
from app import guardrails as G
from app.config import GROUP_MAX_GUEST_ITEMS, GROUP_TTL_HOURS, PUBLIC_BASE_URL
from app.models import Dish, GroupContribution, GroupOrder, Order, User
from app.schemas import GroupStarted

DIET_LABEL = {"veg": "Vegetarian", "jain": "Jain", "eggetarian": "Eggetarian", "nonveg": "No diet restriction"}


def share_url(code: str) -> str:
    return f"{PUBLIC_BASE_URL}/g/{code}"


def _host_name(u: User) -> str:
    return (u.name or "").strip().split(" ")[0][:20] or "Your friend"


def clean_name(name: str | None) -> str:
    n = re.sub(r"[^\w .'-]", "", (name or ""), flags=re.UNICODE)
    n = re.sub(r"\s+", " ", n).strip()[:30]
    if not n:
        raise C.CommerceError("NAME_REQUIRED", "Tell your friend who you are: enter a name (up to 30 characters).")
    return n


def active_group(s: Session, user: User) -> GroupOrder | None:
    g = s.scalar(select(GroupOrder).where(GroupOrder.host_id == user.id, GroupOrder.status == "open")
                 .order_by(GroupOrder.created_at.desc()))
    if g and C._aware(g.expires_at) < C._now():
        g.status = "closed"
        s.flush()
        return None
    return g


_start_lock = threading.Lock()  # single-process deploy


def start_group_order(s: Session, user: User, restaurant_id: str | None = None) -> GroupStarted:
    rows = C._cart_rows(s, user)
    in_cart = {c.dish.restaurant_id: c.dish.restaurant for c in rows}
    if restaurant_id:
        r = C._get_restaurant(s, restaurant_id.strip().upper())
    elif len(in_cart) == 1:
        r = next(iter(in_cart.values()))
    elif in_cart:
        raise C.CommerceError("RESTAURANT_REQUIRED", "Your cart has dishes from several restaurants: pass the "
                                                     "restaurant_id friends should order from.")
    else:
        raise C.CommerceError("RESTAURANT_REQUIRED", "Pick a restaurant first (pass restaurant_id) or add a dish, "
                                                     "so friends know where they're ordering from.")
    if not r.is_open:
        raise C.CommerceError("RESTAURANT_CLOSED", f"{r.name} ({r.id}) is closed and cannot take orders.")
    with _start_lock:  # a double click sends two requests at once: one must see the other's group
        g = active_group(s, user)
        if g and g.restaurant_id != r.id:
            g.status = "closed"
            g = None
        if g is None:
            now = C._now()
            g = GroupOrder(id=secrets.token_urlsafe(9), host_id=user.id, restaurant_id=r.id, created_at=now,
                           expires_at=now + timedelta(hours=GROUP_TTL_HOURS))
            s.add(g)
            s.commit()  # visible to the next caller before the lock is released
    return GroupStarted(code=g.id, share_url=share_url(g.id), restaurant_id=r.id, restaurant_name=r.name,
                        expires_at=g.expires_at,
                        message=f"Group order started at {r.name}. Share {share_url(g.id)} with friends: they add "
                                f"dishes (checked against your diet and allergies), then you preview and place it.")


def close_group(s: Session, user: User) -> dict:
    g = active_group(s, user)
    if g:
        g.status = "closed"
        s.flush()
    return {"closed": bool(g)}


def mark_ordered(s: Session, user: User, order: Order) -> None:
    """Called by place_order: the open group (if any) now points at the placed order."""
    g = active_group(s, user)
    if g and g.restaurant_id == order.restaurant_id:
        g.status, g.order_id = "ordered", order.id


def _get(s: Session, code: str) -> GroupOrder:
    g = s.get(GroupOrder, (code or "").strip())
    if g is None:
        raise C.CommerceError("GROUP_NOT_FOUND", "This group order link is not valid.")
    if g.status == "open" and C._aware(g.expires_at) < C._now():
        g.status = "closed"
        s.flush()
    return g


def _attribution(g: GroupOrder, items: list[dict]) -> list[dict]:
    guest = defaultdict(lambda: defaultdict(int))
    for c in g.contributions:
        guest[c.dish_id][c.name] += c.quantity
    out = []
    for it in items:
        names = dict(guest.get(it["dish_id"], {}))
        host_qty = it["quantity"] - sum(names.values())
        by = ([f"{_host_name(g.host)} (host)"] if host_qty > 0 else []) + list(names)
        out.append({**it, "added_by": by})
    return out


def group_view(s: Session, code: str) -> dict:
    """Public view for anyone with the link: no address, email or phone; just what friends need."""
    g = _get(s, code)
    host, r = g.host, g.restaurant
    view = {"code": g.id, "status": g.status, "expires_at": g.expires_at.isoformat(), "host_name": _host_name(host),
            "restaurant": {"id": r.id, "name": r.name, "cuisine": r.cuisine, "city": r.city, "rating": r.rating,
                           "is_open": r.is_open},
            "rules": {"diet": host.diet, "diet_label": DIET_LABEL.get(host.diet, host.diet),
                      "allergens": list(host.allergens or [])},
            "items": [], "total": 0, "order": None}
    if g.status == "ordered" and g.order_id:
        o = s.get(Order, g.order_id)
        if o:
            C.advance_order(o)
            items = [{"dish_id": i.dish_id, "name": i.name, "unit_price": i.unit_price, "quantity": i.quantity,
                      "line_total": i.unit_price * i.quantity} for i in o.items]
            view.update(items=_attribution(g, items), total=o.total,
                        order={"order_id": o.id, "status": o.status, "eta_minutes": o.eta_minutes})
        return view
    if g.status == "open":
        cart = C.view_cart(s, host)
        items = [{"dish_id": i.dish_id, "name": i.name, "unit_price": i.unit_price, "quantity": i.quantity,
                  "line_total": i.line_total} for i in cart.items if i.restaurant_id == g.restaurant_id]
        view.update(items=_attribution(g, items), total=sum(i["line_total"] for i in items))
    return view


def group_menu(s: Session, code: str) -> dict:
    g = _get(s, code)
    menu = C.get_menu(s, g.host, g.restaurant_id)
    return {"restaurant": {"id": menu.restaurant.id, "name": menu.restaurant.name},
            "dishes": [{"id": d.id, "name": d.name, "price": d.price, "veg_type": d.veg_type,
                        "spice_level": d.spice_level, "allergens": d.allergens, "allowed": d.safe_for_you,
                        "blocked_reason": d.blocked_reason} for d in menu.dishes]}


def guest_add(s: Session, code: str, name: str | None, dish_id: str, quantity: int = 1,
              my_allergens: list[str] | None = None, my_diet: str | None = None) -> dict:
    g = _get(s, code)
    if g.status != "open":
        raise C.CommerceError("GROUP_CLOSED", "This group order is closed"
                              + (" because the order was placed." if g.status == "ordered" else "."))
    who = clean_name(name)
    dish = s.get(Dish, (dish_id or "").strip().upper())
    if dish is None:
        raise C.CommerceError("DISH_NOT_FOUND", f"No dish with id {C._short(dish_id)!r}")
    if dish.restaurant_id != g.restaurant_id:
        raise C.CommerceError("WRONG_RESTAURANT", f"This group order is from {g.restaurant.name}; pick a dish from "
                                                  f"its menu.")
    if sum(c.quantity for c in g.contributions) + quantity > GROUP_MAX_GUEST_ITEMS:
        raise C.CommerceError("GROUP_FULL", f"Friends can add at most {GROUP_MAX_GUEST_ITEMS} items in total.")
    # the friend's own needs (optional), on top of the host's rules enforced by add_to_cart
    reason = (G.allergen_violation(G.normalize_allergens(my_allergens or []), dish)
              or (G.diet_violation(G.normalize_diet(my_diet), dish) if my_diet else None))
    if reason:
        raise C.CommerceError("NOT_SAFE_FOR_YOU", reason.replace("your ", "your own ", 1))
    C.add_to_cart(s, g.host, dish.id, quantity)  # host's diet/allergens, closed, quantity limits
    s.add(GroupContribution(group_id=g.id, name=who, dish_id=dish.id, quantity=quantity))
    s.flush()
    s.refresh(g)
    return {"message": f"{who} added {quantity} × {dish.name}", "group": group_view(s, code)}


def host_view(s: Session, user: User) -> dict | None:
    g = active_group(s, user)
    if g is None:
        return None
    v = group_view(s, g.id)
    v["share_url"] = share_url(g.id)
    v["friends"] = sorted({c.name for c in g.contributions})
    return v
