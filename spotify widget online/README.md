# OBS Now Playing

Віджет для OBS: обкладинка (інколи QR на трек у Spotify), назва, виконавець і кільце прогресу.
Два способи роботи:

| | Дані беруться | У OBS |
|---|---|---|
| **A. Cloudflare Worker** (без ПК) | зі Spotify API | посилання `https://…workers.dev/` |
| **B. Локально** (Windows) | із системного медіа-сеансу, будь-який плеєр | `http://localhost:8765/` |

Розмір Browser Source в обох випадках **460×140**, позиція X=0, Y=940 (1080p).
Для 1440p: `?scale=1.3333`, розмір 613×187, позиція X=0, Y=1253.

## A. Cloudflare Worker + Spotify API

Працює без запущених програм на ПК, але лише зі Spotify. Для застосунків Spotify у Development Mode
власник акаунта має мати **Premium**, користувачів — не більше 5 (актуальні умови: developer.spotify.com).

1. Потрібні Node.js і акаунт Cloudflare. У папці проєкту: `npm install`, потім `npx wrangler login`.
2. Створи сховище: `npx wrangler kv namespace create NP_KV` — і встав виданий `id` у `wrangler.toml`.
3. Секрети (у git їх немає):
   ```
   npx wrangler secret put SPOTIFY_CLIENT_SECRET     # з developer.spotify.com/dashboard → Settings
   npx wrangler secret put SETUP_KEY                 # будь-який довгий випадковий рядок
   ```
4. `npx wrangler deploy` — команда виведе адресу `https://obs-now-playing.<піддомен>.workers.dev`.
5. У Spotify dashboard → Settings → Redirect URIs додай `https://obs-now-playing.<піддомен>.workers.dev/callback`
   (має збігатися символ у символ) і збережи.
6. Одноразовий вхід: відкрий `https://…workers.dev/login?key=<SETUP_KEY>` → підтверди доступ у Spotify → «Готово ✅».
7. В OBS: Browser Source з адресою `https://…workers.dev/`.

Перевірка: `https://…workers.dev/now` має показати JSON із поточним треком. Поле `setup: true` — ще не було входу (крок 6);
`error: "spotify 403"` — Spotify не пускає застосунок (перевір Premium власника та обмеження Development Mode).

Через git: запуш проєкт на GitHub, у Cloudflare → Workers & Pages → Create → Import a repository. Секрети задай
у Settings → Variables and Secrets. `SPOTIFY_CLIENT_ID` не секрет, він у `wrangler.toml`.

Налаштування в хмарному режимі — лише параметрами URL (меню трея немає): `?qr=0`, `?panel=0.6`, `?glow=1`.

## B. Локальний запуск (Windows)
```
python -m pip install -r requirements.txt
```
Двічі клікни `server.pyw` або запусти `python server.py` — програма сама сховається в трей (`--console` лишає консоль).
Правий клік на іконці → **Показувати QR**, **Темна підкладка**, **Світіння внизу** (за замовчуванням вимкнені підкладка й світіння).
Вибір запам'ятовується. QR веде на пошук Spotify; для прямого посилання на трек створи `spotify.json` поруч зі скриптом
(`{"client_id": "...", "client_secret": "..."}`, у `.gitignore`).

## Параметри URL
`scale`, `cover` (с), `qr` (с, 0 — вимкнути), `qrsize` (px, 52), `qrzoom` (1 — без збільшення; 3 — збільшувати,
тоді джерело 460×300), `panel` (0 — завжди вимкнена, >0 — завжди ввімкнена), `shade`, `glow`, `color=dominant`, `bg`, `api`.

## Git
```
git init -b main
git add .
git commit -m "OBS Now Playing"
git remote add origin https://github.com/<user>/obs-now-playing.git
git push -u origin main
```
Не публікуй `spotify.json`, `.dev.vars` і секрети — вони в `.gitignore`.
