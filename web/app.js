// Twiggy Genie web client: vanilla JS, no build step.
const state = { token: localStorage.getItem("twg_token"), profile: null, conv: "c" + Date.now(), busy: false,
                speak: false, tracking: null, group: null, ctl: null };

function md(text) {
  // tiny, safe markdown: escape first, then **bold**, *em*, `code`, lists, paragraphs
  const lines = esc(text).split("\n");
  let html = "", list = null, table = null;
  const inline = (s) => s.replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`([^`]+)`/g, "<code>$1</code>");
  const flushTable = () => {
    if (!table) return;
    const rows = table.filter((r) => !/^\|?\s*:?-{2,}/.test(r.replace(/\s/g, "").replace(/^\|/, "")));
    const cells = (r) => r.replace(/^\s*\|/, "").replace(/\|\s*$/, "").split("|").map((c) => inline(c.trim()));
    html += '<table class="md-table">' + rows.map((r, i) => "<tr>" + cells(r).map((c) => i ? `<td>${c}</td>` : `<th>${c}</th>`).join("") + "</tr>").join("") + "</table>";
    table = null;
  };
  for (const raw of lines) {
    if (/^\s*\|.*\|\s*$/.test(raw)) { if (list) { html += `</${list}>`; list = null; } (table ||= []).push(raw); continue; }
    flushTable();
    const line = raw.replace(/\*\*(.+?)\*\*/g, "<b>$1</b>").replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/(^|[^*])\*([^*]+)\*/g, "$1<em>$2</em>");
    const ul = line.match(/^\s*[-•*]\s+(.*)/), ol = line.match(/^\s*\d+[.)]\s+(.*)/);
    if (ul || ol) {
      const tag = ul ? "ul" : "ol";
      if (list !== tag) { if (list) html += `</${list}>`; html += `<${tag}>`; list = tag; }
      html += `<li>${(ul || ol)[1]}</li>`;
    } else {
      if (list) { html += `</${list}>`; list = null; }
      if (line.trim()) html += `<p>${line}</p>`;
    }
  }
  flushTable();
  if (list) html += `</${list}>`;
  return html;
}

async function api(path, opts = {}) {
  const res = await fetchT(path, {
    ...opts,
    headers: { "content-type": "application/json", ...(state.token ? { authorization: `Bearer ${state.token}` } : {}), ...(opts.headers || {}) },
    body: opts.body && typeof opts.body !== "string" ? JSON.stringify(opts.body) : opts.body,
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && state.token) { logout(); throw new Error("Session expired"); }
  if (!res.ok) {
    const err = new Error(errMsg(data, res.statusText));
    err.code = data.code; throw err;
  }
  return data;
}

// ------------------------------------------------------------------ views
function show(view) {
  $$(".view").forEach((v) => (v.hidden = v.id !== view));
  $$("#nav .navlink[data-view]").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  if (view === "orders") loadOrders();
  if (view === "profile") fillProfile();
  if (view === "mcp") fillMcp();
}

function renderAllergenPicks() {
  $$(".allergen-picks").forEach((box) => {
    box.innerHTML = '<span class="cap">Allergies</span>' + ALLERGENS.map((a) =>
      `<label><input type="checkbox" name="allergens" value="${a}"> ${a.replace("_", " ")}</label>`).join("");
  });
}

async function boot() {
  renderAllergenPicks();
  $("#mcp-url").textContent = location.origin + "/mcp";
  $$(".mcp-url-inline").forEach((e) => (e.textContent = location.origin + "/mcp"));
  if (!state.token) return show("auth");
  try {
    // one round trip for everything the chat needs (each one costs ~0.3 s from India to the host)
    const b = await api("/api/bootstrap");
    state.profile = b.me;
    $("#nav").hidden = false;
    $("#who").textContent = state.profile.name || state.profile.email;
    renderProfileMini();
    show("chat");
    state.group = b.group; renderCart(b.cart);
    greet(); loadSuggestions(b.suggestions); startRolling();
    if (b.live_order_id) track(b.live_order_id);
  } catch (e) {
    show("auth");
    if (e.network) $("#auth-error").textContent = e.message;   // keep the token: a reload after recovery logs in again
  }
}

function logout() {
  if (state.token) fetch("/api/auth/logout", { method: "POST", headers: { authorization: `Bearer ${state.token}` } });
  localStorage.removeItem("twg_token");
  state.token = null; state.profile = null;
  resetChat();
  state.cart = null; state.group = null; state.next = null;
  if (state.ctl) state.ctl.abort();
  if (state.tracking) { state.tracking.close(); state.tracking = null; }
  clearInterval(roll.timer);
  ["#cart", "#tracking", "#orders-list", "#profile-mini", "#turn-stats", "#suggestions"].forEach((q) => ($(q).innerHTML = ""));
  $("#turn-stats").textContent = "";
  $("#tracking-card").hidden = true;
  $("#profile-welcome").hidden = true;
  $("#nav").hidden = true;
  show("auth");
}
// Empty the conversation (new chat, or the previous user logging out).
function resetChat() {
  state.conv = "c" + Date.now();
  $$("#messages .msg:not(.intro)").forEach((m) => m.remove());
  $(".hello").classList.remove("compact");
}

// ------------------------------------------------------------------ auth
$$(".tab").forEach((t) => t.onclick = () => {
  $$(".tab").forEach((x) => x.classList.toggle("active", x === t));
  $("#login-form").hidden = t.dataset.tab !== "login";
  $("#signup-form").hidden = t.dataset.tab !== "signup";
});
async function doLogin(email, password) {
  $("#auth-error").textContent = "";
  try {
    const r = await api("/api/auth/login", { method: "POST", body: { email, password } });
    state.token = r.token; localStorage.setItem("twg_token", r.token); boot();
  } catch (e) { $("#auth-error").textContent = e.message; }
}
$("#login-form").onsubmit = (e) => { e.preventDefault(); const f = new FormData(e.target); doLogin(f.get("email"), f.get("password")); };
$$(".demo-login").forEach((b) => b.onclick = () => doLogin(b.dataset.email, "twiggy123"));
$("#signup-form").onsubmit = async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  const body = { name: f.get("name"), email: f.get("email"), password: f.get("password"), diet: f.get("diet"),
    city: f.get("city"), address: f.get("address") || null, allergens: f.getAll("allergens"),
    budget: f.get("budget") ? Number(f.get("budget")) : null };
  try {
    const r = await api("/api/auth/signup", { method: "POST", body });
    state.token = r.token; localStorage.setItem("twg_token", r.token); boot();
  } catch (err) { $("#auth-error").textContent = err.message; }
};
// Sign in with Google: shown only when the server has a client id. Google's script is loaded on demand.
async function setupGoogle() {
  let cfg;
  try { cfg = await api("/api/auth/config"); } catch { return; }
  if (!cfg.google_client_id) return;
  const s = document.createElement("script");
  s.src = "https://accounts.google.com/gsi/client"; s.async = true;
  s.onload = () => {
    google.accounts.id.initialize({ client_id: cfg.google_client_id, callback: onGoogleCredential });
    google.accounts.id.renderButton($("#google-btn"), { theme: "outline", size: "large", text: "continue_with", width: 320 });
    $("#google-signin").hidden = false;
  };
  document.head.appendChild(s);
}
async function onGoogleCredential({ credential }) {
  $("#auth-error").textContent = "";
  try {
    const r = await api("/api/auth/google", { method: "POST", body: { credential } });
    state.token = r.token; localStorage.setItem("twg_token", r.token);
    await boot();
    if (r.new_user) { show("profile"); $("#profile-welcome").hidden = false; }
  } catch (e) { $("#auth-error").textContent = e.message; }
}
setupGoogle();

$("#logout").onclick = logout;
$$("#nav .navlink[data-view]").forEach((b) => b.onclick = () => show(b.dataset.view));

// ------------------------------------------------------------------ profile
function renderProfileMini() {
  const p = state.profile;
  const diet = { veg: "Vegetarian", jain: "Jain", eggetarian: "Eggetarian", nonveg: "Non-veg" }[p.diet] || p.diet;
  $("#profile-mini").innerHTML = `<div class="eyebrow">Ordering for</div><div class="profile-name">${esc(p.name || p.email)}</div>
    <dl class="kv"><dt>Diet</dt><dd>${esc(diet)}</dd><dt>Allergies</dt><dd>${esc(p.allergens.join(", ").replaceAll("_", " ") || "none")}</dd>
    <dt>Deliver to</dt><dd>${esc(p.address)}${p.address.toLowerCase().includes(p.city.toLowerCase()) ? "" : ", " + esc(p.city)}</dd><dt>Budget</dt><dd>${p.budget ? "₹" + p.budget : "not set"}</dd>
    <dt>Asks twice</dt><dd>above ₹${p.high_value_threshold}${p.budget ? " or ₹" + p.budget : ""}</dd></dl>`;
}
function fillProfile() {
  const f = $("#profile-form"), p = state.profile;
  f.name.value = p.name || ""; f.diet.value = p.diet; f.city.value = p.city; f.address.value = p.address || "";
  f.budget.value = p.budget ?? "";
  $$('input[name="allergens"]', f).forEach((c) => (c.checked = p.allergens.includes(c.value)));
  f.other_allergens.value = p.allergens.filter((x) => !ALLERGENS.includes(x)).join(", ");
}
$("#profile-form").onsubmit = async (e) => {
  e.preventDefault();
  const f = new FormData(e.target), saved = $("#profile-saved");
  try {
    const body = { name: f.get("name"), diet: f.get("diet"), city: f.get("city"),
      allergens: [...f.getAll("allergens"), ...f.get("other_allergens").split(",").map((x) => x.trim()).filter(Boolean)],
      budget: f.get("budget") ? Number(f.get("budget")) : null };
    // an untouched address is left out, so the server can pick the default one for a new city
    if (f.get("address") !== (state.profile.address || "")) body.address = f.get("address");
    state.profile = await api("/api/me", { method: "PUT", body });
    renderProfileMini();
    $("#who").textContent = state.profile.name || state.profile.email;
    saved.style.color = ""; saved.textContent = "Saved ✓"; $("#profile-welcome").hidden = true;
  } catch (err) { saved.style.color = "var(--bad)"; saved.textContent = "Not saved: " + err.message; }
  clearTimeout(saved.t); saved.t = setTimeout(() => (saved.textContent = ""), 4000);
};

// ------------------------------------------------------------------ MCP page
function fillMcp(token) {
  const t = token || "<YOUR_TOKEN>";
  $("#mcp-config").textContent = JSON.stringify({ mcpServers: { twiggy: { command: "npx", args: ["-y", "mcp-remote",
    location.origin + "/mcp", "--header", "Authorization:Bearer " + t] } } }, null, 2) +
    "\n\n# Or, in clients with native remote MCP support:\n# URL: " + location.origin + "/mcp\n# Header: Authorization: Bearer " + t;
}
$("#mint").onclick = async () => {
  const err = $("#mcp-error");
  err.hidden = true;
  try {
    const r = await api("/api/auth/mcp-token", { method: "POST" });
    $("#mcp-token").hidden = false; $("#mcp-token").textContent = r.token; fillMcp(r.token);
  } catch (e) { err.hidden = false; err.textContent = "Couldn't create a token: " + e.message; }
};

// ------------------------------------------------------------------ cart panel
async function refreshCart() {
  try {
    const [cart, g] = await Promise.all([api("/api/cart"), api("/api/groups/mine").catch(() => ({ group: null }))]);
    state.group = g.group; renderCart(cart);
  } catch {}
}
function groupBox(cart) {
  const g = state.group;
  if (g) {
    const friends = g.friends.length ? `Added so far by ${g.friends.map(esc).join(", ")}.` : "No friends have added anything yet.";
    return `<div class="group-box"><div class="eyebrow" style="margin-bottom:6px">Group order · open</div>
      <div class="small muted" style="margin-bottom:8px">Friends add dishes from this link (no account needed). Your diet and allergies apply to everything.</div>
      <div class="row" style="gap:6px"><input id="group-link" readonly value="${esc(location.origin + "/g/" + g.code)}"><button class="btn btn-ghost btn-sm" id="group-copy">Copy</button></div>
      <div class="small muted" style="margin-top:8px">${friends}</div>
      <button class="link-btn small" id="group-stop" style="margin-top:6px">Stop the group order</button></div>`;
  }
  return cart && cart.items.length ? `<button class="btn btn-ghost btn-sm" id="group-start" style="margin-top:12px">👥 Start a group order</button>` : "";
}
function wireGroupBox() {
  const start = $("#group-start"), copy = $("#group-copy"), stop = $("#group-stop");
  if (start) start.onclick = async () => {
    start.disabled = true;
    try { await api("/api/groups", { method: "POST", body: {} }); await refreshCart(); }
    catch (e) { start.disabled = false; alert(e.message); }
  };
  if (copy) copy.onclick = async () => {
    const i = $("#group-link"); i.select();
    try { await navigator.clipboard.writeText(i.value); copy.textContent = "Copied"; } catch { document.execCommand("copy"); }
  };
  if (stop) stop.onclick = async () => {
    stop.disabled = true;
    try { await api("/api/groups/mine/close", { method: "POST" }); refreshCart(); }
    catch (e) { stop.disabled = false; alert(e.message); }
  };
}
// While a group order is open, friends change the cart from elsewhere: keep the panel fresh.
setInterval(() => { if (state.group && state.token && !$("#chat").hidden && !document.hidden) refreshCart(); }, 5000);
let qtyQueue = Promise.resolve();
function renderCart(cart) {
  state.cart = cart;
  const el = $("#cart");
  const by = Object.fromEntries(((state.group && state.group.items) || []).map((i) => [i.dish_id, i.added_by]));
  if (!cart || !cart.items.length) {
    el.innerHTML = '<p class="muted small" style="margin:0">Empty. Ask Genie for something tasty.</p>' + groupBox(cart);
    wireGroupBox(); return;
  }
  const multi = (cart.restaurants || []).length > 1;
  const head = multi
    ? `<div class="cart-rest">${cart.restaurants.length} restaurants</div><div class="muted small">One checkout · ${cart.restaurants.length} separate deliveries</div>`
    : `<div class="cart-rest">${esc(cart.restaurant_name)}</div><div class="muted small">ETA ${cart.eta_minutes} min</div>`;
  const restHead = (i, k) => multi && (k === 0 || cart.items[k - 1].restaurant_id !== i.restaurant_id)
    ? `<div class="cart-subhead">${esc(i.restaurant_name)} <span class="muted">· ETA ${(cart.restaurants.find((r) => r.id === i.restaurant_id) || {}).eta_minutes} min</span></div>` : "";
  const items = multi ? [...cart.items].sort((a, b) => cart.restaurants.findIndex((r) => r.id === a.restaurant_id) - cart.restaurants.findIndex((r) => r.id === b.restaurant_id)) : cart.items;
  cart = { ...cart, items };
  el.innerHTML = head +
    cart.items.map((i, k) => restHead(i, k) + `<div class="cart-line"><div><span class="tag ${i.veg_type}">${i.veg_type}</span>${esc(i.name)}
      <div class="muted small">₹${i.unit_price} · spice ${i.spice_level}/5${state.group && by[i.dish_id] ? ` · ${esc(by[i.dish_id].join(", "))}` : ""}</div></div>
      <div class="qty"><button data-d="${i.dish_id}" data-delta="-1">−</button>${i.quantity}
      <button data-d="${i.dish_id}" data-delta="1">+</button></div></div>`).join("") +
    `<div class="totals"><span>Total</span><span>₹${cart.total}</span></div>` +
    cart.warnings.filter((w) => !w.startsWith("Dishes from")).map((w) => `<div class="warn">⚠ ${esc(w)}</div>`).join("") +
    `<button class="btn btn-primary review-btn" id="review-order">Review &amp; order</button>` +
    `<div class="small muted" style="margin-top:6px">Checks budget, allergies and deliveries, then shows a preview. Nothing is placed until you say yes.</div>` + groupBox(cart);
  wireGroupBox();
  // The API takes an absolute quantity, so clicks run one at a time, each from the quantity the last one left.
  $$(".qty button", el).forEach((b) => b.onclick = () => {
    qtyQueue = qtyQueue.then(async () => {
      const line = state.cart.items.find((i) => i.dish_id === b.dataset.d);
      if (!line) return;
      try { const r = await api(`/api/cart/items/${b.dataset.d}`, { method: "PATCH", body: { quantity: line.quantity + Number(b.dataset.delta) } }); renderCart(r.cart); }
      catch (e) { alert(e.message); }
    });
  });
  const rv = $("#review-order");
  if (rv) rv.onclick = reviewCart;
}
// Cart-side checkout: Genie reviews the cart and previews it; if Genie is unavailable, preview directly.
const REVIEW_MSG = "Review my cart and show me the order preview";  // answered in code (fast path), instantly
async function reviewCart() {
  if (state.busy) return;
  show("chat");
  const ok = await send(REVIEW_MSG);
  const last = [...$$("#messages .msg.bot")].pop();
  if (!ok && !(last && $(".preview-card", last))) {
    const bot = addMsg("bot", md("Genie couldn't answer just now, so here's the preview straight from your cart. The same checks apply: nothing is placed until you confirm."));
    const box = document.createElement("div"); box.className = "dish-options"; bot.appendChild(box);
    await directPreview(box);
  }
}

// ------------------------------------------------------------------ tracking (SSE)
function track(orderId) {
  if (state.tracking) state.tracking.close();
  $("#tracking-card").hidden = false;
  const es = new EventSource(`/api/orders/${orderId}/events?token=${encodeURIComponent(state.token)}`);
  state.tracking = es;
  let last = null;
  es.addEventListener("status", (ev) => {
    const o = JSON.parse(ev.data);
    renderTracking(o);
    if (last && last !== o.status) systemNote(`📦 Order ${o.order_id} is now <b>${o.status.replaceAll("_", " ").toLowerCase()}</b>.`);
    last = o.status;
    if (["DELIVERED", "CANCELLED"].includes(o.status)) es.close();
  });
  es.onerror = () => { es.close(); setTimeout(() => { if (state.tracking === es && state.token) track(orderId); }, 4000); };
}
// Cancel-before time in the user's clock (the server also sends an IST sentence for Genie)
function clock(iso) {
  const d = new Date(iso), withSec = state.cancelShort;
  return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit", ...(withSec ? { second: "2-digit" } : {}) }).toLowerCase();
}
function cancelLine(o) {
  if (!o.cancel_before) return o.cancellation_policy ? `<div class="muted small" style="margin-top:8px">${esc(o.cancellation_policy)}</div>` : "";
  return `<div class="cancel-by small" data-until="${esc(o.cancel_before)}" style="margin-top:10px">↩ Cancel before <b>${clock(o.cancel_before)}</b> · <span class="left"></span></div>`;
}
function tickCancel() {
  const el = $("#tracking .cancel-by"); if (!el) return;
  const left = Math.round((new Date(el.dataset.until) - Date.now()) / 1000);
  if (left <= 0) {
    el.innerHTML = "Cancellation window closed: the restaurant has handed it to the rider.";
    const b = $("#cancel-live"); if (b) b.remove();
    return;
  }
  $(".left", el).textContent = left >= 120 ? `${Math.ceil(left / 60)} min left` : `${left} s left`;
}
setInterval(tickCancel, 1000);
function renderTracking(o) {
  const idx = STEPS.indexOf(o.status);
  if (o.cancel_before) state.cancelShort = (new Date(o.cancel_before) - new Date(o.placed_at)) < 600000;
  $("#tracking").innerHTML = `<div class="cart-rest">${esc(o.restaurant_name)}</div><div class="mono small">${esc(o.order_id)} · ₹${o.total}</div>
    <div class="muted small">ETA ${o.eta_minutes} min · to ${esc(o.deliver_to)}</div>` +
    (o.status === "CANCELLED" ? '<p><span class="status CANCELLED">CANCELLED</span></p>' :
    `<ul class="steps">${STEPS.map((s, i) => `<li class="${i < idx ? "done" : i === idx ? "now" : ""}">${s.replaceAll("_", " ").toLowerCase()}</li>`).join("")}</ul>`) +
    cancelLine(o) +
    (o.can_cancel ? `<button class="btn btn-ghost btn-sm" id="cancel-live" style="margin-top:8px">Cancel order</button>` : "");
  const c = $("#cancel-live");
  if (c) c.onclick = () => send(`cancel my order ${o.order_id}`);
  tickCancel();
}

// ------------------------------------------------------------------ orders page
async function loadOrders() {
  let r;
  try { r = await api("/api/orders"); }
  catch (e) { $("#orders-list").innerHTML = `<p class="error">Couldn't load your orders: ${esc(e.message)}</p>`; return; }
  $("#orders-list").innerHTML = r.orders.length ? r.orders.map((o) => `<div class="order-row"><span class="status ${o.status}">${o.status.replaceAll("_", " ")}</span>
    <b>${esc(o.restaurant_name)}</b> · ₹${o.total} <span class="mono muted">${esc(o.order_id)}</span>
    <div class="muted small">${o.items.map((i) => `${i.quantity} × ${esc(i.name)}`).join(", ")} · ${new Date(o.placed_at).toLocaleString()}</div></div>`).join("")
    : '<p class="muted">No orders yet.</p>';
}

