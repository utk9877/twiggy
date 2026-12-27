// Helpers shared by the app page (app.js) and the friend page (group.js).
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const ALLERGENS = ["dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish"];
const STEPS = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// One readable sentence from an error body. FastAPI 422s carry detail as an array of {loc, msg, input}.
function errMsg(data, fallback) {
  if (data && typeof data.message === "string") return data.message;
  const d = data && data.detail;
  if (typeof d === "string") return d.slice(0, 200);
  if (Array.isArray(d) && d.length) {
    return d.slice(0, 3).map((x) => {
      const field = Array.isArray(x.loc) ? x.loc.filter((p) => p !== "body" && p !== "query").join(" ") : "";
      const msg = String((x && x.msg) || "is invalid").replace(/^Value error, /, "").slice(0, 120);
      return field ? `${field}: ${msg}` : msg;
    }).join("; ");
  }
  return fallback || "Something went wrong";
}

// fetch with a timeout; failures to connect or answer become plain messages (err.network = true).
async function fetchT(url, opts = {}, ms = 20000) {
  const ctl = new AbortController(), t = setTimeout(() => ctl.abort(), ms);
  try { return await fetch(url, { ...opts, signal: ctl.signal }); }
  catch (e) {
    const err = new Error(e.name === "AbortError" ? "The server took too long to answer. Please try again."
      : "Can't reach the server. Check your connection and try again.");
    err.network = true; throw err;
  } finally { clearTimeout(t); }
}
