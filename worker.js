/**
 * OBS Now Playing — Cloudflare Worker.
 * Бере поточний трек зі Spotify API й віддає його разом із самим віджетом,
 * тому в OBS досить посилання; жоден скрипт на ПК не потрібен.
 *
 *   /            віджет (widget.html)
 *   /now         JSON у тому ж форматі, що й локальний server.py
 *   /cover?u=…   проксі обкладинок Spotify (щоб віджет міг узяти з них колір)
 *   /login?key=  одноразовий вхід у Spotify (потрібен SETUP_KEY)
 *   /callback    сюди повертає Spotify після входу
 */
import widgetHtml from "./widget.html";

const SCOPES = "user-read-currently-playing user-read-playback-state";
const CACHE_MS = 2500;                       // не частіше за раз на 2.5 с питаємо Spotify

let tok = { value: "", exp: 0 };             // access-токен живе в пам'яті ізоляту
let tokInflight = null;
let cache = { at: 0, until: 0, base: null };
let nowInflight = null;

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

const basic = (env) => "Basic " + btoa(`${env.SPOTIFY_CLIENT_ID}:${env.SPOTIFY_CLIENT_SECRET}`);

// ---------- токени ----------
async function accessToken(env) {
  if (tok.value && Date.now() < tok.exp) return tok.value;
  tokInflight ??= refreshToken(env).finally(() => { tokInflight = null; });
  return tokInflight;
}

async function refreshToken(env) {
  const refresh = await env.NP_KV.get("refresh");
  if (!refresh) return "";
  const r = await fetch(`${accBase(env)}/api/token`, {
    method: "POST",
    headers: { Authorization: basic(env), "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ grant_type: "refresh_token", refresh_token: refresh }),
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
  if (!(cache.base && (now < cache.until || now - cache.at < CACHE_MS))) {
    nowInflight ??= fetchBase(env)
      .then((base) => { cache.base = base; cache.at = Date.now(); })
      .catch(() => { cache.base = { active: false, error: "network" }; cache.at = Date.now(); })
      .finally(() => { nowInflight = null; });
    await nowInflight;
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
        return json(await nowPlaying(env));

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

      case "/login": {
        if (!env.SETUP_KEY) return page("Не задано секрет <code>SETUP_KEY</code>.", 503);
        if (url.searchParams.get("key") !== env.SETUP_KEY) return page("Заборонено.", 403);
        const state = crypto.randomUUID();
        await env.NP_KV.put(`state:${state}`, "1", { expirationTtl: 600 });
        const p = new URLSearchParams({
          client_id: env.SPOTIFY_CLIENT_ID, response_type: "code", redirect_uri: `${url.origin}/callback`,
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
        cache = { at: 0, until: 0, base: null };
        return page(`<h2>Готово ✅</h2><p>Spotify підключено. Додай у OBS Browser Source з адресою <a href="/">${esc(url.origin)}/</a></p>`);
      }

      default:
        return new Response("Not found", { status: 404 });
    }
  },
};
