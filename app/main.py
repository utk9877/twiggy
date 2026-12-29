"""ASGI entry point: FastAPI (REST + Genie web app) with the MCP server mounted at /mcp."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import secrets
from typing import Any

import anyio
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from openai import APIError, AsyncOpenAI
from pydantic import BaseModel, EmailStr, Field, StrictBool, field_validator
from sqlalchemy import select
from starlette.middleware.cors import CORSMiddleware

from app import commerce as C
from app import guardrails as G
from app import groups as GRP
from app import suggest
from app.schemas import Quantity
from app.agent.genie import genie
from app import auth as A
from app.auth import bearer_from_header, hash_password, issue_token, revoke_token, user_for_token, verify_password
from app.config import ENABLE_EVAL_TOKEN, GOOGLE_CLIENT_ID, GROQ_API_KEY, GROQ_BASE_URL, ROOT
from app.db import session_scope
from app.geo import CITY_CENTERS, normalize_city
from app.mcp_server import BearerAuthASGI, mcp, run_tool
from app.models import User
from app.seed import init_db

log = logging.getLogger("twiggy")
logging.basicConfig(level=logging.INFO)

mcp_http_app = mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True,
                                       host="0.0.0.0")


async def _simulator_loop() -> None:
    while True:
        try:
            def tick():
                with session_scope() as s:
                    return C.advance_all_active(s)
            await anyio.to_thread.run_sync(tick)
        except Exception:  # pragma: no cover - keep the loop alive
            log.exception("simulator tick failed")
        await asyncio.sleep(3)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    task = asyncio.create_task(_simulator_loop())
    async with mcp.session_manager.run():
        yield
    task.cancel()


api = FastAPI(title="Twiggy Commerce API", version="1.0.0", lifespan=lifespan)


# --------------------------------------------------------------------------- errors & auth
@api.exception_handler(C.CommerceError)
async def _commerce_error(_: Request, exc: C.CommerceError):
    status = 404 if exc.code.endswith("NOT_FOUND") else 401 if exc.code == "UNAUTHORIZED" else 409
    return JSONResponse({"code": exc.code, "message": exc.message}, status_code=status)


def current_user_id(authorization: str | None = Header(None)) -> int:
    token = bearer_from_header(authorization)
    with session_scope() as s:
        user = user_for_token(s, token)
        if user is None:
            raise HTTPException(401, "Missing or invalid bearer token", headers={"WWW-Authenticate": "Bearer"})
        return user.id


def tool(user_id: int, name: str, **args: Any) -> dict:
    return run_tool(user_id, name, {k: v for k, v in args.items() if v is not None})


# --------------------------------------------------------------------------- profile models
class ProfileUpdate(BaseModel):
    """Every field optional: PUT /api/me changes only what the client sent."""
    diet: str | None = None
    allergens: list[str] | None = Field(None, max_length=20)
    city: str | None = None
    budget: int | None = Field(None, ge=0, le=1_000_000)
    address: str | None = Field(None, max_length=255)  # matches users.address
    name: str | None = Field(None, max_length=120)  # matches users.name

    @field_validator("diet")
    @classmethod
    def _diet(cls, v: str | None) -> str | None:
        return None if v is None else G.normalize_diet(v)

    @field_validator("allergens")
    @classmethod
    def _allergens(cls, v: list[str] | None) -> list[str] | None:
        return None if v is None else G.normalize_allergens(v)

    @field_validator("city")
    @classmethod
    def _city(cls, v: str | None) -> str | None:
        if v is None:
            return None
        c = normalize_city(v)
        if c not in CITY_CENTERS:
            raise ValueError(f"city must be one of {', '.join(CITY_CENTERS)}")
        return c


class ProfileIn(ProfileUpdate):
    """A full profile (signup, eval token): unsent fields take these defaults."""
    diet: str = "nonveg"
    allergens: list[str] = Field(default_factory=list, max_length=20)
    city: str = "Bengaluru"


class SignupIn(ProfileIn):
    email: EmailStr
    password: str = Field(min_length=6, max_length=128)


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class GoogleLoginIn(BaseModel):
    credential: str = Field(min_length=20, max_length=4096)  # the ID token from Google's sign-in button


def _apply_profile(u: User, p: ProfileUpdate, *, partial: bool = False) -> None:
    sent = p.model_dump(exclude_unset=partial)
    for f in ("diet", "allergens", "name"):
        if sent.get(f) is not None:
            setattr(u, f, sent[f])
    if "budget" in sent:
        u.budget = sent["budget"]
    moved = sent.get("city") is not None and sent["city"] != u.city
    if moved:
        u.city = sent["city"]
    if sent.get("address"):
        u.address = sent["address"]
    elif moved or not u.address:
        u.address = f"{u.city} city centre"
    if moved or u.lat is None:
        u.lat, u.lng = CITY_CENTERS[u.city]


# --------------------------------------------------------------------------- auth routes
@api.post("/api/auth/signup", tags=["auth"])
def signup(body: SignupIn):
    with session_scope() as s:
        if s.scalar(select(User).where(User.email == body.email.lower())):
            raise HTTPException(409, "An account with this email already exists")
        u = User(email=body.email.lower(), password_hash=hash_password(body.password))
        _apply_profile(u, body)
        s.add(u)
        s.flush()
        return {"token": issue_token(s, u), "profile": C.profile(u).model_dump()}


@api.post("/api/auth/login", tags=["auth"])
def login(body: LoginIn):
    with session_scope() as s:
        u = s.scalar(select(User).where(User.email == body.email.lower()))
        if u is None or not verify_password(body.password, u.password_hash):
            raise HTTPException(401, "Wrong email or password")
        return {"token": issue_token(s, u), "profile": C.profile(u).model_dump()}


@api.get("/api/auth/config", tags=["auth"])
def auth_config():
    """What the login page can offer. The Google client id is public (it's in every page that shows the button)."""
    return {"google_client_id": GOOGLE_CLIENT_ID or None}


@api.post("/api/auth/google", tags=["auth"])
def login_google(body: GoogleLoginIn):
    """Sign in with Google. A verified Google email logs into the account with that email, or creates one.

    New accounts get the default profile and `new_user: true`, so the page sends them to Profile to set their
    diet, allergies and city before ordering.
    """
    try:
        g = A.verify_google_id_token(body.credential)
    except A.GoogleAuthError as e:
        raise HTTPException(401, str(e))
    with session_scope() as s:
        u = s.scalar(select(User).where(User.email == g["email"]))
        new_user = u is None
        if new_user:
            u = User(email=g["email"], name=(g["name"] or "")[:120] or None)
            _apply_profile(u, ProfileIn())
            s.add(u)
            s.flush()
        return {"token": issue_token(s, u), "profile": C.profile(u).model_dump(), "new_user": new_user}


@api.post("/api/auth/logout", tags=["auth"])
def logout(authorization: str | None = Header(None)):
    token = bearer_from_header(authorization)
    if token:
        with session_scope() as s:
            revoke_token(s, token)
    return {"ok": True}


@api.post("/api/auth/mcp-token", tags=["auth"])
def new_mcp_token(uid: int = Depends(current_user_id)):
    """A separate long-lived token to paste into Claude Desktop / Cursor / MCP Inspector."""
    with session_scope() as s:
        return {"token": issue_token(s, s.get(User, uid), label="mcp")}


@api.post("/api/eval/token", tags=["eval"])
def eval_token(body: ProfileIn):
    """Graders' contract: create a fresh user with this profile and return a bearer token for /mcp."""
    if not ENABLE_EVAL_TOKEN:
        raise HTTPException(404, "disabled")
    with session_scope() as s:
        u = User(email=f"eval-{secrets.token_hex(6)}@eval.twiggy.local", name="Eval user", is_eval=True)
        _apply_profile(u, body)
        s.add(u)
        s.flush()
        return {"token": issue_token(s, u, label="eval"), "user_id": u.id}


@api.get("/api/me", tags=["auth"])
def me(uid: int = Depends(current_user_id)):
    return tool(uid, "get_profile")


@api.put("/api/me", tags=["auth"])
def update_me(body: ProfileUpdate, uid: int = Depends(current_user_id)):
    with session_scope() as s:
        u = s.get(User, uid)
        _apply_profile(u, body, partial=True)
        s.flush()
        return C.profile(u).model_dump()


# --------------------------------------------------------------------------- commerce routes
@api.get("/api/restaurants", tags=["commerce"])
def restaurants(uid: int = Depends(current_user_id), query: str | None = None, cuisine: str | None = None,
                city: str | None = None, veg_only: bool = False, max_price: int | None = None,
                min_rating: float | None = None, max_eta_minutes: int | None = None, include_closed: bool = False,
                limit: int = Query(10, ge=1)):
    return tool(uid, "search_restaurants", query=query, cuisine=cuisine, city=city, veg_only=veg_only,
                max_price=max_price, min_rating=min_rating, max_eta_minutes=max_eta_minutes,
                include_closed=include_closed, limit=limit)


@api.get("/api/restaurants/{restaurant_id}/menu", tags=["commerce"])
def menu(restaurant_id: str, uid: int = Depends(current_user_id), only_safe: bool = False):
    return tool(uid, "get_menu", restaurant_id=restaurant_id, only_safe=only_safe)


@api.get("/api/dishes", tags=["commerce"])
def dishes(uid: int = Depends(current_user_id), query: str | None = None, city: str | None = None,
           cuisine: str | None = None, max_price: int | None = None, min_rating: float | None = None,
           max_eta_minutes: int | None = None, min_spice: int | None = None, max_spice: int | None = None,
           sort_by: str = "rating", limit: int = Query(15, ge=1)):
    return tool(uid, "search_dishes", query=query, city=city, cuisine=cuisine, max_price=max_price,
                min_rating=min_rating, max_eta_minutes=max_eta_minutes, min_spice=min_spice, max_spice=max_spice,
                sort_by=sort_by, limit=limit)


class AddItemIn(BaseModel):
    dish_id: str
    quantity: Quantity = Field(1, ge=1, le=20)
    replace_cart: bool = False


class QtyIn(BaseModel):
    quantity: Quantity = Field(ge=0, le=20)


class PlaceIn(BaseModel):
    confirmation_id: str
    acknowledge_high_value: StrictBool = False


@api.get("/api/cart", tags=["cart"])
def get_cart(uid: int = Depends(current_user_id)):
    return tool(uid, "view_cart")


@api.post("/api/cart/items", tags=["cart"])
def add_item(body: AddItemIn, uid: int = Depends(current_user_id)):
    return tool(uid, "add_to_cart", dish_id=body.dish_id, quantity=body.quantity, replace_cart=body.replace_cart)


@api.patch("/api/cart/items/{dish_id}", tags=["cart"])
def set_qty(dish_id: str, body: QtyIn, uid: int = Depends(current_user_id)):
    return tool(uid, "update_cart_item", dish_id=dish_id, quantity=body.quantity)


@api.delete("/api/cart", tags=["cart"])
def empty_cart(uid: int = Depends(current_user_id)):
    return tool(uid, "clear_cart")


@api.post("/api/orders/preview", tags=["orders"])
def preview(uid: int = Depends(current_user_id)):
    return tool(uid, "preview_order")


@api.post("/api/orders", tags=["orders"])
def place(body: PlaceIn, uid: int = Depends(current_user_id)):
    return tool(uid, "place_order", confirmation_id=body.confirmation_id,
                acknowledge_high_value=body.acknowledge_high_value)


@api.get("/api/orders", tags=["orders"])
def orders(uid: int = Depends(current_user_id)):
    with session_scope() as s:
        return C.list_orders(s, s.get(User, uid)).model_dump(mode="json")


@api.get("/api/orders/{order_id}", tags=["orders"])
def order(order_id: str, uid: int = Depends(current_user_id)):
    return tool(uid, "track_order", order_id=order_id)


@api.post("/api/orders/{order_id}/cancel", tags=["orders"])
def cancel(order_id: str, uid: int = Depends(current_user_id)):
    return tool(uid, "cancel_order", order_id=order_id)


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


@api.get("/api/orders/{order_id}/events", tags=["orders"])
async def order_events(order_id: str, token: str = Query(..., description="EventSource can't send headers")):
    """Live order tracking pushed over Server-Sent Events."""
    def resolve():
        with session_scope() as s:
            u = user_for_token(s, token)
            return u.id if u else None
    uid = await anyio.to_thread.run_sync(resolve)
    if uid is None:
        raise HTTPException(401, "invalid token")
    first = await anyio.to_thread.run_sync(lambda: tool(uid, "track_order", order_id=order_id))

    async def stream():
        last = None
        data = first
        while True:
            if data["status"] != last:
                last = data["status"]
                yield _sse("status", data)
                if last in ("DELIVERED", "CANCELLED"):
                    return
            else:
                yield ": keep-alive\n\n"
            await asyncio.sleep(2)
            data = await anyio.to_thread.run_sync(lambda: tool(uid, "track_order", order_id=order_id))

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# --------------------------------------------------------------------------- Genie chat
class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: str = "default"


@api.post("/api/chat", tags=["genie"])
async def chat(body: ChatIn, uid: int = Depends(current_user_id)):
    """Streams the agent's turn as SSE: text deltas, tool_call / tool_result trace, cart updates, done."""

    async def stream():
        async for ev in genie.run_turn(uid, body.conversation_id, body.message):
            yield _sse(ev["type"], ev)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@api.post("/api/chat/reset", tags=["genie"])
def chat_reset(body: dict | None = None, uid: int = Depends(current_user_id)):
    genie.reset(uid, (body or {}).get("conversation_id", "default"))
    return {"ok": True}


@api.get("/health", tags=["meta"])
def health():
    return {"ok": True}


# --------------------------------------------------------------------------- page bootstrap
@api.get("/api/bootstrap", tags=["genie"])
def bootstrap(uid: int = Depends(current_user_id)):
    """Everything the chat page needs on load, in one round trip (profile, cart, open group order, the order to
    keep tracking, suggestions) instead of five. From India each round trip to the host costs ~0.3 s."""
    with session_scope() as s:
        user = s.get(User, uid)
        orders = C.list_orders(s, user, limit=5).orders
        live = next((o.order_id for o in orders if o.status not in ("DELIVERED", "CANCELLED")), None)
        return {"me": C.profile(user).model_dump(mode="json"), "cart": C.view_cart(s, user).model_dump(mode="json"),
                "group": GRP.host_view(s, user), "live_order_id": live, "suggestions": suggest.build(s, user)}


# --------------------------------------------------------------------------- rolling suggestions
@api.get("/api/suggestions", tags=["genie"])
def suggestions(uid: int = Depends(current_user_id)):
    """Prompt ideas built from the catalogue for this user (open, safe, real prices). No LLM call."""
    with session_scope() as s:
        user = s.get(User, uid)
        return {"suggestions": suggest.build(s, user)}


# --------------------------------------------------------------------------- voice input (bonus)
_STT_PROMPT = ("Food order in English or Hinglish, written in Roman script. Words like biryani, paneer, dosa, "
               "idli, momos, meetha, kuch, bhejo, chahiye, haan, nahi, rupees.")


@api.post("/api/voice/transcribe", tags=["genie"])
async def transcribe(request: Request, uid: int = Depends(current_user_id)):
    """Speech to text for the mic button (Groq Whisper). The browser records audio and posts the raw bytes,
    so voice works in every browser, including ones without the Web Speech API (Brave, Firefox)."""
    audio = await request.body()
    if not audio:
        raise HTTPException(400, "No audio received")
    if len(audio) > 5_000_000:
        raise HTTPException(413, "Recording too long (max ~1 minute)")
    if not GROQ_API_KEY:
        raise HTTPException(503, "Voice input needs GROQ_API_KEY on the server")
    ctype = (request.headers.get("content-type") or "audio/webm").split(";")[0]
    ext = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "mp4", "audio/mpeg": "mp3", "audio/wav": "wav",
           "audio/x-wav": "wav"}.get(ctype, "webm")
    client = AsyncOpenAI(api_key=GROQ_API_KEY, base_url=GROQ_BASE_URL, max_retries=1, timeout=30)
    try:
        r = await client.audio.transcriptions.create(model="whisper-large-v3-turbo", file=(f"speech.{ext}", audio, ctype),
                                                     language="en", prompt=_STT_PROMPT, temperature=0,
                                                     response_format="verbose_json")
    except APIError as e:
        log.warning("transcription failed: %s", e)
        raise HTTPException(502, "Couldn't transcribe that. Please try again or type your message.")
    return {"text": _clean_transcript(r)}


