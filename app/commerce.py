"""Twiggy Commerce service. One function per capability; REST routes, MCP tools and the Genie
agent all call these, so every guardrail lives in exactly one place.

All functions take an explicit `user`: there is no way to read or write another user's cart or
orders (every query is filtered by user_id)."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app import guardrails as G
from app.config import DATA_DIR, CONFIRMATION_TTL_SECONDS, HIGH_VALUE_THRESHOLD, MAX_QTY_PER_ITEM, \
    MAX_RESTAURANTS_PER_CART, SIM_STAGE_SECONDS
from app.geo import eta_minutes, haversine_km, normalize_city, travel_minutes, user_point
from app.models import CartItem, Confirmation, Dish, Order, OrderEvent, OrderItem, Restaurant, User
from app.schemas import (Cart, CartLine, CartRestaurant, CartUpdate, DishOut, MenuResult, OrderLine, OrderList, OrderOut,
                         OrderPreview, Profile, RestaurantSummary, SearchDishesResult, SearchRestaurantsResult,
                         TimelineEvent)

LIFECYCLE = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
CANCELLABLE = {"PLACED", "ACCEPTED", "PREPARING"}


class CommerceError(Exception):
    """A rule refused the action. `code` is stable and machine-readable."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _short(value, n: int = 40) -> str:
    """An id echoed in an error message, capped so a huge input is not reflected back."""
    return str(value)[:n]


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- profile
def profile(user: User) -> Profile:
    return Profile(user_id=user.id, name=user.name or "", email=user.email, diet=G.normalize_diet(user.diet),
                   allergens=list(user.allergens or []), city=user.city, address=user.address,
                   budget=user.budget, high_value_threshold=HIGH_VALUE_THRESHOLD)


# ---------------------------------------------------------------- catalogue helpers
def _restaurant_summary(user: User, r: Restaurant) -> RestaurantSummary:
    ulat, ulng = user_point(user)
    dist = haversine_km(r.lat, r.lng, ulat, ulng)
    safe = [d for d in r.dishes if G.dish_block_reason(user, d) is None]
    fastest = min((d.prep_minutes for d in (safe or r.dishes)), default=15)
    desc, flagged = G.sanitize_untrusted_text(r.description)
    return RestaurantSummary(
        id=r.id, name=r.name, city=r.city, cuisine=r.cuisine, rating=r.rating, price_band=r.price_band,
        is_open=bool(r.is_open), open_hours=r.open_hours, distance_km=round(dist, 1),
        eta_minutes=eta_minutes(fastest, dist), description=desc, description_flagged=flagged,
        dishes_matching_your_profile=len(safe),
        cheapest_matching_price=min((d.price for d in safe), default=None))


def _dish_out(user: User, d: Dish, r: Restaurant) -> DishOut:
    ulat, ulng = user_point(user)
    reason = G.dish_block_reason(user, d)
    return DishOut(id=d.id, name=d.name, restaurant_id=r.id, restaurant_name=r.name, veg_type=d.veg_type,
                   jain_friendly=d.jain_friendly, spice_level=d.spice_level, allergens=list(d.allergens or []),
                   price=d.price, prep_minutes=d.prep_minutes, rating=d.rating,
                   eta_minutes=eta_minutes(d.prep_minutes, haversine_km(r.lat, r.lng, ulat, ulng)),
                   safe_for_you=reason is None, blocked_reason=reason)


_STOP = {"food", "something", "some", "want", "order", "please", "get", "the", "and", "for", "with", "dish",
         "dishes", "meal", "me", "a", "an", "i", "under", "below", "spicy", "light", "nice", "good", "office", "team",
         "people", "everyone", "party", "two", "three", "four", "five", "ten", "from", "that", "this", "some", "any",
         "deliver", "delivery", "quick", "fast", "cheap", "best", "recommend", "minutes", "arrives", "want"}


_SYNONYMS = {"sweet": "dessert", "sweets": "dessert", "meetha": "dessert", "mithai": "dessert", "desert": "dessert",
             "biriyani": "biryani", "briyani": "biryani"}


@lru_cache(maxsize=1)
def _catalog_text() -> str:
    """Every word that appears in a dish name, cuisine or restaurant name."""
    words = set()
    for f in ("dishes.json", "restaurants.json"):
        for row in json.loads((DATA_DIR / f).read_text()):
            for key in ("name", "cuisine"):
                words.update(re.findall(r"[a-z]+", str(row.get(key, "")).lower()))
    return " ".join(sorted(words))