// ------------------------------------------------------------------ chat
// Rolling suggestions: built on the server from the catalogue (open, safe for this user, real prices), no LLM.
const FALLBACK_SUGS = [{ emoji: "🍛", tag: "Dinner", text: "suggest dinner" }, { emoji: "⚡", tag: "Quick bites", text: "what arrives in 30 minutes?" },
  { emoji: "💸", tag: "Pocket-friendly", text: "best dishes under ₹200" }, { emoji: "👥", tag: "With friends", text: "start a group order" }];
const roll = { list: [], at: 0, timer: null, paused: false, tryAt: 0 };
async function loadSuggestions(preloaded) {
  if (preloaded) roll.list = preloaded;
  else { try { roll.list = (await api("/api/suggestions")).suggestions; } catch { roll.list = []; } }
  if (!roll.list.length) roll.list = FALLBACK_SUGS;
  // chips show 0..3; the "Try" line and the ghost prompt start further along, so all three differ
  roll.at = 0; roll.tryAt = 5; renderSuggestions(true); rotateTry();
  if (!state.next && !$$("#messages .msg").length) setNext(roll.list[4 % roll.list.length].text);
}
function chipHTML(x) { return `<button class="chip" title="${esc(x.tag)}"><span class="chip-e">${x.emoji}</span>${esc(x.text)}</button>`; }
function renderSuggestions(first) {
  const box = $("#suggestions"), L = roll.list.length ? roll.list : FALLBACK_SUGS, n = Math.min(4, L.length);
  const show = Array.from({ length: n }, (_, k) => L[(roll.at + k) % L.length]);
  const paint = () => {
    box.innerHTML = show.map(chipHTML).join("");
    $$(".chip", box).forEach((b, k) => b.onclick = () => send(show[k].text));
    box.classList.remove("fade");
  };
  if (first) paint(); else { box.classList.add("fade"); setTimeout(paint, 260); }
}
function startRolling() {
  clearInterval(roll.timer);
  roll.timer = setInterval(() => {
    if (roll.paused || state.busy || document.hidden || roll.list.length <= 4) return;
    roll.at = (roll.at + 4) % roll.list.length; renderSuggestions(false);
  }, 7000);
}
$("#suggestions").onmouseenter = () => (roll.paused = true);
$("#suggestions").onmouseleave = () => (roll.paused = false);
function rotateTry() {
  const el = $("#try-ex"); if (!el || !roll.list.length) return;
  const x = roll.list[roll.tryAt++ % roll.list.length];
  el.classList.add("fade");
  setTimeout(() => { el.textContent = `"${x.text}"`; el.onclick = () => send(x.text); el.classList.remove("fade"); }, 220);
}
setInterval(() => { if (!document.hidden && !$("#try-ex").closest("[hidden]")) rotateTry(); }, 4200);
function greet() {
  const h = new Date().getHours(), name = ((state.profile && state.profile.name) || "").split(" ")[0];
  const part = h < 5 ? "Up late" : h < 12 ? "Good morning" : h < 17 ? "Good afternoon" : "Good evening";
  $("#hello-title").textContent = `${part}${name ? ", " + name : ""}. What are you craving?`;
}

