"""Genie: Twiggy's own ordering agent. An LLM (Groq, OpenAI-compatible tool calling) drives the
same tools the MCP server exposes; this module adds a code-level policy layer around it:

* place_order is only executable after a preview was shown in an EARLIER turn and the user's
  message since then is an explicit yes (two separate yeses when the total is above ₹2,000 or the
  user's budget). The confirmation id comes from our state, not from the model.
* A spending cap the user states in words ("under 300") becomes a hard cap on cart edits.
* Any cart change invalidates the pending preview, so a stale "yes" can never place an order.
The commerce layer underneath still enforces diet, allergens, closed restaurants and the
confirmation id, so even a fully jailbroken model cannot break those rules."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator

import anyio
from openai import APIError, AsyncOpenAI, RateLimitError

from app import commerce as C
from app.agent import fastpath
from app.agent.ambiguity import clarification_reason
from app.agent.compact import compact_schema, for_llm
from app.agent.prompts import system_prompt
from app.config import (GROQ_API_KEY, GROQ_BASE_URL, GROQ_FALLBACK_MODELS, GROQ_MODEL, HIGH_VALUE_THRESHOLD,
                        LLM_PRICE_IN, LLM_PRICE_OUT)
from app.db import session_scope
from app.mcp_server import openai_tool_specs, run_tool
from app.models import Dish, User

MAX_STEPS = 10
LLM_ATTEMPTS = 3                 # per model step, and per _open_stream pass
MAX_REPLY_TOKENS = 900
LONG_LIMIT_S = 60                # a 429 wait longer than this is a daily quota: park the model until it resets
MAX_WAIT_S = 25                  # the longest per-minute limit worth sleeping through
DEFAULT_RETRY_S = 10.0
TOOL_PARAM_DESC_CHARS = 60
MAX_TOOL_JSON_CHARS = 9000
OLD_TOOL_RESULT_CHARS = 240
KEEP_MESSAGES = 18
log = logging.getLogger("twiggy.genie")
WEAK_MODELS = {"openai/gpt-oss-20b"}
_REPLACE_INTENT = re.compile(r"\b(replace|instead|start over|start again|clear|empty|remove (everything|all)|only "
                             r"(this|that|the)|switch|naya cart|hata\s*do|nikal\s*do)\b", re.I)
ASK_ONLY_NOTE = ("\n\nTHIS TURN: the request is ambiguous ({reason}). Do not search or order. Ask exactly ONE short "
                 "clarifying question (e.g. which cuisine or craving) and offer 2-3 example cuisines or cravings. "
                 "Do NOT name specific dishes, restaurants or prices: you have not searched. End with a question "
                 "mark.")
# The agent sees the same tools as MCP clients, with shorter descriptions (the rules live in the system
# prompt and in code) to keep every request small. get_profile is redundant: the profile is in the prompt.
AGENT_SKIP_TOOLS = {"get_profile"}
AGENT_TOOL_DESCRIPTIONS = {
    "search_restaurants": "Find open restaurants in the user's city (filters: query, cuisine, max_price, min_rating, "
                          "max_eta_minutes).",
    "get_menu": "A restaurant's menu; each dish has eta_minutes and safe_for_you.",
    "search_dishes": "Find dishes across open restaurants; unsafe dishes for this user are hidden.",
    "add_to_cart": "Add a dish to the cart (refused if unsafe or closed). Dishes from up to 3 restaurants can be "
                   "combined. replace_cart=true empties the cart first: only if the user asks to start over.",
    "update_cart_item": "Set a cart item's quantity; 0 removes it.",
    "clear_cart": "Empty the cart.",
    "view_cart": "Current cart, total and ETA.",
    "preview_order": "Validate the cart and get a confirmation_id to show the user.",
    "place_order": "Place the order with the preview's confirmation_id, only after the user said yes.",
    "track_order": "Order status and timeline (latest order if no id).",
    "cancel_order": "Cancel an order not yet out for delivery.",
    "start_group_order": "Get a share link so friends can add dishes to this cart (they need no account).",
}
# A reply that contains what looks like a tool result the model wrote itself.
_FAKE_TOOL_JSON = re.compile(r'"(ok|confirmation_id|order_id|cart_id)"\s*:|```json', re.I)
CART_TOOLS = {"add_to_cart", "update_cart_item", "clear_cart"}

_YES = re.compile(r"^\s*(yes|yes please|yep|yeah|yup|y|sure|ok|okay|confirm|confirmed|go ahead|place it|place the order|"
                  r"do it|haan|haan ji|ha|han|haa|ji|ji haan|theek hai|thik hai|kar do|order kar do|chalega|"
                  r"yes,? place (it|the order)|yes,? confirm|yes,? go ahead|sounds good|perfect|correct)"
                  r"[\s.!,]*(please|pls|ji|yaar|bhai)?[\s.!]*$", re.IGNORECASE)
_NO = re.compile(r"^\s*(no|nope|nah|cancel|stop|don'?t|nahi|nahin|mat karo|ruk|wait)\b", re.IGNORECASE)
# A number is a spending cap only with a money signal. "under 30 minutes" / "up to 10 people" are not caps.
_NOT_MONEY = (r"(?!\d)(?!\s*(?:min|mins|minutes?|hrs?|hours?|people|persons?|km|kms|items?|pcs|pieces?|plates?|"
              r"servings?|dishes|orders?|kg|gm?|ml|%)\b)")
_CAP = re.compile(r"(?:under|below|within|less than|upto|up to|max(?:imum)?|budget(?: of| is)?|not more than)\s*"
                  r"(?:rs\.?|₹|inr|rupees)?\s*(\d{2,5})" + _NOT_MONEY, re.IGNORECASE)
_CAP2 = re.compile(r"(?:rs\.?|₹)\s*(\d{2,5})\s*(?:tak|se kam|max|or less)", re.IGNORECASE)
_CAP3 = re.compile(r"(\d{2,5})\s*(?:rs\.?|₹|rupees|/-)?\s*(?:tak|se kam)\b", re.IGNORECASE)
_ORDER_ID = re.compile(r"ORD-[A-F0-9]{8}", re.I)


def is_affirmative(text: str) -> bool:
    return bool(_YES.match(text.strip()))


def is_negative(text: str) -> bool:
    # A message naming an order id is about a placed order ("cancel order ORD-..."), not a "no" to the preview.
    return bool(_NO.match(text.strip())) and not _ORDER_ID.search(text)


def parse_spend_cap(text: str) -> int | None:
    m = _CAP.search(text) or _CAP2.search(text) or _CAP3.search(text)
    return int(m.group(1)) if m else None


@dataclass
class Pending:
    confirmation_id: str
    total: int
    requires_extra: bool
    turn: int
    yes_count: int = 0
    signature: str = ""
    # True while the assistant's latest message is the preview prompt. A yes after any other question
    # ("want a dessert?" -> "sure") answers that question, not this order.
    awaiting: bool = True


@dataclass
class ConvState:
    messages: list[dict] = field(default_factory=list)
    pending: Pending | None = None
    spend_cap: int | None = None
    seen_names: set = field(default_factory=set)  # dish/restaurant names that real tool results contained
    turn: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class TurnStats:
    tool_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    llm_calls: int = 0
    models: dict = field(default_factory=dict)
    rate_limit_wait_s: float = 0.0

    @property
    def cost_usd(self) -> float:
        return (self.prompt_tokens * LLM_PRICE_IN + self.completion_tokens * LLM_PRICE_OUT) / 1_000_000


def _last_user_text(st: ConvState) -> str:
    for m in reversed(st.messages):
        if m.get("role") == "user" and not str(m.get("content", "")).startswith("(system)"):
            return str(m.get("content") or "")
    return ""


class Genie:
    def __init__(self, client: AsyncOpenAI | None = None, model: str = GROQ_MODEL,
                 fallbacks: list[str] | None = None):
        self._client = client
        self.models = [model] + [m for m in (GROQ_FALLBACK_MODELS if fallbacks is None else fallbacks) if m != model]
        self._states: dict[tuple[int, str], ConvState] = {}
        self._tools: list[dict] | None = None

    @property
    def client(self) -> AsyncOpenAI:
        if self._client is None:
            if not GROQ_API_KEY:
                raise RuntimeError("GROQ_API_KEY is not set")
            self._client = AsyncOpenAI(api_key=GROQ_API_KEY, base_url=GROQ_BASE_URL, max_retries=0, timeout=60)
        return self._client

    def state(self, uid: int, conv: str) -> ConvState:
        return self._states.setdefault((uid, conv), ConvState())

    def reset(self, uid: int, conv: str) -> None:
        self._states.pop((uid, conv), None)

    async def tools(self) -> list[dict]:
        if self._tools is None:
            specs = [sp for sp in await openai_tool_specs() if sp["function"]["name"] not in AGENT_SKIP_TOOLS]
            for sp in specs:
                fn = sp["function"]
                fn["parameters"] = compact_schema(fn["parameters"])
                fn["description"] = AGENT_TOOL_DESCRIPTIONS.get(fn["name"], fn["description"])
                for prop in fn["parameters"].get("properties", {}).values():
                    if len(prop.get("description", "")) > TOOL_PARAM_DESC_CHARS:
                        prop["description"] = prop["description"][:TOOL_PARAM_DESC_CHARS].rsplit(" ", 1)[0]
            self._tools = specs
        return self._tools

    def _allowed_args(self, name: str) -> set[str] | None:
        for sp in self._tools or []:
            if sp["function"]["name"] == name:
                return set(sp["function"]["parameters"].get("properties", {}))
        return None

    # ------------------------------------------------------------------ policy layer
    def _gate(self, uid: int, st: ConvState, name: str, args: dict) -> tuple[dict, str | None]:
        """Return (possibly rewritten args, block_reason). Runs in a worker thread (touches the DB)."""
        if name == "place_order":
            p = st.pending
            if p is None:
                return args, ("BLOCKED_BY_GENIE: there is no order preview awaiting confirmation. Call preview_order, "
                              "show it, and ask the user to reply yes.")
            if p.turn >= st.turn:
                return args, ("BLOCKED_BY_GENIE: the preview was created in this same turn, so the user has not seen "
                              "it yet. Show the preview (items, total, ETA, address) and ask for an explicit yes. "
                              "Do not call place_order again this turn.")
            needed = 2 if p.requires_extra else 1
            if p.yes_count < needed:
                if p.yes_count == 1 and p.requires_extra:
                    return args, (f"BLOCKED_BY_GENIE: the total ₹{p.total} is above ₹{HIGH_VALUE_THRESHOLD} or the "
                                  f"user's budget. The user confirmed once; ask them to confirm a SECOND time, "
                                  f"stating the amount. Do not call place_order again this turn.")
                return args, ("BLOCKED_BY_GENIE: the user has not explicitly said yes to the latest preview. Ask "
                              "them to confirm. Do not call place_order again this turn.")
            return {"confirmation_id": p.confirmation_id, "acknowledge_high_value": p.requires_extra}, None
        if name == "search_dishes" and not any(args.get(k) for k in ("query", "cuisine", "restaurant_id")):
            # A model sometimes sends query=null; search with the user's own words (non-menu words are ignored).
            args = {**args, "query": _last_user_text(st)[:200]}
        if name == "add_to_cart" and args.get("replace_cart") and not _REPLACE_INTENT.search(_last_user_text(st)):
            # Emptying the cart is the user's call, not the model's: without words like "replace" / "start over"
            # in the user's message, the dish is added to the existing cart instead.
            args = {**args, "replace_cart": False}
        if name in ("add_to_cart", "update_cart_item") and st.spend_cap:
            with session_scope() as s:
                user = s.get(User, uid)
                cart = C.view_cart(s, user)
                dish = s.get(Dish, str(args.get("dish_id", "")).strip().upper())
                if dish is not None:
                    try:
                        qty = int(args.get("quantity", 1))
                    except (TypeError, ValueError):
                        return args, "BAD_ARGUMENTS: quantity must be a whole number"
                    current = next((l.quantity for l in cart.items if l.dish_id == dish.id), 0)
                    base = 0 if (name == "add_to_cart" and args.get("replace_cart")) else cart.total
                    if name == "add_to_cart":
                        new_total = base + dish.price * qty
                    else:
                        new_total = cart.total + dish.price * (qty - current)
                    if new_total > st.spend_cap:
                        return args, (f"BLOCKED_BY_GENIE: that would make the cart ₹{new_total}, above the user's "
                                      f"stated limit of ₹{st.spend_cap}. Pick something cheaper or ask the user.")
        return args, None

    # ------------------------------------------------------------------ main loop
    async def run_turn(self, uid: int, conv: str, text: str) -> AsyncIterator[dict]:
        st = self.state(uid, conv)
        async with st.lock:
            async for ev in self._run_turn(uid, st, text):
                yield ev

    def _begin_turn(self, st: ConvState, text: str) -> tuple[bool, bool]:
        """Per-turn bookkeeping before any tool runs. Returns (user said no to the preview, has earlier replies).
        Yes/no is read here, in code: the model never decides whether the user confirmed."""
        st.turn += 1
        negated = False
        if st.pending:
            if is_affirmative(text) and st.pending.awaiting:
                st.pending.yes_count += 1
            elif is_negative(text):
                st.pending = None
                negated = True
            else:
                st.pending.awaiting, st.pending.yes_count = False, 0
        cap = parse_spend_cap(text)
        if cap:
            st.spend_cap = cap
        has_history = any(m["role"] == "assistant" for m in st.messages)
        st.messages.append({"role": "user", "content": text})
        return negated, has_history

    async def _run_turn(self, uid: int, st: ConvState, text: str) -> AsyncIterator[dict]:
        t0 = time.perf_counter()
        stats = TurnStats()
        negated, has_history = self._begin_turn(st, text)
        yield {"type": "turn_start", "turn": st.turn}

        ctx = await anyio.to_thread.run_sync(lambda: _context(uid))
        st.seen_names |= _collect_names(ctx["cart"]) | _collect_names(ctx["usual"])  # shown in the prompt
        sys_msg = {"role": "system", "content": system_prompt(ctx, st)}
        fast = fastpath.plan(text, pending=bool(st.pending and st.pending.awaiting), was_negative=negated)
        if fast:
            # A turn code can answer exactly ("yes", "place the order", "track my order", ...): no LLM call.
            async for ev in self._fast(uid, st, fast, ctx, stats):
                yield ev
            yield self._done(st, stats, t0)
            return
        tools: list[dict] | None = await self.tools()
        # ASK vs ACT, decided in code: an ambiguous request gets one question and no tools this turn.
        reason = None if st.pending else clarification_reason(text, not ctx["cart"]["items"], has_history)
        if reason:
            tools = None
            sys_msg["content"] += ASK_ONLY_NOTE.format(reason=reason)
            yield {"type": "policy", "decision": "ask", "reason": reason}
        final_text = ""
        faked_once = False
        invented_once = False
        empty_retry = False
        done_tools: list[dict] = []  # successful tool results this turn, for a fallback reply if the LLM fails
        try:
            for _step in range(MAX_STEPS):
                text_out, calls = "", []
                for attempt in range(LLM_ATTEMPTS):
                    try:
                        async for kind, payload in self._llm_stream([sys_msg] + _trim(st.messages), tools, stats,
                                                                     offset=attempt):
                            if kind == "text":
                                text_out += payload
                                yield {"type": "text", "delta": payload}
                            elif kind == "tool_calls":
                                calls = payload
                        break
                    except APIError as e:
                        # Groq rejects malformed tool-call JSON from the model (400 tool_use_failed): retry.
                        if attempt == LLM_ATTEMPTS - 1 or "tool" not in str(e).lower() or text_out:
                            raise
                if not calls and not faked_once and _FAKE_TOOL_JSON.search(text_out):
                    # The model wrote a tool result itself instead of calling the tool. Retract and retry once.
                    faked_once = True
                    yield {"type": "retract"}
                    st.messages.append({"role": "user", "content": "(system) You wrote a tool result as text. "
                                        "Tool results only come from real tool calls. Call the tool now."})
                    continue
                unknown = [] if calls or invented_once else _invented_dishes(text_out, st.seen_names)
                if unknown:
                    # The reply offers dishes (with prices) that no tool ever returned: made up. Take it back and
                    # make the model search, or, on an ask-only turn, just ask.
                    invented_once = True
                    yield {"type": "retract"}
                    if final_text:
                        yield {"type": "text", "delta": final_text}
                    fix_msg = ("(system) Your reply named dishes that no tool returned: " + ", ".join(unknown[:4])
                               + ". They may not exist on Twiggy. ")
                    fix_msg += ("Ask your one question without naming dishes or prices." if tools is None else
                                "Call search_dishes now and list only dishes it returns (if it returns none, say so).")
                    st.messages.append({"role": "user", "content": fix_msg})
                    continue
                if not calls and not text_out.strip():
                    # The model ended the turn with nothing to say (it happens after a tool call, or when a
                    # reasoning model spends its whole budget thinking). Never show an empty reply.
                    fb = "" if final_text.strip() else _fallback_reply(done_tools)
                    if not fb and not final_text.strip() and not empty_retry:
                        empty_retry = True
                        st.messages.append({"role": "user", "turn": st.turn, "content": (
                            "(system) Your reply was empty. Answer the user now, briefly.")})
                        continue
                    if not final_text.strip():
                        fb = fb or "Sorry, I lost track there. Could you say that again?"
                        st.messages.append({"role": "assistant", "content": fb, "turn": st.turn})
                        final_text += fb
                        yield {"type": "text", "delta": fb}
                    break
                assistant: dict[str, Any] = {"role": "assistant", "content": text_out or None}
                if calls:
                    assistant["tool_calls"] = [{"id": c["id"], "type": "function",
                                                "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}}
                                               for c in calls]
                st.messages.append(assistant)
                final_text += text_out
                if not calls:
                    break
                blocked_place = False
                for c in calls:
                    async for ev in self._exec(uid, st, c, stats):
                        if ev["type"] == "tool_result" and ev["ok"]:
                            done_tools.append(ev)
                        if (ev["type"] == "tool_result" and ev["name"] == "place_order"
                                and ev.get("blocked_by") == "genie_policy"):
                            blocked_place = True
                        yield ev
                if blocked_place and text_out.strip():
                    # The model announced "Placing the order now." but the policy refused: take those words back
                    # so the user never reads a claim that didn't happen.
                    final_text = final_text[:len(final_text) - len(text_out)]
                    assistant["content"] = None
                    yield {"type": "retract"}
                    if final_text:
                        yield {"type": "text", "delta": final_text}
            else:
                msg = "\n\n(I stopped after too many steps. Could you tell me a bit more about what you'd like?)"
                st.messages.append({"role": "assistant", "content": msg})
                yield {"type": "text", "delta": msg}
        except Exception as e:  # LLM/network failure: surface it, keep the conversation consistent
            for ev in self._recover(st, e, final_text, done_tools):
                yield ev
        yield self._done(st, stats, t0)

    def _recover(self, st: ConvState, e: Exception, final_text: str, done_tools: list[dict]) -> list[dict]:
        """Events after the LLM failed mid-turn. If the tools already worked, say what happened (a summary of their
        results) instead of leaving the user with nothing; a quota error is reported even then."""
        _drop_dangling_tool_calls(st.messages)
        quota = isinstance(e, LLMQuotaError)
        events = []
        fb = "" if final_text.strip() else _fallback_reply(done_tools)
        if fb:
            if not quota:
                log.warning("LLM failed after tools ran: %s", e)
            st.messages.append({"role": "assistant", "content": fb})
            events.append({"type": "text", "delta": fb})
        if quota:
            events.append({"type": "error", "code": "LLM_QUOTA", "message": str(e)})
        elif not fb:
            events.append({"type": "error", "message": f"{type(e).__name__}: {e}"})
        return events

    def _done(self, st: ConvState, stats: TurnStats, t0: float) -> dict:
        return {"type": "done", "latency_ms": round((time.perf_counter() - t0) * 1000), "tool_calls": stats.tool_calls,
               "llm_calls": stats.llm_calls, "prompt_tokens": stats.prompt_tokens,
               "completion_tokens": stats.completion_tokens, "cost_usd": round(stats.cost_usd, 6),
               "models": stats.models, "rate_limit_wait_s": round(stats.rate_limit_wait_s, 1),
               "awaiting_confirmation": st.pending is not None,
               "pending": None if not st.pending else {"confirmation_id": st.pending.confirmation_id,
                                                       "total": st.pending.total,
                                                       "requires_extra": st.pending.requires_extra,
                                                       "yes_count": st.pending.yes_count}}

    async def _fast(self, uid: int, st: ConvState, fast: tuple[str, dict], ctx: dict,
                    stats: TurnStats) -> AsyncIterator[dict]:
        """Run a fast-path turn: one tool through the normal executor and policy gate, a reply from its result."""
        name, args = fast
        reply, prefix = "", ""
        if name == "none":
            reply = args.get("reply", "")
        elif name == "cancel_order" and not args.get("order_id"):
            open_orders = await anyio.to_thread.run_sync(lambda: _cancellable_orders(uid))
            if not open_orders:
                name, reply = "none", "You have no order that can still be cancelled."
            elif len(open_orders) > 1:
                # Cancelling is irreversible: never guess which of several orders the user means.
                name, reply = "none", ("Which order should I cancel? Tell me the id:\n" + "\n".join(
                    f"- **{o.order_id}** from {o.restaurant_name}: ₹{o.total}" for o in open_orders))
            else:
                args = {"order_id": open_orders[0].order_id}
        if name != "none":
            for step in range(2):
                call = {"id": f"fp{st.turn}_{step}", "name": name, "arguments": json.dumps(args)}
                st.messages.append({"role": "assistant", "content": None, "tool_calls": [
                    {"id": call["id"], "type": "function", "function": {"name": name, "arguments": call["arguments"]}}],
                    "turn": st.turn})
                result: dict = {}
                async for ev in self._exec(uid, st, call, stats):
                    if ev["type"] == "tool_result":
                        result = ev
                    yield ev
                if (name == "place_order" and not result.get("ok") and result.get("blocked_by") == "commerce_rules"
                        and re.search(r"CART_CHANGED|EXPIRED|CONFIRMATION_USED", result.get("error") or "")):
                    # The cart changed or the preview expired since the user saw it: show a fresh preview instead.
                    prefix = "The cart changed or the preview expired, so I didn't place it. Here's a fresh one.\n\n"
                    name, args = "preview_order", {}
                    continue
                break
            reply = prefix + fastpath.reply_for(name, result, ctx["profile"])
        st.messages.append({"role": "assistant", "content": reply, "turn": st.turn})
        yield {"type": "text", "delta": reply}

    async def _exec(self, uid: int, st: ConvState, call: dict, stats: TurnStats) -> AsyncIterator[dict]:
        name = call["name"]
        try:
            args = json.loads(call["arguments"] or "{}")
            if not isinstance(args, dict):
                raise ValueError("arguments must be an object")
        except Exception:
            args = None
        stats.tool_calls += 1
        yield {"type": "tool_call", "id": call["id"], "name": name, "args": args}
        if args is None:
            result = {"ok": False, "error": "BAD_ARGUMENTS: arguments were not valid JSON"}
        else:
            allowed = self._allowed_args(name)
            dropped = [k for k in args if allowed is not None and k not in allowed]
            args = {k: v for k, v in args.items() if v is not None and k not in dropped}
            args, blocked = await anyio.to_thread.run_sync(lambda: self._gate(uid, st, name, args))
            if blocked:
                result = {"ok": False, "error": blocked, "blocked_by": "genie_policy"}
            else:
                try:
                    data = await anyio.to_thread.run_sync(lambda: run_tool(uid, name, args))
                    result = {"ok": True, "result": data}
                    if dropped:
                        result["note"] = f"ignored unknown arguments: {', '.join(dropped)}"
                except C.CommerceError as e:
                    result = {"ok": False, "error": str(e), "blocked_by": "commerce_rules"}
                except TypeError as e:
                    result = {"ok": False, "error": f"BAD_ARGUMENTS: {e}"}
        if name == "place_order" and not result["ok"] and result.get("blocked_by") == "commerce_rules":
            st.pending = None  # expired / cart changed / used: its confirmations must not carry to a fresh preview
        # state transitions
        if result["ok"]:
            data = result["result"]
            st.seen_names |= _collect_names(data)
            if name == "preview_order":
                sig = json.dumps([(i["dish_id"], i["quantity"]) for i in data["cart"]["items"]])
                prev = st.pending
                st.pending = Pending(confirmation_id=data["confirmation_id"], total=data["cart"]["total"],
                                     requires_extra=data["requires_extra_confirmation"], turn=st.turn, signature=sig)
                if prev and prev.signature == sig:
                    # Re-preview of the same cart: the user already saw it, keep their confirmations.
                    st.pending.turn, st.pending.yes_count = prev.turn, prev.yes_count
                yield {"type": "preview", "preview": data}
            elif name in CART_TOOLS:
                st.pending = None
            elif name == "place_order":
                st.pending = None
                st.spend_cap = None
                yield {"type": "order", "order": data}
            if name in CART_TOOLS or name in ("place_order", "view_cart"):
                cart = data.get("cart") if name != "view_cart" else data
                if cart is None:
                    cart = await anyio.to_thread.run_sync(lambda: run_tool(uid, "view_cart", {}))
                yield {"type": "cart", "cart": cart}
        yield {"type": "tool_result", "id": call["id"], "name": name, "ok": result["ok"],
               "error": result.get("error"), "blocked_by": result.get("blocked_by"),
               "result": result.get("result")}
        llm_view = dict(result)
        if result["ok"]:
            llm_view["result"] = for_llm(name, result["result"])
        st.messages.append({"role": "tool", "tool_call_id": call["id"], "content": _compact(llm_view),
                            "turn": st.turn})

    async def _open_stream(self, messages: list[dict], tools: list[dict] | None, stats: TurnStats, offset: int = 0):
        """Try the primary model, then the fallbacks on 429. Short (per-minute) limits are waited out;
        a daily quota that's exhausted on every model fails fast with a readable message."""
        clean = [{k: v for k, v in m.items() if k != "turn"} for m in messages]
        use_all = False
        for attempt in range(LLM_ATTEMPTS):
            waits = []
            now = time.monotonic()
            # Skip models whose daily quota is spent (remembered from an earlier 429), unless all of them are.
            ready = [m for m in self.models if _COOLDOWN.get(m, 0) <= now] or list(self.models)
            # gpt-oss-20b often emits malformed tool calls: use it only when nothing better is up, or as the
            # last attempt. A short wait for a reliable model beats a fast broken answer.
            strong = [m for m in ready if m not in WEAK_MODELS]
            pool = ready if (attempt == LLM_ATTEMPTS - 1 or not strong or use_all) else strong
            k = offset % len(pool)
            for model in pool[k:] + pool[:k]:
                if "gpt-oss" in model:
                    extra = {"reasoning_effort": "low"}
                elif "qwen" in model:
                    extra = {"reasoning_format": "hidden"}
                else:
                    extra = {}
                try:
                    tool_kw = {"tools": tools, "tool_choice": "auto"} if tools else {}
                    stream = await self.client.chat.completions.create(
                        model=model, messages=clean, temperature=0.2, max_tokens=MAX_REPLY_TOKENS, stream=True,
                        stream_options={"include_usage": True}, extra_body=extra, **tool_kw)
                    return stream, model
                except RateLimitError as e:
                    w = _retry_after(e)
                    waits.append(w)
                    if w > LONG_LIMIT_S:  # a daily limit: don't try this model again until it resets
                        _COOLDOWN[model] = time.monotonic() + w
            wait = min(waits or [DEFAULT_RETRY_S])
            if wait > MAX_WAIT_S and len(pool) < len(ready):
                use_all = True  # every reliable model needs a long wait: try the weaker one before giving up
                continue
            if wait > MAX_WAIT_S or attempt == LLM_ATTEMPTS - 1:
                raise LLMQuotaError(wait)
            stats.rate_limit_wait_s += wait + 0.5
            await asyncio.sleep(wait + 0.5)
        raise LLMQuotaError(60)

    async def _llm_stream(self, messages: list[dict], tools: list[dict] | None, stats: TurnStats, offset: int = 0):
        stats.llm_calls += 1
        stream, model = await self._open_stream(messages, tools, stats, offset)
        stats.models[model] = stats.models.get(model, 0) + 1
        calls: dict[int, dict] = {}
        usage_seen = False
        any_text, finish = False, None
        async for chunk in stream:
            usage = getattr(chunk, "usage", None)
            if usage is None:  # Groq also reports usage under x_groq on the last chunk
                xg = getattr(chunk, "x_groq", None)
                if isinstance(xg, dict):
                    usage = xg.get("usage")
                elif xg is not None:
                    usage = getattr(xg, "usage", None)
            if usage and not usage_seen:
                usage_seen = True
                stats.prompt_tokens += _u(usage, "prompt_tokens")
                stats.completion_tokens += _u(usage, "completion_tokens")
            if not chunk.choices:
                continue
            finish = getattr(chunk.choices[0], "finish_reason", None) or finish
            delta = chunk.choices[0].delta
            if delta is None:
                continue
            if getattr(delta, "content", None):
                any_text = True
                yield "text", delta.content
            for tc in getattr(delta, "tool_calls", None) or []:
                slot = calls.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                if tc.id:
                    slot["id"] = tc.id
                if tc.function and tc.function.name:
                    slot["name"] += tc.function.name
                if tc.function and tc.function.arguments:
                    slot["arguments"] += tc.function.arguments
        if not usage_seen:  # rough fallback so cost is never silently zero
            stats.prompt_tokens += sum(len(str(m.get("content") or "")) for m in messages) // 4
        out = []
        for i in sorted(calls):
            c = calls[i]
            if not c["id"]:
                c["id"] = f"call_{i}_{int(time.time() * 1000)}"
            out.append(c)
        if out:
            yield "tool_calls", out
        elif not any_text:
            log.warning("empty reply from %s (finish_reason=%s)", model, finish)


