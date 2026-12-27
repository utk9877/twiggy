"""Rolling prompt suggestions for the chat, built from the catalogue: no LLM call.

Every suggestion names only dishes, cuisines and prices that exist for this user right now: restaurants that are
open in their city, dishes that pass their diet and allergen rules. So a tap never leads to "we don't have that"
(no dessert prompt in a city without desserts, no butter chicken for a vegetarian).
"""
from __future__ import annotations

import math
import random
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app import commerce as C
from app.models import User
from app.schemas import DishOut

_IST = timezone(timedelta(hours=5, minutes=30))
_BREAKFAST = ("Idli Sambar", "Masala Dosa", "Mysore Masala Dosa", "Medu Vada", "Rava Upma", "Aloo Paratha")
_COMFORT = ("Dal Makhani", "Millet Khichdi", "Veg Thali", "Rajma", "Pav Bhaji", "Chole Bhature", "Lemon Rice")
_SNACKS = ("Pani Puri", "Vada Pav", "Bhel Puri", "Dabeli", "Sprouts Chaat", "Pav Bhaji", "Chicken Kathi Roll")


def _base(name: str) -> str:
    return name.split(" (")[0]


def _up(x: float, step: int) -> int:
    return int(math.ceil(x / step) * step)


def _safe_dishes(s: Session, user: User) -> list[DishOut]:
    """All safe dishes from open restaurants in the user's city, in one pass over the cached catalogue (the same
    open/diet/allergen rules search_dishes applies, without running eight searches)."""
    from app import guardrails as G
    out = []
    for r in C._load_restaurants(s, C._city_for(user, None)):
        if not r.is_open:
            continue
        for d in r.dishes:
            if G.dish_block_reason(user, d) is None:
                out.append(C._dish_out(user, d, r))
    return out


_CACHE: dict[tuple, list[dict]] = {}


def build(s: Session, user: User, now: datetime | None = None, k: int = 12) -> list[dict]:
    """Cached per user and hour (and the profile fields that change the answer): page loads cost nothing extra."""
    now = (now or datetime.now(timezone.utc)).astimezone(_IST)
    has_usual = bool(C.usual_orders(s, user, limit=1))
    key = (user.id, now.strftime("%Y%m%d%H"), user.diet, tuple(sorted(user.allergens or [])), user.city,
           user.address, has_usual, k)
    if key not in _CACHE:
        if len(_CACHE) > 5000:
            _CACHE.clear()
        _CACHE[key] = _build(s, user, now, k)
    return _CACHE[key]


def _build(s: Session, user: User, now: datetime, k: int) -> list[dict]:
    """[{tag, emoji, text}], shuffled per user and hour so the set changes over the day."""
    dishes = _safe_dishes(s, user)
    if not dishes:
        return [{"emoji": "🔍", "tag": "Explore", "text": "what's open near me right now?"}]
    rng = random.Random(f"{user.id}-{now:%Y%m%d%H}")
    by_cuisine: dict[str, list[DishOut]] = {}
    rest_cuisine = {r.id: r.cuisine for r in C._load_restaurants(s, C._city_for(user, None))}
    for d in dishes:
        by_cuisine.setdefault(rest_cuisine.get(d.restaurant_id, ""), []).append(d)
    names = sorted({_base(d.name) for d in dishes})
    used: set[str] = set()

    def pick(pool):
        """A random dish name from pool, preferring ones no other suggestion uses yet."""
        pool = sorted(set(pool))
        fresh = [n for n in pool if n not in used]
        if not fresh:  # every candidate is already used by another suggestion: skip this one
            return None
        nm = rng.choice(fresh)
        used.add(nm)
        return nm

    price_of = lambda nm: min(d.price for d in dishes if _base(d.name) == nm)  # noqa: E731
    out: list[dict] = []

    def add(emoji: str, tag: str, text: str | None):
        if text:
            out.append({"emoji": emoji, "tag": tag, "text": text})

    # time of day first: what a delivery app would put on top
    h = now.hour
    if 6 <= h < 11:
        nm = pick([n for n in names if n in _BREAKFAST])
        add("🌅", "Breakfast", nm and f"{nm} for breakfast")
    elif 11 <= h < 16:
        nm = pick([n for n in names if n in _COMFORT])
        add("🍱", "Lunch", nm and f"a {nm} lunch under ₹{_up(price_of(nm) + 40, 50)}")
    elif 16 <= h < 19:
        nm = pick([n for n in names if n in _SNACKS])
        add("☕", "Evening snack", nm and f"something chatpata like {nm}")
    elif 19 <= h < 23:
        main = [n for n in names if any(w in n for w in ("Biryani", "Paneer", "Chicken", "Dal", "Thali", "Curry",
                                                           "Rogan", "Masala"))]
        nm = pick(main or [_base(d.name) for d in sorted(dishes, key=lambda d: -d.rating)[:10]])
        add("🍛", "Dinner", nm and f"{nm} for dinner tonight")
    else:
        fast = sorted(dishes, key=lambda d: d.eta_minutes)[:15]
        nm = pick({_base(d.name) for d in fast})
        add("🌙", "Late night", nm and f"late-night {nm} that arrives fast")

    etas = sorted(d.eta_minutes for d in dishes)
    quick = _up(etas[len(etas) // 4], 5)
    add("⚡", "Quick bites", f"what can reach me in under {quick} minutes?")
    prices = sorted(d.price for d in dishes)
    cheap = _up(prices[len(prices) // 4], 10)
    add("💸", "Pocket-friendly", f"best dishes under ₹{cheap}")
    if by_cuisine:
        best = max(by_cuisine, key=lambda c: sum(d.rating for d in by_cuisine[c]) / len(by_cuisine[c]))
        if best:
            add("⭐", "Top rated", f"the top-rated {best} near me")
    if any(d.spice_level >= 5 for d in dishes):
        hot = sorted(d.price for d in dishes if d.spice_level >= 4)
        add("🌶️", "Spice lovers", f"kuch teekha khilao under ₹{_up(hot[len(hot) // 2], 50)}")
    sweets = by_cuisine.get("Desserts") or []
    if sweets:
        add("🍰", "Sweet tooth", f"kuch meetha bhejo under ₹{_up(min(d.price for d in sweets) + 30, 50)}")
    healthy = by_cuisine.get("Healthy") or []
    if healthy:
        nm = pick({_base(d.name) for d in healthy})
        add("🥗", "Eat light", f"a healthy {nm} under ₹{_up(price_of(nm) + 30, 50)}")
    nm = pick([n for n in names if "Biryani" in n] or names)
    if nm:
        add("🎉", "Party order", f"{nm} for four under ₹{_up(price_of(nm) * 4 + 100, 100)}")
    comfort = pick([n for n in names if n in _COMFORT])
    add("🏠", "Ghar jaisa", comfort and f"ghar jaisa {comfort}, not too spicy")
    for cuisine in rng.sample(sorted(c for c in by_cuisine if c), k=min(2, len([c for c in by_cuisine if c]))):
        nm = pick({_base(d.name) for d in by_cuisine[cuisine]})
        add("🧭", "Something different", nm and f"show me the best {nm} near me")
    add("👥", "With friends", "start a group order so my friends can pick")
    if C.usual_orders(s, user, limit=1):
        add("🔁", "Your usual", "order my usual")

    head, rest = out[:1], out[1:]
    rng.shuffle(rest)
    return (head + rest)[:k]