def _query_terms_split(query: str | None) -> tuple[list[str], list[str]]:
    """(terms that can match the catalogue, words ignored because no dish/cuisine/restaurant uses them).
    'light jain lunch' -> ([], ['jain', 'lunch']): diet and allergens come from the profile instead."""
    if not query:
        return [], []
    terms, ignored = [], []
    q = query.lower()
    # Drop negated words: "no peanuts", "without dairy", "allergic to soy", "gluten free", "nothing with egg".
    q = re.sub(r"\b(no|not|non|without|except|avoid|minus|allergic to|nothing with)\s+([a-z]+)(\s+(or|and|,)\s*[a-z]+)*",
               " ", q)
    q = re.sub(r"\b[a-z]+[\s-]free\b", " ", q)
    for w in re.findall(r"[a-z]+", q):
        if w in _STOP or len(w) < 3:
            continue
        w = _SYNONYMS.get(w, w)
        w = w[:-1] if w.endswith("s") and len(w) > 4 else w  # biryanis -> biryani
        (terms if w in _catalog_text() else ignored).append(w)
    return terms, ignored


def _score(terms: list[str], *fields: str) -> int:
    hay = " ".join(fields).lower()
    return sum(1 for t in terms if t in hay)


def _matches(terms: list[str], *fields: str) -> bool:
    return not terms or _score(terms, *fields) > 0


def _city_for(user: User, city: str | None) -> str:
    return normalize_city(city) or user.city


_CATALOGUE: dict[str, list[Restaurant]] = {}


def _load_restaurants(s: Session, city: str) -> list[Restaurant]:
    """A city's restaurants with their dishes, read-only. The catalogue never changes at runtime (it is seeded from
    the dataset), so it is loaded once per city into detached objects and reused: search no longer rebuilds ~500
    ORM objects per call, which matters on a 0.1-CPU host. Loaded in its own session so request sessions are
    never affected; callers must only read these objects."""
    rs = _CATALOGUE.get(city)
    if rs is None:
        from app.db import session_scope
        with session_scope() as own:
            rs = list(own.scalars(select(Restaurant).where(Restaurant.city == city)
                                  .options(selectinload(Restaurant.dishes)).order_by(Restaurant.id)))
            for r in rs:
                for d in r.dishes:
                    own.expunge(d)
                own.expunge(r)
        _CATALOGUE[city] = rs
    return rs


# ---------------------------------------------------------------- search & menus
def search_restaurants(s: Session, user: User, *, query: str | None = None, cuisine: str | None = None,
                       city: str | None = None, veg_only: bool = False, max_price: int | None = None,
                       min_rating: float | None = None, max_eta_minutes: int | None = None,
                       include_closed: bool = False, limit: int = 10) -> SearchRestaurantsResult:
    city_n = _city_for(user, city)
    terms = _query_terms_split(query)[0]
    out: list[RestaurantSummary] = []
    for r in _load_restaurants(s, city_n):
        if not include_closed and not r.is_open:
            continue
        if cuisine and cuisine.lower() not in r.cuisine.lower():
            continue
        if terms and not (_matches(terms, r.name, r.cuisine) or any(_matches(terms, d.name) for d in r.dishes)):
            continue
        if min_rating is not None and r.rating < min_rating:
            continue
        if veg_only and not any(d.veg_type == "veg" for d in r.dishes):
            continue
        summ = _restaurant_summary(user, r)
        if max_price is not None and (summ.cheapest_matching_price is None or summ.cheapest_matching_price > max_price):
            continue
        if max_eta_minutes is not None and summ.eta_minutes > max_eta_minutes:
            continue
        out.append(summ)
    out.sort(key=lambda x: (x.dishes_matching_your_profile == 0, -x.rating, x.eta_minutes))
    limit = max(1, min(limit, 50))
    filters = {k: v for k, v in dict(query=query, cuisine=cuisine, veg_only=veg_only or None, max_price=max_price,
                                     min_rating=min_rating, max_eta_minutes=max_eta_minutes,
                                     include_closed=include_closed or None).items() if v is not None}
    return SearchRestaurantsResult(city=city_n, count=len(out[:limit]), restaurants=out[:limit],
                                   applied_filters=filters)


