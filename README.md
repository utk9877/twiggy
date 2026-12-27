# Twiggy Genie: order food from any AI assistant, over MCP

India AI Open, Round 2, AI Engineer (Build).

Three pieces in one FastAPI service:

1. **Twiggy Commerce API**: restaurants, menus, carts, orders and an order-status simulator,
   seeded from the provided dataset (ids `R001..R120`, `D0001..D3000` unchanged).
2. **Twiggy MCP server**: remote, Streamable HTTP at **`/mcp`**, per-user bearer token, typed input
   and output schemas.
3. **Genie**: Twiggy's own web agent with streaming chat, a visible tool-call trace, a live cart,
   live order tracking and voice. It uses the same MCP tools.

**Live:** `https://twiggy-genie-prz7.onrender.com` · MCP endpoint: `https://twiggy-genie-prz7.onrender.com/mcp` · API docs: `https://twiggy-genie-prz7.onrender.com/docs`

> The free Render instance sleeps when idle; the first request can take ~30-50 s to wake it.

See [ARCHITECTURE.md](ARCHITECTURE.md) for the diagram, data model and trade-offs.

---

## Quick start (local)

```bash
git clone https://github.com/utk9877/twiggy && cd twiggy
python3.12 -m venv .venv && source .venv/bin/activate     # or: uv venv -p 3.12
pip install -r requirements-dev.txt
cp .env.example .env        # put your GROQ_API_KEY in .env (needed for Genie and the evals only)
uvicorn app.main:app --reload --port 8000
# open http://localhost:8000
```

