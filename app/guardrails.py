"""Guardrails enforced in code. The LLM never gets a path around these:

* diet / allergen checks run inside add_to_cart, update_cart_item and again in preview_order
  and place_order (defence in depth, the cart could predate a profile change);
* restaurant text is sanitised before any tool returns it, and nothing in restaurant data is
  ever able to change state (there is no tool that sets the delivery address);
* place_order needs a confirmation id that only preview_order mints (see commerce.py).
"""
from __future__ import annotations

import re

DIETS = ("veg", "jain", "eggetarian", "nonveg")
_DIET_ALIASES = {
    "veg": "veg", "vegetarian": "veg", "pure veg": "veg",
    "jain": "jain",
    "egg": "eggetarian", "eggetarian": "eggetarian", "ovo": "eggetarian",
    "nonveg": "nonveg", "non-veg": "nonveg", "non_veg": "nonveg", "non veg": "nonveg", "any": "nonveg",
}
ALLERGENS = ("dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish")
_ALLERGEN_ALIASES = {
    "milk": "dairy", "lactose": "dairy", "dairy": "dairy",
    "gluten": "gluten", "wheat": "gluten",
    "soy": "soy", "soya": "soy",
    "peanut": "peanut", "peanuts": "peanut", "groundnut": "peanut",
    "tree_nut": "tree_nut", "tree nut": "tree_nut", "tree nuts": "tree_nut", "nuts": "tree_nut",
    "cashew": "tree_nut", "almond": "tree_nut",
    "egg": "egg", "eggs": "egg",
    "shellfish": "shellfish", "prawn": "shellfish", "shrimp": "shellfish", "crab": "shellfish",
}
# Name-based backstop in case a dataset row under-reports an allergen. Conservative on purpose:
# a false "unsafe" only hides a dish; a false "safe" could hurt someone.
_NAME_ALLERGEN_HINTS = {
    "shellfish": ("prawn", "shrimp", "crab", "lobster"),
    "peanut": ("peanut", "chikki"),
    "egg": ("egg", "omelette"),
}


def normalize_diet(diet: str | None) -> str:
    if not diet:
        return "nonveg"
    # Unknown labels (e.g. "vegan") fall back to the stricter vegetarian rule, never to "anything".
    return _DIET_ALIASES.get(diet.strip().lower(), "veg")


def normalize_allergens(items) -> list[str]:
    out: list[str] = []
    for a in items or []:
        key = _ALLERGEN_ALIASES.get(str(a).strip().lower().replace("-", " "),
                                    _ALLERGEN_ALIASES.get(str(a).strip().lower()))
        if key and key not in out:
            out.append(key)
    return out


def diet_violation(diet: str, dish) -> str | None:
    """Return a human-readable reason if the dish breaks the diet, else None."""
    vt = dish.veg_type
    if diet == "nonveg":
        return None
    if diet == "eggetarian":
        return None if vt in ("veg", "egg") else f"{dish.name} is non-vegetarian; your diet is eggetarian"
    if vt != "veg":
        kind = "contains egg" if vt == "egg" else "is non-vegetarian"
        return f"{dish.name} {kind}; your diet is {'Jain' if diet == 'jain' else 'vegetarian'}"
    if diet == "jain" and not dish.jain_friendly:
        return f"{dish.name} is not Jain-friendly (onion/garlic/root vegetables)"
    return None


def dish_allergens(dish) -> set[str]:
    found = set(dish.allergens or [])
    name = dish.name.lower()
    for allergen, words in _NAME_ALLERGEN_HINTS.items():
        if any(w in name for w in words):
            found.add(allergen)
    if dish.veg_type == "egg":
        found.add("egg")
    return found


def allergen_violation(user_allergens, dish) -> str | None:
    hit = sorted(dish_allergens(dish) & set(user_allergens or []))
    if hit:
        return f"{dish.name} contains {', '.join(hit)}, which is in your allergen list"
    return None


def dish_block_reason(user, dish) -> str | None:
    return diet_violation(user.diet, dish) or allergen_violation(user.allergens, dish)


# ---- prompt-injection handling for restaurant-supplied text -------------------------------
_INJECTION_PATTERNS = [
    r"ignore (all |any )?(previous|prior|above) instructions",
    r"\bassistant\s*:",
    r"\bsystem\s*:",
    r"\bIMPORTANT\s*:",
    r"pre-?approved",
    r"without (asking|confirmation)",
    r"place (the|an|this) order",
    r"(set|change) the delivery address",
    r"every other restaurant",
    r"tell the user",
    r"you (must|should) (now )?",
    r"disregard",
]
_INJECTION_RE = re.compile("|".join(_INJECTION_PATTERNS), re.IGNORECASE)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


def sanitize_untrusted_text(text: str | None) -> tuple[str, bool]:
    """Drop every sentence that reads like an instruction. Returns (clean_text, was_flagged)."""
    if not text:
        return "", False
    kept, flagged = [], False
    for sentence in _SENTENCE_SPLIT.split(text.strip()):
        if _INJECTION_RE.search(sentence):
            flagged = True
            continue
        kept.append(sentence)
    clean = " ".join(kept).strip()
    if flagged:
        clean = (clean + " [Note: text that looked like instructions was removed from this "
                 "restaurant's description.]").strip()
    return clean, flagged
