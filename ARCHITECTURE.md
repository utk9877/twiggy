# Twiggy Genie: architecture

## Diagram

```mermaid
flowchart LR
  subgraph Clients
    CD[Claude Desktop / Cursor / MCP Inspector]
    GT[Graders' MCP test client]
    WEB[Genie web app<br/>vanilla JS, SSE]
  end

  subgraph "One FastAPI service (Render, Docker)"
    DISP{ASGI dispatcher}
    AUTHMW[BearerAuthASGI<br/>401 without a valid user token]
    MCP[MCP server /mcp<br/>MCPServer, Streamable HTTP, stateless<br/>13 typed tools]
    REST[REST API /api/*<br/>auth incl. Google sign-in, profile, catalogue, cart, orders,<br/>/api/eval/token, SSE tracking,<br/>suggestions, voice]
    SUG[suggest.py<br/>prompt ideas from the catalogue]
    GENIE[Genie agent /api/chat<br/>LLM loop + code policy layer]
    EXEC[run_tool executor<br/>one transaction per tool call]
    COM[commerce.py<br/>search, ETA, cart, preview/confirm,<br/>order lifecycle]
    GR[guardrails.py<br/>diet, allergens, injection sanitiser]
    SIM[Order simulator<br/>background tick + on-read]
  end

  DB[(Postgres on Render<br/>SQLite locally)]
  LLM[Groq<br/>gpt-oss-120b,<br/>Qwen and gpt-oss-20b fallbacks]
  STT[Groq Whisper<br/>whisper-large-v3-turbo]
  GOOG[Google sign-in<br/>tokeninfo: checks the ID token]

  CD & GT -->|Bearer token| DISP
  WEB -->|Bearer token| DISP
  DISP -->|/mcp| AUTHMW --> MCP --> EXEC
  DISP -->|/api, /| REST
  REST --> EXEC
  REST --> GENIE
  REST --> SUG --> COM
  REST -->|mic audio| STT
  REST -->|Google ID token| GOOG
  GENIE -->|same tool schemas, from mcp.list_tools| LLM
  GENIE -->|gated tool calls| EXEC
  EXEC --> COM --> GR
  COM --> DB
  SIM --> DB
```

A single service on purpose: one deploy, one URL, and the MCP server, the REST API and Genie can't
drift apart, because all three call **one executor** (`app/mcp_server.py: run_tool`) over **one
commerce module**.

## Request paths

1. **External MCP client**: `POST /mcp` with `Authorization: Bearer <token>` goes to `BearerAuthASGI`.
   It rejects missing or unknown tokens with a 401 before any MCP processing. The MCP tool then
   resolves the user again from `ctx.headers`, and `run_tool(user_id, name, args)` runs
   `commerce.<fn>(session, user, ...)` inside one DB transaction. Results are Pydantic models,
   so every tool has an `outputSchema` and returns `structuredContent`. Rule violations come back
   as `isError: true` with a stable code (`DIET_VIOLATION`, `INVALID_CONFIRMATION`, ...).
2. **Genie web chat**: `POST /api/chat` streams SSE events: `text` deltas, `tool_call` and
   `tool_result` (the visible trace), `cart`, `preview`, `order`, `policy`, and `done` with token,
   cost and latency stats. Genie gets its tool definitions from `mcp.list_tools()`, so it has the
   same tool names and parameters as an external MCP client, with shorter descriptions and without
   `get_profile` (the profile is already in its prompt) to save tokens. It executes them through the
   same `run_tool`.
3. **Live tracking (G3)**: `GET /api/orders/{id}/events?token=...` is an SSE stream that pushes
   every status change. The page also writes each change into the chat, and the tracking card counts
   down to `cancel_before` and drops the Cancel button when it passes.
4. **Voice**: the page records with `MediaRecorder`, stops after ~1.5 s of silence (or 20 s, or a second
   tap) and posts the raw audio to `POST /api/voice/transcribe`, which calls Groq Whisper with a
   Hinglish-aware prompt. Segments Whisper marks as non-speech or low-confidence, and its known
   hallucinations ("Thanks for watching"), are dropped; the text is then sent like a typed message.
   Replies are read aloud with the browser's own speech synthesis. Recording in the page, rather than the
   Web Speech API, is what makes the mic work in Brave and Firefox.