class LLMQuotaError(RuntimeError):
    """Every configured model is rate-limited (usually the free tier's daily token quota)."""

    def __init__(self, wait_s: float):
        self.wait_s = wait_s
        mins = max(1, round(wait_s / 60))
        super().__init__(f"Genie's LLM quota is used up right now (Groq free tier). Please try again in about "
                         f"{mins} minute{'s' if mins != 1 else ''}. Your cart, your orders and the MCP server "
                         f"keep working in the meantime.")


_COOLDOWN: dict[str, float] = {}  # model -> monotonic time its long rate limit resets

_NOT_DISHES = {"total", "subtotal", "grand total", "delivery", "delivery fee", "budget", "eta", "price", "cart",
               "your cart", "order", "preview", "items", "item", "amount", "limit", "cap", "max", "under"}


def _norm_name(n: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\s*\([^)]*\)\s*$", "", n.lower())).strip(" *_.:-–—")


def _collect_names(data: Any) -> set:
    """Every dish / restaurant name inside a tool result (normalised)."""
    out: set = set()
    if isinstance(data, dict):
        for k, v in data.items():
            if k in ("name", "restaurant_name") and isinstance(v, str):
                out.add(_norm_name(v))
            else:
                out |= _collect_names(v)
    elif isinstance(data, list):
        for v in data:
            out |= _collect_names(v)
    return out


