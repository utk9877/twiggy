"""Create tables and load the Twiggy dataset (ids kept exactly: R001.., D0001..).
Also creates the demo logins documented in the README. Idempotent."""
from __future__ import annotations

import json

from sqlalchemy import func, select

from app.auth import hash_password
from app.config import DATA_DIR
from app.db import Base, engine, session_scope
from app.geo import CITY_CENTERS
from app.models import Dish, Restaurant, User

DEMO_USERS = [
    # email, password, name, diet, allergens, city, address, budget
    ("demo@twiggy.app", "twiggy123", "Asha (veg, peanut allergy)", "veg", ["peanut"], "Bengaluru",
     "12 MG Road, Bengaluru", 500),
    ("jain@twiggy.app", "twiggy123", "Mehul (Jain, gluten-free)", "jain", ["gluten"], "Mumbai",
     "4 Marine Drive, Mumbai", 400),
    ("foodie@twiggy.app", "twiggy123", "Ravi (non-veg, shellfish allergy)", "nonveg", ["shellfish"], "Hyderabad",
     "Road No. 10, Banjara Hills, Hyderabad", 800),
]


def init_db() -> None:
    Base.metadata.create_all(engine)
    with session_scope() as s:
        if s.scalar(select(func.count()).select_from(Restaurant)) == 0:
            restaurants = json.loads((DATA_DIR / "restaurants.json").read_text())
            dishes = json.loads((DATA_DIR / "dishes.json").read_text())
            s.add_all(Restaurant(**r) for r in restaurants)
            s.flush()
            s.add_all(Dish(**d) for d in dishes)
        for email, pw, name, diet, allergens, city, address, budget in DEMO_USERS:
            if s.scalar(select(User).where(User.email == email)) is None:
                lat, lng = CITY_CENTERS[city]
                s.add(User(email=email, name=name, password_hash=hash_password(pw), diet=diet,
                           allergens=allergens, city=city, address=address, lat=lat, lng=lng, budget=budget))


if __name__ == "__main__":
    init_db()
    print("seeded")