_HALLUCINATIONS = re.compile(r"altyaz|subtitle|thanks? (you )?for watching|amara\.org|please subscribe|♪", re.I)


def _clean_transcript(r) -> str:
    """Whisper invents text from silence ('Altyazı M.K.', 'Thanks for watching'). Drop segments it marks as
    probably-not-speech or low confidence, and known hallucinations."""
    segs = getattr(r, "segments", None) or []
    get = lambda s, k: s.get(k) if isinstance(s, dict) else getattr(s, k, None)
    if segs:
        text = " ".join((get(s, "text") or "").strip() for s in segs
                        if (get(s, "no_speech_prob") or 0) < 0.6 and (get(s, "avg_logprob") or 0) > -1.0)
    else:
        text = getattr(r, "text", "") or ""
    text = text.strip()
    return "" if _HALLUCINATIONS.search(text) else text


# --------------------------------------------------------------------------- group orders (shared link)
class GroupStartIn(BaseModel):
    restaurant_id: str | None = None


class GuestAddIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    dish_id: str = Field(max_length=8)
    quantity: int = Field(1, ge=1, le=10)
    my_allergens: list[str] = Field(default_factory=list, max_length=10)
    my_diet: str | None = Field(None, max_length=16)


@api.post("/api/groups", tags=["groups"])
def start_group(body: GroupStartIn | None = None, uid: int = Depends(current_user_id)):
    """Host: start (or reuse) a group order and get the share link."""
    return tool(uid, "start_group_order", restaurant_id=body.restaurant_id if body else None)