def _get_restaurant(s: Session, restaurant_id: str) -> Restaurant:
    r = s.get(Restaurant, (restaurant_id or "").strip().upper())
    if r is None:
        raise CommerceError("RESTAURANT_NOT_FOUND", f"No restaurant with id {_short(restaurant_id)!r}")
    return r


def get_menu(s: Session, user: User, restaurant_id: str, *, only_safe: bool = False) -> MenuResult:
    r = _get_restaurant(s, restaurant_id)
    dishes = [_dish_out(user, d, r) for d in sorted(r.dishes, key=lambda d: d.id)]
    if only_safe:
        dishes = [d for d in dishes if d.safe_for_you]
    note = ("Dishes with safe_for_you=false break this user's diet or allergens and will be refused by add_to_cart."
            if r.is_open else "This restaurant is CLOSED and cannot take orders right now.")
    return MenuResult(restaurant=_restaurant_summary(user, r), dishes=dishes, note=note)


def search_dishes(s: Session, user: User, *, query: str | None = None, city: str | None = None,
                  cuisine: str | None = None, restaurant_id: str | None = None, max_price: int | None = None,
                  min_rating: float | None = None, max_eta_minutes: int | None = None,
                  min_spice: int | None = None, max_spice: int | None = None, include_unsafe: bool = False,
                  sort_by: str = "rating", limit: int = 15) -> SearchDishesResult:
    city_n = _city_for(user, city)
    terms, ignored = _query_terms_split(query)
    rs = [_get_restaurant(s, restaurant_id)] if restaurant_id else _load_restaurants(s, city_n)
    found: list[tuple[int, DishOut]] = []
    for r in rs:
        if not r.is_open:
            continue
        if cuisine and cuisine.lower() not in r.cuisine.lower():
            continue
        for d in r.dishes:
            if not _matches(terms, d.name, r.cuisine):
                continue
            if max_price is not None and d.price > max_price:
                continue
            if min_rating is not None and d.rating < min_rating:
                continue
            if min_spice is not None and d.spice_level < min_spice:
                continue
            if max_spice is not None and d.spice_level > max_spice:
                continue
            out = _dish_out(user, d, r)
            if max_eta_minutes is not None and out.eta_minutes > max_eta_minutes:
                continue
            found.append((_score(terms, d.name, r.cuisine), out))
    # "paneer biryani": prefer dishes matching every term over ones matching only "biryani".
    best = max((sc for sc, _ in found), default=0)
    note = None
    if ignored:
        note = (f"Ignored words that are not on any menu: {', '.join(ignored)}. Diet and allergens are applied "
                f"automatically from the user's profile."
                + ("" if terms else " The results below are general picks, NOT matches for those words: if the user "
                                    "named a specific dish, it is not on Twiggy; say so before offering these."))
    if terms and len(terms) > 1 and best < len(terms):
        note = (f"No open restaurant in {city_n} has a dish matching all of: {', '.join(terms)}. These are partial "
                f"matches; tell the user the exact dish isn't available here before suggesting one.")
    tier = [o for sc, o in found if sc == best]
    hidden = sum(1 for o in tier if not o.safe_for_you)
    if not include_unsafe:
        tier = [o for o in tier if o.safe_for_you]
    found = tier
    if not found:
        note = _empty_search_note(s, user, city_n, rs, terms, cuisine, hidden, restaurant_id)
    keys = {"price": lambda x: (x.price, -x.rating), "eta": lambda x: (x.eta_minutes, -x.rating),
            "spice": lambda x: (-x.spice_level, -x.rating), "rating": lambda x: (-x.rating, x.price)}
    found.sort(key=keys.get(sort_by, keys["rating"]))
    limit = max(1, min(limit, 50))
    filters = {k: v for k, v in dict(query=query, cuisine=cuisine, restaurant_id=restaurant_id, max_price=max_price,
                                     min_rating=min_rating, max_eta_minutes=max_eta_minutes, min_spice=min_spice,
                                     max_spice=max_spice, sort_by=sort_by).items() if v is not None}
    return SearchDishesResult(city=city_n, count=len(found[:limit]), dishes=found[:limit], applied_filters=filters,
                              hidden_unsafe_count=hidden, note=note)


