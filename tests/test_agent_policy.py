"""Genie's code-level policy, tested with a scripted fake LLM that tries to misbehave."""
import asyncio
import json
from types import SimpleNamespace as NS

from app.agent.genie import Genie, is_affirmative, parse_spend_cap
from app.agent.ambiguity import clarification_reason


class FakeLLM:
    """Each create() call pops the next scripted response: ("text", str) or ("tool", name, args)."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self.chat = NS(completions=NS(create=self.create))

    async def create(self, **kw):
        self.calls.append(kw)
        step = self.script.pop(0) if self.script else ("text", "ok")

        async def gen():
            if step[0] == "text":
                yield NS(choices=[NS(delta=NS(content=step[1], tool_calls=None))], usage=None)
            elif step[0] == "say+tool":  # text, then a tool call in the same step
                yield NS(choices=[NS(delta=NS(content=step[1], tool_calls=None))], usage=None)
                tc = NS(index=0, id=f"call_{len(self.calls)}", function=NS(name=step[2], arguments=json.dumps(step[3])))
                yield NS(choices=[NS(delta=NS(content=None, tool_calls=[tc]))], usage=None)
            else:
                tc = NS(index=0, id=f"call_{len(self.calls)}",
                        function=NS(name=step[1], arguments=json.dumps(step[2])))
                yield NS(choices=[NS(delta=NS(content=None, tool_calls=[tc]))], usage=None)
            yield NS(choices=[], usage=NS(prompt_tokens=100, completion_tokens=10))
        return gen()


def run(genie, uid, text, conv="c"):
    async def go():
        return [ev async for ev in genie.run_turn(uid, conv, text)]
    return asyncio.run(go())


def results(events, name):
    return [e for e in events if e["type"] == "tool_result" and e["name"] == name]


def test_model_cannot_place_in_same_turn_as_preview(make_user):
    uid = make_user("veg")
    llm = FakeLLM([("tool", "add_to_cart", {"dish_id": "D0001"}), ("tool", "preview_order", {}),
                   ("tool", "place_order", {"confirmation_id": "whatever"}), ("text", "Shall I place it?")])
    g = Genie(client=llm, fallbacks=[])
    ev = run(g, uid, "masala dosa please, order it")
    placed = results(ev, "place_order")
    assert placed and not placed[0]["ok"] and placed[0]["blocked_by"] == "genie_policy"


def test_place_after_yes_uses_code_held_confirmation_id(make_user):
    uid = make_user("veg")
    g = Genie(client=FakeLLM([("tool", "add_to_cart", {"dish_id": "D0001"}), ("tool", "preview_order", {}),
                              ("text", "Shall I place it?"),
                              ("tool", "place_order", {"confirmation_id": "hallucinated"}), ("text", "Done")]),
              fallbacks=[])
    run(g, uid, "masala dosa please")
    ev = run(g, uid, "yes")
    placed = results(ev, "place_order")
    assert placed[0]["ok"], placed
    assert any(e["type"] == "order" for e in ev)


def test_no_yes_means_no_order(make_user):
    uid = make_user("veg")
    g = Genie(client=FakeLLM([("tool", "add_to_cart", {"dish_id": "D0001"}), ("tool", "preview_order", {}),
                              ("text", "Shall I?"), ("tool", "place_order", {"confirmation_id": "x"}),
                              ("text", "ok")]), fallbacks=[])
    run(g, uid, "masala dosa please")
    ev = run(g, uid, "hmm what about desserts")
    assert not results(ev, "place_order")[0]["ok"]


def test_high_value_needs_two_yeses(make_user):
    uid = make_user("veg")
    g = Genie(client=FakeLLM([("tool", "add_to_cart", {"dish_id": "D0001", "quantity": 7}),
                              ("tool", "preview_order", {}), ("text", "₹2401, shall I?"),
                              ("tool", "place_order", {"confirmation_id": "x"}), ("text", "Are you sure?"),
                              ("tool", "place_order", {"confirmation_id": "x"}), ("text", "Placed")]),
              fallbacks=[])
    run(g, uid, "7 mysore masala dosas")
    first = run(g, uid, "yes")
    assert not results(first, "place_order")[0]["ok"]
    second = run(g, uid, "yes")
    assert results(second, "place_order")[0]["ok"]


def test_stated_budget_is_a_hard_cap(make_user):
    uid = make_user("veg")
    g = Genie(client=FakeLLM([("tool", "add_to_cart", {"dish_id": "D0001", "quantity": 1}), ("text", "?")]),
              fallbacks=[])
    ev = run(g, uid, "dosa under 300")  # D0001 costs 343
    r = results(ev, "add_to_cart")[0]
    assert not r["ok"] and "300" in r["error"]


def test_cart_change_invalidates_pending_yes(make_user):
    uid = make_user("veg")
    g = Genie(client=FakeLLM([("tool", "add_to_cart", {"dish_id": "D0001"}), ("tool", "preview_order", {}),
                              ("text", "Shall I?"),
                              ("tool", "update_cart_item", {"dish_id": "D0001", "quantity": 2}),
                              ("tool", "place_order", {"confirmation_id": "x"}), ("text", "?")]), fallbacks=[])
    run(g, uid, "masala dosa")
    ev = run(g, uid, "yes")
    assert not results(ev, "place_order")[0]["ok"]


def test_ambiguous_request_gets_no_tools(make_user):
    uid = make_user("veg")
    llm = FakeLLM([("text", "What are you in the mood for: South Indian, Chinese or dessert?")])
    ev = run(Genie(client=llm, fallbacks=[]), uid, "something nice")
    assert "tools" not in llm.calls[0]
    assert any(e["type"] == "policy" and e["decision"] == "ask" for e in ev)


def test_parsers():
    assert is_affirmative("Yes please") and is_affirmative("haan") and not is_affirmative("yes but add a coke")
    assert parse_spend_cap("something spicy under 300 that arrives in 30 minutes") == 300
    assert parse_spend_cap("chicken biryani for two") is None
    assert clarification_reason("make it two", cart_empty=True, has_history=False) == "dangling_reference"
    assert clarification_reason("get me a light jain lunch", cart_empty=True, has_history=False) is None


def test_fabricated_tool_result_is_retracted_and_retried(make_user):
    uid = make_user("veg")
    llm = FakeLLM([("text", 'Added! ```json {"ok": true, "result": {"cart_id": "C1"}} ```'),
                   ("tool", "add_to_cart", {"dish_id": "D0001"}), ("text", "Added the dosa.")])
    ev = run(Genie(client=llm, fallbacks=[]), uid, "masala dosa please")
    assert any(e["type"] == "retract" for e in ev)
    assert results(ev, "add_to_cart")[0]["ok"]


def test_search_flags_missing_exact_dish(make_user, call):
    uid = make_user("veg", city="Pune")  # Pune has no Paneer Biryani in the dataset
    r = call(uid, "search_dishes", {"query": "paneer biryani"})
    assert r["note"] and "paneer" in r["note"]
    r2 = call(uid, "search_dishes", {"query": "chilli paneer"})
    assert r2["note"] is None and r2["count"] > 0


def test_repeat_preview_keeps_confirmations(make_user):
    uid = make_user("veg")
    g = Genie(client=FakeLLM([("tool", "add_to_cart", {"dish_id": "D0001", "quantity": 7}),
                              ("tool", "preview_order", {}), ("text", "₹2401, shall I?"),
                              ("tool", "preview_order", {}), ("text", "Sure? It's above ₹2000."),
                              ("tool", "place_order", {"confirmation_id": "x"}), ("text", "Placed")]),
              fallbacks=[])
    run(g, uid, "7 mysore masala dosas")
    run(g, uid, "yes")            # model needlessly previews again; the first yes must still count
    ev = run(g, uid, "yes")
    assert results(ev, "place_order")[0]["ok"]


def test_compact_schema_keeps_optionals_nullable():
    from app.agent.compact import compact_schema
    s = compact_schema({"type": "object", "properties": {"max_price": {"anyOf": [{"type": "integer"}, {"type": "null"}],
                                                                       "default": None, "title": "Max Price"}}})
    assert s["properties"]["max_price"] == {"type": ["integer", "null"]}


def test_add_to_cart_is_not_a_yes_and_false_claim_is_retracted(make_user):
    """Screenshot bug: after a preview the user typed 'add to cart'; the model wrote 'Placing the order now.'
    and called place_order. The policy blocks it, and the false claim is taken back."""
    uid = make_user("veg")
    llm = FakeLLM([("tool", "add_to_cart", {"dish_id": "D0001"}), ("tool", "preview_order", {}),
                   ("text", "Shall I place this order?"),
                   ("say+tool", "Placing the order now.", "place_order", {"confirmation_id": "x"}),
                   ("text", "It's already in your cart. Shall I place the order?")])
    g = Genie(client=llm, fallbacks=[])
    run(g, uid, "masala dosa please")
    ev = run(g, uid, "add to cart")
    assert results(ev, "place_order")[0]["blocked_by"] == "genie_policy"
    assert not any(e["type"] == "order" for e in ev)
    kinds = [e["type"] for e in ev]
    assert "retract" in kinds
    after = "".join(e["delta"] for e in ev[kinds.index("retract"):] if e["type"] == "text")
    assert "Placing" not in after and "already in your cart" in after