// Next-prompt suggestion (like Claude Code): shown in the empty input, Tab sends it, → puts it in the box to edit.
// Picked by simple rules from what just happened: no LLM call, no tokens. It never suggests a confirmation,
// so Tab can't place an order.
function setNext(text) {
  state.next = text || null;
  const i = $("#chat-input");
  i.dataset.ph = state.next || "Ask Genie… e.g. a vegetarian dinner without dairy under 350";
  if (!$("#mic").classList.contains("rec")) i.placeholder = i.dataset.ph;
  i.classList.toggle("ghost", !!state.next);
  $("#tab-hint").hidden = !state.next || !!i.value;
}
function nextAfterTurn(t) {
  if (t.error || t.awaitingYes) return null;
  if (t.ordered) return "track my order";
  if (t.options.length) { const o = t.options[0]; return `add ${o.name} from ${o.restaurant_name}`; }
  if (t.tools.includes("add_to_cart") && state.cart && state.cart.items.length) return "review my cart and place the order";
  if (t.tools.includes("cancel_order")) return roll.list.length ? roll.list[roll.at % roll.list.length].text : null;
  if (t.asked) return null;   // Genie asked a question: the answer is the user's
  return roll.list.length ? roll.list[(roll.at + 1) % roll.list.length].text : null;
}
$("#chat-input").addEventListener("keydown", (e) => {
  const i = e.target;
  if (i.value || !state.next) return;
  if (e.key === "Tab" && !e.shiftKey) { e.preventDefault(); const t = state.next; setNext(null); send(t); }
  else if (e.key === "ArrowRight") { e.preventDefault(); i.value = state.next; setNext(null); }
});
$("#chat-input").addEventListener("input", (e) => { $("#tab-hint").hidden = !state.next || !!e.target.value; });
$("#tab-hint").onclick = () => { if (state.next) { const t = state.next; setNext(null); send(t); } };