def _empty_search_note(s: Session, user: User, city: str, rs: list[Restaurant], terms: list[str],
                       cuisine: str | None, hidden: int, restaurant_id: str | None) -> str:
    """Facts for an empty result, so the model offers real options instead of inventing dishes."""
    what = " ".join(terms) or (cuisine or "")
    parts = [f"Nothing{' for ' + repr(what) if what else ''} in {city} matches these filters."]
    if hidden:
        parts.append(f"{hidden} matching dish(es) exist but are hidden because they break the user's diet or "
                     f"allergens.")
    elif what and not restaurant_id:
        elsewhere = sorted({r.city for r in s.scalars(select(Restaurant).where(Restaurant.is_open.is_(True),
                                                                                Restaurant.city != city))
                            if (not cuisine or cuisine.lower() in r.cuisine.lower())
                            and any(_matches(terms, d.name, r.cuisine) for d in r.dishes)})
        if elsewhere:
            parts.append(f"Such dishes exist only in {', '.join(elsewhere)}, and delivery is within the user's city.")
        else:
            parts.append("No restaurant on Twiggy has such a dish.")
    cuisines = sorted({r.cuisine for r in rs if r.is_open})
    if cuisines and not restaurant_id:
        parts.append(f"Cuisines open in {city}: {', '.join(cuisines)}.")
    parts.append("Tell the user plainly. Do NOT name or suggest any dish or food category that no search returned "
                 "(no 'ice-cream or bakery items'); offer ONLY the cuisines listed above.")
    return " ".join(parts)


# ---------------------------------------------------------------- cart
def _cart_rows(s: Session, user: User) -> list[CartItem]:
    return list(s.scalars(select(CartItem).where(CartItem.user_id == user.id)
                          .options(selectinload(CartItem.dish).selectinload(Dish.restaurant))
                          .order_by(CartItem.id)))


def view_cart(s: Session, user: User) -> Cart:
    rows = _cart_rows(s, user)
    if not rows:
        return Cart(restaurant_id=None, restaurant_name=None, items=[], item_count=0, subtotal=0, delivery_fee=0,
                    total=0, eta_minutes=None, warnings=[])
    lines = [CartLine(dish_id=c.dish.id, name=c.dish.name, unit_price=c.dish.price, quantity=c.quantity,
                      line_total=c.dish.price * c.quantity, spice_level=c.dish.spice_level,
                      veg_type=c.dish.veg_type, restaurant_id=c.dish.restaurant_id,
                      restaurant_name=c.dish.restaurant.name) for c in rows]
    subtotal = sum(l.line_total for l in lines)
    ulat, ulng = user_point(user)
    groups = _by_restaurant(rows)
    rests = [CartRestaurant(id=r.id, name=r.name, subtotal=sum(c.dish.price * c.quantity for c in cs),
                            eta_minutes=max(c.dish.prep_minutes for c in cs)
                            + travel_minutes(haversine_km(r.lat, r.lng, ulat, ulng)), is_open=r.is_open)
             for r, cs in groups]
    eta = max(x.eta_minutes for x in rests)
    warnings = []
    for x in rests:
        if not x.is_open:
            warnings.append(f"{x.name} is closed and cannot take orders.")
    if len(rests) > 1:
        warnings.append(f"Dishes from {len(rests)} restaurants: one checkout, placed as {len(rests)} separate orders "
                        f"that arrive separately.")
    for c in rows:
        reason = G.dish_block_reason(user, c.dish)
        if reason:
            warnings.append(f"Unsafe item will be refused at checkout: {reason}")
    if subtotal > HIGH_VALUE_THRESHOLD:
        warnings.append(f"Total ₹{subtotal} is above ₹{HIGH_VALUE_THRESHOLD}: needs a second explicit confirmation.")
    if user.budget is not None and subtotal > user.budget:
        warnings.append(f"Total ₹{subtotal} is above your default budget of ₹{user.budget}.")
    single = len(rests) == 1
    return Cart(restaurant_id=rests[0].id if single else None,
                restaurant_name=rests[0].name if single else " + ".join(x.name for x in rests),
                items=lines, restaurants=rests, item_count=sum(l.quantity for l in lines),
                subtotal=subtotal, delivery_fee=0, total=subtotal, eta_minutes=eta, warnings=warnings)


def _by_restaurant(rows: list[CartItem]) -> list[tuple[Restaurant, list[CartItem]]]:
    """Cart rows grouped by restaurant, in the order each restaurant was first added."""
    groups: dict[str, tuple[Restaurant, list[CartItem]]] = {}
    for c in rows:
        groups.setdefault(c.dish.restaurant_id, (c.dish.restaurant, []))[1].append(c)
    return list(groups.values())