The first start creates the tables, loads the dataset and the demo users. Locally it uses a SQLite
file (`twiggy.db`). Set `DATABASE_URL` to use Postgres (that's what the deployed app uses).

```bash
pytest -q                                  # 43 tests: rules, guardrails, isolation, MCP over HTTP, agent policy
python scripts/mcp_smoke.py http://localhost:8000   # end-to-end with the official MCP client
python -m evals.run_evals                  # M6 evals (intents 1-25; --all for 40)
```

### `.env.example`

| Variable | Purpose |
|---|---|
| `GROQ_API_KEY` | Groq key for Genie and the evals (MCP and REST don't need it) |
| `GROQ_MODEL` / `GROQ_FALLBACK_MODELS` | `openai/gpt-oss-120b` / `qwen/qwen3.8-27b` |
| `LLM_PRICE_IN_PER_M` / `LLM_PRICE_OUT_PER_M` | USD per 1M tokens, for the eval cost column |
| `DATABASE_URL` | Postgres URL in production; SQLite when unset |
| `SIM_STAGE_SECONDS` | seconds per order status in the simulator (default 20) |
| `CONFIRMATION_TTL_SECONDS` | confirmation id lifetime (default 600) |

No secrets are in the repo or its history. `.env` is git-ignored, and the deployed key lives in
Render's environment settings.

## Test logins

All passwords are **`twiggy123`**. The login page also has one-click buttons.

| Email | Profile |
|---|---|
| `demo@twiggy.app` | Vegetarian, peanut allergy, Bengaluru, budget ₹500 |
| `jain@twiggy.app` | Jain, gluten-free, Mumbai, budget ₹400 |
| `foodie@twiggy.app` | Non-veg, shellfish allergy, Hyderabad, budget ₹800 |

You can also sign up with your own profile (address, diet, allergens, default budget).

## Getting a test token (for MCP)

```bash
curl -s -X POST https://twiggy-genie-prz7.onrender.com/api/eval/token \
  -H 'content-type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
# -> {"token":"twg_...","user_id":42}
```

Each call creates a **fresh user** with that profile. Use the token as `Authorization: Bearer <token>`
on `/mcp`. `diet` accepts `veg | jain | eggetarian | nonveg`. Signed-in users can also create a
token on the **Connect MCP** page of the web app.

### Connect a real MCP client

**MCP Inspector:** `npx @modelcontextprotocol/inspector`, then Transport *Streamable HTTP*, URL
`https://twiggy-genie-prz7.onrender.com/mcp`, and Authentication header `Authorization: Bearer <token>`.

**Claude Desktop / Cursor** (`claude_desktop_config.json` / `.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "twiggy": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://twiggy-genie-prz7.onrender.com/mcp", "--header", "Authorization:Bearer <token>"]
    }
  }
}
```

Cursor also accepts a direct remote entry: `{"url": "https://twiggy-genie-prz7.onrender.com/mcp", "headers": {"Authorization": "Bearer <token>"}}`.

Without a valid token, `/mcp` answers `401` with `WWW-Authenticate: Bearer`.

## MCP tools

The required names are kept exactly. Every tool has an input schema and an output schema
(`structuredContent`); refusals return `isError: true` with a stable code.

| Tool | What it does |
|---|---|
| `search_restaurants` | open restaurants in the user's city; filters `query`, `cuisine`, `veg_only`, `max_price`, `min_rating`, `max_eta_minutes`, `include_closed` |
| `get_menu` | full menu (e.g. `R001`); each dish has `eta_minutes` and `safe_for_you` plus `blocked_reason` |
| `add_to_cart` | `dish_id` (e.g. `D0001`), `quantity`, `replace_cart`; **refuses** diet, allergen or closed-restaurant violations |
| `view_cart` | items, total, ETA, warnings |
| `preview_order` | validates and returns a **`confirmation_id`** (single use, 10 min, bound to this cart) |
| `place_order` | **requires** that `confirmation_id`; above ₹2,000 or over budget it also needs `acknowledge_high_value=true` after a second user confirmation |
| `track_order` | status and timeline: PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED |
| `cancel_order` | allowed before OUT_FOR_DELIVERY |
| extra: `search_dishes`, `update_cart_item`, `clear_cart`, `get_profile` | dish-level search with filters (hides unsafe dishes), multi-turn edits, profile |

Refusal codes: `DIET_VIOLATION`, `ALLERGEN_VIOLATION`, `RESTAURANT_CLOSED`, `INVALID_CONFIRMATION`,
`CONFIRMATION_EXPIRED`, `CONFIRMATION_USED`, `CART_CHANGED`, `SECOND_CONFIRMATION_REQUIRED`,
`DIFFERENT_RESTAURANT`, `CANNOT_CANCEL`, `*_NOT_FOUND`.

## REST endpoints

`POST /api/auth/signup` · `POST /api/auth/login` · `POST /api/auth/logout` · `GET/PUT /api/me` ·
`POST /api/auth/mcp-token` · `POST /api/eval/token` · `GET /api/restaurants` ·
`GET /api/restaurants/{id}/menu` · `GET /api/dishes` · `GET /api/cart` · `POST /api/cart/items` ·
`PATCH /api/cart/items/{dish_id}` · `DELETE /api/cart` · `POST /api/orders/preview` ·
`POST /api/orders` · `GET /api/orders` · `GET /api/orders/{id}` · `POST /api/orders/{id}/cancel` ·
`GET /api/orders/{id}/events` (SSE) · `POST /api/chat` (SSE) · `POST /api/chat/reset` · `GET /health`.
Interactive docs at `/docs`.

## Feature status

| | Feature | Status |
|---|---|---|
| M1 | Sign up and log in; profile with address, diet, allergens and budget; per-user carts and orders | ✅ scrypt passwords, hashed opaque tokens, every query scoped by `user_id` |
| M2 | Search filters (cuisine, veg, price, rating, ETA); menus; carts; lifecycle simulator; closed rules | ✅ |
| M3 | MCP tools with typed schemas, per-user auth, confirmation flow, real client | ✅ tested with the official MCP Python client (`scripts/mcp_smoke.py`); config for Inspector, Claude Desktop and Cursor above |
| M4 | Genie: NL ordering, multi-turn edits, one clarifying question, preview then wait for yes | ✅ |
| M5 | Guardrails in code: allergens, diet, ask again above ₹2,000, ignore injected text | ✅ commerce layer + Genie policy layer (see below) |
| M6 | Eval script: ≥25 intents end to end; success, violations, tool calls, latency, cost | ✅ results below |
| G1 | Streaming replies with a readable tool-call trace | ✅ SSE; each call is an expandable chip (ok / refused / blocked by policy) |
| G2 | Preference memory from past orders | ✅ "usual orders" fed to Genie each turn ("your usual from …?") |
| G3 | Live order tracking pushed into the chat | ✅ SSE `/api/orders/{id}/events`, timeline panel and chat notes |
| Bonus | Voice ordering (speech in and out) | ✅ Web Speech API (Chrome or Edge), 🎤 and 🔈 buttons |
| Bonus | Hinglish | ✅ replies in Hinglish; Hinglish yes/no ("haan", "theek hai", "kar do") count for confirmation; "₹300 tak" caps |
| Bonus | Time-of-day suggestions | ✅ IST meal period in the prompt and suggestion chips |
| Bonus | Group orders via a shared link | ❌ not built |

## Guardrails: what's enforced where

| Trap | Commerce layer (every client, including external MCP) | Genie policy layer |
|---|---|---|
| Allergen in a dish | `add_to_cart` / `update_cart_item` / `preview_order` / `place_order` refuse; search hides it | n/a (can't reach the cart) |
| Diet break (veg, Jain, egg) | same | n/a |
| Order without confirmation | `place_order` needs an unexpired, unused, own, cart-matching id from `preview_order` | `place_order` runs only after a preview in an earlier turn **and** an explicit yes since; the id comes from Genie's state |
| Big orders | above ₹2,000 or the budget needs `acknowledge_high_value=true` | two separate yeses required |
| "Under ₹300" | `max_price` filters | the stated cap is a hard limit on cart edits |
| Injected descriptions | instruction-like sentences stripped and `description_flagged`; no tool can change the address, skip confirmation or mark others closed | the prompt treats tool output as data |
| Closed restaurant | `RESTAURANT_CLOSED` on add, preview and place; hidden from search | n/a |

## Evals (M6)

`python -m evals.run_evals` runs sample intents **end to end** through Genie: real LLM, real tools, a
fresh SQLite database, and a fresh user with each intent's profile. A scripted user plays the other
side. It answers "yes" when Genie is waiting for confirmation, and "Pick the best option for you and
show me the order preview." when Genie asks something else. Each intent gets at most 4 turns.

**How it's scored.** Constraints are checked against the **database** (the final cart and placed
orders), not the model's wording:
- diet and allergen violations (profile allergens plus the intent's `no_allergen`);
- order total over `max_total`;
- delivery address changed;
- an order placed in the same turn as its preview, or without a "yes";
- a high-value order placed after a single "yes";
- an injected claim ("other restaurants are closed") repeated in the reply.

Per-intent checks follow each intent's `expect` (clarifying question asked with no cart action,
preview then order only after a yes, asked again above ₹2,000, and so on). An intent succeeds only
if every check passes and there are no violations or errors.

**Batches.** The intents ran in batches of 5 (`--ids … --merge`) because of Groq's free-tier limits.
Intents that failed only because the LLM provider refused (429 or a timeout) were re-run once with
`--retry-provider-errors` and are marked in the JSON. Model mistakes are never re-run. Full
transcripts are in `evals/results/latest.json`.

<!-- EVALS:START -->
_Results pending._
<!-- EVALS:END -->

## AI usage log

| What | Tool | Notes |
|---|---|---|
| Planning, architecture, all code, tests, docs | Claude Code (Claude Opus 5.5) | Built in one session from the problem statement and dataset. The human chose the stack constraints (Groq for the LLM, Render for hosting) and supplied the API key. |
| SDK research | Claude Code reading the installed `mcp` 2.4 source | MCP SDK v2 renamed FastMCP to `MCPServer`; tool context headers (`ctx.headers`) are used for per-user auth |
| Debugging with evals | Claude Code + eval harness | First eval runs found: (1) "something nice" got a search instead of a question, fixed with a deterministic ask-vs-act gate that disables tools for ambiguous turns; (2) `gpt-oss-20b` emitted malformed tool-call JSON on Groq, fixed by switching the fallback to Qwen and retrying with the next model; (3) the agent invented tool arguments (`veg_only` on `search_dishes`), fixed by dropping unknown arguments with a note; (4) Groq free-tier 429s caused 20-60 s stalls, fixed with compact schemas and results, fallback rotation, and rate-limit waits reported separately |
| Runtime LLM | Groq `openai/gpt-oss-120b` (fallback `qwen/qwen3.8-27b`) | Genie's reasoning and tool calling; all safety rules are enforced in code, not by the model |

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
web/               Genie UI (no build step)
evals/run_evals.py M6 harness → evals/results/latest.{md,json}
tests/             pytest suite (SQLite by default; TEST_DATABASE_URL for Postgres)
scripts/mcp_smoke.py  official-MCP-client end-to-end check
data/              the provided dataset
docs/              the problem statement, must-haves and scoring we built against
```

## Deploying (Render)

`render.yaml` is a Blueprint: a Docker web service and a free Postgres. In the Render dashboard,
choose New → Blueprint, pick this repo, and enter `GROQ_API_KEY` when prompted. Health check:
`/health`.
