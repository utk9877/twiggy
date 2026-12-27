"""Fast paths: turns that code can answer exactly, with no LLM call.

"yes" to a pending preview, "place the order", "track my order", "cancel my order", "show my cart": the right tool
and its arguments are certain, and the reply is a summary of the tool result. Running them in code takes
milliseconds instead of two LLM calls (and, on Groq's free tier, often a long rate-limit wait). They go through
the same executor and policy gate as the model's tool calls, so every rule still applies, and they are written into
the conversation history, so the model knows what happened in later turns.

Only a whole message that matches one of these phrasings takes a fast path; anything else goes to the model.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

_ID = r"(ORD-[A-F0-9]{8})"
_PLEASE = r"(?:\s+(?:please|pls|now|na|yaar))*[\s.!?]*$"
CHECKOUT = re.compile(
    r"^\s*(?:ok(?:ay)?,?\s+|please\s+|go\s+ahead\s+and\s+)?"
    r"(?:(?:place|confirm|review|complete|proceed\s+with|finali[sz]e)\s+(?:my\s+|the\s+|this\s+)?(?:order|cart)"
    r"|check\s*out|checkout|order\s+now|review\s+my\s+cart\s+and\s+place\s+the\s+order"
    r"|review\s+my\s+cart\s+and\s+show\s+me\s+the\s+order\s+preview\b.*)" + _PLEASE, re.I | re.S)
TRACK = re.compile(
    r"^\s*(?:please\s+)?(?:track|where(?:'?s|\s+is)|status\s+of|show)\s+(?:my\s+|the\s+)?(?:latest\s+|last\s+)?"
    r"(?:order|food|delivery)(?:\s+status)?(?:\s+" + _ID + r")?" + _PLEASE
    + r"|^\s*(?:track\s+)?" + _ID + _PLEASE
    + r"|^\s*(?:order\s+status|mera\s+order\s+(?:kahan|kaha)\s+(?:hai|h)|order\s+kahan\s+(?:hai|pahuncha))" + _PLEASE,
    re.I)
CANCEL = re.compile(
    r"^\s*(?:please\s+)?cancel\s+(?:my\s+|the\s+|this\s+)?(?:latest\s+|last\s+)?order(?:\s+" + _ID + r")?" + _PLEASE
    + r"|^\s*cancel\s+" + _ID + _PLEASE, re.I)
_BARE_NO = re.compile(r"^\s*(?:no(?:pe)?(?:\s+thanks?)?|nah|nahi|nahin|stop|wait|ruk|mat\s+karo|not\s+now|"
                      r"don'?t(?:\s+place)?(?:\s+(?:it|the\s+order))?|cancel(?:\s+(?:it|the\s+order|my\s+order))?)"
                      r"(?:\s+(?:please|pls|yaar))?[\s.!]*$", re.I)
REVIEW_BUTTON = "review my cart and show me the order preview"
CART = re.compile(r"^\s*(?:show|view|see|open|what'?s\s+in)\s+(?:me\s+)?(?:my\s+|the\s+)?cart" + _PLEASE, re.I)


def _id(m: re.Match | None) -> str | None:
    return next((g.upper() for g in (m.groups() if m else ()) if g), None)


def plan(text: str, *, pending: bool, was_negative: bool) -> tuple[str, dict] | None:
    """(tool, args) for a fast path, ('none', {'reply': ...}) for a fixed reply, or None for the LLM."""
    t = text.strip()
    if t.lower().startswith(REVIEW_BUTTON):  # the cart panel's "Review & order" button
        return ("preview_order", {}) if not was_negative else None
    if len(t) > 140:
        return None
    if was_negative:
        if not _BARE_NO.match(t):
            return None  # "no, add a coke": the preview is already dropped; the model handles the edit
        return "none", {"reply": "Okay, I won't place it. Your cart is unchanged: tell me what to change, or say "
                                 "\"place the order\" when you're ready."}
    if pending and _is_yes(t):
        return "place_order", {}
    if CHECKOUT.match(t):
        return "preview_order", {}
    if m := CANCEL.match(t):
        return "cancel_order", {"order_id": _id(m)}
    if m := TRACK.match(t):
        return "track_order", ({"order_id": _id(m)} if _id(m) else {})
    if CART.match(t):
        return "view_cart", {}
    return None


def _is_yes(t: str) -> bool:
    from app.agent.genie import is_affirmative
    return is_affirmative(t)


# ---------------------------------------------------------------- replies from tool results
def _ist(ts: str | None) -> str:
    if not ts:
        return ""
    dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(timezone(timedelta(hours=5, minutes=30)))
    return dt.strftime("%I:%M %p").lstrip("0").lower() + " IST"


def _items(cart: dict) -> str:
    rows = []
    multi = len(cart.get("restaurants") or []) > 1
    for i in cart["items"]:
        where = f" ({i.get('restaurant_name')})" if multi and i.get("restaurant_name") else ""
        rows.append(f"- {i['quantity']} × **{i['name']}**{where}: ₹{i['line_total']}")
    return "\n".join(rows)


def preview_reply(p: dict, profile: dict) -> str:
    cart = p["cart"]
    rests = cart.get("restaurants") or []
    head = (f"Here's your order from **{rests[0]['name']}**:" if len(rests) == 1 else
            f"Here's your order from **{len(rests)} restaurants**:")
    lines = [head, _items(cart), "",
             f"**Total ₹{cart['total']}** · arriving in about {cart['eta_minutes']} min · to {p['deliver_to']}", ""]
    checks = []
    budget = profile.get("budget")
    if budget and cart["total"] > budget:
        checks.append(f"⚠️ ₹{cart['total'] - budget} over your ₹{budget} budget")
    if cart["total"] > 2000:
        checks.append("⚠️ above ₹2,000")
    if len(rests) > 1:
        etas = ", ".join(f"{r['name']} ~{r['eta_minutes']} min" for r in rests)
        checks.append(f"⚠️ {len(rests)} restaurants, so {len(rests)} separate deliveries ({etas})")
    for w in cart.get("warnings") or []:
        if not re.search(r"budget|above ₹|Dishes from", w):
            checks.append(f"⚠️ {w}")
    checks.append("✅ every dish fits your diet and allergies, and the restaurants are open")
    lines += ["**Checks**", *[f"- {c}" for c in checks], ""]
    if p.get("cancellation_policy"):
        lines += [p["cancellation_policy"], ""]
    if p["requires_extra_confirmation"]:
        lines.append("Because of the ⚠️ above I'll ask you twice. Shall I place this order? Reply **yes**.")
    else:
        lines.append("Shall I place this order? Reply **yes**.")
    return "\n".join(lines)


def order_reply(o: dict) -> str:
    extra = o.get("other_orders") or []
    first = (f"Order **{o['order_id']}** placed with {o['restaurant_name']} 🎉 ₹{o['total']}, arriving in about "
             f"{o['eta_minutes']} min.")
    if extra:
        first = (f"Placed {1 + len(extra)} orders 🎉 **{o['order_id']}** ({o['restaurant_name']}) and "
                 + ", ".join(f"**{x}**" for x in extra) + ". Each restaurant delivers separately.")
    out = [first]
    if o.get("cancellation_policy"):
        out.append(o["cancellation_policy"])
    out.append("Live tracking is in the cart panel.")
    return " ".join(out)


def track_reply(o: dict) -> str:
    status = o["status"].replace("_", " ").lower()
    if o["status"] == "CANCELLED":
        return f"Order **{o['order_id']}** from {o['restaurant_name']} was cancelled."
    if o["status"] == "DELIVERED":
        return f"Order **{o['order_id']}** from {o['restaurant_name']} has been delivered. Enjoy! 🍽️"
    eta = _ist(o.get("estimated_delivery_at"))
    out = f"Order **{o['order_id']}** from {o['restaurant_name']} is **{status}**" + (
        f", expected around {eta}." if eta else ".")
    if o.get("cancellation_policy"):
        out += " " + o["cancellation_policy"]
    return out


def cart_reply(c: dict) -> str:
    if not c["items"]:
        return "Your cart is empty. Tell me what you're craving."
    return "Your cart:\n" + _items(c) + f"\n\n**Total ₹{c['total']}**. Say \"place the order\" for a preview."


def reply_for(name: str, result: dict, profile: dict) -> str:
    """The user-facing reply for a fast-path tool result (ok or not)."""
    if not result["ok"]:
        err = result.get("error") or "That didn't work."
        if result.get("blocked_by") == "genie_policy" and name == "place_order":
            return ("This order needs a second yes because it's above ₹2,000 or over your budget. "
                    "Reply **yes** again to place it, or tell me what to change.")
        if "CART_EMPTY" in err or "cart is empty" in err.lower():
            return "Your cart is empty. Tell me what you'd like and I'll find it."
        if "ORDER_NOT_FOUND" in err or "no orders" in err.lower():
            return "You don't have any orders yet."
        msg = re.sub(r"^[A-Z_]+:\s*", "", err)
        return f"I couldn't do that: {msg}"
    data = result["result"]
    if name == "preview_order":
        return preview_reply(data, profile)
    if name == "place_order":
        return order_reply(data)
    if name == "track_order":
        return track_reply(data)
    if name == "cancel_order":
        return f"Cancelled order **{data['order_id']}** from {data['restaurant_name']}. Nothing will be delivered."
    if name == "view_cart":
        return cart_reply(data)
    return ""
