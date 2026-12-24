#!/usr/bin/env python3
"""PH Player — a small local media player / browser for one site.

Paste any page link (home, search, category, model, video) -> video grid ->
click to play in any quality. Also has a built-in resumable download manager.

Why a local server? This network resets TLS when the browser sends an SNI for
the site's domains, so the browser cannot talk to the site/CDN directly. This
server talks to the origin by IP (Host header, no SNI), resolves signed MP4
URLs, and proxies streams with full Range/seek support.
"""

import argparse
import http.client
import http.server
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from html import unescape

PH_HOST = "www.pornhub.com"
PH_IP = os.environ.get("PH_IP", "66.254.114.41")
PH_FALLBACK_IPS = ["66.254.114.41", "66.254.114.42", "66.254.114.43", "66.254.114.44"]
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
BASE = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "ph-player")
CONF_DIR = os.path.join(os.path.expanduser("~"), ".config", "ph-player")
CONF_FILE = os.path.join(CONF_DIR, "settings.json")
JOBS_FILE = os.path.join(CONF_DIR, "downloads.json")
DEFAULT_DL_DIR = os.path.join(os.path.expanduser("~"), "Videos", "PHPlayer")
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
VK_RE = re.compile(r"^[0-9a-f]{13}$")
URL_RE = re.compile(r"viewkey=([0-9a-f]{13})", re.I)

_lock = threading.Lock()
_mem = {}
_dns = {}
_page_cache = {}
PAGE_TTL = 90

_conn_pool = {}
_conn_pool_lock = threading.Lock()


def _get_pooled_conn(ip, host, timeout=45):
    key = (ip, host)
    now = time.time()
    with _conn_pool_lock:
        pool = _conn_pool.get(key, [])
        while pool:
            conn, exp = pool.pop()
            if exp > now and conn.sock and conn.sock.fileno() != -1:
                return conn
            try:
                conn.close()
            except Exception:
                pass
    return http.client.HTTPSConnection(ip, 443, context=CTX, timeout=timeout)


def _release_pooled_conn(ip, host, conn, max_age=25):
    if not conn or not conn.sock or conn.sock.fileno() == -1:
        return
    key = (ip, host)
    now = time.time()
    with _conn_pool_lock:
        pool = _conn_pool.setdefault(key, [])
        if len(pool) < 10:
            pool.append((conn, now + max_age))
            return
    try:
        conn.close()
    except Exception:
        pass


class ResolveError(Exception):
    pass


def log(*a):
    print("[ph-player]", *a, flush=True)


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------
_settings = {"download_dir": DEFAULT_DL_DIR}


def load_settings():
    global _settings
    try:
        with open(CONF_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("download_dir"):
            _settings["download_dir"] = os.path.expanduser(data["download_dir"])
    except Exception:
        pass


def save_settings():
    try:
        os.makedirs(CONF_DIR, exist_ok=True)
        with open(CONF_FILE, "w", encoding="utf-8") as f:
            json.dump(_settings, f, indent=2)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# low level http (origin by IP, Host header, no SNI)
# ---------------------------------------------------------------------------
def ip_for(host, fallback=None):
    now = time.time()
    hit = _dns.get(host)
    if hit and hit[1] > now:
        return hit[0]
    try:
        ip = socket.gethostbyname(host)
    except OSError:
        if fallback:
            ip = fallback
        elif host == PH_HOST or host.endswith(".pornhub.com"):
            ip = PH_IP
        else:
            raise ResolveError(f"DNS failed for {host}")
    _dns[host] = (ip, now + 300)
    return ip


def http_get(ip, host, path, headers=None, method="GET", timeout=45, max_redirects=4):
    """Fetch a path from an origin by IP, following a few redirects.

    Returns ``(connection, response)``; the caller owns/closes the connection.
    Redirects are followed here so callers always receive a body response.
    """
    h = {"Host": host, "User-Agent": UA, "Accept": "*/*",
         "Accept-Language": "en-US,en;q=0.9"}
    if headers:
        h.update(headers)

    for _ in range(max_redirects + 1):
        conn = _get_pooled_conn(ip, host, timeout=timeout)
        try:
            conn.request(method, path, headers=h)
            r = conn.getresponse()
        except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError, ssl.SSLError):
            try:
                conn.close()
            except Exception:
                pass
            conn = http.client.HTTPSConnection(ip, 443, context=CTX, timeout=timeout)
            try:
                conn.request(method, path, headers=h)
                r = conn.getresponse()
            except Exception:
                conn.close()
                raise
        except Exception:
            conn.close()
            raise

        loc = r.getheader("Location")
        if r.status in (301, 302, 303, 307, 308) and loc:
            try:
                r.read()
                _release_pooled_conn(ip, host, conn)
            except Exception:
                conn.close()
            target = urllib.parse.urljoin(f"https://{host}{path}", loc)
            u = urllib.parse.urlsplit(target)
            if u.scheme not in ("http", "https") or not u.hostname:
                raise ResolveError("bad redirect target")
            host = u.hostname
            ip = ip_for(host)
            path = (u.path or "/") + (("?" + u.query) if u.query else "")
            h["Host"] = host
            if r.status == 303 and method not in ("GET", "HEAD"):
                method = "GET"
            continue
        return conn, r

    raise ResolveError("too many redirects")


def origin_path(url):
    p = urllib.parse.urlsplit(url)
    q = ("?" + p.query) if p.query else ""
    return p.path + q


# ---------------------------------------------------------------------------
# resolve media urls
# ---------------------------------------------------------------------------
def _cache_file(vk):
    return os.path.join(CACHE_DIR, vk + ".json")