@api.get("/api/groups/mine", tags=["groups"])
def my_group(uid: int = Depends(current_user_id)):
    """Host: the open group order with who added what, or null."""
    with session_scope() as s:
        return {"group": GRP.host_view(s, s.get(User, uid))}


@api.post("/api/groups/mine/close", tags=["groups"])
def close_my_group(uid: int = Depends(current_user_id)):
    with session_scope() as s:
        return GRP.close_group(s, s.get(User, uid))


@api.get("/api/groups/{code}", tags=["groups"])
def group_public(code: str):
    """Anyone with the link: host's first name, restaurant, rules, items and who added them. No address."""
    with session_scope() as s:
        return GRP.group_view(s, code)


@api.get("/api/groups/{code}/menu", tags=["groups"])
def group_public_menu(code: str):
    with session_scope() as s:
        return GRP.group_menu(s, code)


@api.post("/api/groups/{code}/items", tags=["groups"])
def group_guest_add(code: str, body: GuestAddIn):
    """A friend adds a dish (no account). Checked against the host's diet and allergens, and the friend's own."""
    with session_scope() as s:
        return GRP.guest_add(s, code, body.name, body.dish_id, body.quantity, body.my_allergens, body.my_diet)


WEB = ROOT / "web"
class _Static(StaticFiles):
    """Static files that browsers must revalidate (ETag), so a deploy is picked up on the next load."""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        # Pages link assets as /static/x?v=<content hash>: that URL can never change content, so browsers may keep
        # it for a year without asking again. Unversioned URLs are revalidated (ETag) on every load.
        versioned = b"v=" in (scope.get("query_string") or b"")
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable" if versioned else "no-cache"
        return resp


