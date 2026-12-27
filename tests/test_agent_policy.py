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

        if step[0] == "raise":
            raise RuntimeError(step[1])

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
    """The cart changes after the preview (another tab, a group-order friend): "yes" must not place the old
    preview; the user gets a fresh preview instead."""
    from app.mcp_server import run_tool
    uid = make_user("veg")
    g = Genie(client=FakeLLM([("tool", "add_to_cart", {"dish_id": "D0001"}), ("tool", "preview_order", {}),
                              ("text", "Shall I?")]), fallbacks=[])
    run(g, uid, "masala dosa")
    run_tool(uid, "update_cart_item", {"dish_id": "D0001", "quantity": 2})
    ev = run(g, uid, "yes")
    assert not results(ev, "place_order")[0]["ok"]
    assert results(ev, "preview_order")[0]["ok"]   # fresh preview, no order
    assert "fresh" in "".join(e["delta"] for e in ev if e["type"] == "text")
    assert g.state(uid, "c").pending is not None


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


def test_model_cannot_empty_the_cart_on_its_own(make_user):
    """Screenshot bug: the model called add_to_cart(replace_cart=true) and wiped the user's cart."""
    uid = make_user("veg")
    g = Genie(client=FakeLLM([("tool", "add_to_cart", {"dish_id": "D0001"}), ("text", "Added."),
                              ("tool", "add_to_cart", {"dish_id": "D0003", "replace_cart": True}), ("text", "Added."),
                              ("tool", "add_to_cart", {"dish_id": "D0005", "replace_cart": True}), ("text", "Done.")]),
              fallbacks=[])
    run(g, uid, "masala dosa please")
    ev = run(g, uid, "also add D0003")
    cart = [e for e in ev if e["type"] == "cart"][-1]["cart"]
    assert {"D0001", "D0003"} <= {i["dish_id"] for i in cart["items"]}
    ev = run(g, uid, "start over and just get me D0005")
    cart = [e for e in ev if e["type"] == "cart"][-1]["cart"]
    assert [i["dish_id"] for i in cart["items"]] == ["D0005"]


def test_agent_schemas_drop_numeric_bounds():
    import asyncio as _a
    specs = _a.run(Genie(client=FakeLLM([]), fallbacks=[]).tools())
    blob = json.dumps(specs)
    assert '"minimum"' not in blob and '"maximum"' not in blob


def test_llm_failure_after_tools_gives_a_real_summary(make_user):
    uid = make_user("veg")
    llm = FakeLLM([("tool", "add_to_cart", {"dish_id": "D0001"}), ("raise", "Failed to parse tool call arguments")])
    ev = run(Genie(client=llm, fallbacks=[]), uid, "add a masala dosa")
    text = "".join(e["delta"] for e in ev if e["type"] == "text")
    assert "Mysore Masala Dosa" in text and "₹" in text
    assert not any(e["type"] == "error" for e in ev)


def test_empty_search_uses_the_users_words(make_user):
    uid = make_user("nonveg", city="Mumbai")
    llm = FakeLLM([("tool", "search_dishes", {"query": None}), ("text", "ok")])
    ev = run(Genie(client=llm, fallbacks=[]), uid, "also add veg hakka noodles")
    res = results(ev, "search_dishes")[0]["result"]
    assert res["applied_filters"]["query"] == "also add veg hakka noodles"
    assert res["dishes"] and all("noodles" in d["name"].lower() for d in res["dishes"][:3])