function addMsg(role, html) {
  const m = document.createElement("div");
  m.className = `msg ${role}`;
  m.innerHTML = `${role === "bot" ? '<div class="eyebrow">Genie</div><div class="trace"></div>' : ""}<div class="bubble">${html}</div>`;
  $("#messages").appendChild(m);
  scroll();
  return m;
}
function systemNote(html) { const m = addMsg("note", html); return m; }
const scroll = () => { const el = $("#messages"); el.scrollTop = el.scrollHeight; };

function toolLabel(name, args) {
  const a = args || {};
  const bits = Object.entries(a).filter(([, v]) => v !== false && v !== null && v !== "").map(([k, v]) => `${k}=${typeof v === "string" ? v : JSON.stringify(v)}`);
  return `${name}(${bits.join(", ").slice(0, 90)})`;
}

async function send(text) {
  if (state.busy || !text.trim()) return false;
  if ("speechSynthesis" in window) speechSynthesis.cancel();
  state.busy = true; $("#send").disabled = true;
  setNext(null); $("#hello-title") && $(".hello").classList.add("compact");
  addMsg("user", esc(text));
  const bot = addMsg("bot", '<span class="typing"></span>');
  const bubble = $(".bubble", bot), trace = $(".trace", bot);
  let full = "", errorText = "";
  const calls = {}, seen = new Map(), toolNames = [];
  let ordered = false;
  // give up if the server sends nothing for 60 s, so Send never stays disabled behind a hung connection
  const ctl = state.ctl = new AbortController();
  let idle; const arm = () => { clearTimeout(idle); idle = setTimeout(() => ctl.abort(), 60000); };
  try {
    arm();
    const res = await fetch("/api/chat", { method: "POST", headers: { "content-type": "application/json", authorization: `Bearer ${state.token}` },
      body: JSON.stringify({ message: text, conversation_id: state.conv }), signal: ctl.signal });
    if (!res.ok) throw new Error(errMsg(await res.json().catch(() => ({})), res.statusText));
    const reader = res.body.getReader(); const dec = new TextDecoder(); let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      arm();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf("\n\n")) >= 0) {
        const raw = buf.slice(0, i); buf = buf.slice(i + 2);
        const ev = Object.fromEntries(raw.split("\n").map((l) => [l.slice(0, l.indexOf(":")), l.slice(l.indexOf(":") + 1).trim()]));
        if (!ev.data) continue;
        const d = JSON.parse(ev.data);
        if (d.type === "retract") { full = ""; bubble.innerHTML = '<span class="typing"></span>'; }
        else if (d.type === "text") { full += d.delta; bubble.innerHTML = md(full) + '<span class="typing"></span>'; }
        else if (d.type === "tool_call") {
          const det = document.createElement("details");
          det.className = "tool pending";
          det.innerHTML = `<summary><span class="badge">…</span><code>${esc(toolLabel(d.name, d.args))}</code></summary><pre></pre>`;
          trace.appendChild(det); calls[d.id] = det; toolNames.push(d.name);
        } else if (d.type === "tool_result") {
          const det = calls[d.id];
          if (det) {
            det.className = `tool ${d.ok ? "ok" : "err"}`;
            $(".badge", det).textContent = d.ok ? "ok" : (d.blocked_by === "genie_policy" ? "blocked by policy" : "refused");
            $("pre", det).textContent = d.ok ? JSON.stringify(d.result, null, 2) : d.error;
          }
          if (d.ok && (d.name === "search_dishes" || d.name === "get_menu"))
            (d.result.dishes || []).filter((x) => x.safe_for_you).forEach((x) => seen.set(x.id, x));
        } else if (d.type === "cart") renderCart(d.cart);
        else if (d.type === "preview") showPreview(bot, d.preview);
        else if (d.type === "order") { ordered = true; track(d.order.order_id); loadOrdersQuiet(); }
        else if (d.type === "policy") {
          const det = document.createElement("details");
          det.className = "tool pending policy";
          det.innerHTML = `<summary><span class="badge">policy</span><code>ambiguous request (${esc(d.reason)}): asking one question, tools off</code></summary>`;
          trace.appendChild(det);
        }
        else if (d.type === "error") { errorText = d.message; }
        else if (d.type === "done") {
          refreshCart();
          $("#turn-stats").textContent = `${d.tool_calls} tool ${d.tool_calls === 1 ? "call" : "calls"} · ${(d.latency_ms / 1000).toFixed(1)}s · ${d.prompt_tokens + d.completion_tokens} tokens · $${d.cost_usd.toFixed(4)}`;
        }
        scroll();
      }
    }
  } catch (e) {
    errorText = ctl.signal.aborted ? "Genie stopped answering. Please try again." : e instanceof TypeError ? "Can't reach the server. Check your connection and try again." : e.message;
  } finally { clearTimeout(idle); if (state.ctl === ctl) state.ctl = null; }
  if (!state.token) { state.busy = false; $("#send").disabled = false; return false; }   // logged out mid-reply
  bubble.innerHTML = md(full) || (errorText ? "" : "(no reply)");
  const opts = full ? pickOptions(full, seen) : [];
  if (opts.length && !$(".preview-card", bot)) showDishOptions(bot, opts);
  if (errorText) {
    const n = systemNote(esc(errorText));
    n.classList.add("error-msg");
    if (!full) bot.remove();
  }
  if (state.speak && full) speakText(full);
  state.busy = false; $("#send").disabled = false; $("#chat-input").focus();
  const pv = $(".preview-card .actions", bot);
  setNext(nextAfterTurn({ error: !!errorText, awaitingYes: !!pv, ordered, options: opts, tools: toolNames,
                          asked: !toolNames.length && /\?\s*$/.test(full.trim()) }));
  return !errorText;
}
const loadOrdersQuiet = () => loadOrders().catch(() => {});