def _load_disk(vk):
    try:
        with open(_cache_file(vk), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _save_disk(vk, entry):
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(_cache_file(vk), "w", encoding="utf-8") as f:
            json.dump(entry, f)
    except Exception:
        pass


def _validto(url):
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        return int(q.get("validto", ["0"])[0])
    except Exception:
        return 0


def _quality_int(value):
    """Turn '720', '720p' or None into an int for sorting."""
    try:
        return int(str(value).split("p")[0])
    except (TypeError, ValueError):
        return 0


def _stream_quality(media):
    """Stable quality label for a media definition."""
    q = media.get("quality")
    if q in (None, ""):
        q = media.get("height")
    return str(q if q not in (None, "") else _quality_int(media.get("height")))


def resolve(vk, force=False):
    if not VK_RE.match(vk):
        raise ResolveError("invalid viewkey")

    now = time.time()
    with _lock:
        ent = _mem.get(vk)
    if ent is None:
        disk = _load_disk(vk)
        if disk:
            with _lock:
                _mem[vk] = disk
            ent = disk
    if ent and not force and ent.get("exp", 0) > now:
        return ent["info"]

    page_path = f"/view_video.php?viewkey={vk}"
    ip = ip_for(PH_HOST, PH_IP)
    conn, r = http_get(ip, PH_HOST, page_path)
    html = r.read().decode("utf-8", "ignore")
    cookies = "; ".join(
        v.split(";")[0] for k, v in r.getheaders() if k.lower() == "set-cookie"
    )
    conn.close()
    if r.status != 200:
        raise ResolveError(f"page fetch failed (HTTP {r.status})")

    m = re.search(r"var flashvars_\d+\s*=\s*(\{.*?\});\s*\n", html, re.S)
    if not m:
        m = re.search(r"flashvars_\d+\s*=\s*(\{.*?\});", html, re.S)
    if not m:
        raise ResolveError("could not parse the video page")
    d = json.loads(m.group(1))

    title = (d.get("video_title") or vk).strip()
    image = d.get("image_url") or ""
    duration = d.get("video_duration") or 0

    # Extra rich metadata
    up_m = re.search(
        r'<span class="usernameBadgesWrapper[^"]*">.*?<a[^>]+href="([^"]+)"[^>]*>([^<]+)</a>',
        html,
        re.S,
    )
    uploader = unescape(up_m.group(2).strip()) if up_m else ""
    uploader_url = up_m.group(1).strip() if up_m else ""
    if not uploader:
        up_m2 = re.search(
            r'<div class="videoUploaderBlock[^"]*">.*?<a[^>]+href="([^"]+)"[^>]*>([^<]+)</a>',
            html,
            re.S,
        )
        if up_m2:
            uploader = unescape(up_m2.group(2).strip())
            uploader_url = up_m2.group(1).strip()

    vm = re.search(r'class="views"[^>]*>.*?<span class="count">([^<]+)</span>', html, re.S)
    if not vm:
        vm = re.search(r'<span class="count">([\d,\.KMB]+)</span>\s*<span[^>]*>Views</span>', html, re.I)
    views = vm.group(1).strip() if vm else ""

    rm = re.search(r'class="percent">([^<]+)</span>', html)
    rating = rm.group(1).strip() if rm else ""

    categories = []
    cat_wrap = re.search(r'<div class="categoriesWrapper"[^>]*>(.*?)</div>', html, re.S)
    if cat_wrap:
        for cm in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>([^<]+)</a>', cat_wrap.group(1)):
            c_name = unescape(cm.group(2).strip())
            if c_name and c_name.lower() != "categories" and not c_name.startswith("+"):
                categories.append({"name": c_name, "url": cm.group(1).strip()})

    tags = []
    tag_wrap = re.search(r'<div class="tagsWrapper"[^>]*>(.*?)</div>', html, re.S)
    if tag_wrap:
        for tm in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(?:<span>)?([^<]+)(?:</span>)?</a>', tag_wrap.group(1)):
            t_name = unescape(tm.group(1).strip())
            if t_name and t_name.lower() != "tags" and not t_name.startswith("+"):
                tags.append({"name": t_name, "url": tm.group(1).strip()})

    next_video = None
    nv = d.get("nextVideo")
    if isinstance(nv, dict) and nv.get("vkey"):
        next_video = {
            "vk": nv.get("vkey"),
            "title": unescape(nv.get("title") or ""),
            "duration": nv.get("duration") or 0,
            "image": "/img?u=" + urllib.parse.quote(nv.get("thumb") or "", safe="") if nv.get("thumb") else "",
            "views": nv.get("views") or "",
            "rating": nv.get("rating") or "",
            "uploader": nv.get("channelTitle") or "",
        }

    media, gm_url = [], ""
    for md in d.get("mediaDefinitions") or []:
        if md.get("format") != "mp4" or not md.get("videoUrl"):
            continue
        if "get_media" in md["videoUrl"]:
            gm_url = md["videoUrl"]
        else:
            media.append(md)

    if gm_url and not media:
        hdrs = {
            "Cookie": cookies,
            "Referer": f"https://{PH_HOST}/view_video.php?viewkey={vk}",
            "Origin": f"https://{PH_HOST}",
            "X-Requested-With": "XMLHttpRequest",
        }
        conn, r = http_get(ip, PH_HOST, origin_path(gm_url), headers=hdrs)
        body = r.read().decode("utf-8", "ignore")
        conn.close()
        if r.status != 200:
            raise ResolveError(f"media lookup failed (HTTP {r.status})")
        media = json.loads(body)

    media = [x for x in media if x.get("format") == "mp4" and x.get("videoUrl")]
    if not media:
        raise ResolveError("no mp4 streams available for this video")

    # Keep one entry per quality label, and sort low -> high. Some pages return
    # duplicate labels (e.g. two 720p CDN URLs); last one wins, which is fine.
    by_quality = {}
    for x in media:
        by_quality[_stream_quality(x)] = x
    media = sorted(by_quality.values(),
                   key=lambda x: _quality_int(x.get("height") or x.get("quality")))

    exp = now + 3600
    for x in media:
        v = _validto(x["videoUrl"])
        if v:
            exp = min(exp, v - 90)

    info = {
        "viewkey": vk,
        "title": title,
        "image": image,
        "duration": duration,
        "uploader": uploader,
        "uploader_url": uploader_url,
        "views": views,
        "rating": rating,
        "categories": categories,
        "tags": tags,
        "next_video": next_video,
        "page": f"https://{PH_HOST}/view_video.php?viewkey={vk}",
        "qualities": [
            {"q": _stream_quality(x),
             "height": _quality_int(x.get("height") or x.get("quality")),
             "width": int(x.get("width") or 0)}
            for x in media
        ],
        "_urls": {_stream_quality(x): x["videoUrl"] for x in media},
    }
    entry = {"exp": exp, "info": info}
    with _lock:
        _mem[vk] = entry
    _save_disk(vk, entry)
    return info


def pick_media(info, q):
    urls = info.get("_urls") or {}
    if not urls:
        raise ResolveError("no mp4 streams available")
    if q and q != "best":
        if q in urls:
            return q, urls[q]
        # Accept "720" even if the site labelled the stream "720p" (and vice versa).
        qn = _quality_int(q)
        if qn:
            for label in urls:
                if _quality_int(label) == qn:
                    return label, urls[label]
    best = max(urls, key=_quality_int)
    return best, urls[best]


def content_total(url):
    host = urllib.parse.urlsplit(url).hostname
    ip = ip_for(host)
    try:
        conn, r = http_get(ip, host, origin_path(url), headers={
            "Referer": f"https://{PH_HOST}/",
            "Range": "bytes=0-0",
        })
        cr = r.getheader("Content-Range") or ""
        total = int(cr.split("/")[-1]) if "/" in cr else 0
        if not total:
            total = int(r.getheader("Content-Length") or 0)
        conn.close()
        return total
    except Exception:
        return 0


def viewkey_from(value):
    value = (value or "").strip()
    if VK_RE.match(value):
        return value.lower()
    m = URL_RE.search(value)
    if m:
        return m.group(1).lower()
    return ""


# ---------------------------------------------------------------------------
# browsing
# ---------------------------------------------------------------------------
ALLOWED_HOSTS = {"www.pornhub.com", "pornhub.com", "m.pornhub.com"}


def normalize_target(raw):
    raw = (raw or "").strip()
    if not raw:
        return "/"
    low = raw.lower()
    if low in ("categories", "category", "/categories", "/category"):
        return "/categories"
    if low.startswith(("categories/", "/categories/")):
        return "/" + raw.lstrip("/")
    if raw.startswith(("http://", "https://")):
        u = urllib.parse.urlsplit(raw)
        host = (u.hostname or "").lower()
        if host not in ALLOWED_HOSTS and not host.endswith(".pornhub.com"):
            raise ResolveError("sirf isi site ke links allowed hain")
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        return path
    if raw.startswith("/"):
        return raw
    if VK_RE.match(raw) or URL_RE.search(raw):
        return f"/view_video.php?viewkey={viewkey_from(raw)}"
    return "/video/search?search=" + urllib.parse.quote(raw)


def with_params(path, hd=False, order="", page=""):
    u = urllib.parse.urlsplit(path if path.startswith("/") else "/" + path)
    q = urllib.parse.parse_qs(u.query, keep_blank_values=True)
    if hd:
        q["hd"] = ["1"]
    else:
        q.pop("hd", None)
    if order:
        q["o"] = [order]
    else:
        q.pop("o", None)
    if page:
        q["page"] = [str(page)]
    query = urllib.parse.urlencode(q, doseq=True)
    return u.path + (("?" + query) if query else "")


def parse_cards(html):
    items, seen = [], set()
    parts = html.split('<li class="pcVideoListItem')
    if len(parts) <= 1:
        parts = re.split(r'<(?:li|div)[^>]+class="[^"]*(?:pcVideoListItem|videoblock|videoBox)[^"]*"', html)
    if len(parts) <= 1:
        parts = re.split(r'<(?:li|div)[^>]+data-video-vkey=', html)

    for part in parts[1:]:
        head = part[:800]
        m = re.search(r'data-video-vkey="([0-9a-f]{13})"', head)
        if not m:
            m = re.search(r'data-entry-vkey="([0-9a-f]{13})"', head)
        if not m:
            m = re.search(r'viewkey=([0-9a-f]{13})', head)
        if not m:
            continue
        vk = m.group(1).lower()
        if vk in seen:
            continue
        seg = part[:7500]
        tm = re.search(r'<a[^>]+href="[^"]*viewkey=' + vk + r'[^"]*"[^>]*title="([^"]*)"', seg)
        if not tm:
            tm = re.search(r'\btitle="([^"]{3,})"', seg)
        if not tm:
            tm = re.search(r'\balt="([^"]{3,})"', seg)
        im = re.search(r'data-image="([^"]+)"', seg)
        if not im:
            im = re.search(r'data-thumb_url="([^"]+)"', seg)
        if not im:
            im = re.search(r'data-src="([^"]+)"', seg)
        if not im:
            im = re.search(r'<img[^>]+src="(https?://[^"]+phncdn[^"]*)"', seg)
        dm = re.search(r'<var class="duration">([^<]+)</var>', seg)
        if not dm:
            dm = re.search(r'class="duration">([^<]+)<', seg)
        pv = re.search(r'data-mediabook="([^"]+)"', seg)
        if not pv:
            pv = re.search(r'data-preview="([^"]+)"', seg)

        vm = re.search(r'<span class="views">.*?<var>([^<]+)</var>', seg, re.S)
        upm = re.search(r'<div class="usernameWrap">.*?<a[^>]+>([^<]+)</a>', seg, re.S)
        rm = re.search(r'<div class="value">([^<]+)</div>', seg)
        if not rm:
            rm = re.search(r'<span class="value">([^<]+)</span>', seg)
        title = unescape(tm.group(1)) if tm else vk
        title = re.sub(r"\s+", " ", title).strip()
        hd = bool(re.search(r'\b(?:hd-thumbnail|marker-hd|hd)\b', seg, re.I) or re.search(r'\b(?:1080p|720p|4k|hd)\b', title, re.I))
        item = {
            "vk": vk,
            "title": title,
            "dur": dm.group(1).strip() if dm else "",
            "image": "/img?u=" + urllib.parse.quote(im.group(1), safe="") if im else "",
            "prev": "/preview?u=" + urllib.parse.quote(pv.group(1), safe="") if pv else "",
            "views": vm.group(1).strip() if vm else "",
            "uploader": unescape(upm.group(1).strip()) if upm else "",
            "rating": rm.group(1).strip() if rm else "",
            "hd": hd,
        }
        seen.add(vk)
        items.append(item)
        if len(items) >= 60:
            break
    return items


def parse_categories(html):
    cats = []
    seen = set()
    for m in re.finditer(r'<li[^>]*class="[^"]*catPic[^"]*"[^>]*data-category="(\d+)"[^>]*>(.*?)</li>', html, re.S):
        cat_id = m.group(1)
        block = m.group(2)
        im = re.search(r'<img[^>]+(?:src|data-path)="([^"]+)"', block)
        tm = re.search(r'<strong>([^<]+)</strong>', block)
        vm = re.search(r'<span class="videoCount"[^>]*>.*?<var>([^<]+)</var>', block, re.S)
        lm = re.search(r'<a[^>]+href="([^"]+)"', block)
        if not tm:
            continue
        name = unescape(tm.group(1).strip())
        if name in seen:
            continue
        seen.add(name)
        img_url = im.group(1).strip() if im else ""
        cats.append({
            "id": cat_id,
            "name": name,
            "url": lm.group(1).strip() if lm else f"/video?c={cat_id}",
            "count": vm.group(1).strip() if vm else "",
            "image": "/img?u=" + urllib.parse.quote(img_url, safe="") if img_url else "",
        })

    if not cats:
        for m in re.finditer(r'<li[^>]*data-category="(\d+)"[^>]*>(.*?)</li>', html, re.S):
            cat_id = m.group(1)
            block = m.group(2)
            im = re.search(r'<img[^>]+(?:src|data-path|data-src|data-image)="([^"]+)"', block)
            tm = re.search(r'<strong>([^<]+)</strong>', block)
            if not tm:
                tm = re.search(r'<span class="title">([^<]+)</span>', block)
            if not tm:
                tm = re.search(r'alt="([^"]+)"', block)
            vm = re.search(r'<span class="videoCount"[^>]*>.*?<var>([^<]+)</var>', block, re.S)
            lm = re.search(r'<a[^>]+href="([^"]+)"', block)
            if not tm:
                continue
            name = unescape(tm.group(1).strip())
            if name in seen or not name or len(name) < 2:
                continue
            seen.add(name)
            img_url = im.group(1).strip() if im else ""
            cats.append({
                "id": cat_id,
                "name": name,
                "url": lm.group(1).strip() if lm else f"/video?c={cat_id}",
                "count": vm.group(1).strip() if vm else "",
                "image": "/img?u=" + urllib.parse.quote(img_url, safe="") if img_url else "",
            })

    if not cats:
        for m in re.finditer(r'<a[^>]+href="(/video\?c=(\d+))"[^>]*>([^<]+)</a>', html):
            c_url, cat_id, name = m.group(1), m.group(2), unescape(m.group(3).strip())
            if name in seen or not name or len(name) < 2 or name.lower() == "categories":
                continue
            seen.add(name)
            cats.append({
                "id": cat_id,
                "name": name,
                "url": c_url,
                "count": "",
                "image": "",
            })

    return cats


def parse_next(html):
    m = re.search(r'<link[^>]+rel="next"[^>]+href="([^"]+)"', html, re.I)
    if not m:
        m = re.search(r'<link[^>]+href="([^"]+)"[^>]+rel="next"', html, re.I)
    if not m:
        m = re.search(r'<li[^>]*class="[^"]*page_next[^"]*"[^>]*>.*?<a[^>]+href="([^"]+)"', html, re.S)
    if not m:
        m = re.search(r'<a[^>]+class="[^"]*(?:orangeButton|next)[^"]*"[^>]+href="([^"]+)"', html, re.I)
    if not m:
        return ""
    u = urllib.parse.urlsplit(unescape(m.group(1)))
    return u.path + (("?" + u.query) if u.query else "")


def _cache_get_page(path):
    with _lock:
        hit = _page_cache.get(path)
        if hit and hit[1] > time.time():
            return hit[0]
        if hit:
            _page_cache.pop(path, None)
    return None


def _cache_put_page(path, data):
    with _lock:
        if len(_page_cache) > 80:
            _page_cache.clear()
        _page_cache[path] = (data, time.time() + PAGE_TTL)


def browse(raw, hd=False, order="", page=""):
    norm_path = normalize_target(raw)
    path = with_params(norm_path, hd=hd, order=order, page=page)
    cached = _cache_get_page(path)
    if cached is not None:
        return cached

    ip = ip_for(PH_HOST, PH_IP)
    conn, r = http_get(ip, PH_HOST, path, headers={"Referer": f"https://{PH_HOST}/"})
    html = r.read().decode("utf-8", "ignore")
    conn.close()
    if r.status != 200:
        raise ResolveError(f"page fetch failed (HTTP {r.status})")

    clean_target = norm_path.strip("/").split("?")[0]
    if clean_target == "categories":
        cats = parse_categories(html)
        data = {
            "type": "categories",
            "viewkey": "",
            "title": "All Categories",
            "path": path,
            "count": len(cats),
            "items": cats,
            "next": "",
        }
        _cache_put_page(path, data)
        return data

    is_video = False
    vk, title = "", ""
    m = re.search(r"var flashvars_\d+\s*=\s*(\{.*?\});\s*\n", html, re.S)
    if not m:
        m = re.search(r"flashvars_\d+\s*=\s*(\{.*?\});", html, re.S)
    if m:
        try:
            d = json.loads(m.group(1))
            if d.get("video_title"):
                is_video = True
                title = d["video_title"].strip()
        except Exception:
            pass
    if is_video:
        cm = re.search(r'<link rel="canonical" href="[^"]*viewkey=([0-9a-f]{13})"', html)
        vm = cm.group(1) if cm else ""
        if not vm:
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            vm = (q.get("viewkey") or [""])[0]
        vk = vm.lower()

    data = {
        "type": "video" if is_video else "list",
        "viewkey": vk,
        "title": title,
        "path": path,
        "count": 0,
        "items": parse_cards(html),
        "next": "" if is_video else parse_next(html),
    }
    _cache_put_page(path, data)
    return data


# ---------------------------------------------------------------------------
# download manager
# ---------------------------------------------------------------------------
_jobs = []
_jobs_lock = threading.Lock()
_job_seq = 0
_worker_started = False


def load_jobs():
    global _jobs, _job_seq
    try:
        if os.path.exists(JOBS_FILE):
            with open(JOBS_FILE, encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, list):
                with _jobs_lock:
                    _jobs = []
                    max_id = 0
                    for item in saved:
                        if not isinstance(item, dict):
                            continue
                        jid = item.get("id", 0)
                        if jid > max_id:
                            max_id = jid
                        st = item.get("status", "queued")
                        if st == "running":
                            st = "paused"
                        path = item.get("path", "")
                        have = os.path.getsize(path) if (path and os.path.exists(path)) else item.get("have", 0)
                        job = {
                            "id": jid,
                            "vk": item.get("vk", ""),
                            "q": item.get("q", "best"),
                            "title": item.get("title", ""),
                            "path": path,
                            "total": item.get("total", 0),
                            "have": have,
                            "status": st,
                            "speed": 0,
                            "error": item.get("error", ""),
                            "_pause": (st == "paused"),
                            "_cancel": (st == "canceled"),
                        }
                        _jobs.append(job)
                    _job_seq = max_id
    except Exception as e:
        log("failed to load saved download jobs:", e)


def save_jobs():
    try:
        os.makedirs(CONF_DIR, exist_ok=True)
        snaps = jobs_snapshot()
        with open(JOBS_FILE, "w", encoding="utf-8") as f:
            json.dump(snaps, f, indent=2)
    except Exception as e:
        log("failed to save download jobs:", e)


def open_path(path):
    if not path or not os.path.exists(path):
        return False
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif sys.platform == "win32":
            os.startfile(path)
        else:
            subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


def _snapshot(job):
    total = job.get("total") or 0
    have = job.get("have") or 0
    return {
        "id": job["id"], "vk": job["vk"], "q": job["q"],
        "title": job["title"], "path": job.get("path", ""),
        "status": job["status"], "total": total, "have": have,
        "percent": round(have * 100.0 / total, 1) if total else 0,
        "speed": job.get("speed", 0), "error": job.get("error", ""),
    }


def jobs_snapshot():
    with _jobs_lock:
        return [_snapshot(j) for j in _jobs]


def safe_name(title, q):
    t = re.sub(r'[\\/:*?"<>|]+', " ", title or "")
    t = re.sub(r"\s+", " ", t).strip().strip(".") or "video"
    suffix = f" [{q}p]"
    # Most filesystems cap a single name at 255 bytes. Trim by encoded bytes so
    # non-ASCII titles cannot overflow, and leave room for ".mp4".
    while len((t + suffix).encode("utf-8")) > 240 and t:
        t = t[:-1]
    return t.rstrip() + suffix


def add_job(vk, q):
    global _job_seq
    info = resolve(vk)
    q, url = pick_media(info, q)
    total = content_total(url)
    ddir = _settings["download_dir"]
    os.makedirs(ddir, exist_ok=True)
    path = os.path.join(ddir, safe_name(info["title"], q) + ".mp4")
    have = os.path.getsize(path) if os.path.exists(path) else 0

    with _jobs_lock:
        for j in _jobs:
            if j["vk"] == vk and j["q"] == q and j["status"] in ("queued", "running", "paused"):
                return _snapshot(j)
        _job_seq += 1
        job = {
            "id": _job_seq, "vk": vk, "q": q, "title": info["title"],
            "path": path, "total": total, "have": have,
            "status": "done" if (total and have >= total) else "queued",
            "speed": 0, "error": "", "_pause": False, "_cancel": False,
        }
        _jobs.append(job)
        snap = _snapshot(job)
    save_jobs()
    ensure_worker()
    return snap


def pause_job(job_id):
    ok = False
    with _jobs_lock:
        for j in _jobs:
            if j["id"] == job_id and j["status"] in ("queued", "running"):
                j["_pause"] = True
                j["status"] = "paused"
                ok = True
                break
    if ok:
        save_jobs()
    return ok


def resume_job(job_id):
    ok = False
    with _jobs_lock:
        for j in _jobs:
            if j["id"] == job_id and j["status"] == "paused":
                j["_pause"] = False
                j["_cancel"] = False
                j["error"] = ""
                j["status"] = "queued"
                ok = True
                break
    if ok:
        save_jobs()
        ensure_worker()
    return ok


def retry_job(job_id):
    """Put an errored/canceled job back in the queue (resumes partial file)."""
    ok = False
    with _jobs_lock:
        for j in _jobs:
            if j["id"] == job_id and j["status"] in ("error", "canceled"):
                j["_pause"] = False
                j["_cancel"] = False
                j["error"] = ""
                j["status"] = "queued"
                j["have"] = (
                    os.path.getsize(j["path"]) if os.path.exists(j["path"]) else 0
                )
                ok = True
                break
    if ok:
        save_jobs()
        ensure_worker()
    return ok


def cancel_job(job_id):
    ok = False
    with _jobs_lock:
        for j in _jobs:
            if j["id"] == job_id and j["status"] in ("queued", "running", "paused"):
                j["_cancel"] = True
                j["status"] = "canceled"
                try:
                    if os.path.exists(j["path"]):
                        os.remove(j["path"])
                except Exception:
                    pass
                ok = True
                break
    if ok:
        save_jobs()
    return ok


def remove_job(job_id):
    removed = False
    with _jobs_lock:
        for j in list(_jobs):
            if j["id"] == job_id:
                j["_cancel"] = True
                _jobs.remove(j)
                removed = True
                break
    if removed:
        save_jobs()
    return removed


def clear_jobs():
    with _jobs_lock:
        for j in list(_jobs):
            if j["status"] in ("done", "canceled", "error"):
                _jobs.remove(j)
    save_jobs()


def reduce_job(job):
    with _jobs_lock:
        if job in _jobs:
            _jobs.remove(job)
    save_jobs()


def ensure_worker():
    global _worker_started
    if _worker_started:
        return
    _worker_started = True
    threading.Thread(target=_worker, daemon=True).start()


def _worker():
    while True:
        job = None
        with _jobs_lock:
            for j in _jobs:
                if j["status"] == "queued" and not j["_pause"]:
                    j["status"] = "running"
                    job = j
                    break
        if job is None:
            time.sleep(0.7)
            continue
        try:
            _run_job(job)
        except Exception as e:  # noqa: BLE001
            log("download error:", repr(e))
            with _jobs_lock:
                job["status"] = "error"
                job["error"] = str(e)
            save_jobs()


def _run_job(job):
    attempts = 0
    job["error"] = ""
    # refresh signed urls up-front
    info = resolve(job["vk"], force=True)
    q, url = pick_media(info, job["q"])
    total = job["total"] or content_total(url)
    job["total"] = total
    have = os.path.getsize(job["path"]) if os.path.exists(job["path"]) else 0
    job["have"] = have

    last_t, last_b, speed = time.time(), have, 0
    while True:
        if job["_cancel"]:
            return
        if job["_pause"]:
            with _jobs_lock:
                job["status"] = "paused"
                job["speed"] = 0
            while job["_pause"] and not job["_cancel"]:
                time.sleep(0.4)
            if job["_cancel"]:
                return
            with _jobs_lock:
                job["status"] = "running"
            continue

        if total and have >= total:
            with _jobs_lock:
                job["status"] = "done"
                job["speed"] = 0
                job["error"] = ""
            save_jobs()
            return

        try:
            host = urllib.parse.urlsplit(url).hostname
            ip = ip_for(host)
            hdrs = {
                "Referer": f"https://{PH_HOST}/view_video.php?viewkey={job['vk']}",
                "Origin": f"https://{PH_HOST}",
                "Range": f"bytes={have}-",
            }
            conn, up = http_get(ip, host, origin_path(url), headers=hdrs, timeout=120)
            if up.status in (401, 403, 404, 410):
                conn.close()
                info = resolve(job["vk"], force=True)
                url = info["_urls"].get(job["q"]) or pick_media(info, job["q"])[1]
                attempts += 1
                if attempts > 25:
                    raise ResolveError(f"CDN HTTP {up.status}")
                time.sleep(1.5)
                continue
            if up.status not in (200, 206):
                conn.close()
                attempts += 1
                if attempts > 25:
                    raise ResolveError(f"CDN HTTP {up.status}")
                time.sleep(2)
                continue

            cr = up.getheader("Content-Range") or ""
            if "/" in cr:
                try:
                    t = int(cr.split("/")[-1])
                    if t:
                        total = job["total"] = t
                except ValueError:
                    pass
            mode = "ab" if have else "wb"
            with open(job["path"], mode) as f:
                while True:
                    if job["_cancel"] or job["_pause"]:
                        break
                    chunk = up.read(262144)
                    if not chunk:
                        break
                    f.write(chunk)
                    have += len(chunk)
                    now = time.time()
                    if now - last_t >= 0.8:
                        speed = int((have - last_b) / (now - last_t))
                        with _jobs_lock:
                            job["have"] = have
                            job["speed"] = speed
                        last_t, last_b = now, have
            conn.close()
            with _jobs_lock:
                job["have"] = have
                job["speed"] = speed
            attempts = 0
            if job["_pause"] or job["_cancel"]:
                continue
            if total and have > total:
                with open(job["path"], "r+b") as f:
                    f.truncate(total)
                have = total
            if total and have >= total:
                with _jobs_lock:
                    job["status"] = "done"
                    job["speed"] = 0
                    job["error"] = ""
                save_jobs()
                return
        except Exception as e:  # noqa: BLE001
            attempts += 1
            with _jobs_lock:
                job["error"] = str(e)
            if attempts > 25:
                with _jobs_lock:
                    job["status"] = "error"
                save_jobs()
                return
            time.sleep(2)
        # loop continues; for exhausted urls next iteration re-resolves on 403


# ---------------------------------------------------------------------------
# http handler
# ---------------------------------------------------------------------------
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PHPlayer/1.2"

    def _send(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if "Cache-Control" not in (extra or {}):
            self.send_header("Cache-Control", "no-store")
        # Allow the deployed web player (static page) to call this local API.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj), "application/json; charset=utf-8")

    def log_message(self, fmt, *args):
        log(self.address_string(), fmt % args)

    def do_HEAD(self):
        self.route()

    def do_GET(self):
        self.route()

    def do_OPTIONS(self):
        self._send(204)

    def route(self):
        try:
            u = urllib.parse.urlsplit(self.path)
            path, qs = u.path, urllib.parse.parse_qs(u.query)
            routes = {
                "/": self.serve_index,
                "/index.html": self.serve_index,
                "/api/resolve": self.api_resolve,
                "/api/browse": self.api_browse,
                "/api/categories": self.api_categories,
                "/api/dl": self.api_dl,
                "/api/dl/add": self.api_dl_add,
                "/api/dl/pause": self.api_dl_pause,
                "/api/dl/resume": self.api_dl_resume,
                "/api/dl/retry": self.api_dl_retry,
                "/api/dl/cancel": self.api_dl_cancel,
                "/api/dl/clear": self.api_dl_clear,
                "/api/dl/remove": self.api_dl_remove,
                "/api/dl/open": self.api_dl_open,
                "/api/dl/open_dir": self.api_dl_open_dir,
                "/api/settings": self.api_settings,
                "/stream": self.proxy_media,
                "/thumb": self.proxy_thumb,
                "/img": self.proxy_img,
                "/preview": self.proxy_preview,
            }
            fn = routes.get(path)
            if fn is None:
                return self._send(404, "not found")
            if path.startswith("/api/") or path == "/":
                return fn(qs)
            return fn(qs)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except ResolveError as e:
            self._json(502, {"ok": False, "error": str(e)})
        except Exception as e:  # noqa: BLE001
            log("error:", repr(e))
            try:
                self._json(500, {"ok": False, "error": str(e)})
            except Exception:
                pass

    # ---- static / api -------------------------------------------------
    def serve_index(self, qs=None):
        p = os.path.join(BASE, "index.html")
        try:
            with open(p, "rb") as f:
                body = f.read()
        except OSError:
            return self._send(500, "index.html missing")
        self._send(200, body, "text/html; charset=utf-8")

    def api_resolve(self, qs):
        raw = (qs.get("url") or qs.get("vk") or [""])[0]
        vk = viewkey_from(raw)
        if not vk:
            return self._json(400, {"ok": False, "error": "viewkey nahi mila"})
        info = resolve(vk, force=(qs.get("force", ["0"])[0] == "1"))
        return self._json(200, {
            "ok": True,
            "viewkey": info["viewkey"],
            "title": info["title"],
            "duration": info["duration"],
            "image": f"/thumb?vk={info['viewkey']}" if info["image"] else "",
            "uploader": info.get("uploader", ""),
            "uploader_url": info.get("uploader_url", ""),
            "views": info.get("views", ""),
            "rating": info.get("rating", ""),
            "categories": info.get("categories", []),
            "tags": info.get("tags", []),
            "next_video": info.get("next_video"),
            "qualities": info["qualities"],
        })

    def api_browse(self, qs):
        raw = (qs.get("url") or [""])[0]
        hd = qs.get("hd", ["0"])[0] == "1"
        order = qs.get("o", [""])[0]
        page = qs.get("page", [""])[0]
        try:
            data = browse(raw, hd=hd, order=order, page=page)
        except ResolveError as e:
            return self._json(400, {"ok": False, "error": str(e)})
        # Copy so the page cache entry is never mutated by API-only fields.
        data = dict(data)
        data["ok"] = True
        data["count"] = len(data["items"])
        return self._json(200, data)

    def api_categories(self, qs):
        try:
            data = browse("/categories")
            return self._json(200, {
                "ok": True,
                "count": len(data.get("items", [])),
                "items": data.get("items", []),
            })
        except ResolveError as e:
            return self._json(502, {"ok": False, "error": str(e)})

    def api_settings(self, qs):
        if "dir" in qs:
            d = os.path.expanduser(qs["dir"][0].strip())
            if not d:
                return self._json(400, {"ok": False, "error": "empty dir"})
            try:
                os.makedirs(d, exist_ok=True)
                probe = os.path.join(d, ".ph-player-write-test")
                with open(probe, "w") as f:
                    f.write("ok")
                os.remove(probe)
            except Exception as e:
                return self._json(400, {"ok": False, "error": f"directory not writable: {e}"})
            _settings["download_dir"] = d
            save_settings()
        return self._json(200, {"ok": True, "download_dir": _settings["download_dir"]})

    def api_dl(self, qs):
        return self._json(200, {
            "ok": True,
            "dir": _settings["download_dir"],
            "jobs": jobs_snapshot(),
        })

    def api_dl_add(self, qs):
        vk = viewkey_from((qs.get("vk") or [""])[0])
        q = (qs.get("q") or ["best"])[0]
        if not vk:
            return self._json(400, {"ok": False, "error": "bad viewkey"})
        try:
            snap = add_job(vk, q)
        except ResolveError as e:
            return self._json(400, {"ok": False, "error": str(e)})
        return self._json(200, {"ok": True, "job": snap})

    def _job_action(self, qs, fn):
        try:
            jid = int((qs.get("id") or ["0"])[0])
        except ValueError:
            return self._json(400, {"ok": False, "error": "bad id"})
        ok = fn(jid)
        return self._json(200, {"ok": ok})

    def api_dl_pause(self, qs):
        return self._job_action(qs, pause_job)

    def api_dl_resume(self, qs):
        return self._job_action(qs, resume_job)

    def api_dl_retry(self, qs):
        return self._job_action(qs, retry_job)

    def api_dl_cancel(self, qs):
        return self._job_action(qs, cancel_job)

    def api_dl_remove(self, qs):
        return self._job_action(qs, remove_job)

    def api_dl_clear(self, qs):
        clear_jobs()
        return self._json(200, {"ok": True})

    def api_dl_open(self, qs):
        try:
            jid = int((qs.get("id") or ["0"])[0])
        except ValueError:
            return self._json(400, {"ok": False, "error": "bad id"})
        path = ""
        with _jobs_lock:
            for j in _jobs:
                if j["id"] == jid:
                    path = j.get("path")
                    break
        if not path or not os.path.exists(path):
            return self._json(404, {"ok": False, "error": "file not found"})
        ok = open_path(path)
        return self._json(200, {"ok": ok})

    def api_dl_open_dir(self, qs):
        d = _settings.get("download_dir", DEFAULT_DL_DIR)
        os.makedirs(d, exist_ok=True)
        ok = open_path(d)
        return self._json(200, {"ok": ok, "dir": d})

    # ---- proxies ------------------------------------------------------
    def proxy_media(self, qs):
        vk = viewkey_from((qs.get("vk") or [""])[0])
        if not vk:
            return self._send(400, "bad viewkey")
        q = (qs.get("q") or ["best"])[0]
        want_dl = qs.get("dl", ["0"])[0] == "1"
        info = resolve(vk)
        q, url = pick_media(info, q)
        self.stream_url(vk, url, download=want_dl, filename=info["title"], quality=q)

    def _proxy_simple(self, qs, allowed_suffix, default_ctype):
        raw = (qs.get("u") or [""])[0]
        try:
            u = urllib.parse.urlsplit(raw)
        except ValueError:
            return self._send(400, "bad url")
        host = (u.hostname or "").lower()
        if u.scheme not in ("http", "https") or not (
            host.endswith(allowed_suffix) or host.endswith(".pornhub.com")
        ):
            return self._send(403, "host not allowed")
        conn = None
        sent = False
        try:
            ip = ip_for(host)
            headers = {"Referer": f"https://{PH_HOST}/"}
            rng = self.headers.get("Range")
            if rng:
                headers["Range"] = rng
            conn, up = http_get(ip, host, origin_path(raw), headers=headers,
                                method=self.command, timeout=60)
            self.send_response(up.status)
            for h in ("Content-Type", "Content-Length", "Content-Range",
                       "Accept-Ranges"):
                v = up.getheader(h)
                if v:
                    self.send_header(h, v)
            if not up.getheader("Content-Type"):
                self.send_header("Content-Type", default_ctype)
            self.send_header("Cache-Control", "public, max-age=600")
            self.end_headers()
            sent = True
            if self.command != "HEAD":
                while True:
                    # read1() returns as soon as any bytes are available instead of
                    # waiting for a full 256 KB buffer. This keeps latency low and
                    # lets several tabs stream at once on slow links.
                    chunk = up.read1(65536)
                    if not chunk:
                        _release_pooled_conn(ip, host, conn)
                        conn = None
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            if not sent:
                try:
                    self._send(502, "fetch failed")
                except Exception:
                    pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def proxy_img(self, qs):
        self._proxy_simple(qs, ".phncdn.com", "image/jpeg")

    def proxy_preview(self, qs):
        # webm previews live on kw.phncdn.com which rejects no-SNI requests (421);
        # the same object is served by ei.phncdn.com, so rewrite the host.
        raw = (qs.get("u") or [""])[0]
        try:
            u = urllib.parse.urlsplit(raw)
        except ValueError:
            return self._send(400, "bad url")
        host = (u.hostname or "").lower()
        if u.scheme not in ("http", "https") or not (
            host.endswith(".phncdn.com") or host.endswith(".pornhub.com")
        ):
            return self._send(403, "host not allowed")
        if host != "ei.phncdn.com":
            u = u._replace(netloc="ei.phncdn.com")
            raw = urllib.parse.urlunsplit(u)
        self._proxy_simple({"u": [raw]}, ".phncdn.com", "video/webm")

    def proxy_thumb(self, qs):
        vk = viewkey_from((qs.get("vk") or [""])[0])
        if not vk:
            return self._send(400, "bad viewkey")
        info = resolve(vk)
        if not info.get("image"):
            return self._send(404, "no image")
        qs2 = {"u": [info["image"]]}
        self._proxy_simple(qs2, ".phncdn.com", "image/jpeg")

    def stream_url(self, vk, url, download=False, filename="video", quality=""):
        headers = {
            "Referer": f"https://{PH_HOST}/view_video.php?viewkey={vk}",
            "Origin": f"https://{PH_HOST}",
        }
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng

        up = conn = None
        for attempt in (1, 2):
            host = urllib.parse.urlsplit(url).hostname
            ip = ip_for(host)
            conn, up = http_get(ip, host, origin_path(url), headers=headers,
                                method=self.command, timeout=90)
            if up.status in (401, 403, 404, 410) and attempt == 1:
                conn.close()
                conn = None
                info = resolve(vk, force=True)
                url = info["_urls"].get(quality) or pick_media(info, quality)[1]
                continue
            break

        if up is None:
            return self._send(502, "stream failed")
        if up.status not in (200, 206, 416):
            try:
                detail = up.read(200) or b"stream failed"
            except Exception:
                detail = b"stream failed"
            try:
                self._send(up.status if up.status >= 400 else 502, detail)
            finally:
                if conn is not None:
                    conn.close()
            return

        try:
            self.send_response(up.status)
            for h in ("Content-Type", "Content-Length", "Content-Range",
                      "Accept-Ranges", "Last-Modified", "ETag"):
                v = up.getheader(h)
                if v:
                    self.send_header(h, v)
            if not up.getheader("Accept-Ranges"):
                self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            if download:
                safe = re.sub(r'[\\/:*?"<>|]+', " ", filename or "video")
                safe = re.sub(r"\s+", " ", safe).strip()[:120] or "video"
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="{safe} [{quality}p].mp4"',
                )
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.flush()
                while True:
                    chunk = up.read1(65536)
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        break
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log("stream error:", repr(sys.exc_info()[1]))
        finally:
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass


def main():
    ap = argparse.ArgumentParser(description="PH Player local server")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--open", action="store_true", help="open the browser")
    args = ap.parse_args()

    load_settings()
    try:
        os.makedirs(_settings["download_dir"], exist_ok=True)
    except OSError as e:
        log(f"download folder not usable ({e}); falling back to {DEFAULT_DL_DIR}")
        _settings["download_dir"] = DEFAULT_DL_DIR
        os.makedirs(DEFAULT_DL_DIR, exist_ok=True)
    load_jobs()
    ensure_worker()

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        log(f"warning: {args.host} is reachable from other machines")

    class Server(http.server.ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            import sys
            if sys.exc_info()[0] in (BrokenPipeError, ConnectionResetError):
                return
            super().handle_error(request, client_address)

    srv = Server((args.host, args.port), Handler)
    srv.daemon_threads = True
    url = f"http://{args.host}:{args.port}/"
    log(f"ready at {url} (downloads: {_settings['download_dir']})")
    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        save_jobs()
        log("bye")


if __name__ == "__main__":
    main()