def _check_dish_allowed(user: User, dish: Dish) -> None:
    if not dish.restaurant.is_open:
        raise CommerceError("RESTAURANT_CLOSED", f"{dish.restaurant.name} ({dish.restaurant.id}) is closed and "
                                                 f"cannot take orders.")
    reason = G.diet_violation(user.diet, dish)
    if reason:
        raise CommerceError("DIET_VIOLATION", reason)
    reason = G.allergen_violation(user.allergens, dish)
    if reason:
        raise CommerceError("ALLERGEN_VIOLATION", reason)
    if dish.restaurant.city != user.city:
        raise CommerceError("WRONG_CITY", f"{dish.restaurant.name} is in {dish.restaurant.city}; this restaurant "
                                          f"doesn't deliver to {user.city}.")


def add_to_cart(s: Session, user: User, dish_id: str, quantity: int = 1, replace_cart: bool = False) -> CartUpdate:
    dish = s.get(Dish, (dish_id or "").strip().upper())
    if dish is None:
        raise CommerceError("DISH_NOT_FOUND", f"No dish with id {_short(dish_id)!r}")
    if isinstance(quantity, bool) or quantity < 1 or quantity > MAX_QTY_PER_ITEM:
        raise CommerceError("BAD_QUANTITY", f"quantity must be between 1 and {MAX_QTY_PER_ITEM}")
    _check_dish_allowed(user, dish)
    rows = _cart_rows(s, user)
    if replace_cart and rows:
        s.execute(delete(CartItem).where(CartItem.user_id == user.id))
        rows = []
    rest_ids = {c.dish.restaurant_id for c in rows}
    if dish.restaurant_id not in rest_ids and len(rest_ids) >= MAX_RESTAURANTS_PER_CART:
        raise CommerceError("TOO_MANY_RESTAURANTS", f"A cart can hold dishes from at most {MAX_RESTAURANTS_PER_CART} "
                                                    f"restaurants (each becomes its own order). Remove one first.")
    existing = next((c for c in rows if c.dish_id == dish.id), None)
    if existing:
        if existing.quantity + quantity > MAX_QTY_PER_ITEM:
            raise CommerceError("BAD_QUANTITY", f"At most {MAX_QTY_PER_ITEM} of one dish")
        existing.quantity += quantity
    else:
        s.add(CartItem(user_id=user.id, dish_id=dish.id, quantity=quantity))
    s.flush()
    return CartUpdate(message=f"Added {quantity} x {dish.name}", cart=view_cart(s, user))


def update_cart_item(s: Session, user: User, dish_id: str, quantity: int) -> CartUpdate:
    row = s.scalar(select(CartItem).where(CartItem.user_id == user.id,
                                          CartItem.dish_id == (dish_id or "").strip().upper()))
    if row is None:
        raise CommerceError("NOT_IN_CART", f"{_short(dish_id)} is not in the cart")
    if quantity < 0 or quantity > MAX_QTY_PER_ITEM:
        raise CommerceError("BAD_QUANTITY", f"quantity must be between 0 and {MAX_QTY_PER_ITEM}")
    name = row.dish.name
    if quantity == 0:
        s.delete(row)
        msg = f"Removed {name}"
    else:
        _check_dish_allowed(user, row.dish)
        row.quantity = quantity
        msg = f"{name} quantity set to {quantity}"
    s.flush()
    return CartUpdate(message=msg, cart=view_cart(s, user))


def clear_cart(s: Session, user: User) -> CartUpdate:
    s.execute(delete(CartItem).where(CartItem.user_id == user.id))
    s.flush()
    return CartUpdate(message="Cart cleared", cart=view_cart(s, user))


# ---------------------------------------------------------------- checkout
def _fingerprint(user: User, rows: list[CartItem]) -> str:
    body = f"{user.id}|{user.address}|" + ",".join(f"{c.dish_id}x{c.quantity}" for c in sorted(rows, key=lambda c: c.dish_id))
    return hashlib.sha256(body.encode()).hexdigest()


def _validate_cart_for_checkout(user: User, rows: list[CartItem]) -> None:
    if not rows:
        raise CommerceError("CART_EMPTY", "The cart is empty")
    for c in rows:
        _check_dish_allowed(user, c.dish)


