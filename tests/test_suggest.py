"""Rolling suggestions only name dishes that exist, are open and are safe for the user."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app import commerce as C
from app import suggest
from app.db import session_scope
from app.models import User

IST = timezone(timedelta(hours=5, minutes=30))


def _names(s, user):
    return {suggest._base(d.name) for d in suggest._safe_dishes(s, user)}


def test_suggestions_name_only_safe_open_dishes(make_user):
    for diet, city in (("veg", "Bengaluru"), ("jain", "Mumbai"), ("nonveg", "Hyderabad")):
        uid = make_user(diet, city=city)
        with session_scope() as s:
            u = s.get(User, uid)
            safe = _names(s, u)
            all_names = {suggest._base(n) for n in s.scalars(select(C.Dish.name))}
            for hour in (8, 13, 17, 21, 2):
                sg = suggest.build(s, u, now=datetime(2026, 12, 27, hour, tzinfo=IST))
                assert 5 <= len(sg) <= 12
                texts = [x["text"] for x in sg]
                assert len(set(texts)) == len(texts)
                for t in texts:
                    for n in all_names:
                        if n.lower() in t.lower():
                            assert n in safe, (diet, city, t)


def test_no_dessert_prompt_where_there_are_no_desserts(make_user):
    uid = make_user("veg", city="Mumbai")
    with session_scope() as s:
        u = s.get(User, uid)
        has_desserts = any(r.cuisine == "Desserts" and r.is_open for r in C._load_restaurants(s, "Mumbai"))
        sg = suggest.build(s, u)
        assert not has_desserts  # the dataset has no open dessert place in Mumbai
        assert not any("meetha" in x["text"] or "dessert" in x["text"].lower() for x in sg)