function previewHTML(p, extraNote) {
  const rs = p.cart.restaurants || [], multi = rs.length > 1;
  const lines = multi
    ? rs.map((r) => `<div class="pv-rest">${esc(r.name)} <span class="muted">· ETA ${r.eta_minutes} min</span></div>` +
        p.cart.items.filter((i) => i.restaurant_id === r.id).map((i) => `<div class="line"><span>${i.quantity} × ${esc(i.name)}</span><span>₹${i.line_total}</span></div>`).join("")).join("")
    : p.cart.items.map((i) => `<div class="line"><span>${i.quantity} × ${esc(i.name)}</span><span>₹${i.line_total}</span></div>`).join("");
  return `<div class="eyebrow">Order preview · ${multi ? `${rs.length} restaurants, ${rs.length} separate orders` : esc(p.cart.restaurant_name)}</div>` + lines +
    `<div class="total"><span>Total</span><span>₹${p.cart.total}</span></div>` +
    `<div class="meta">${multi ? "Each arrives separately; last one in ~" : "ETA "}${p.cart.eta_minutes} min · deliver to ${esc(p.deliver_to)}</div>` +
    (p.requires_extra_confirmation ? `<div class="warn">${esc(p.extra_confirmation_reasons.join("; "))}: ${extraNote}</div>` : "") +
    (p.cart.warnings || []).filter((w) => !/above ₹|budget/i.test(w)).map((w) => `<div class="warn">⚠ ${esc(w)}</div>`).join("") +
    (p.cancellation_policy ? `<div class="meta">↩ ${esc(p.cancellation_policy)}</div>` : "") +
    `<div class="actions"><button class="btn btn-primary btn-sm yes">Yes, place it</button><button class="btn btn-ghost btn-sm no">No</button></div>` +
    `<div class="small pv-status"></div>`;
}
// Preview created by Genie: the buttons answer Genie in the chat (its code-level gate checks the yes).
function showPreview(bot, p) {
  const c = document.createElement("div");
  c.className = "preview-card";
  c.innerHTML = previewHTML(p, "Genie will ask you twice.");
  bot.appendChild(c);
  $(".yes", c).onclick = () => send("yes");
  $(".no", c).onclick = () => send("no, don't place it");
}

