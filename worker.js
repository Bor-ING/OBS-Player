/**
 * OBS Now Playing — Cloudflare Worker.
 * Бере поточний трек зі Spotify API й віддає його разом із самим віджетом,
 * тому в OBS досить посилання; жоден скрипт на ПК не потрібен.
 *
 *   /            віджет (widget.html)
 *   /now         JSON у тому ж форматі, що й локальний server.py
 *   /cover?u=…   проксі обкладинок Spotify (щоб віджет міг узяти з них колір)
 *   /login       одноразовий вхід у Spotify (потрібен SETUP_KEY; форма або ?key=)
 *   /status      які секрети задані (лише так/ні) і яку адресу додати в Spotify
 *   /callback    сюди повертає Spotify після входу
 *   /panel       панель керування: версія віджета, розташування й усі параметри
 *   /settings    GET — збережені налаштування і список окремих силок; POST — зберегти, DELETE — видалити силку
 *                (для змін потрібен заголовок X-Setup-Key = SETUP_KEY)
 *
 * ?set=ID у /, /now і /settings — окрема силка зі своїм набором налаштувань; без нього діють основні
 */
import widgetHtml from "./widget.html";
import panelHtml from "./panel.html";

const SCOPES = "user-read-currently-playing user-read-playback-state";
const CACHE_MS = 2500;                       // не частіше за раз на 2.5 с питаємо Spotify

let tok = { value: "", exp: 0 };             // access-токен живе в пам'яті ізоляту
// Між запитами ділимо лише готові дані, ніколи не проміси: якщо клієнт від'єднався посеред запиту,
// Cloudflare скасовує його, проміс не завершується, і кожен, хто його чекає, падає з помилкою 1101.
let cache = { at: 0, until: 0, base: null, busy: 0 };   // busy — коли почався запит до Spotify, що ще триває
const cfgCache = new Map();                  // налаштування з панелі, ключ KV → { at, value }, кеш у пам'яті на 10 с

// дозволені ключі налаштувань і їхні типи (усе інше відкидаємо)
const CFG_KEYS = { ver: "n", dark: "n", contrast: "n", flow: "n", flowspeed: "n", pos: "s", scale: "n", cover: "n", qr: "n", _qr: "n", qrsize: "n", qrzoom: "n", color: "s",
                   glow: "n", _glow: "n", shade: "n", panel: "n", _panel: "n", radius: "n", speed: "n" };
function cleanCfg(input) {
  const out = {};
  for (const [k, t] of Object.entries(CFG_KEYS)) {
    const v = input?.[k];
    if (v === undefined || v === null || v === "") continue;
    if (t === "n") { const n = Number(v); if (Number.isFinite(n)) out[k] = n; }
    else out[k] = String(v).slice(0, 20);
  }
  return out;
}
// Основні налаштування лежать у KV "cfg", окремі силки — у "set:ID" (назва в метаданих ключа).
// Кожна силка має свій ключ, тож збереження однієї не може затерти іншу.
const SET_ID = /^[a-z0-9]{1,16}$/;
const setKey = (url) => { const id = url.searchParams.get("set"); return id === null ? "cfg" : SET_ID.test(id) ? "set:" + id : null; };

async function readCfg(env, key) {                                    // null — такої силки немає
  const raw = await env.NP_KV.get(key);
  if (raw === null) return key === "cfg" ? {} : null;
  try { return JSON.parse(raw); } catch { return {}; }
}
function cacheCfg(key, value) {
  if (cfgCache.size > 100) cfgCache.clear();
  cfgCache.set(key, { at: Date.now(), value });
}
// для віджета: невідома або видалена силка показує основні налаштування
async function getCfg(env, key) {
  key ??= "cfg";
  let c = cfgCache.get(key);
  if (!c || Date.now() - c.at >= 10000) {
    let v = null;
    try { v = await readCfg(env, key); } catch { v = c?.value ?? (key === "cfg" ? {} : null); }   // збій KV — лишаємо останнє відоме
    cacheCfg(key, v);
    c = { value: v };
  }
  return c.value ?? getCfg(env, "cfg");
}
async function listSets(env) {
  const { keys } = await env.NP_KV.list({ prefix: "set:" });
  return keys.map((k) => ({ id: k.name.slice(4), name: k.metadata?.name || "" }));
}

const apiBase = (env) => env.SPOTIFY_API || "https://api.spotify.com";
const accBase = (env) => env.SPOTIFY_ACCOUNTS || "https://accounts.spotify.com";

const json = (data, status = 200) =>
  new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store" },
  });