api.mount("/static", _Static(directory=WEB), name="static")


_PAGES: dict[str, str] = {}


def _page(name: str) -> HTMLResponse:
    """Serve an HTML page with versioned asset URLs (?v=<content hash>), so a new deploy can't be masked by
    a cached app.js or style.css. Built once per process: the files only change with a deploy."""
    if name not in _PAGES:
        _PAGES[name] = _build_page(name)
    return HTMLResponse(_PAGES[name], headers={"Cache-Control": "no-cache"})


def _build_page(name: str) -> str:
    html = (WEB / name).read_text()

    def stamp(m):
        f = WEB / m.group(2)
        v = hashlib.sha1(f.read_bytes()).hexdigest()[:10] if f.exists() else "0"
        return f'{m.group(1)}/static/{m.group(2)}?v={v}"'
    return re.sub(r'((?:src|href)=")/static/([\w.-]+)"', stamp, html)


@api.get("/favicon.ico", include_in_schema=False)
def favicon():
    """Browsers ask for /favicon.ico on every site; serve the Genie orb instead of a 404."""
    return FileResponse(WEB / "favicon.ico", media_type="image/x-icon",
                        headers={"Cache-Control": "public, max-age=604800"})


@api.get("/", include_in_schema=False)
def index():
    return _page("index.html")


@api.get("/g/{code}", include_in_schema=False)
def group_page(code: str):
    return _page("group.html")


# --------------------------------------------------------------------------- top-level dispatcher
_mcp_guarded = BearerAuthASGI(mcp_http_app)


async def _dispatch(scope, receive, send):
    if scope["type"] == "http" and (scope["path"] == "/mcp" or scope["path"].startswith("/mcp/")):
        await _mcp_guarded(scope, receive, send)
    else:
        await api(scope, receive, send)


app = CORSMiddleware(_dispatch, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
                     expose_headers=["mcp-session-id", "mcp-protocol-version", "www-authenticate"])