// ------------------------------------------------------------------ pick a dish without typing
// Cards come from the real search results of this turn (never from the model's text), limited to the dishes
// the reply actually mentions, so every button points at a real, safe dish id.
function pickOptions(text, seen) {
  const t = text.toLowerCase(), strip = (n) => n.toLowerCase().replace(/\s*\([^)]*\)\s*$/, "");
  const count = (hay, needle) => hay.split(needle).length - 1;
  const exact = [], partial = new Map();
  for (const d of seen.values()) {
    const name = d.name.toLowerCase(), base = strip(d.name);
    const priceHit = text.includes(`₹${d.price}`) || new RegExp(`\\b${d.price}\\b`).test(text);
    const score = (priceHit ? 2 : 0) + (t.includes(d.restaurant_name.toLowerCase()) ? 1 : 0);
    // "Veg Manchurian" also occurs inside "Veg Manchurian (Regular)": count only its stand-alone mentions
    const longer = [...seen.values()].map((o) => o.name.toLowerCase()).filter((n) => n !== name && n.includes(name));
    const own = count(t, name) - [...new Set(longer)].reduce((s, n) => s + count(t, n), 0);
    if (own > 0) exact.push({ d, score, base });
    else if (t.includes(base) && priceHit) {           // "Veg Hakka Noodles" in text, "(Large)" in data
      const key = base + "|" + d.restaurant_id, cur = partial.get(key);
      if (!cur || score > cur.score) partial.set(key, { d, score, base });
    }
  }
  const covered = new Set(exact.map((x) => x.base + "|" + x.d.restaurant_id));
  const all = exact.concat([...partial.entries()].filter(([k]) => !covered.has(k)).map(([, v]) => v));
  return all.sort((a, b) => b.score - a.score).slice(0, 6)
    .sort((a, b) => t.indexOf(a.base) - t.indexOf(b.base)).map((x) => x.d);
}
function showDishOptions(bot, dishes) {
  const box = document.createElement("div");
  box.className = "dish-options";
  box.innerHTML = `<div class="eyebrow">Tap to choose</div>` + dishes.map((d, k) => `<div class="dish-opt" data-k="${k}">
      <div><span class="tag ${d.veg_type}">${d.veg_type}</span><b>${esc(d.name)}</b>
        <div class="muted small">${esc(d.restaurant_name)} · ₹${d.price} · spice ${d.spice_level}/5 · ETA ${d.eta_minutes} min</div></div>
      <div class="opt-actions"><button class="btn btn-ghost btn-sm add">Add to cart</button>
        <button class="btn btn-primary btn-sm order">Order now</button></div></div>`).join("") +
    `<div class="small muted opt-status"></div>`;
  bot.appendChild(box);
  $$(".dish-opt", box).forEach((row) => {
    const d = dishes[Number(row.dataset.k)];
    $(".add", row).onclick = (e) => addDish(d, e.currentTarget, box, false);
    $(".order", row).onclick = (e) => addDish(d, e.currentTarget, box, true);
  });
  scroll();
}
async function addDish(d, btn, box, thenPreview) {
  const status = $(".opt-status", box);
  btn.disabled = true;
  try {
    const r = await api("/api/cart/items", { method: "POST", body: { dish_id: d.id, quantity: 1 } });
    renderCart(r.cart); refreshCart();
    btn.textContent = thenPreview ? "Order now" : "Added ✓";
    status.textContent = `${d.name} is in your cart (₹${r.cart.total} total).`;
    if (thenPreview) await directPreview(box);
  } catch (e) {
    status.textContent = e.message;
  } finally { btn.disabled = false; }
}
// Preview created by a tap: shown as the same card; placing still needs a click on Yes
// (and a second, explicit click above the high-value limit or the budget). The server checks the confirmation id.
async function directPreview(box) {
  $$(".preview-card.direct", box).forEach((c) => c.remove());
  const c = document.createElement("div");
  c.className = "preview-card direct";
  box.appendChild(c);
  let p;
  try { p = await api("/api/orders/preview", { method: "POST" }); }
  catch (e) { c.innerHTML = `<div class="warn">${esc(e.message)}</div>`; return; }
  c.innerHTML = previewHTML(p, "you'll be asked to confirm twice.");
  const yes = $(".yes", c), no = $(".no", c), st = $(".pv-status", c);
  let acked = false;
  yes.onclick = async () => {
    if (p.requires_extra_confirmation && !acked) {
      acked = true; yes.textContent = `Yes, I confirm ₹${p.cart.total}`;
      st.textContent = `This order is above ₹${state.profile.high_value_threshold} or your budget. Please confirm once more.`; return;
    }
    yes.disabled = no.disabled = true;
    try {
      const o = await api("/api/orders", { method: "POST", body: { confirmation_id: p.confirmation_id, acknowledge_high_value: acked } });
      $(".actions", c).remove();
      const ids = [o.order_id, ...(o.other_orders || [])];
      st.innerHTML = ids.length > 1
        ? `✅ ${ids.length} orders placed: ${ids.map((x) => `<span class="mono">${esc(x)}</span>`).join(", ")}. Tracking ${esc(o.order_id)} in the cart panel; all are on the Orders page.`
        : `✅ Order <span class="mono">${esc(o.order_id)}</span> placed · ETA ${o.eta_minutes} min. Live tracking is in the cart panel.`;
      if (o.cancel_before) state.cancelShort = (new Date(o.cancel_before) - new Date(o.placed_at)) < 600000;
      if (o.cancel_before) st.innerHTML += `<br><span class="small">↩ Cancel before <b>${clock(o.cancel_before)}</b>${ids.length > 1 ? " (each order separately, from the Orders page or tracking card)" : ""}.</span>`;
      track(o.order_id); loadOrdersQuiet(); refreshCart();
    } catch (e) {
      yes.disabled = no.disabled = false;
      if (["CART_CHANGED", "CONFIRMATION_EXPIRED", "CONFIRMATION_USED"].includes(e.code)) {
        st.textContent = "The cart changed or the preview expired. Showing a fresh preview…";
        setTimeout(() => directPreview(box), 900);
      } else st.textContent = e.message;
    }
  };
  no.onclick = () => { $(".actions", c).remove(); st.textContent = "Not placed. Your cart is kept; change it in the cart panel or keep chatting."; };
  scroll();
}