def test_long_wait_on_strong_models_falls_back_to_weak_before_failing(make_user):
    import httpx
    from openai import RateLimitError
    from app.agent import genie as GN
    GN._COOLDOWN.clear()

    class Client:
        def __init__(self):
            self.models = []
            self.chat = NS(completions=NS(create=self.create))

        async def create(self, **kw):
            self.models.append(kw["model"])
            if kw["model"] != "openai/gpt-oss-20b":
                req = httpx.Request("POST", "https://x")
                raise RateLimitError("Rate limit reached. Please try again in 50s.",
                                     response=httpx.Response(429, request=req), body=None)
            return await FakeLLM([("text", "hello from the fallback")]).create(**kw)

    cl = Client()
    g = Genie(client=cl, fallbacks=["qwen/qwen3.8-27b", "openai/gpt-oss-20b"])
    ev = run(g, make_user("veg"), "masala dosa please")
    assert "hello from the fallback" in "".join(e.get("delta", "") for e in ev if e["type"] == "text")
    assert cl.models[-1] == "openai/gpt-oss-20b" and "openai/gpt-oss-20b" not in cl.models[:2]
    GN._COOLDOWN.clear()


INVENTED = "Here are a few:\n- **Chocolate Lava Cake** – Dosa Cafe 8 – ₹250\n- **Mango Kulfi** – Dosa Cafe 8 – ₹150"


def test_invented_dishes_are_retracted_and_model_must_search(make_user):
    """Screenshot bug: 'okay list them' got a list of desserts no tool had returned."""
    uid = make_user("nonveg", city="Mumbai")
    llm = FakeLLM([("text", INVENTED), ("tool", "search_dishes", {"query": "dessert"}),
                   ("text", "Sorry, there are no desserts in Mumbai on Twiggy.")])
    ev = run(Genie(client=llm, fallbacks=[]), uid, "list some desserts")
    kinds = [e["type"] for e in ev]
    assert "retract" in kinds and results(ev, "search_dishes")
    after = "".join(e["delta"] for e in ev[kinds.index("retract"):] if e["type"] == "text")
    assert "Lava" not in after and "no desserts" in after


def test_ask_only_turn_cannot_list_dishes(make_user):
    uid = make_user("veg")
    llm = FakeLLM([("text", "Which do you fancy? " + INVENTED), ("text", "Sweet, spicy or something light?")])
    ev = run(Genie(client=llm, fallbacks=[]), uid, "surprise me")
    final = "".join(e["delta"] for e in ev[[e["type"] for e in ev].index("retract"):] if e["type"] == "text")
    assert "₹" not in final and final.endswith("?")


def test_real_dishes_are_not_flagged(make_user):
    uid = make_user("veg")
    llm = FakeLLM([("tool", "search_dishes", {"query": "dosa"}), ("text", "- **Mysore Masala Dosa** – ₹343"),
                   ("text", "should not be needed")])
    ev = run(Genie(client=llm, fallbacks=[]), uid, "masala dosa options")
    assert "retract" not in [e["type"] for e in ev]


# ---------------------------------------------------------------- fast paths (no LLM call)
def test_fastpath_phrasings():
    from app.agent.fastpath import plan
    P = lambda t, pending=False: (plan(t, pending=pending, was_negative=False) or ("llm",))[0]  # noqa: E731
    for t in ["place the order", "checkout", "review my cart and place the order", "confirm my order please",
              "Review my cart and show me the order preview. Warn me about anything: budget, the ₹2,000 limit, "
              "allergies or diet, closed restaurants, separate deliveries."]:
        assert P(t) == "preview_order", t
    for t in ["track my order", "where is my order?", "track ORD-1A2B3C4D", "mera order kahan hai", "order status"]:
        assert P(t) == "track_order", t
    assert plan("track ORD-1A2B3C4D", pending=False, was_negative=False)[1] == {"order_id": "ORD-1A2B3C4D"}
    for t in ["cancel my order", "cancel order ORD-1A2B3C4D", "cancel ORD-1A2B3C4D"]:
        assert P(t) == "cancel_order", t
    assert P("show my cart") == "view_cart" and P("what's in my cart?") == "view_cart"
    assert P("yes", pending=True) == "place_order" and P("haan", pending=True) == "place_order"
    # anything with more in it goes to the model
    for t in ["yes", "place the order for paneer biryani", "track my order and add a dessert", "add a dosa",
              "cancel the biryani", "where is the best biryani?", "show me the cart and suggest a drink"]:
        assert P(t) == "llm", t
    assert plan("no", pending=False, was_negative=True)[0] == "none"