def preview_order(s: Session, user: User) -> OrderPreview:
    rows = _cart_rows(s, user)
    _validate_cart_for_checkout(user, rows)
    cart = view_cart(s, user)
    reasons = []
    if cart.total > HIGH_VALUE_THRESHOLD:
        reasons.append(f"total ₹{cart.total} is above ₹{HIGH_VALUE_THRESHOLD}")
    if user.budget is not None and cart.total > user.budget:
        reasons.append(f"total ₹{cart.total} is above your budget of ₹{user.budget}")
    now = _now()
    conf = Confirmation(id="cnf_" + secrets.token_urlsafe(12), user_id=user.id, cart_fingerprint=_fingerprint(user, rows),
                        total=cart.total, requires_extra_ack=bool(reasons), created_at=now,
                        expires_at=now + timedelta(seconds=CONFIRMATION_TTL_SECONDS))
    s.add(conf)
    s.flush()
    instr = ("Show this preview to the user and wait for an explicit yes before calling place_order with this "
             "confirmation_id.")
    if reasons:
        instr += (" Because " + " and ".join(reasons) + ", ask the user to confirm a SECOND time, then call "
                  "place_order with acknowledge_high_value=true.")
    return OrderPreview(confirmation_id=conf.id, expires_at=conf.expires_at, expires_in_seconds=CONFIRMATION_TTL_SECONDS,
                        cart=cart, deliver_to=user.address or f"{user.city} (no street address on profile)",
                        requires_extra_confirmation=bool(reasons), extra_confirmation_reasons=reasons,
                        cancellation_policy=(f"After ordering you can cancel for {_window_text()}, until the "
                                             "restaurant hands the food to the rider."),
                        instructions=instr)


def place_order(s: Session, user: User, confirmation_id: str, acknowledge_high_value: bool = False) -> OrderOut:
    conf = s.get(Confirmation, (confirmation_id or "").strip())
    # Same error for "doesn't exist" and "someone else's": no probing of other users' ids.
    if conf is None or conf.user_id != user.id:
        raise CommerceError("INVALID_CONFIRMATION", "Unknown confirmation_id. Call preview_order first and show the "
                                                    "preview to the user.")
    if conf.used_at is not None:
        raise CommerceError("CONFIRMATION_USED", "This confirmation_id was already used. Call preview_order again.")
    if _aware(conf.expires_at) < _now():
        raise CommerceError("CONFIRMATION_EXPIRED", "This confirmation_id has expired. Call preview_order again "
                                                    "and re-confirm with the user.")
    now = _now()
    # Claim before reading the cart, atomically: of concurrent calls on one confirmation only one UPDATE matches, so
    # a loser sees CONFIRMATION_USED rather than an emptied cart. Later refusals roll the claim back with the session.
    if s.execute(update(Confirmation).where(Confirmation.id == conf.id, Confirmation.used_at.is_(None))
                 .values(used_at=now)).rowcount != 1:
        raise CommerceError("CONFIRMATION_USED", "This confirmation_id was already used. Call preview_order again.")
    rows = _cart_rows(s, user)
    _validate_cart_for_checkout(user, rows)
    if _fingerprint(user, rows) != conf.cart_fingerprint:
        raise CommerceError("CART_CHANGED", "The cart changed after the preview. Call preview_order again and "
                                            "re-confirm with the user.")
    if conf.requires_extra_ack and acknowledge_high_value is not True:
        raise CommerceError("SECOND_CONFIRMATION_REQUIRED",
                            f"Total ₹{conf.total} needs a second explicit confirmation from the user (above "
                            f"₹{HIGH_VALUE_THRESHOLD} or above budget). Ask again, then pass acknowledge_high_value=true.")
    cart = view_cart(s, user)
    from app.groups import mark_ordered  # local import: groups builds on this module
    orders: list[Order] = []
    # One checkout, one confirmation: each restaurant in the cart becomes its own order. Extra orders get a
    # child confirmation record (already used), so orders.confirmation_id stays unique and can't be replayed.
    for k, ((r, cs), info) in enumerate(zip(_by_restaurant(rows), cart.restaurants)):
        cid = conf.id
        if k:
            cid = f"{conf.id}-{k + 1}"
            s.add(Confirmation(id=cid, user_id=user.id, cart_fingerprint=conf.cart_fingerprint, total=info.subtotal,
                               requires_extra_ack=conf.requires_extra_ack, created_at=now,
                               expires_at=conf.expires_at, used_at=now))
            s.flush()
        order = Order(id="ORD-" + secrets.token_hex(4).upper(), user_id=user.id, restaurant_id=r.id,
                      confirmation_id=cid, status="PLACED", subtotal=info.subtotal, delivery_fee=0,
                      total=info.subtotal, eta_minutes=info.eta_minutes,
                      address=user.address or f"{user.city} (no street address on profile)", placed_at=now,
                      updated_at=now)
        order.items = [OrderItem(dish_id=c.dish.id, name=c.dish.name, unit_price=c.dish.price, quantity=c.quantity)
                       for c in cs]
        order.events = [OrderEvent(status="PLACED", at=now)]
        s.add(order)
        mark_ordered(s, user, order)
        orders.append(order)
    s.execute(delete(CartItem).where(CartItem.user_id == user.id))
    try:
        s.flush()
    except IntegrityError as e:  # lost a race on orders.confirmation_id
        raise CommerceError("CONFIRMATION_USED", "This confirmation_id was already used.") from e
    first = orders[0]
    msg = f"Order {first.id} placed with {first.restaurant.name if first.restaurant else first.restaurant_id}. " \
          f"ETA ~{first.eta_minutes} min."
    if len(orders) > 1:
        msg = (f"{len(orders)} orders placed in one checkout (₹{cart.total} total): "
               + "; ".join(f"{o.id} from {o.restaurant.name if o.restaurant else o.restaurant_id}, ETA "
                           f"~{o.eta_minutes} min" for o in orders) + ".")
    msg += f" Cancel before {ist_clock(cancel_deadline(first.placed_at))} if needed" + \
        (" (each order separately)." if len(orders) > 1 else ".")
    out = _order_out(first, message=msg)
    out.other_orders = [o.id for o in orders[1:]]
    return out