$("#chat-form").onsubmit = (e) => { e.preventDefault(); const i = $("#chat-input"); const t = i.value; i.value = ""; send(t); };
$("#new-chat").onclick = async () => {
  await api("/api/chat/reset", { method: "POST", body: { conversation_id: state.conv } }).catch(() => {});
  state.conv = "c" + Date.now();
  $$("#messages .msg:not(.intro)").forEach((m) => m.remove());
  $(".hello").classList.remove("compact"); loadSuggestions();
};

// ------------------------------------------------------------------ voice (bonus): speech in + out
// Speech in: record in the page (MediaRecorder) and transcribe on the server (Groq Whisper), so the mic works in
// every browser, including Brave and Firefox, which have no working Web Speech recognition.
const voice = { rec: null, stream: null, chunks: [], timer: null, ctx: null };
function micState(s) {
  const b = $("#mic"), i = $("#chat-input");
  b.classList.toggle("rec", s === "rec"); b.classList.toggle("on", s === "busy");
  b.setAttribute("aria-pressed", s === "rec" ? "true" : "false");
  i.placeholder = s === "rec" ? "Listening… tap the mic again when you're done" : s === "busy" ? "Transcribing…" : i.dataset.ph;
}
function stopRecording() {
  clearInterval(voice.timer); voice.timer = null;
  if (voice.rec && voice.rec.state === "recording") voice.rec.stop();
}
$("#mic").onclick = async () => {
  if (voice.rec && voice.rec.state === "recording") return stopRecording();
  if (state.busy) return;
  if (!navigator.mediaDevices || !window.MediaRecorder) {
    systemNote("Voice input isn't supported in this browser. Please type your order.").classList.add("error-msg"); return;
  }
  try { voice.stream = await navigator.mediaDevices.getUserMedia({ audio: true }); }
  catch (e) {
    systemNote(e.name === "NotAllowedError"
      ? "Microphone access is blocked. Allow it from the icon in the address bar (site settings), then tap the mic again."
      : `Couldn't open the microphone (${esc(e.message || e.name)}).`).classList.add("error-msg");
    return;
  }
  const type = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg"].find((m) => MediaRecorder.isTypeSupported(m)) || "";
  voice.chunks = [];
  voice.rec = new MediaRecorder(voice.stream, type ? { mimeType: type } : {});
  voice.rec.ondataavailable = (e) => e.data.size && voice.chunks.push(e.data);
  voice.rec.onstop = transcribe;
  voice.rec.start();
  if ("speechSynthesis" in window) speechSynthesis.cancel();
  micState("rec");
  // stop by itself after ~1.5 s of silence once you've spoken, or after 20 s
  const started = Date.now();
  let quietSince = Date.now();
  voice.spoke = false;
  try {
    voice.ctx = new (window.AudioContext || window.webkitAudioContext)();
    await voice.ctx.resume().catch(() => {});
    // If the browser keeps the audio graph paused we can't measure levels: don't discard speech, just use the
    // 20 s limit and the second tap.
    if (voice.ctx.state !== "running") voice.spoke = true;
    const an = voice.ctx.createAnalyser(); an.fftSize = 1024;
    voice.ctx.createMediaStreamSource(voice.stream).connect(an);
    const buf = new Float32Array(an.fftSize);
    voice.timer = setInterval(() => {
      an.getFloatTimeDomainData(buf);
      const rms = Math.sqrt(buf.reduce((s, x) => s + x * x, 0) / buf.length);
      if (rms > 0.02) { voice.spoke = true; quietSince = Date.now(); }
      if ((voice.spoke && Date.now() - quietSince > 1500) || Date.now() - started > 20000) stopRecording();
    }, 100);
  } catch { voice.spoke = true; voice.timer = setInterval(() => { if (Date.now() - started > 20000) stopRecording(); }, 500); }
};
async function transcribe() {
  voice.stream && voice.stream.getTracks().forEach((t) => t.stop());
  voice.ctx && voice.ctx.close().catch(() => {});
  const blob = new Blob(voice.chunks, { type: (voice.rec && voice.rec.mimeType) || "audio/webm" });
  voice.rec = null;
  if (blob.size < 2000) { micState("idle"); return; }   // a tap with no speech
  if (!voice.spoke) { micState("idle"); systemNote("I couldn't hear anything. Check the microphone and try again."); return; }
  micState("busy");
  try {
    const res = await fetch("/api/voice/transcribe", { method: "POST", body: blob,
      headers: { "content-type": blob.type.split(";")[0], authorization: `Bearer ${state.token}` } });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || res.statusText);
    micState("idle");
    const text = (data.text || "").trim();
    if (!text) { systemNote("I didn't catch that. Please try again."); return; }
    send(text);
  } catch (e) { micState("idle"); systemNote(esc(e.message)).classList.add("error-msg"); }
}