def _llm_calls(ev):
    return next(e for e in ev if e["type"] == "done")["llm_calls"]


def test_fastpath_checkout_yes_track_cancel_without_llm(make_user):
    from app.mcp_server import run_tool
    uid = make_user("veg")
    run_tool(uid, "add_to_cart", {"dish_id": "D0001"})
    g = Genie(client=FakeLLM([]), fallbacks=[])  # any LLM call would fail the test
    ev = run(g, uid, "place the order")
    assert results(ev, "preview_order")[0]["ok"] and _llm_calls(ev) == 0
    text = "".join(e["delta"] for e in ev if e["type"] == "text")
    assert "Shall I place this order?" in text and "✅" in text
    ev = run(g, uid, "yes")
    o = results(ev, "place_order")[0]
    assert o["ok"] and _llm_calls(ev) == 0
    assert "cancel until" in "".join(e["delta"] for e in ev if e["type"] == "text")
    ev = run(g, uid, "track my order")
    assert results(ev, "track_order")[0]["ok"] and _llm_calls(ev) == 0
    ev = run(g, uid, "cancel my order")
    c = results(ev, "cancel_order")[0]
    assert c["ok"] and c["result"]["order_id"] == o["result"]["order_id"] and _llm_calls(ev) == 0


def test_fastpath_high_value_still_needs_two_yeses(make_user):
    from app.mcp_server import run_tool
    uid = make_user("veg")
    run_tool(uid, "add_to_cart", {"dish_id": "D0001", "quantity": 7})  # ₹2,401
    g = Genie(client=FakeLLM([]), fallbacks=[])
    run(g, uid, "checkout")
    first = run(g, uid, "yes")
    assert not results(first, "place_order")[0]["ok"]
    assert "second yes" in "".join(e["delta"] for e in first if e["type"] == "text")
    assert results(run(g, uid, "yes"), "place_order")[0]["ok"]


def test_fastpath_no_keeps_cart_and_places_nothing(make_user):
    from app.mcp_server import run_tool
    uid = make_user("veg")
    run_tool(uid, "add_to_cart", {"dish_id": "D0001"})
    g = Genie(client=FakeLLM([]), fallbacks=[])
    run(g, uid, "place the order")
    ev = run(g, uid, "no")
    assert not [e for e in ev if e["type"] == "tool_call"] and _llm_calls(ev) == 0
    assert g.state(uid, "c").pending is None
    assert run_tool(uid, "view_cart", {})["items"]


def test_empty_model_reply_after_tools_gets_a_summary(make_user):
    """The model ran add_to_cart, then returned an empty message: the user must still get a real reply."""
    uid = make_user("veg")
    g = Genie(client=FakeLLM([("tool", "add_to_cart", {"dish_id": "D0001"}), ("text", "")]), fallbacks=[])
    ev = run(g, uid, "add a mysore masala dosa")
    text = "".join(e["delta"] for e in ev if e["type"] == "text")
    assert "Mysore Masala Dosa" in text and "place the order" in text
    assert not [m for m in g.state(uid, "c").messages if m["role"] == "assistant" and not m.get("content")
                and not m.get("tool_calls")]


def test_empty_model_reply_without_tools_is_retried_once(make_user):
    uid = make_user("veg")
    g = Genie(client=FakeLLM([("text", ""), ("text", "Sure, what would you like?")]), fallbacks=[])
    ev = run(g, uid, "hello there, I want a dosa")
    assert "what would you like" in "".join(e["delta"] for e in ev if e["type"] == "text")
    g2 = Genie(client=FakeLLM([("text", ""), ("text", "")]), fallbacks=[])
    ev = run(g2, uid, "hello there, I want a dosa", conv="d")
    assert "lost track" in "".join(e["delta"] for e in ev if e["type"] == "text")
