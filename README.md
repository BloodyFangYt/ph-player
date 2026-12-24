# PH Player

Apni machine ke liye chhota local browser + media player: kisi bhi page ka link
paste karo, videos ki grid aayegi, click karo aur kisi bhi quality mein chalao.
Saath mein resumable download manager, favorites/watch-later, filters aur
player extras.

Ye is liye zaroori hai ke is network par site ke domains ke liye TLS SNI reset
hoti hai — browser direct connect nahi kar sakta. Ye server origin IP par
`Host` header ke saath connect karta hai, signed MP4 URLs resolve karta hai,
aur `Range` support ke saath stream proxy karta hai (seeking/quality switch kaam
karta hai).

## Chalana

```bash
cd ~/ph-player
./run.sh              # browser khud khul jayega
# ya
python3 server.py --port 8899 --open
```

Phir browser mein: <http://127.0.0.1:8899/>

App menu mein bhi "PH Player" entry hai.

## Kaise use karein

1. Upar box mein koi bhi site link paste karo — home, search, category, model,
   video page — ya seedha search term likho (e.g. `pakistani`) aur **Go**.
2. Videos ki **grid** aayegi; kisi bhi card par **click** = player mein play.
3. **Filters** (grid ke upar): `HD only`, duration (short/medium/long), sort
   (most viewed, top rated, longest, newest).
4. **Infinite scroll**: neeche scroll karo, agla page khud load hota hai
   (`Load more` button bhi hai).
5. **Quality pills** 240p–1080p; switch karne par wahi timestamp rehta hai.
6. Card ke hover par **⬇** = best quality download; **☆** = favorite.
7. Watched videos par red progress bar aur "WATCHED" indicator aati hai.
8. Player ke buttons: ★ favorite, 🕒 watch later, ⛶ theater mode (T), ⛶ fullscreen (F),
   PiP, speed 0.25×–2×, A–B loop, 🔁 single video loop (R), 📷 screenshot (S),
   🎧 audio-only, 🔗 share link copy, ⬇ download, `next` autoplay toggle.
   Sleep timer se 15/30/45/60 minutes baad ya current video ke end par playback rok sakte ho.
   Mobile par favorite, watch-later aur download actions hamesha visible hain.
9. Video ke neeche uploader channel button, views/rating count, aur clickable
   category & tag chips — kisi par bhi click karo to seedha wo videos aayengi.
10. `?` dabane par poori keyboard shortcuts ki cheat-sheet khul jati hai.

## Features

- Kisi bhi listing/search/category/model page se video grid
- Naya **Categories browser**: cover photos aur video counts ke saath 100+ categories
- Click to play, related videos, official next video recommendation (8s countdown)
- Card par **watched progress bar** (YouTube style)
- Search history dropdown aur **1-click clipboard paste** button
- **Persistent Download Manager**: server restart par bhi downloads yaad rehte hain,
  progress, speed, ETA, pause/resume, individual remove, system folder mein reveal
- Favorites + Watch later: title search filter, sort, aur **JSON Export/Import backup**
- **HTTPS Connection Pooling** + 256KB streaming buffer: fast thumbnail loads aur smooth video
- Zero Python dependencies — sirf standard library

## API (agar script karna ho)

| Endpoint | Kaam |
|---|---|
| `GET /api/browse?url=…&hd=1&o=mv&page=2` | Page se video cards ya categories |
| `GET /api/categories` | Saari categories ki list |
| `GET /api/resolve?url=<vk>` | Title, qualities, uploader, views, tags, categories, next |
| `GET /stream?vk=…&q=1080` | Range streaming (player) |
| `GET /api/dl` | Jobs list |
| `GET /api/dl/add?vk=…&q=best` | Download queue mein daalo |
| `GET /api/dl/pause?id=1` / `resume` / `retry` / `cancel` / `clear` | Job control |
| `GET /api/dl/remove?id=1` | Ek specific job list se hatao |
| `GET /api/dl/open?id=1` | Downloaded file ko system file manager mein kholo |
| `GET /api/dl/open_dir` | Download folder ko kholo |
| `GET /api/settings?dir=/path` | Download folder badlo |
| `GET /img?u=…`, `/preview?u=…`, `/thumb?vk=…` | Thumbnail/preview proxies |

## Options

```bash
python3 server.py --port 8899 --host 127.0.0.1 --open
PH_IP=66.254.114.41 python3 server.py   # agar site ka IP badal jaye
```

## Troubleshooting

- **"resolve failed"**: internet check karo; site ka IP badla ho to
  `PH_IP=<naya-ip>` set karo (`getent ahostsv4 www.pornhub.com`).
- **Video 410/403**: signed URL expire ho gayi — page reload/quality switch,
  server khud refresh kar leta hai.
- **Download folder**: default `~/Videos/PHPlayer`; Downloads section ke 📁 se
  badal sakte ho.
- Port busy: `--port 8900`.