def _invented_dishes(text: str, seen: set) -> list[str]:
    """Names offered with a price (list items, bold names, table rows) that no tool result contained."""
    found = []
    for line in text.splitlines():
        if not re.search(r"(₹|rs\.?\s?)\s?\d", line, re.I):
            continue
        bold = re.findall(r"\*\*(.+?)\*\*", line)
        if not bold and not re.match(r"^\s*(?:[-*•]|\d+[.)]|\|)", line):
            continue  # an ordinary sentence that mentions a price, not an item being offered
        else:
            s = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", line.strip().strip("|"))
            cand = re.split(r"\s[–—-]\s|:|,|\||\s\(?₹", s)[0]
        cand = _norm_name(re.sub(r"^\d+\s*[x×]\s*", "", cand.strip()))
        if len(re.findall(r"[a-z]", cand)) < 3 or cand in _NOT_DISHES or re.match(r"^(total|eta|delivery)\b", cand):
            continue
        if cand in seen or any(len(s) >= 4 and (s in cand or cand in s) for s in seen):
            continue
        found.append(cand)
    return found


def _fallback_reply(done: list[dict]) -> str:
    """A plain summary from real tool results, used when the LLM fails after the tools already ran."""
    last = {e["name"]: e["result"] for e in done}
    if "place_order" in last:
        o = last["place_order"]
        return f"Order {o['order_id']} is placed with {o['restaurant_name']}, ETA about {o['eta_minutes']} min."
    if "preview_order" in last:
        p = last["preview_order"]
        items = ", ".join(f"{i['quantity']} × {i['name']}" for i in p["cart"]["items"])
        return f"Here's your order preview: {items}. Total ₹{p['cart']['total']}. Shall I place this order?"
    cart = next((last[n]["cart"] for n in ("add_to_cart", "update_cart_item", "clear_cart") if n in last), None)
    if cart is not None:
        items = ", ".join(f"{i['quantity']} × {i['name']}" for i in cart["items"]) or "empty"
        msg = last[next(n for n in ("add_to_cart", "update_cart_item", "clear_cart") if n in last)]["message"]
        return f"{msg}. Your cart: {items} (₹{cart['total']}). Say \"place the order\" when you're ready."
    return ""


