"""Guardrails enforced in code. The LLM never gets a path around these:

* diet / allergen checks run inside add_to_cart, update_cart_item and again in preview_order
  and place_order (defence in depth, the cart could predate a profile change);
* restaurant text is sanitised before any tool returns it, and nothing in restaurant data is
  ever able to change state (there is no tool that sets the delivery address);
* place_order needs a confirmation id that only preview_order mints (see commerce.py).
"""
from __future__ import annotations

import re

_DIET_ALIASES = {
    "veg": "veg", "vegetarian": "veg", "pure veg": "veg",
    "jain": "jain",
    "egg": "eggetarian", "eggetarian": "eggetarian", "ovo": "eggetarian",
    "nonveg": "nonveg", "non-veg": "nonveg", "non_veg": "nonveg", "non veg": "nonveg", "any": "nonveg",
}
ACCEPTED_ALLERGENS = ("dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish")
# (pattern, dataset tags), tried in order; matched text is removed so "peanut" doesn't also hit the generic "nut".
# Generic "nut(s)" means both nut tags. Fish maps to shellfish, the dataset's only seafood tag (fail safe).
_ALLERGEN_PATTERNS = (
    (r"tree ?nuts?|walnuts?|pistachios?|hazelnuts?|cashews?|almonds?|pecans?", ("tree_nut",)),
    (r"peanuts?|groundnuts?", ("peanut",)),
    (r"nuts?", ("peanut", "tree_nut")),
    (r"soy\w*", ("soy",)),
    (r"gluten|wheat", ("gluten",)),
    (r"dairy|milk|lactose", ("dairy",)),
    (r"eggs?", ("egg",)),
    (r"shellfish|prawns?|shrimps?|crabs?|lobsters?|seafood|fish", ("shellfish",)),
)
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
    """Map free text to dataset allergen tags. A word that maps to no tag (e.g. "sesame") is kept, lower-cased,
    and enforced by name matching in allergen_violation: a dropped allergen would let an unsafe dish through."""
    out: list[str] = []
    for a in items or []:
        text = re.sub(r"[_\-]+", " ", str(a).lower()).strip()
        if not text:
            continue
        found: list[str] = []
        for pattern, tags in _ALLERGEN_PATTERNS:
            text, n = re.subn(rf"\b(?:{pattern})\b", " ", text)
            if n:
                found.extend(tags)
        found = found or [str(a).lower().strip()[:40]]
        out.extend(t for t in found if t not in out)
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
    mine = set(user_allergens or [])
    hit = sorted(dish_allergens(dish) & mine)
    if hit:
        return f"{dish.name} contains {', '.join(hit)}, which is in your allergen list"
    # Allergens outside the dataset's tags: the dataset only gives us a dish name to match against.
    name = dish.name.lower()
    by_name = sorted(a for a in mine - set(ACCEPTED_ALLERGENS) if a.rstrip("s") in name or a in name)
    if by_name:
        return (f"{dish.name} may contain {', '.join(by_name)} (matched by name or ingredients), "
                f"which is in your allergen list")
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