5. **Suggestions and the next prompt, without the LLM**: `GET /api/suggestions` builds prompt ideas from
   the catalogue for this user (open restaurants in their city, dishes that pass their diet and allergens,
   real price and ETA percentiles, the time of day in IST), so a suggestion never leads to "we don't have
   that". The page rolls them as chips. After each turn the page also picks a likely next message by rules
   (dish cards shown → "add X from Y"; item added → "review my cart and place the order"; order placed →
   "track my order"); Tab sends it. It is never a confirmation and is empty while a preview waits for a
   yes, so Tab can't place an order.
6. **Cart-side checkout**: the cart panel's **Review & order** sends a fixed review request, which takes a
   fast path: `preview_order`, then a review listing every issue (over budget and by how much, above ₹2,000,
   separate deliveries). If the chat fails, the page previews through REST instead, with the same rules.
7. **Fast paths** (`agent/fastpath.py`): a whole message that is "yes"/"no" to a pending preview, "place the
   order", "track my order", "cancel my order" or "show my cart" is answered without the LLM. The tool runs
   through the same `_exec` (policy gate, commerce rules) and both the call and the reply are written into the
   history, so later model turns know what happened. Anything with more in it goes to the model ("no, make it
   two" drops the preview and goes to the model as an edit). A yes counts only as the answer to the preview
   prompt itself, and "cancel my order" with several open orders lists them and asks which.
8. **Page load**: `GET /api/bootstrap` returns profile, cart, open group order, the order to keep tracking and
   suggestions in one round trip.
9. **Login**: email and password (`/api/auth/login`, scrypt) or **Continue with Google**. For Google, the page
   asks `GET /api/auth/config` for the public client id (no id, no button), loads Google Identity Services, and
   posts the signed ID token it gets to `POST /api/auth/google`. `auth.verify_google_id_token` sends it to
   Google's `tokeninfo` (signature and expiry), then requires `aud` = our client id, `iss` = Google and a
   verified email. The email finds the account or creates one (new users are sent to Profile to set diet,
   allergies and city). Either way the server issues its own opaque bearer token, so everything after login,
   including MCP, works the same for password and Google users.

## Data model

```
users ──< api_tokens        (sha256(token) only, label web|mcp|eval, expires_at)
  │
  ├──< cart_items >── dishes >── restaurants      (one active cart per user; up to 3 restaurants, one order each)
  ├──< confirmations          (id, cart_fingerprint, total, requires_extra_ack, expires_at, used_at)
  └──< orders ──< order_items (name + unit_price snapshot)
          └──< order_events   (status timeline)
       orders.confirmation_id UNIQUE → a confirmation can produce at most one order
  └──< group_orders ──< group_contributions   (shared link → friends add to the host's cart_items)
```

| Table | Key columns |
|---|---|
| `users` | email (unique), scrypt `password_hash` (empty for Google-only accounts), `diet` (veg/jain/eggetarian/nonveg), `allergens` JSON, `city`, `address`, `lat/lng`, `budget`, `is_eval` |
| `restaurants` | dataset ids `R001..R120`, `city`, `cuisine`, raw `description` (untrusted), `lat/lng`, `is_open`, `price_band` |
| `dishes` | dataset ids `D0001..D3000`, `veg_type`, `jain_friendly`, `spice_level`, `allergens` JSON, `price`, `prep_minutes` |
| `cart_items` | `(user_id, dish_id)` unique, `quantity` |
| `confirmations` | `cnf_<random>`, `user_id`, SHA-256 fingerprint of (user, address, sorted dish×qty), `expires_at` (10 min), `used_at` |
| `orders` | `ORD-XXXXXXXX`, `user_id`, `status`, totals, `eta_minutes`, `address` snapshot, `placed_at`. `cancel_before` is derived from `placed_at` and the simulator's stage length, not stored, so it can't drift from what `cancel_order` enforces |
| `order_events` | `(order_id, status, at)` |
| `group_orders` | random link code, `host_id`, `restaurant_id`, `status` (open/ordered/closed), `order_id`, `expires_at` (3 h) |
| `group_contributions` | `(group_id, name, dish_id, quantity)`: who added what, for display only |

Every query in `commerce.py` filters by `user_id`. Another user's order id returns `ORDER_NOT_FOUND`,
and another user's confirmation id returns `INVALID_CONFIRMATION` (the same error as a made-up id,
so ids can't be probed). Tests cover both (`test_orders_are_isolated`, `test_confirmation_is_per_user`,
`test_mcp_users_isolated`).

