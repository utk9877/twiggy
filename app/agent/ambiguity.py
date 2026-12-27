"""Ask-vs-act, decided in code before the LLM runs.

Genie ACTS when the message carries a food signal it can search on (a dish word, cuisine, meal,
taste, diet, restaurant, budget or an order-management verb). It ASKS one clarifying question, with
tools disabled for that turn, when:
  * the message has no food signal at all ("something nice", "surprise me"), or
  * it is an edit that points at nothing ("make it two", "one more") while the cart is empty and
    nothing has been discussed yet.
Everything else is left to the model, whose prompt also allows a clarifying question."""
from __future__ import annotations

import difflib
import json
import re
from functools import lru_cache

from app.config import DATA_DIR

_GENERIC = """
biryani dessert desserts sweet sweets meetha mithai spicy teekha mild light heavy healthy lunch dinner breakfast
snack snacks brunch supper meal thali curry rice roll rolls salad soup noodles momos pizza burger dosa idli paneer
chicken mutton fish prawn egg veg vegetarian nonveg non-veg jain vegan chinese south north indian street food
seafood starter starters drink drinks chai coffee juice cake icecream ice cream chaat fried tikka kebab gravy bread
naan roti paratha usual again repeat track status where cancel order orders cart preview checkout place budget under
below cheap cheapest fast quick quickly minutes mins protein gluten dairy peanut nut nuts soy shellfish allergic
allergy khana khaana bhook hungry recommend recommendation best popular top rated rating
""".split()
_DANGLING = re.compile(r"^\s*(make it|make that|same|one more|another|add another|double it|change it|swap it|"
                       r"remove it|more of (it|that)|ek aur|do kar do)\b", re.I)


@lru_cache(maxsize=1)
def _vocab() -> frozenset[str]:
    words = set(_GENERIC)
    for f in ("dishes.json", "restaurants.json"):
        for row in json.loads((DATA_DIR / f).read_text()):
            for key in ("name", "cuisine"):
                for w in re.findall(r"[a-z]+", str(row.get(key, "")).lower()):
                    if len(w) > 2 and w not in {"the", "and", "large", "regular", "combo", "special"}:
                        words.add(w)
    return frozenset(words)


def clarification_reason(text: str, cart_empty: bool, has_history: bool) -> str | None:
    t = text.lower()
    if _DANGLING.match(t) and cart_empty and not has_history:
        return "dangling_reference"
    if re.search(r"\b[rd]\d{3,4}\b", t) or re.search(r"\d{2,5}", t):
        return None  # ids, prices, quantities: actionable
    tokens = set(re.findall(r"[a-z]+", t))
    if tokens & _vocab():
        return None
    # misspellings ("deserts", "panner", "biriyani") still count as a food signal
    vocab = sorted(_vocab())
    if any(difflib.get_close_matches(w, vocab, n=1, cutoff=0.8) for w in tokens if len(w) >= 5):
        return None
    if has_history:
        return None  # a follow-up like "the second one" relies on context; let the model handle it
    return "no_food_signal"