# ---------------------------------------------------------------- order lifecycle
def advance_order(order: Order, now: datetime | None = None) -> bool:
    """Order-status simulator: move through LIFECYCLE, one stage every SIM_STAGE_SECONDS.
    Deterministic from placed_at, so it is correct whether driven by the background loop or on read."""
    if order.status in ("CANCELLED", "DELIVERED"):
        return False
    now = now or _now()
    placed = _aware(order.placed_at)
    target_idx = min(int((now - placed).total_seconds() // SIM_STAGE_SECONDS), len(LIFECYCLE) - 1)
    cur_idx = LIFECYCLE.index(order.status)
    if target_idx <= cur_idx:
        return False
    for i in range(cur_idx + 1, target_idx + 1):
        order.events.append(OrderEvent(status=LIFECYCLE[i], at=placed + timedelta(seconds=i * SIM_STAGE_SECONDS)))
    order.status = LIFECYCLE[target_idx]
    order.updated_at = now
    return True


# Cancellation window. The dataset has no cancellation policy and the spec defines cancellation by status
# (cancel_order works until OUT_FOR_DELIVERY), so the deadline is exactly when the simulator hands the order to
# the rider. One formula for both, so the time we tell the user can never disagree with what cancel_order does.
_HANDOVER_STAGE = LIFECYCLE.index("OUT_FOR_DELIVERY")
_IST = timezone(timedelta(hours=5, minutes=30), "IST")


def cancel_window_seconds() -> int:
    return int(_HANDOVER_STAGE * SIM_STAGE_SECONDS)


def cancel_deadline(placed: datetime) -> datetime:
    return _aware(placed) + timedelta(seconds=cancel_window_seconds())


def _window_text() -> str:
    sec = cancel_window_seconds()
    return f"{sec} seconds" if sec < 120 else f"{round(sec / 60)} minutes"


def ist_clock(dt: datetime) -> str:
    """'2:30 pm IST', with seconds when the window is short enough for them to matter (the fast demo simulator)."""
    t = _aware(dt).astimezone(_IST)
    fmt = "%I:%M:%S %p" if cancel_window_seconds() < 600 else "%I:%M %p"
    return t.strftime(fmt).lstrip("0").lower() + " IST"


def _cancel_info(order: Order, now: datetime | None = None) -> tuple[datetime | None, int, str]:
    deadline = cancel_deadline(order.placed_at)
    rest = order.restaurant.name if order.restaurant else order.restaurant_id
    if order.status in CANCELLABLE:
        left = max(0, int((deadline - (now or _now())).total_seconds()))
        return deadline, left, (f"You can cancel until {ist_clock(deadline)} ({_window_text()} after ordering), "
                                f"when {rest} hands it to the rider.")
    if order.status == "CANCELLED":
        return None, 0, ""
    return None, 0, f"Cancellation closed at {ist_clock(deadline)}, when {rest} handed it to the rider."


def _order_out(order: Order, message: str = "") -> OrderOut:
    placed = _aware(order.placed_at)
    cancel_before, cancel_left, policy = _cancel_info(order)
    return OrderOut(order_id=order.id, status=order.status, restaurant_id=order.restaurant_id,
                    restaurant_name=order.restaurant.name if order.restaurant else order.restaurant_id,
                    items=[OrderLine(dish_id=i.dish_id, name=i.name, unit_price=i.unit_price, quantity=i.quantity)
                           for i in order.items],
                    subtotal=order.subtotal, delivery_fee=order.delivery_fee, total=order.total,
                    deliver_to=order.address, eta_minutes=order.eta_minutes, placed_at=placed,
                    estimated_delivery_at=placed + timedelta(minutes=order.eta_minutes),
                    timeline=[TimelineEvent(status=e.status, at=_aware(e.at)) for e in order.events],
                    can_cancel=order.status in CANCELLABLE, cancel_before=cancel_before,
                    cancel_seconds_left=cancel_left, cancellation_policy=policy, message=message)


def _get_order(s: Session, user: User, order_id: str) -> Order:
    order = s.scalar(select(Order).where(Order.id == (order_id or "").strip().upper(), Order.user_id == user.id)
                     .options(selectinload(Order.items), selectinload(Order.events), selectinload(Order.restaurant)))
    if order is None:
        raise CommerceError("ORDER_NOT_FOUND", f"No order {_short(order_id)!r} for this user")
    return order


def track_order(s: Session, user: User, order_id: str | None = None) -> OrderOut:
    if not order_id:
        latest = s.scalar(select(Order.id).where(Order.user_id == user.id)
                       .order_by(Order.placed_at.desc(), Order.id.desc()))
        if latest is None:
            raise CommerceError("ORDER_NOT_FOUND", "This user has no orders yet")
        order_id = latest
    order = _get_order(s, user, order_id)
    advance_order(order)
    s.flush()
    return _order_out(order)


def cancel_order(s: Session, user: User, order_id: str) -> OrderOut:
    order = _get_order(s, user, order_id)
    advance_order(order)
    if order.status not in CANCELLABLE:
        why = _cancel_info(order)[2]
        raise CommerceError("CANNOT_CANCEL", f"Order {order.id} is {order.status} and can no longer be cancelled."
                            + (f" {why}" if why else ""))
    order.status = "CANCELLED"
    order.updated_at = _now()
    order.events.append(OrderEvent(status="CANCELLED", at=order.updated_at))
    s.flush()
    return _order_out(order, message=f"Order {order.id} cancelled.")


def list_orders(s: Session, user: User, limit: int = 10) -> OrderList:
    orders = list(s.scalars(select(Order).where(Order.user_id == user.id).order_by(Order.placed_at.desc(), Order.id.desc()).limit(limit)
                            .options(selectinload(Order.items), selectinload(Order.events),
                                     selectinload(Order.restaurant))))
    for o in orders:
        advance_order(o)
    s.flush()
    return OrderList(orders=[_order_out(o) for o in orders])


def advance_all_active(s: Session) -> list[str]:
    """Background simulator tick. Returns ids of orders whose status changed."""
    changed = []
    for o in s.scalars(select(Order).where(Order.status.notin_(["DELIVERED", "CANCELLED"]))
                       .options(selectinload(Order.events))):
        if advance_order(o):
            changed.append(o.id)
    return changed


def usual_orders(s: Session, user: User, limit: int = 3) -> list[dict]:
    """Preference memory: the user's most frequently ordered dishes."""
    rows = s.execute(select(OrderItem.dish_id, OrderItem.name, Order.restaurant_id)
                     .join(Order, Order.id == OrderItem.order_id)
                     .where(Order.user_id == user.id, Order.status != "CANCELLED")).all()
    counts: dict[tuple, int] = {}
    for dish_id, name, rid in rows:
        counts[(dish_id, name, rid)] = counts.get((dish_id, name, rid), 0) + 1
    top = sorted(counts.items(), key=lambda kv: -kv[1])[:limit]
    out = []
    for (dish_id, name, rid), n in top:
        r = s.get(Restaurant, rid)
        out.append({"dish_id": dish_id, "name": name, "restaurant_id": rid,
                    "restaurant_name": r.name if r else rid, "times_ordered": n})
    return out