const page = (body, status = 200) =>
  new Response(`<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">` +
    `<body style="font:16px system-ui;max-width:34rem;margin:3rem auto;padding:0 1rem">${body}`,
    { status, headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" } });
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

const basic = (env) => "Basic " + btoa(`${String(env.SPOTIFY_CLIENT_ID).trim()}:${String(env.SPOTIFY_CLIENT_SECRET).trim()}`);   // пробіли з вставки ігноруємо

// ---------- токени ----------
async function accessToken(env) {
  if (tok.value && Date.now() < tok.exp) return tok.value;
  return refreshToken(env);
}

async function refreshToken(env) {
  const refresh = await env.NP_KV.get("refresh");
  if (!refresh) return "";
  const r = await fetch(`${accBase(env)}/api/token`, {
    method: "POST",
    headers: { Authorization: basic(env), "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ grant_type: "refresh_token", refresh_token: refresh }),
    signal: AbortSignal.timeout(5000),
  });
  if (!r.ok) return "";
  const d = await r.json();
  tok = { value: d.access_token, exp: Date.now() + Math.max(30, d.expires_in - 60) * 1000 };
  if (d.refresh_token && d.refresh_token !== refresh) await env.NP_KV.put("refresh", d.refresh_token);
  return tok.value;
}

// ---------- поточний трек ----------
function mapPlayback(d) {
  const it = d.item;
  if (!it) return { active: false };                                  // реклама тощо
  const ep = it.type === "episode";
  const images = (ep ? it.images || it.show?.images : it.album?.images) || [];
  const img = images.find((i) => i.width >= 200 && i.width <= 400) || images[1] || images[0];
  return {
    active: true,
    title: it.name || "",
    artist: ep ? it.show?.name || "" : (it.artists || []).map((a) => a.name).join(", "),
    album: ep ? it.show?.name || "" : it.album?.name || "",
    cover: img ? `/cover?u=${encodeURIComponent(img.url)}` : "",
    link: it.external_urls?.spotify || "",
    duration: (it.duration_ms || 0) / 1000,
    position: (d.progress_ms || 0) / 1000,
    playing: !!d.is_playing,
    at: Date.now(),
  };
}

async function fetchBase(env) {
  const token = await accessToken(env);
  if (!token) return { active: false, setup: true };
  const r = await fetch(`${apiBase(env)}/v1/me/player/currently-playing?additional_types=episode`, {
    headers: { Authorization: `Bearer ${token}` },
    signal: AbortSignal.timeout(5000),
  });
  if (r.status === 204) return { active: false };
  if (r.status === 401) { tok = { value: "", exp: 0 }; return { active: false, error: "spotify 401" }; }
  if (r.status === 429) {
    const wait = Math.min(60, parseInt(r.headers.get("Retry-After")) || 5);
    cache.until = Date.now() + wait * 1000;                           // утримуємо останній відомий стан
    return cache.base || { active: false, error: "spotify 429" };
  }
  if (!r.ok) return { active: false, error: `spotify ${r.status}` };
  return mapPlayback(await r.json());
}

async function nowPlaying(env) {
  const now = Date.now();
  const fresh = cache.base && (now < cache.until || now - cache.at < CACHE_MS);
  const waiting = cache.base && now - cache.busy < 5000;              // хтось уже питає Spotify — віддаємо останнє відоме
  if (!fresh && !waiting) {
    cache.busy = now;
    let base;
    try { base = await fetchBase(env); } catch { base = { active: false, error: "network" }; }
    cache.base = base; cache.at = Date.now(); cache.busy = 0;
  }
  const b = cache.base;
  if (!b.active) return b;
  const { at, ...rest } = b;
  let position = b.position + (b.playing ? (Date.now() - at) / 1000 : 0);   // уточнюємо прогрес на момент відповіді
  if (b.duration > 0) position = Math.min(position, b.duration);
  return { ...rest, position };
}

// ---------- маршрути ----------
export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (request.method === "OPTIONS")
      return new Response(null, { status: 204, headers: { "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, OPTIONS" } });

    switch (url.pathname) {
      case "/":
      case "/widget.html": {
        const body = widgetHtml.replace("<head>", `<head>\n<script>window.NP_API="";window.NP_POLL=3000;</script>`);
        return new Response(body, { headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" } });
      }

      case "/now":
        return json({ ...(await nowPlaying(env)), cfg: await getCfg(env, setKey(url)) });

      case "/panel":
        return new Response(panelHtml, { headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" } });

      case "/settings": {
        const target = setKey(url);
        if (!target) return json({ error: "bad set" }, 400);
        if (request.method === "POST" || request.method === "DELETE") {
          const key = request.headers.get("X-Setup-Key") || "";
          if (!env.SETUP_KEY || key.trim() !== String(env.SETUP_KEY).trim()) return json({ error: "bad key" }, 401);
          if (request.method === "DELETE") {
            if (target === "cfg") return json({ error: "main settings cannot be deleted" }, 400);
            await env.NP_KV.delete(target);
            cacheCfg(target, null);
            return json({ ok: true });
          }
          let body;
          try { body = await request.json(); } catch { return json({ error: "bad json" }, 400); }
          const v = cleanCfg(body);
          const name = String(body?.name ?? "").trim().slice(0, 40);
          await env.NP_KV.put(target, JSON.stringify(v), target === "cfg" ? undefined : { metadata: { name } });
          cacheCfg(target, v);
          return json({ ok: true, cfg: v });
        }
        const saved = await readCfg(env, target);
        if (!saved) return json({ error: "no such set" }, 404);
        return json({ cfg: saved, sets: await listSets(env).catch(() => null), needsKey: true });
      }

      case "/cover": {
        let u;
        try { u = new URL(url.searchParams.get("u") || ""); } catch { return new Response("bad url", { status: 400 }); }
        const ok = /(^|\.)scdn\.co$|(^|\.)spotifycdn\.com$/.test(u.hostname) ||
          (env.COVER_ALLOW_HOST && u.hostname === env.COVER_ALLOW_HOST);      // другий варіант — лише для тестів
        if (!ok || (u.protocol !== "https:" && !env.COVER_ALLOW_HOST)) return new Response("forbidden", { status: 403 });
        const r = await fetch(u.toString(), { cf: { cacheTtl: 86400, cacheEverything: true } });
        return new Response(r.body, {
          status: r.status,
          headers: { "Content-Type": r.headers.get("Content-Type") || "image/jpeg", "Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*" },
        });
      }

      case "/status":                                                  // лише так/ні, жодних значень секретів
        return json({
          setup_key_set: !!env.SETUP_KEY,
          client_id_set: !!env.SPOTIFY_CLIENT_ID,
          client_secret_set: !!env.SPOTIFY_CLIENT_SECRET,
          kv_bound: !!env.NP_KV,
          linked: !!(env.NP_KV && (await env.NP_KV.get("refresh"))),
          redirect_uri_to_add_in_spotify: `${url.origin}/callback`,
        });

      case "/login": {
        if (!env.SETUP_KEY) return page("Не задано секрет <code>SETUP_KEY</code>. Виконай <code>npx wrangler secret put SETUP_KEY</code> і спробуй знову.", 503);
        if (!env.SPOTIFY_CLIENT_ID || !env.SPOTIFY_CLIENT_SECRET)
          return page("<h2>Не вистачає налаштувань</h2><p>Задані не всі змінні Spotify: " +
            `<code>SPOTIFY_CLIENT_ID</code> — ${env.SPOTIFY_CLIENT_ID ? "є" : "<b>немає</b>"}, ` +
            `<code>SPOTIFY_CLIENT_SECRET</code> — ${env.SPOTIFY_CLIENT_SECRET ? "є" : "<b>немає</b>"}.</p>` +
            "<p>Client ID береться з розділу <code>[vars]</code> файла <code>wrangler.toml</code>, після змін виконай <code>wrangler deploy</code>.</p>", 503);
        const form = '<form method="post" action="/login"><p>Введи ключ <code>SETUP_KEY</code>:</p>' +
          '<input name="key" type="password" autofocus style="font:inherit;padding:.4rem"> ' +
          '<button style="font:inherit;padding:.4rem 1rem">Продовжити</button></form>';
        let key = url.searchParams.get("key");
        if (request.method === "POST") key = (await request.formData()).get("key");
        if (key == null) return page(`<h2>Підключення Spotify</h2>${form}`);
        if (String(key).trim() !== String(env.SETUP_KEY).trim())
          return page(`<h2>Ключ не збігається</h2><p>Перевір, що вводиш саме те, що задавав командою <code>wrangler secret put SETUP_KEY</code>.</p>${form}`, 403);
        const state = crypto.randomUUID();
        await env.NP_KV.put(`state:${state}`, "1", { expirationTtl: 600 });
        const p = new URLSearchParams({
          client_id: String(env.SPOTIFY_CLIENT_ID).trim(), response_type: "code", redirect_uri: `${url.origin}/callback`,
          scope: SCOPES, state, show_dialog: "true",
        });
        return Response.redirect(`${accBase(env)}/authorize?${p}`, 302);
      }

      case "/callback": {
        const state = url.searchParams.get("state"), code = url.searchParams.get("code");
        if (url.searchParams.get("error")) return page(`Spotify повернув помилку: ${esc(url.searchParams.get("error"))}.`, 400);
        if (!state || !code || !(await env.NP_KV.get(`state:${state}`)))
          return page("Недійсний або прострочений запит. Почни знову з <code>/login</code>.", 400);
        await env.NP_KV.delete(`state:${state}`);
        const r = await fetch(`${accBase(env)}/api/token`, {
          method: "POST",
          headers: { Authorization: basic(env), "Content-Type": "application/x-www-form-urlencoded" },
          body: new URLSearchParams({ grant_type: "authorization_code", code, redirect_uri: `${url.origin}/callback` }),
        });
        if (!r.ok) return page(`Spotify відповів ${r.status}. Перевір Client ID/Secret і Redirect URI.<pre>${esc(await r.text())}</pre>`, 502);
        const d = await r.json();
        if (!d.refresh_token) return page("Spotify не видав refresh-токен.", 502);
        await env.NP_KV.put("refresh", d.refresh_token);
        tok = { value: d.access_token, exp: Date.now() + Math.max(30, d.expires_in - 60) * 1000 };
        cache = { at: 0, until: 0, base: null, busy: 0 };
        return page(`<h2>Готово ✅</h2><p>Spotify підключено. Додай у OBS Browser Source з адресою <a href="/">${esc(url.origin)}/</a></p>`);
      }

      default:
        return new Response("Not found", { status: 404 });
    }
  },
};