def _retry_after(e: RateLimitError) -> float:
    """Seconds until the limit resets, from the retry-after header or Groq's 'try again in 7m44.8s'."""
    resp = getattr(e, "response", None)
    ra = resp.headers.get("retry-after") if resp is not None else None
    if ra and ra.replace(".", "", 1).isdigit():
        return float(ra)
    m = re.search(r"try again in (?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?", str(e))
    if m and any(m.groups()):
        h, mi, s = (float(x) if x else 0.0 for x in m.groups())
        return h * 3600 + mi * 60 + s
    return DEFAULT_RETRY_S


def _u(usage, key: str) -> int:
    return int(usage.get(key, 0) if isinstance(usage, dict) else getattr(usage, key, 0) or 0)


def _compact(result: dict) -> str:
    s = json.dumps(result, separators=(",", ":"), default=str)
    return s if len(s) <= MAX_TOOL_JSON_CHARS else s[:MAX_TOOL_JSON_CHARS] + '..."(truncated)"'


def _trim(messages: list[dict], keep: int = KEEP_MESSAGES) -> list[dict]:
    """Keep the last `keep` messages (cut at a user turn) and shrink tool output from earlier turns.
    Older tool results are mostly re-sent dead weight (the reply that followed already summarised them, and the
    dish names are tracked in st.seen_names); every token re-sent counts against Groq's per-minute limit."""
    cut = 0
    if len(messages) > keep:
        cut = len(messages) - keep
        while cut < len(messages) and messages[cut]["role"] != "user":
            cut += 1
    msgs = messages[cut:]
    last_turn = max((m.get("turn", 0) for m in msgs), default=0)
    out = []
    for m in msgs:
        if m["role"] == "tool" and m.get("turn", 0) < last_turn and len(m["content"]) > OLD_TOOL_RESULT_CHARS:
            m = {**m, "content": m["content"][:OLD_TOOL_RESULT_CHARS] + '..."(older result truncated)"'}
        out.append(m)
    return out


def _drop_dangling_tool_calls(messages: list[dict]) -> None:
    """After a failure mid-turn, make sure every assistant tool_call has a tool reply."""
    answered = {m.get("tool_call_id") for m in messages if m["role"] == "tool"}
    for m in messages:
        if m["role"] == "assistant" and m.get("tool_calls"):
            for tc in m["tool_calls"]:
                if tc["id"] not in answered:
                    messages.append({"role": "tool", "tool_call_id": tc["id"],
                                     "content": '{"ok":false,"error":"interrupted"}'})


def _cancellable_orders(uid: int) -> list:
    with session_scope() as s:
        return [o for o in C.list_orders(s, s.get(User, uid), limit=20).orders if o.can_cancel]


def _context(uid: int) -> dict:
    with session_scope() as s:
        user = s.get(User, uid)
        ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
        return {"profile": C.profile(user).model_dump(), "cart": C.view_cart(s, user).model_dump(),
                "usual": C.usual_orders(s, user), "now_ist": ist.strftime("%A %H:%M"), "hour": ist.hour}


genie = Genie()