// Speech out: the browser's speech synthesis, cleaned up for listening and spoken in short chunks
// (Chrome stops long utterances after ~15 s).
const canSpeak = "speechSynthesis" in window;
function pickVoice() {
  const vs = canSpeak ? speechSynthesis.getVoices() : [];
  return vs.find((v) => v.lang === "en-IN") || vs.find((v) => /^en[-_]GB/.test(v.lang)) || vs.find((v) => /^en/.test(v.lang)) || null;
}
function speakText(text) {
  if (!canSpeak || !text) return;
  const clean = text.split("\n").filter((l) => !/^\s*\|/.test(l)).join("\n")
    .replace(/\p{Extended_Pictographic}/gu, "").replace(/[*_`#>]/g, "")
    .replace(/₹\s?(\d[\d,]*)/g, "$1 rupees").replace(/\s[–—]\s/g, ", ").replace(/ × /g, " ")
    .replace(/\bETA\b/g, "arriving in").replace(/\s+/g, " ").trim().slice(0, 900);
  speechSynthesis.cancel();
  const v = pickVoice();
  for (const part of clean.match(/[^.!?]+[.!?]*/g) || [clean]) {
    const u = new SpeechSynthesisUtterance(part.trim());
    u.lang = v ? v.lang : "en-IN"; if (v) u.voice = v; u.rate = 1.02;
    speechSynthesis.speak(u);
  }
}
function setSpeak(on, announce) {
  state.speak = on && canSpeak;
  localStorage.setItem("twg_speak", state.speak ? "1" : "0");
  const b = $("#speak");
  b.classList.toggle("on", state.speak); b.setAttribute("aria-pressed", state.speak ? "true" : "false");
  b.title = state.speak ? "Reading replies aloud: on (tap to turn off)" : "Read replies aloud: off (tap to turn on)";
  if (!state.speak && canSpeak) speechSynthesis.cancel();
  if (state.speak && announce) speakText("Voice replies on.");
}
if (canSpeak) { speechSynthesis.getVoices(); speechSynthesis.onvoiceschanged = () => speechSynthesis.getVoices(); }
else { $("#speak").disabled = true; $("#speak").title = "This browser can't read text aloud"; }
$("#speak").onclick = () => setSpeak(!state.speak, true);
$("#chat-input").dataset.ph = $("#chat-input").placeholder;
setSpeak(localStorage.getItem("twg_speak") === "1", false);

boot();