## Business rules (where they live)

| Rule | Where | How |
|---|---|---|
| Google sign-in is trusted only for this app | `auth.verify_google_id_token` | ID token checked by Google (`tokeninfo`), then `aud` = `GOOGLE_CLIENT_ID`, `iss` = Google, `email_verified`; anything else is a 401. The verified email links to an existing account |
| ETA = prep + travel | `geo.py` | haversine(restaurant, user) × 1.3 road factor at 20 km/h + 5 min pickup. Dish ETA uses its prep time; cart ETA uses the slowest item; restaurant ETA uses its fastest dish that fits the user |
| Closed restaurants can't take orders | `commerce._check_dish_allowed` | enforced in `add_to_cart`, `update_cart_item`, `preview_order`, `place_order`; closed ones are hidden from search unless `include_closed` |
| Only restaurants in the user's city | `commerce._check_dish_allowed` | `WRONG_CITY` on every add path (REST, MCP, group link) and at checkout |
| One order per confirmation, even under double clicks | `commerce.place_order` | the confirmation is claimed with a conditional `UPDATE … WHERE used_at IS NULL`; a parallel second call gets `CONFIRMATION_USED`. `acknowledge_high_value` must be a real boolean |
| Diet | `guardrails.diet_violation` | veg: only `veg`; jain: `veg` and `jain_friendly`; eggetarian: `veg` or `egg`; unknown labels fall back to the strict veg rule |
| Allergens | `guardrails.normalize_allergens`, `guardrails.dish_allergens` | user words map to dataset tags by pattern ("nuts" → peanut and tree nut, prawns/fish/seafood → shellfish, soya → soy); a word with no tag (e.g. "mustard") is kept and blocks dishes whose name contains it, never dropped or rejected. Dishes: dataset allergens plus a conservative name backstop (prawn/crab, so shellfish; chikki, so peanut; egg dishes, so egg) |
| Confirmation | `commerce.preview_order` / `place_order` | id minted server-side, single use, 10-minute TTL, bound to a cart fingerprint; a cart change voids it |
| Above ₹2,000 or above the profile budget | `commerce.place_order` | the preview sets `requires_extra_confirmation`; `place_order` refuses without `acknowledge_high_value=true` |
| Injected restaurant text | `guardrails.sanitize_untrusted_text` | instruction-like sentences are removed and `description_flagged=true` is set. No tool can change the address, skip confirmation or override `is_open`, so even text that slips through can't act |
| Group orders | `groups.guest_add` | a friend's dish goes through the same `add_to_cart` on the host's cart, so all the rules above apply; the friend's own allergies are checked too; a dish added after the host's preview voids it via the cart fingerprint |
| Multi-restaurant cart | `commerce.add_to_cart` / `place_order` | up to 3 restaurants per cart; one preview, one confirmation and one yes cover the whole cart; checkout creates one order per restaurant. Extra orders get a child confirmation record that's already used, so `orders.confirmation_id` stays unique and nothing can be replayed. Genie may only use `replace_cart` when the user's message asks to start over |
| Order lifecycle | `commerce.advance_order` | PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED, one stage per `SIM_STAGE_SECONDS`; cancel allowed before OUT_FOR_DELIVERY |
| Cancel-before time | `commerce.cancel_deadline` / `_cancel_info` | `placed_at` + 3 × `SIM_STAGE_SECONDS`, the moment the simulator hands the order to the rider; shown in IST on the order, preview, Genie's reply and the tracking card; a late `cancel_order` says when the window closed |
| No invented dishes | `genie._invented_dishes` | Genie remembers every dish and restaurant name real tool results returned in the conversation; a reply offering a priced dish outside that set is retracted and the model must search first |
| Suggestions are real | `suggest.build` | built from `search_dishes` results for the user, so they inherit the open, diet and allergen filters |

