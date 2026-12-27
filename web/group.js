// Friend page for a shared group-order link: no account, no build step.
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const ALLERGENS = ["dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish"];
const STEPS = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];
const code = decodeURIComponent(location.pathname.split("/").pop());
const mine = JSON.parse(localStorage.getItem("twg_guest") || "{}");
let menu = [], group = null, timer = null;

async function api(path, opts = {}) {
  const res = await fetch(path, { ...opts, headers: { "content-type": "application/json" },
    body: opts.body ? JSON.stringify(opts.body) : undefined });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.message || (typeof data.detail === "string" ? data.detail : "Something went wrong"));
  return data;
}
function myAllergens() { return $$("#g-allergens input:checked").map((i) => i.value); }
function save() { localStorage.setItem("twg_guest", JSON.stringify({ name: $("#g-name").value, allergens: myAllergens() })); }
function flash(msg, bad) {
  const e = $("#g-error"); e.hidden = false; e.textContent = msg; e.style.color = bad ? "" : "var(--ok)";
  clearTimeout(flash.t); flash.t = setTimeout(() => (e.hidden = true), 4000);
}

function renderHead() {
  const g = group, r = g.restaurant;
  $("#g-title").textContent = `Add to ${g.host_name}'s order from ${r.name}`;
  $("#g-lede").textContent = `${r.cuisine} · ${r.city} · ★ ${r.rating}. Pick dishes, and ${g.host_name} reviews and places the order.`;
  $("#g-status").textContent = g.status === "ordered" ? "order placed" : g.status;
  const rules = [g.rules.diet !== "nonveg" ? g.rules.diet_label : null, ...g.rules.allergens.map((a) => `no ${a.replace("_", " ")}`)].filter(Boolean);
  $("#g-rules").textContent = rules.length ? `This order follows ${g.host_name}'s rules: ${rules.join(", ")}. Dishes that break them can't be added.` : "";
}
function renderMenu() {
  const mineA = myAllergens(), open = group.status === "open";
  $("#g-menu").innerHTML = menu.map((d) => {
    const own = d.allergens.find((a) => mineA.includes(a));
    const why = !d.allowed ? d.blocked_reason : own ? `contains ${own.replace("_", " ")} (your allergy)` : "";
    return `<div class="cart-line${why ? " blocked" : ""}"><div><span class="tag ${d.veg_type}">${d.veg_type}</span>${esc(d.name)}
      <div class="muted small">₹${d.price} · spice ${d.spice_level}/5${d.allergens.length ? " · " + esc(d.allergens.join(", ")) : ""}</div>
      ${why ? `<div class="small" style="color:var(--bad)">${esc(why)}</div>` : ""}</div>
      ${open && !why ? `<button class="btn btn-ghost btn-sm" data-d="${esc(d.id)}">Add</button>` : ""}</div>`;
  }).join("");
  $$("#g-menu button").forEach((b) => (b.onclick = () => add(b.dataset.d)));
}
function renderCart() {
  const g = group;
  let html = g.items.length ? g.items.map((i) => `<div class="cart-line"><div>${i.quantity} × ${esc(i.name)}
      <div class="muted small">${esc(i.added_by.join(", "))}</div></div><div>₹${i.line_total}</div></div>`).join("") +
      `<div class="totals"><span>Total</span><span>₹${g.total}</span></div>`
    : '<p class="muted small" style="margin:0">Nothing yet. Add the first dish!</p>';
  if (g.order) {
    const idx = STEPS.indexOf(g.order.status);
    html += `<div class="small" style="margin-top:12px"><span class="status ${esc(g.order.status)}">${esc(g.order.status.replaceAll("_", " "))}</span>
      ${esc(g.order.order_id)} · ETA ${g.order.eta_minutes} min</div>` +
      (g.order.status === "CANCELLED" ? "" : `<ul class="steps">${STEPS.map((s, i) => `<li class="${i < idx ? "done" : i === idx ? "now" : ""}">${s.replaceAll("_", " ").toLowerCase()}</li>`).join("")}</ul>`);
  } else if (g.status === "closed") html += '<div class="warn">This group order is closed.</div>';
  else html += `<div class="small muted" style="margin-top:10px">${esc(g.host_name)} will review the cart and place the order.</div>`;
  $("#g-cart").innerHTML = html;
}
async function load(withMenu) {
  try {
    group = await api(`/api/groups/${encodeURIComponent(code)}`);
    if (withMenu) menu = (await api(`/api/groups/${encodeURIComponent(code)}/menu`)).dishes;
    $("#g-body").hidden = false; renderHead(); renderMenu(); renderCart();
    if (group.status === "closed" || (group.order && ["DELIVERED", "CANCELLED"].includes(group.order.status))) clearInterval(timer);
  } catch (e) {
    $("#g-title").textContent = "This link doesn't work"; $("#g-lede").textContent = e.message; clearInterval(timer);
  }
}
async function add(dishId) {
  const name = $("#g-name").value.trim();
  if (!name) { $("#g-name").focus(); flash("Enter your name first, so the host knows who added it.", true); return; }
  save();
  try {
    const r = await api(`/api/groups/${encodeURIComponent(code)}/items`, { method: "POST",
      body: { name, dish_id: dishId, quantity: 1, my_allergens: myAllergens() } });
    group = r.group; renderMenu(); renderCart(); flash(r.message);
  } catch (e) { flash(e.message, true); load(false); }
}

$("#g-allergens").innerHTML = ALLERGENS.map((a) => `<label class="check"><input type="checkbox" value="${a}"
  ${(mine.allergens || []).includes(a) ? "checked" : ""}> ${a.replace("_", " ")}</label>`).join("");
$("#g-name").value = mine.name || "";
$$("#g-allergens input").forEach((i) => (i.onchange = () => { save(); renderMenu(); }));
load(true);
timer = setInterval(() => load(false), 4000);