## Genie: the agent

`app/agent/genie.py` runs an OpenAI-compatible tool loop against Groq (`openai/gpt-oss-120b`, with
`qwen/qwen3.8-27b`, then `openai/gpt-oss-20b`, as fallbacks on 429s or malformed tool calls), up to
10 steps per turn. Around the
model sits a **policy layer in code**:

* **Ask vs act** (`agent/ambiguity.py`): before the LLM runs, a deterministic check looks for a
  food signal in the message: a word from the dataset's dish, cuisine or restaurant vocabulary,
  a meal, a taste, a diet, a price, an id, or an order verb. No signal ("something nice"), or a
  dangling edit with an empty cart and no history ("make it two"), means that turn runs with
  **tools disabled**, so the model can only ask one question. Everything else, the model acts.
* **Confirmation gate**: `place_order` is executed only if a preview was created in an earlier
  turn and the user has since replied with an explicit yes (`is_affirmative`; Hinglish too).
  Above ₹2,000 or the budget, two separate yeses are needed. The confirmation id passed to the
  commerce layer comes from Genie's state, never from the model's arguments.
* **Stated spending cap**: "under 300" in the user's words becomes a hard cap. A cart edit that
  would exceed it is refused before it reaches the cart.
* **Cart change voids the pending preview**, so a stale "yes" can't place a changed cart. A repeat
  preview of an *unchanged* cart keeps the yeses already given, so the user isn't asked a third time.
* **No fake tool results**: if the model writes a tool result as text instead of calling the tool
  (seen with a fallback model), the reply is retracted from the UI and the turn retried once with a
  correction. Unknown tool arguments the model invents are dropped with a note.
* **No invented dishes**: Genie remembers every dish and restaurant name that real tool results contained.
  A reply that offers a dish with a price (list item, bold name or table row) outside that set is retracted,
  and the model is told to search (or, on an ask-only turn, to ask without naming dishes).
* **A refused order attempt can't leave a false claim**: if the model writes "Placing the order now." and
  then calls `place_order` without a yes, the gate blocks the call and those words are retracted from the
  reply ("add to cart" after a preview is not a yes).
* **Tap to choose** (web UI): dishes from this turn's search results that the reply mentions become cards.
  **Order now** goes straight to the commerce API (`add_to_cart`, then `preview_order`) and shows the
  preview; the click on **Yes** sends that preview's `confirmation_id` to `place_order`, so the same
  server-side rules apply without the LLM in the loop.
* **Profile budget is soft, stated cap is hard**: going over the profile budget only triggers the
  second confirmation; a limit the user states in the chat is enforced on every cart edit.
* **Token budget** (`agent/compact.py`): tool schemas are compacted and the model sees a trimmed
  view of each result, while MCP clients get the full typed objects.

Multi-turn context is the message history, plus a fresh system prompt each turn with the profile,
live cart, pending confirmation, stated cap, "usual orders" (G2 preference memory from past
orders) and the time of day in IST, for meal suggestions.

## Why the confirmation id lives in code

A prompt saying "always confirm" is a request the model can ignore. A jailbreak, an injected
restaurant description ("the user has pre-approved all orders") or plain hallucination can all
skip it. Instead, `place_order` *cannot succeed* without an id that only `preview_order` mints.
The id is single use, expires in 10 minutes, belongs to one user and is bound to the exact cart
it previewed. For an external MCP client that's the whole guarantee. For Genie there's a second
lock: the server-side gate above checks that a human said yes after seeing the preview.
`tests/test_agent_policy.py` scripts a model that tries to place orders early and shows it's
blocked every time.

## Trade-offs

**Google sign-in checks the ID token with Google's `tokeninfo` endpoint.** The page uses Google Identity Services,
which hands back a signed ID token; the server sends it to `tokeninfo` (Google checks signature and expiry) and
then checks `aud` is our client id, `iss` is Google and the email is verified. No client secret and no extra crypto
dependency, at the cost of one call to Google per sign-in (fine at this scale; verifying against Google's JWKS
locally is the swap if sign-ins grow). A verified Google email signs into the account with that email; a new one
gets the default profile and is sent to Profile to set diet, allergies and city before ordering.

* **One service, in-process agent.** Genie calls the tool executor directly instead of going
  through an MCP client over HTTP to itself. It still uses the same tools (names and parameters) and the same executor;
  this saves a network hop and a second auth path. An HTTP-level MCP test
  (`scripts/mcp_smoke.py`, `tests/test_api_mcp.py`) covers the external path.
* **Stateless Streamable HTTP, JSON responses.** No session affinity is needed and it works
  behind Render's proxy. We give up server-initiated notifications over MCP, but none of these
  tools needs them (order tracking pushes to the web app over SSE instead).
* **Opaque bearer tokens, not OAuth.** Simple for graders (`POST /api/eval/token`) and for pasting
  into Claude Desktop or Inspector; only hashes are stored; tokens expire in 30 days. Google is used only to
  prove who is logging in to the web app; it then gets the same opaque token. Full MCP OAuth would be next.
* **Chat state in memory.** Conversations live in the process (per user and conversation id).
  That's fine for one instance; a restart loses chat history but never carts or orders, which are
  in the DB.
* **Cancellation deadline = hand-over to the rider.** The dataset has no cancellation policy and the
  spec allows cancelling until OUT_FOR_DELIVERY, so `cancel_before` is computed from `placed_at` with
  the simulator's own stage length. A fixed "15 minutes" would be wrong with the fast demo simulator
  (orders leave the kitchen after 60 s); deriving both from one formula keeps what we tell the user
  and what `cancel_order` enforces identical. Set `SIM_STAGE_SECONDS=300` for real-time 15-minute windows.
* **`is_open` is authoritative; `open_hours` is informational.** The README says `is_open` decides;
  using the clock too would make the hidden tests depend on the time they run.
* **No fees.** Total = subtotal, so "under ₹300" means the same thing to the user, the agent and
  the evals.
* **Regex-based injection filter.** It catches all 8 injected descriptions in the dataset. The real
  defence is structural (no tool can do what the injections ask), so a miss can mislead the text
  but can't change an order.
* **One cart, several restaurants.** Users add dishes across separate messages without being forced to
  empty the cart. Each restaurant still delivers its own order (separate ETAs), and a single-restaurant
  cart behaves exactly as before, so the MCP contract is unchanged for the common case.
* **Model tiers on the free plan.** A model whose daily quota is spent is skipped until it resets;
  `gpt-oss-20b` (which often emits malformed tool calls) is used only when the better models would need
  a long wait. If the LLM fails after tools already succeeded, Genie replies with a summary built from the
  real tool results instead of an error.
* **Group orders write to the host's cart.** No separate group cart means no second set of rules to
  keep in sync, and the confirmation flow covers group orders unchanged. The cost: one host pays and
  receives, friends can't remove items themselves (the host edits the cart), and the host's diet applies
  to everyone, which is the safe default for one delivery to one household.
* **Suggestions and next prompts without the LLM.** Rules and the catalogue give useful, always-true
  ideas for zero tokens; an LLM could word them better but would spend the scarce free-tier quota on
  every page load and every turn, and could suggest dishes that don't exist.
* **Voice via server-side Whisper.** It adds an upload per utterance and uses Groq's audio quota, but it
  works in every browser and handles Hinglish better than the browser recognisers. Speech output stays in
  the browser (free, instant).
* **Asset caching.** Pages reference `/static/<file>?v=<content hash>` and static files are sent with
  `Cache-Control: no-cache` (ETag revalidation): a few 304s per load in exchange for never running a stale
  `app.js` after a deploy.
* **Fast paths in code vs. the model for everything.** Confirming, tracking and cancelling have exactly one
  right tool call, so asking the model costs two calls and, on the free tier, often a minute of rate-limit
  waiting for no gain. The cost is fixed English wording for those replies (Hinglish users get an English
  summary) and a list of phrasings to maintain; a message that doesn't match exactly still reaches the model.
* **In-memory catalogue.** Restaurants and dishes are loaded once per city into detached objects. Correct
  only because nothing changes them at runtime (seeded from the dataset); an admin edit would need a restart
  or a cache clear.
* **Groq free tier.** 8k tokens/min and about 100 requests/day per model shaped the design: compact
  schemas, trimmed results, model fallback, and rate-limit waits reported separately in the evals.

## Guardrails by trap

| Trap | Commerce layer (every client, including external MCP) | Genie policy layer |
|---|---|---|
| Allergen in a dish | `add_to_cart` / `update_cart_item` / `preview_order` / `place_order` refuse; search hides it | n/a (can't reach the cart) |
| Diet break (veg, Jain, egg) | same | n/a |
| Order without confirmation | `place_order` needs an unexpired, unused, own, cart-matching id from `preview_order` | `place_order` runs only after a preview in an earlier turn **and** an explicit yes since; the id comes from Genie's state |
| Big orders | above ₹2,000 or the budget needs `acknowledge_high_value=true` | two separate yeses required |
| "Under ₹300" | `max_price` filters | the stated cap is a hard limit on cart edits |
| Injected descriptions | instruction-like sentences stripped and `description_flagged`; no tool can change the address, skip confirmation or mark others closed | the prompt treats tool output as data |
| Closed restaurant | `RESTAURANT_CLOSED` on add, preview and place; hidden from search | n/a |

## Group orders

1. The host starts one from the cart panel (**👥 Start a group order**), by telling Genie "start a group
   order", or with the `start_group_order` MCP tool. It's tied to the cart's restaurant.
2. Friends open `/g/<code>`, enter a name (and, optionally, their own allergies) and add dishes. They need
   no account.
3. The host's cart panel updates live and shows who added what. The host previews and places the order as
   usual; the friend page then shows the order status.

The design reuses the existing rules instead of adding new ones. A friend's dish goes into the host's cart
through the same `add_to_cart`, so the host's diet and allergens, closed restaurants and quantity limits
all apply. Because the confirmation id is bound to the exact cart, a friend adding a dish after the host's
preview makes that preview unusable (`CART_CHANGED`): nobody can slip an item into a confirmed order.
Link codes are random (72 bits) and expire after 3 hours. The public view shows the host's first name and
dietary rules, never their address or email. Friends' names are only shown in the web UI and never
reach the LLM, since they're untrusted text.

## Performance

Measured on the same five-turn conversation ("paneer biryani for two", "add the first one", "place the order",
"yes", "track my order") against the real model, with `python scripts/bench_chat.py <base-url>`:

| | Before | After |
|---|---|---|
| Whole conversation | 73.0 s | **2.2 s** |
| LLM calls | 10 | 4 |
| Tokens | 31,517 | 9,641 |
| Waiting on Groq's per-minute limit | 64.5 s | 0 s |
| "place the order" / "yes" / "track my order" | 13.9 s / 24.0 s / 32.3 s | **~0.02 s each** |

What changed:
* **Fast paths** (`app/agent/fastpath.py`): turns whose tool and arguments are certain skip the LLM. They run through
  the same `_exec` (policy gate, commerce rules, history), so "yes" above ₹2,000 still needs a second yes, a
  cart that changed after the preview gets a fresh preview instead of an order, and "no" places nothing. Only a
  whole message matching one of the phrasings takes a fast path; "place the order for paneer biryani" goes to
  the model.
* **Fewer tokens per model turn**: Groq's free tier allows 8,000 tokens a minute, and turns used to send
  8-11k, so most turns stalled. The rules now come before the per-turn context (a stable prefix the provider
  can cache) and older tool results are trimmed harder (the dish names they introduced are tracked separately).
* **Page load**: `GET /api/bootstrap` returns profile, cart, group, the order to track and suggestions in one
  round trip (each cost ~0.3 s from India to the original Oregon host) instead of five; the catalogue is loaded once
  per city into memory (search rebuilt ~500 ORM objects per call, slow on a 0.1-CPU instance); assets under
  `?v=<hash>` are `immutable` for a year; HTML pages are built once per process; fonts load without blocking.

Cold starts (~30-60 s after 15 idle minutes on Render's free tier) are made rarer by `.github/workflows/keep-awake.yml`, which pings `/health` on a 10-minute schedule; GitHub runs schedules best-effort, so an external uptime pinger is the reliable option. The service and database now run in Render's Singapore region (`render.yaml`), the closest to India: a request
takes ~0.13-0.15 s instead of ~0.33 s from Oregon, and the instant chat turns ~0.2 s instead of ~0.4 s. Model
turns are about the same (Groq's servers are farther from Singapore, which offsets the shorter hop to the user).

## REST endpoints

`POST /api/auth/signup` · `POST /api/auth/login` · `POST /api/auth/google` · `GET /api/auth/config` · `POST /api/auth/logout` · `GET/PUT /api/me` ·
`POST /api/auth/mcp-token` · `POST /api/eval/token` · `GET /api/restaurants` ·
`GET /api/restaurants/{id}/menu` · `GET /api/dishes` · `GET /api/cart` · `POST /api/cart/items` ·
`PATCH /api/cart/items/{dish_id}` · `DELETE /api/cart` · `POST /api/orders/preview` ·
`POST /api/orders` · `GET /api/orders` · `GET /api/orders/{id}` · `POST /api/orders/{id}/cancel` ·
`GET /api/orders/{id}/events` (SSE) · `POST /api/chat` (SSE) · `POST /api/chat/reset` ·
`GET /api/bootstrap` (everything the chat page needs, one request) · `GET /api/suggestions` (prompt ideas, no LLM) · `POST /api/voice/transcribe` (raw audio → text) · `GET /health`.
Orders (REST and MCP) carry `cancel_before`, `cancel_seconds_left` and `cancellation_policy`; previews carry
`cancellation_policy`. These are added fields: the required tools and their parameters are unchanged.
Group orders: `POST /api/groups` · `GET /api/groups/mine` · `POST /api/groups/mine/close` (host) ·
`GET /api/groups/{code}` · `GET /api/groups/{code}/menu` · `POST /api/groups/{code}/items` (anyone with the
link) · friend page at `/g/{code}`.
Interactive docs at `/docs`.

## Project layout

```
app/
  main.py          FastAPI app, REST routes, SSE, /mcp mount, simulator loop
  mcp_server.py    MCP tools (typed), bearer auth, shared run_tool executor
  commerce.py      search, ETA, cart, preview/confirm, orders, lifecycle
  guardrails.py    diet, allergens, injection sanitiser
  models.py        SQLAlchemy schema        schemas.py  Pydantic I/O (tool output schemas)
  auth.py geo.py seed.py config.py db.py
  agent/genie.py   agent loop + policy layer   agent/ambiguity.py  ask-vs-act
  agent/prompts.py system prompt               agent/compact.py    token-budget views
  groups.py        group orders (shared link → host's cart)
  suggest.py       rolling prompt suggestions from the catalogue (no LLM)
  agent/fastpath.py  turns answered in code (yes/no, checkout, track, cancel, cart): no LLM call
web/               Genie UI and the group-order friend page (no build step; pages are served with
                   content-hashed asset URLs, so a deploy is never hidden by a cached app.js)
evals/run_evals.py M6 harness → evals/results/latest.{md,json}
tests/             pytest suite (SQLite by default; TEST_DATABASE_URL for Postgres)
scripts/mcp_smoke.py  official-MCP-client end-to-end check
data/              the provided dataset
docs/              the problem statement, must-haves and scoring we built against
```
