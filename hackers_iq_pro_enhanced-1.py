#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
دراما الاميري — منصة الأفلام والمسلسلات
===============================================================
- بدون مكتبات خارجية (مكتبات بايثون القياسية فقط — يعمل مباشرة بدون تثبيت)
- مفصول تماماً عن ايجي ديد (سحب مباشر وسريع عبر API ذكي + كاش فوري)
- كافة الأفلام (13,610+) وكافة المسلسلات (9,337+) + كل الأقسام
- مشغل ثابت ومستقر (لا يطفر أبداً) مع Plyr + hls.js + Range Proxy
- شريط مواسم واضح + كارتات حلقات مسماة + استخراج ونسخ وتحميل كافة الروابط

التشغيل: python hackers_iq_pro.py
"""

from __future__ import annotations

import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import os
import ipaddress
import socket
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "8092"))

API_BASE = "https://wecima.bar/api.php"
API_HEADERS = {
    "User-Agent": os.environ.get("API_USER_AGENT", "okhttp/4.12.0"),
    "X-App-Key": os.environ.get("API_APP_KEY", "sv_x9k2m7p4q8n3r6t1w5y0z"),
    "X-App-Sig": os.environ.get("API_APP_SIG", "0de08ec6cd0526dcc699041ed8e6dfb3"),
    "X-App-Chk": os.environ.get("API_APP_CHK", "cebe2159"),
    "X-Device-ID": os.environ.get("API_DEVICE_ID", "3b29c9ef4e872d8a"),
    "X-Device-Name": os.environ.get("API_DEVICE_NAME", "Samsung SM-S901B"),
}

SSL_CTX = ssl.create_default_context()

# ---------------------------------------------------------------------------
# Smart In-Memory TTL Cache
# ---------------------------------------------------------------------------
_CACHE: OrderedDict[str, tuple[object, float]] = OrderedDict()
_CACHE_LOCK = threading.Lock()
CACHE_TTL = 604800
_CACHE_FILE = os.environ.get("CACHE_FILE", "/var/data/alameeere_cache.json")
if not os.path.isdir(os.path.dirname(_CACHE_FILE) or "."):
    _CACHE_FILE = "/tmp/alameeere_cache.json"

def _load_disk_cache() -> None:
    try:
        with open(_CACHE_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        now = time.time()
        for key, entry in saved.items():
            if isinstance(entry, list) and len(entry) == 2 and now - float(entry[1]) < CACHE_TTL:
                _CACHE[key] = (entry[0], float(entry[1]))
    except (OSError, ValueError, TypeError):
        pass

def _save_disk_cache() -> None:
    try:
        folder = os.path.dirname(_CACHE_FILE)
        if folder:
            os.makedirs(folder, exist_ok=True)
        # Persist only JSON-safe values. Image responses contain bytes and stay
        # in memory; attempting to dump them directly would break cache writes.
        serializable = {}
        for key, (value, ts) in _CACHE.items():
            try:
                json.dumps(value, ensure_ascii=False)
                serializable[key] = [value, ts]
            except (TypeError, ValueError):
                continue
        with open(_CACHE_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(serializable, f, ensure_ascii=False)
        os.replace(_CACHE_FILE + ".tmp", _CACHE_FILE)
    except OSError:
        pass

_load_disk_cache()


def cache_get(key: str):
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry is None:
            return None
        val, ts = entry
        if time.time() - ts < CACHE_TTL:
            _CACHE.move_to_end(key)
            return val
        del _CACHE[key]
        return None


def cache_set(key: str, val: object) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = (val, time.time())
        _CACHE.move_to_end(key)
        if len(_CACHE) > 800:
            _CACHE.popitem(last=False)
        _save_disk_cache()



def validate_public_http_url(raw_url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(raw_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("رابط غير صالح")
        host = parsed.hostname.strip("[]").lower()
        if host in ("localhost",) or host.endswith((".localhost", ".local")):
            raise ValueError("هذا المضيف غير مسموح")
        try:
            addresses = {ipaddress.ip_address(host)}
        except ValueError:
            addresses = {ipaddress.ip_address(item[4][0]) for item in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)}
        if not addresses or any(not addr.is_global for addr in addresses):
            raise ValueError("العنوان الداخلي أو الخاص غير مسموح")
        return raw_url
    except (socket.gaierror, ValueError, OSError) as exc:
        raise ValueError(f"رابط المصدر مرفوض أو غير صالح: {exc}")

# ---------------------------------------------------------------------------
# Smart API Client & Deduplication
# ---------------------------------------------------------------------------
def api_get(params: dict, use_cache: bool = True):
    qs = urllib.parse.urlencode(params)
    cache_key = f"api:{qs}"
    if use_cache:
        cached = cache_get(cache_key)
        if cached is not None:
            return cached

    url = f"{API_BASE}?{qs}"
    req = urllib.request.Request(url, headers=API_HEADERS, method="GET")
    with urllib.request.urlopen(req, timeout=18, context=SSL_CTX) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        if use_cache:
            cache_set(cache_key, data)
        return data


def response_posts(data):
    """Accept the common API response shapes without assuming a dict."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    for key in ("posts", "data", "results", "items", "episodes"):
        value = data.get(key)
        if isinstance(value, list):
            return [x for x in value if isinstance(x, dict)]
        if isinstance(value, dict):
            nested = response_posts(value)
            if nested:
                return nested
    return []


def response_total_pages(data):
    if not isinstance(data, dict):
        return 1
    value = data.get("total_pages") or data.get("pages") or data.get("last_page") or 1
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1


def fetch_season_episodes(season_slug: str):
    if not season_slug:
        raise ValueError("رابط الموسم (season_slug) غير موجود في بيانات المسلسل")
    first = api_get({"action": "posts", "season_slug": season_slug, "page": "1", "per_page": "100"}, use_cache=False)
    raw = response_posts(first)
    pages = response_total_pages(first)
    if pages > 1:
        page_nums = range(2, min(pages + 1, 101))
        with ThreadPoolExecutor(max_workers=4) as pool:
            more = list(pool.map(lambda n: api_get({"action": "posts", "season_slug": season_slug, "page": str(n), "per_page": "100"}, use_cache=False), page_nums))
        for item in more:
            raw.extend(response_posts(item))
    # Deduplicate episodes by stable id, then sort numerically when available.
    unique, seen = [], set()
    for ep in raw:
        key = str(ep.get("realid") or ep.get("id") or ep.get("slug") or "")
        if key and key not in seen:
            seen.add(key)
            unique.append(ep)
    normalized = [normalize_post(ep) for ep in unique]
    def episode_number(item):
        meta = item.get("meta") or {}
        raw_num = meta.get("number") or meta.get("episode_number") or meta.get("episode") or 0
        match = re.search(r"\d+", str(raw_num))
        return int(match.group()) if match else 0
    normalized.sort(key=episode_number)
    return normalized


def normalize_post(p: dict) -> dict:
    meta = p.get("meta") or {}
    series_slug = p.get("series_slug") or p.get("serienameslug") or ""
    season_slug = p.get("season_slug") or ""
    is_series = bool(series_slug or season_slug or p.get("series_info"))
    thumb = p.get("thumbnail") or meta.get("poster") or ""
    if not thumb and isinstance(p.get("series_info"), dict):
        thumb = p["series_info"].get("thumbnail") or ""
    return {
        "id": p.get("id"),
        "realid": p.get("realid") or p.get("id"),
        "title": p.get("title") or "",
        "thumbnail": thumb,
        "year": p.get("release-year") or meta.get("year") or "",
        "is_series": is_series,
        "series_slug": series_slug,
        "season_slug": season_slug,
        "story": p.get("story") or meta.get("story") or "",
        "meta": meta,
    }


def deduplicate_posts(posts: list[dict]) -> list[dict]:
    seen: set[str] = set()
    unique: list[dict] = []
    for p in posts:
        if p["is_series"] and p["series_slug"]:
            key = f"s:{p['series_slug']}"
        elif p["is_series"] and p["season_slug"]:
            key = f"sn:{p['season_slug']}"
        else:
            key = f"id:{p['id']}"
        if key in seen:
            continue
        seen.add(key)
        unique.append(p)
    return unique


def is_series_category(cat_name: str) -> bool:
    c = urllib.parse.unquote_plus(cat_name or "")
    return any(k in c for k in ("مسلسلات", "رمضان", "برامج", "عروض"))



SEARCH_TITLE_ALIASES = {
    "الاصدقاء": ["Friends", "فريندز"],
    "الأصدقاء": ["Friends", "فريندز"],
    "friends": ["الأصدقاء", "الاصدقاء", "فريندز"],
    "فريندز": ["Friends", "الأصدقاء", "الاصدقاء"],
    "فريندس": ["Friends", "الأصدقاء", "الاصدقاء"],
}
def search_variants(term: str) -> list[str]:
    value = (term or "").strip()
    if not value:
        return []
    variants = [value]
    normalized = value.lower().replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    for key, aliases in SEARCH_TITLE_ALIASES.items():
        if normalized == key.lower().replace("أ", "ا").replace("إ", "ا").replace("آ", "ا"):
            variants.extend(aliases)
    # Preserve partial-name searches and remove duplicate spellings.
    result, seen = [], set()
    for item in variants:
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result[:4]

def fetch_bulk_posts(media_type: str, category: str, search: str, ui_page: int) -> dict:
    """Fetch 3 pages in parallel per UI page for instant, full, non-duplicate results."""
    pages_per_ui = 3
    start_page = (ui_page - 1) * pages_per_ui + 1
    clean_cat = urllib.parse.unquote_plus(category or "")

    if search:
        variants = search_variants(search)
        requests = []
        with ThreadPoolExecutor(max_workers=min(6, max(2, len(variants) * 2))) as pool:
            for term in variants:
                requests.append(pool.submit(api_get, {"action": "posts", "search": term, "type": "series", "page": str(ui_page), "per_page": "50"}))
                requests.append(pool.submit(api_get, {"action": "posts", "search": term, "page": str(ui_page), "per_page": "50"}))
            results = [future.result() for future in requests]
        raw = []
        totals, pages = [], []
        for result in results:
            raw.extend(normalize_post(p) for p in (result.get("posts") or []))
            totals.append(int(result.get("total") or 0))
            pages.append(int(result.get("total_pages") or 1))
        return {
            "posts": deduplicate_posts(raw),
            "total": max(totals or [0]),
            "total_pages": max(pages or [1]),
            "page": ui_page,
        }

    if media_type == "all" and not clean_cat:
        with ThreadPoolExecutor(max_workers=4) as pool:
            f_m1 = pool.submit(api_get, {"action": "posts", "page": str(ui_page * 2 - 1), "per_page": "40", "type": "movies"})
            f_m2 = pool.submit(api_get, {"action": "posts", "page": str(ui_page * 2), "per_page": "40", "type": "movies"})
            f_s1 = pool.submit(api_get, {"action": "posts", "page": str(ui_page * 2 - 1), "per_page": "40", "type": "series"})
            f_s2 = pool.submit(api_get, {"action": "posts", "page": str(ui_page * 2), "per_page": "40", "type": "series"})
            rm1, rm2, rs1, rs2 = f_m1.result(), f_m2.result(), f_s1.result(), f_s2.result()

        m_list = [normalize_post(x) for x in (rm1.get("posts") or []) + (rm2.get("posts") or [])]
        s_list = [normalize_post(x) for x in (rs1.get("posts") or []) + (rs2.get("posts") or [])]
        interleaved: list[dict] = []
        for i in range(max(len(m_list), len(s_list))):
            if i < len(m_list):
                interleaved.append(m_list[i])
            if i < len(s_list):
                interleaved.append(s_list[i])
        total = int(rm1.get("total") or 0) + int(rs1.get("total") or 0)
        tp = max(int(rm1.get("total_pages") or 1), int(rs1.get("total_pages") or 1)) // 2
        return {"posts": deduplicate_posts(interleaved), "total": total, "total_pages": max(1, tp), "page": ui_page}

    def fetch_one(p_num: int):
        params = {"action": "posts", "page": str(p_num), "per_page": "50"}
        if clean_cat:
            params["category"] = clean_cat
            if is_series_category(clean_cat):
                params["type"] = "series"
        elif media_type == "movie":
            params["type"] = "movies"
        elif media_type == "series":
            params["type"] = "series"
        return api_get(params)

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(fetch_one, range(start_page, start_page + pages_per_ui)))

    raw_posts: list[dict] = []
    total = int(results[0].get("total") or 0) if results else 0
    tp = int(results[0].get("total_pages") or 1) if results else 1
    for res in results:
        for p in (res.get("posts") or []):
            raw_posts.append(normalize_post(p))

    return {
        "posts": deduplicate_posts(raw_posts),
        "total": total,
        "total_pages": max(1, (tp + pages_per_ui - 1) // pages_per_ui),
        "page": ui_page,
    }


def warmup_cache() -> None:
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            pool.submit(api_get, {"action": "categories"})
            pool.submit(fetch_bulk_posts, "all", "", "", 1)
            pool.submit(fetch_bulk_posts, "movie", "", "", 1)
            pool.submit(fetch_bulk_posts, "series", "", "", 1)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Dark Red x Black UI ("دراما الاميري")
# ---------------------------------------------------------------------------
HTML_PAGE = r"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>AlameeereDrama | أفلام ومسلسلات</title>
  <link rel="stylesheet" href="https://cdn.plyr.io/3.7.8/plyr.css" />
  <style>
    :root {
      --bg: #050507;
      --surface: #0e0e14;
      --card: #14141d;
      --border: #292929;
      --red: #c6a45a;
      --red-glow: #e3c77e;
      --text: #f8fafc;
      --muted: #94a3b8;
      --green: #10b981;
      --blue: #2563eb;
      --plyr-color-main: #c6a45a;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    html { overflow-anchor: none; }
    body {
      font-family: "Segoe UI", Tahoma, Arial, sans-serif;
      background: radial-gradient(circle at top right, #191714 0%, #070707 46%);
      color: var(--text);
      min-height: 100vh;
    }
    header {
      position: sticky; top: 0; z-index: 40;
      background: rgba(5, 5, 7, 0.96);
      backdrop-filter: blur(12px);
      border-bottom: 1px solid #8e7540;
      padding: 11px 18px;
      display: flex; flex-wrap: wrap; gap: 10px; align-items: center;
      box-shadow: 0 5px 22px rgba(198, 164, 90, 0.08);
    }
    .brand {
      display: flex; align-items: center; gap: 8px;
      font-weight: 900; font-size: 19px; color: #fff;
      text-shadow: none;
    }
    .brand-tag {
      background: #c6a45a; color: #111; font-size: 10px;
      padding: 2px 8px; border-radius: 5px; font-weight: 800;
    }
    .type-tabs { display: flex; gap: 6px; flex-wrap: wrap; }
    .btn {
      background: var(--card); color: var(--text);
      border: 1px solid #34312b; padding: 8px 13px; border-radius: 8px;
      cursor: pointer; font-size: 13px; font-weight: 700; transition: 0.15s;
      display: inline-flex; align-items: center; gap: 6px;
    }
    .btn:hover { border-color: var(--red); background: #211e17; }
    .btn.primary, .btn.active { background: #c6a45a; border-color: #c6a45a; color: #111; }
    .btn.green { background: #059669; border-color: #059669; color: #fff; }
    .btn.green:hover { background: var(--green); }
    select, input {
      background: var(--surface); color: var(--text);
      border: 1px solid #34312b; padding: 8px 12px; border-radius: 8px;
      font-size: 13px; outline: none;
    }
    select:focus, input:focus { border-color: var(--red); }
    .search-box { display: flex; gap: 6px; flex: 1; min-width: 220px; }
    .search-box input { flex: 1; }
    main { max-width: 1420px; margin: 0 auto; padding: 16px; }

    /* Category Pills */
    .cat-bar {
      display: flex; gap: 7px; overflow-x: auto; padding: 4px 0 12px;
      scrollbar-width: thin; scrollbar-color: var(--red) var(--bg);
    }
    .cat-pill {
      white-space: nowrap; background: var(--card); color: #e2e8f0;
      border: 1px solid #2e181d; padding: 6px 13px; border-radius: 999px;
      font-size: 12px; font-weight: 700; cursor: pointer; transition: 0.15s;
    }
    .cat-pill:hover, .cat-pill.active { background: var(--red); border-color: var(--red); color: #fff; }

    /* Stable Theater Workspace (Never Jumps!) */
    .theater {
      display: none;
      background: var(--surface);
      border: 2px solid #4a151e;
      border-radius: 14px;
      overflow: hidden;
      margin-bottom: 22px;
      box-shadow: 0 16px 44px rgba(0, 0, 0, 0.75);
      overflow-anchor: none;
    }
    .theater-topbar {
      display: flex; justify-content: space-between; align-items: center;
      padding: 10px 16px; background: #050505; border-bottom: 1px solid var(--border);
    }
    .player-stage {
      width: 100%;
      background: #000;
      aspect-ratio: 16 / 9;
      max-height: 500px;
      position: relative;
      display: flex;
      align-items: center;
      justify-content: center;
    }
    .player-stage .plyr, .player-stage video {
      width: 100% !important;
      height: 100% !important;
      max-height: 500px;
    }
    .theater-body { padding: 16px; display: flex; flex-direction: column; gap: 14px; }

    /* Season Strip & Episode Cards */
    .seasons-box {
      display: none;
      background: #0a0a0f;
      border: 1px solid #3c171f;
      border-radius: 10px;
      padding: 14px;
    }
    .season-strip { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
    .season-tab {
      background: var(--card); border: 1px solid #3c1b22; color: #e2e8f0;
      padding: 8px 14px; border-radius: 8px; cursor: pointer; font-size: 13px; font-weight: 700;
    }
    .season-tab.active, .season-tab:hover { background: var(--red); border-color: var(--red); color: #fff; }
    .eps-cards {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(58px, 1fr));
      gap: 8px;
      max-height: 300px;
      overflow-y: auto;
      padding: 4px;
    }
    .ep-card {
      min-height: 54px;
      aspect-ratio: 1 / 1;
      background: #17181d;
      border: 1px solid #38332a;
      border-radius: 10px;
      padding: 5px;
      display: flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      transition: border-color .15s, background .15s, transform .15s;
      color: #f5f5f2;
      font-size: 17px;
      font-weight: 800;
      direction: rtl;
      user-select: none;
    }
    .ep-card::before { content: "▶"; font-size: 9px; margin-left: 4px; color: #c6a45a; }
    .ep-card:hover { border-color: #c6a45a; }
    .ep-card.active {
      border-color: #c6a45a;
      background: #3a2d17;
      box-shadow: 0 0 0 1px #c6a45a;
      color: #fff;
    }
    @media (max-width: 420px) {
      .eps-cards { grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 7px; }
      .ep-card { min-height: 49px; font-size: 16px; }
    }

    /* Extracted Links Box */
    .links-box {
      background: #08080c; border: 1px solid #3a151b; border-radius: 10px;
      padding: 14px; display: flex; flex-direction: column; gap: 9px;
    }
    .link-row { display: grid; grid-template-columns: 185px 1fr auto auto; gap: 8px; align-items: center; }
    .link-label {
      font-size: 12px; font-weight: 700; color: #fca5a5;
      background: #1a0b0e; border: 1px solid #3d171f;
      padding: 7px 10px; border-radius: 7px; text-align: center;
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }
    .link-input {
      width: 100%; direction: ltr; font-family: Consolas, monospace;
      font-size: 12px; color: #93c5fd; background: var(--card);
      border: 1px solid #2a181c; padding: 8px 10px; border-radius: 7px;
    }
    .copy-btn {
      background: var(--red); color: #fff; border: none;
      padding: 8px 14px; border-radius: 7px; cursor: pointer;
      font-size: 12px; font-weight: 700; white-space: nowrap;
    }
    .copy-btn.copied { background: var(--green) !important; }
    .dl-btn {
      background: var(--blue); color: #fff; padding: 8px 12px; border-radius: 7px;
      font-size: 12px; font-weight: 700; text-decoration: none; white-space: nowrap;
    }

    /* Catalog Grid */
    .status-bar {
      display: flex; justify-content: space-between; align-items: center;
      flex-wrap: wrap; gap: 10px; margin-bottom: 14px; color: var(--muted); font-size: 13px;
    }
    .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(175px, 1fr)); gap: 15px; }
    .card {
      background: var(--card); border: 1px solid #261418; border-radius: 11px;
      overflow: hidden; cursor: pointer; transition: transform 0.16s, border-color 0.16s;
      display: flex; flex-direction: column;
    }
    .card:hover { transform: translateY(-4px); border-color: var(--red); box-shadow: 0 8px 24px rgba(229, 9, 20, 0.25); }
    .poster-box { position: relative; aspect-ratio: 2 / 3; background: #09090d; overflow: hidden; }
    .poster-box img { width: 100%; height: 100%; object-fit: cover; display: block; }
    .card-badge {
      position: absolute; top: 8px; right: 8px;
      background: rgba(229, 9, 20, 0.92); color: #fff;
      font-size: 11px; font-weight: 800; padding: 2px 8px; border-radius: 5px;
    }
    .card-badge.ser { background: #7c3aed; }
    .card-year {
      position: absolute; top: 8px; left: 8px;
      background: rgba(0, 0, 0, 0.82); color: #f8fafc;
      font-size: 11px; font-weight: 700; padding: 2px 7px; border-radius: 5px;
    }
    .card-info { padding: 10px; flex: 1; display: flex; flex-direction: column; justify-content: space-between; }
    .card-title {
      font-size: 13px; font-weight: 700; line-height: 1.4;
      display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
    }
    .library-tools { display:flex; gap:8px; flex-wrap:wrap; margin: 0 0 14px; }
    .library-tools .btn.active { background:var(--red); border-color:var(--red); color:#fff; }
    .card-actions { display:none; }
    .fav-btn {
      position:absolute; z-index:4; top:8px; left:8px;
      width:36px; height:36px; display:grid; place-items:center;
      border:1px solid rgba(255,255,255,.35); border-radius:50%;
      background:rgba(0,0,0,.68); color:#fff; cursor:pointer;
      font-size:23px; line-height:1; padding:0;
    }
    .fav-btn.saved { background:rgba(0,0,0,.72); color:#ff334f; border-color:#ff334f; }
    .pager { display: flex; justify-content: center; gap: 10px; margin: 24px 0; align-items: center; flex-wrap: wrap; }
    .toast {
      position: fixed; bottom: 22px; left: 22px; background: var(--green);
      color: #fff; padding: 11px 18px; border-radius: 9px; font-weight: 700;
      font-size: 13px; display: none; z-index: 999; box-shadow: 0 10px 28px rgba(0,0,0,0.6);
    }
    /* تحسينات سهولة الاستخدام والأجهزة الصغيرة */
    button, a, select { -webkit-tap-highlight-color: transparent; }
    button:focus-visible, a:focus-visible, input:focus-visible, select:focus-visible {
      outline: 2px solid #ff5360; outline-offset: 2px;
    }
    .btn:disabled { opacity: .55; cursor: wait; }
    .card { min-width: 0; }
    .poster-box img { transition: transform .25s ease; }
    .card:hover .poster-box img { transform: scale(1.035); }
    .empty-state, .loading-state {
      grid-column: 1 / -1; text-align: center; padding: 34px 16px;
      color: var(--muted); background: var(--surface); border: 1px dashed #48202a;
      border-radius: 12px; line-height: 1.9;
    }
    .search-box { min-width: min(100%, 220px); }
    .theater { scroll-margin-top: 90px; }
    .theater-topbar { gap: 10px; flex-wrap: wrap; }
    #qualities { max-width: 100%; }
    #qualities .btn { padding: 7px 10px; }
    .eps-cards { overscroll-behavior: contain; }
    @media (max-width: 720px) {
      header { position: sticky; padding: 9px 10px; gap: 8px; }
      .brand { width: 100%; justify-content: space-between; font-size: 17px; }
      .type-tabs { width: 100%; display: grid; grid-template-columns: repeat(3, 1fr); }
      .type-tabs .btn { justify-content: center; padding: 9px 5px; }
      #catSelect { width: 100%; }
      .search-box { width: 100%; min-width: 0; }
      .search-box input { min-width: 0; }
      main { padding: 10px; }
      .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 9px; }
      .card-info { padding: 8px; }
      .card-title { font-size: 12px; }
      .player-stage { aspect-ratio: 16 / 9; max-height: none; }
      .theater-body { padding: 10px; }
      .theater-topbar { align-items: flex-start; }
      .theater-topbar > div:first-child { width: 100%; }
      .theater-topbar > div:last-child { width: 100%; justify-content: space-between; }
      .eps-cards { grid-template-columns: repeat(5, minmax(0, 1fr)); max-height: 48vh; gap: 7px; }
      .pager { gap: 7px; }
      .pager .btn { padding: 8px 10px; }
    }
    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after { scroll-behavior: auto !important; transition-duration: .01ms !important; }
    }
  
    /* Drama AlAmiri: restrained black, white and gold theme */
    .quality-control {
      display:flex; align-items:center; gap:5px; padding:3px 6px;
      border:1px solid #51452d; border-radius:7px; background:#080808;
      color:#f5f5f5; font-size:11px; white-space:nowrap;
    }
    .quality-control label { color:#d7bd7b; font-weight:700; }
    .quality-control select {
      background:#080808; color:#fff; border:1px solid #76613a;
      border-radius:5px; padding:4px 6px; max-width:86px; font-size:11px;
    }
    #actualQuality { color:#d7bd7b; font-size:12px; min-width:27px; text-align:center; }
    .player-stage { background:#000 !important; }
    .player-stage video, .player-stage .plyr, .player-stage .plyr__video-wrapper { background:#000 !important; }
    .theater-topbar { background:#050505 !important; }
    .brand-tag { background:#c6a45a !important; color:#111 !important; }
    .card, .theater, .modal, .season-card { border-color:#302c24 !important; }
    .theater-topbar { border-bottom-color:#302c24 !important; }

  
    /* Cleaner layout */
    #catSelect { display:none !important; }
    #catBar { margin: 8px 0 12px; padding: 2px 0 8px; }
    .cat-pill { padding: 7px 12px; }
    #seriesTitle { display:none !important; }
    .links-box { display:none !important; }
    #copySeasonBtn, .ep-copy-btn, .ep-dl-btn, .copy-btn, .dl-btn { display:none !important; }
    .ep-btns { display:flex; }
    .ep-play-btn { padding:7px 13px; }
    .quality-control {
      display:inline-flex; align-items:center; gap:5px;
      padding:3px 6px; border:1px solid #51452d; border-radius:8px;
      background:#101010; font-size:11px; white-space:nowrap;
    }
    .quality-control label { color:#d7bd7b; }
    .quality-control select { width:auto; max-width:74px; padding:4px 5px; font-size:11px; }
    #actualQuality { color:#e0c47e; font-size:12px; min-width:36px; }
    .theater-topbar { padding:9px 10px; gap:7px; background:#050505; }
    .theater-topbar > div:first-child { min-width:0; }
    #nowPlaying { font-size:14px !important; }
    .player-stage { position:relative; background:#000 !important; }
    #video { background:#000 !important; object-fit:contain; }
    .video-fit-btn {
      position:absolute; z-index:5; top:9px; right:9px;
      border:1px solid rgba(220,190,120,.65); border-radius:8px;
      padding:7px 9px; background:rgba(0,0,0,.78); color:#f5f5f5;
      font-size:12px; cursor:pointer;
    }
    .theater-body { padding:10px; }
    .seasons-box { padding:10px; }
    @media(max-width:600px) {
      .theater-topbar { align-items:center; }
      .theater-topbar > div:first-child { flex:1 1 100%; }
      .theater-topbar > div:last-child { width:100%; justify-content:space-between; }
      .quality-control { margin-left:auto; }
      .brand-tag { display:none; }
    }
  
    /* AlameeereDrama requested layout */
    header { position:relative; top:auto; }
    .brand-name { display:flex; gap:0; direction:ltr; font-size:20px; font-weight:900; letter-spacing:.1px; }
    .brand-name span { color:#fff; }
    .brand-name b { color:#e50914; }
    .brand-tag { display:none !important; }
    .theater { scroll-margin-top:0; }
    .player-dock {
      position:sticky; top:0; z-index:120;
      background:#000; border-bottom:1px solid #332a1b;
      box-shadow:0 8px 24px rgba(0,0,0,.55);
    }
    .player-dock .theater-topbar { background:#000 !important; }
    .player-stage { background:#000 !important; }
    .player-icon-controls {
      position:absolute; z-index:8; top:9px; right:9px;
      display:flex; align-items:center; gap:5px;
      padding:4px; border-radius:22px;
      background:rgba(0,0,0,.72); border:1px solid rgba(198,164,90,.45);
      backdrop-filter:blur(5px);
    }
    .player-icon-btn {
      width:34px; height:34px; display:grid; place-items:center;
      border:0; border-radius:50%; color:#fff;
      background:rgba(35,35,35,.9); font-size:18px; cursor:pointer;
    }
    .player-icon-btn:active { background:#6e5427; }
    .actual-quality { min-width:35px; color:#e5c477; font-size:12px; text-align:center; }
    .quality-select-icon {
      width:26px; height:30px; padding:0; border:0; border-radius:50%;
      color:transparent; background:transparent; font-size:0; cursor:pointer;
      appearance:none; -webkit-appearance:none;
    }
    .quality-select-icon option { color:#fff; background:#111; font-size:13px; }
    .quality-select-icon:focus { width:90px; color:#fff; font-size:11px; border:1px solid #92743c; border-radius:8px; }
    .video-fit-btn { position:static !important; width:34px; height:34px; padding:0 !important; border:0 !important; border-radius:50% !important; font-size:18px !important; }
    .resume-modal {
      position:fixed; inset:0; z-index:1000; display:flex; align-items:center; justify-content:center;
      padding:20px; background:rgba(0,0,0,.78); backdrop-filter:blur(4px);
    }
    .resume-card {
      width:min(100%,360px); padding:22px; border-radius:15px;
      background:#151515; border:1px solid #9b7b3e; color:#fff; text-align:center;
      box-shadow:0 18px 55px rgba(0,0,0,.65);
    }
    .resume-card p { margin:12px 0 18px; color:#c9c9c9; font-size:14px; }
    .resume-actions { display:grid; grid-template-columns:1fr 1fr; gap:9px; }
    .resume-actions .btn { justify-content:center; min-height:44px; }
    @media(max-width:600px) {
      .player-dock .theater-topbar { padding:7px 9px; }
      .player-dock .theater-topbar > div:first-child { width:auto; flex:1; }
      .player-dock .theater-topbar > div:last-child { width:auto; }
      .player-icon-controls { top:7px; right:7px; }
      .resume-actions { grid-template-columns:1fr; }
    }

  
    .theater { overflow:visible; }
    .player-dock { width:100%; }
    .player-dock .player-stage { isolation:isolate; }
    @media (max-width:720px) {
      .player-dock { position:sticky; top:0; }
      .eps-cards { grid-template-columns:repeat(5,minmax(0,1fr)) !important; }
    }

  </style>
</head>
<body>
<header>
  <div class="brand">
    <span class="brand-name"><span>Alameeere</span><b>Drama</b></span>
  </div>
  <div class="type-tabs">
    <button class="btn active" id="tab-all" onclick="setType('all')">الكل</button>
    <button class="btn" id="tab-movie" onclick="setType('movie')">🎬 الأفلام</button>
    <button class="btn" id="tab-series" onclick="setType('series')">📺 المسلسلات</button>
  </div>
  <select id="catSelect" onchange="onCatChange()">
    <option value="">كل الأقسام</option>
  </select>
  <div class="search-box">
    <input id="searchInput" placeholder="ابحث بالعربية أو English عن الاسم أو جزء منه..." onkeydown="if(event.key==='Enter') doSearch()" />
    <button class="btn primary" onclick="doSearch()">🔍 بحث</button>
  </div>
</header>

<main>
  <div id="catBar" class="cat-bar"></div>

  <!-- Stable Theater Workspace -->
  <section id="theater" class="theater">
    <div class="player-dock">
    <div class="theater-topbar">
      <div>
        <strong id="nowPlaying" style="font-size:16px;color:#fff;">-</strong>
        <span id="streamInfo" style="font-size:12px;color:#c6a45a;margin-right:10px;"></span>
      </div>
      <div style="display:flex;gap:8px;align-items:center;">
        <button type="button" class="btn" onclick="closeTheater()" aria-label="إغلاق المشغل">✕</button>
      </div>
    </div>

    <div class="player-stage">
      <div class="player-icon-controls">
        <button type="button" class="player-icon-btn" id="qualityIconBtn" title="اختيار الجودة" aria-label="اختيار الجودة" onclick="toggleQualityMenu()">⚙</button>
        <strong id="actualQuality" class="actual-quality">—p</strong>
        <select id="qualitySelect" class="quality-select-icon" aria-label="الجودة"><option value="auto">تلقائي</option></select>
        <button type="button" class="player-icon-btn" id="videoFitBtn" title="قياس الفيديو" aria-label="تغيير قياس الفيديو" onclick="toggleVideoFit()">▣</button>
      </div>
      <video id="video" playsinline controls></video>
    </div>
    </div>

    <div class="theater-body">
      <!-- Season Strip + Episode Cards -->
      <div id="seasonsBox" class="seasons-box">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:10px;">
          <div>
            <strong id="seriesTitle" style="font-size:15px;color:#fff;"></strong>
            <span id="epCount" style="font-size:12px;color:#fca5a5;margin-right:6px;"></span>
          </div>
        </div>
        <div id="seasonStrip" class="season-strip"></div>
        <div id="epsCards" class="eps-cards"></div>
      </div>

    </div>
  </section>

  <div class="status-bar">
    <span id="status">⏳ جاري التحميل السريع...</span>
    <span style="color:#fca5a5;">واجهة مبسطة • أفلام ومسلسلات</span>
  </div>

  <div class="library-tools" aria-label="مكتبتي">
    <button class="btn active" id="view-all" onclick="switchLibraryView('all')">📚 الكل</button>
    <button class="btn" id="view-favorites" onclick="switchLibraryView('favorites')">❤️ المفضلة <span id="favCount">0</span></button>
    <button class="btn" id="view-history" onclick="switchLibraryView('history')">🕘 سجل المشاهدة</button>
    <button class="btn" id="clear-history" onclick="clearWatchHistory()" style="display:none">🗑️ مسح السجل</button>
  </div>
  <div id="grid" class="grid"></div>

  <div class="pager">
    <button class="btn" onclick="prevPage()">« السابق</button>
    <span id="pageInfo" style="font-size:13px;font-weight:700;">صفحة 1</span>
    <button class="btn primary" onclick="nextPage()">التالي »</button>
    <button class="btn green" onclick="loadMore()">⚡ تحميل المزيد بنفس الصفحة</button>
  </div>
</main>

<div id="resumeModal" class="resume-modal" style="display:none" role="dialog" aria-modal="true" aria-labelledby="resumeTitle">
  <div class="resume-card">
    <strong id="resumeTitle">متابعة المشاهدة</strong>
    <p id="resumeMessage">لديك مشاهدة سابقة لهذا العنوان.</p>
    <div class="resume-actions">
      <button type="button" class="btn primary" id="resumeContinue">▶ متابعة</button>
      <button type="button" class="btn" id="resumeRestart">↺ البدء من جديد</button>
    </div>
  </div>
</div>
<div id="toast" class="toast"></div>

<script src="https://cdn.jsdelivr.net/npm/hls.js@latest"></script>
<script src="https://cdn.plyr.io/3.7.8/plyr.polyfilled.js"></script>
<script>
let state = { page: 1, totalPages: 1, type: 'all', category: '', search: '', libraryView: 'all' };
const FAVORITES_KEY = 'hackers_iq_favorites_v1';
const HISTORY_KEY = 'hackers_iq_history_v1';
function readStore(key) { try { const v = JSON.parse(localStorage.getItem(key) || '[]'); return Array.isArray(v) ? v : []; } catch { return []; } }
function writeStore(key, value) { try { localStorage.setItem(key, JSON.stringify(value)); } catch { toast('مساحة التخزين ممتلئة؛ تعذر حفظ التغييرات'); } }
function itemKey(p) { return String(p.realid || p.id || p.series_slug || p.title || ''); }
function updateLibraryCounts() { document.getElementById('favCount').textContent = readStore(FAVORITES_KEY).length; }
function rememberHistory(p) { if (!p) return; const item = { id:p.id, realid:p.realid || p.id, title:p.title || 'بدون عنوان', thumbnail:p.thumbnail || '', year:p.year || '', is_series:!!p.is_series, series_slug:p.series_slug || '', season_slug:p.season_slug || '', watchedAt:Date.now() }; const key=itemKey(item); const list=readStore(HISTORY_KEY).filter(x=>itemKey(x)!==key); list.unshift(item); writeStore(HISTORY_KEY, list.slice(0,100)); }
function toggleFavorite(p, btn) { const list=readStore(FAVORITES_KEY), key=itemKey(p), exists=list.some(x=>itemKey(x)===key); const clean={id:p.id,realid:p.realid||p.id,title:p.title||'بدون عنوان',thumbnail:p.thumbnail||'',year:p.year||'',is_series:!!p.is_series,series_slug:p.series_slug||'',season_slug:p.season_slug||''}; const next=exists?list.filter(x=>itemKey(x)!==key):[clean,...list]; writeStore(FAVORITES_KEY,next); updateLibraryCounts(); if(btn){btn.classList.toggle('saved',!exists);btn.textContent=!exists?'♥':'♡';btn.setAttribute('aria-label',!exists?'إزالة من المفضلة':'إضافة للمفضلة');btn.title=!exists?'إزالة من المفضلة':'إضافة للمفضلة';} if(state.libraryView==='favorites' && exists) renderLibraryView(); toast(exists?'تمت الإزالة من المفضلة':'أضيف إلى المفضلة ❤️'); }
function renderLibraryView() { const items=state.libraryView==='favorites'?readStore(FAVORITES_KEY):readStore(HISTORY_KEY); renderPostCards(items,false); document.getElementById('status').textContent=state.libraryView==='favorites'?`❤️ ${items.length} عنصر في المفضلة`:`🕘 ${items.length} عنصر في سجل المشاهدة`; document.getElementById('pageInfo').textContent='مكتبتي'; document.getElementById('clear-history').style.display=state.libraryView==='history'?'inline-flex':'none'; }
function switchLibraryView(view) { state.libraryView=view; document.querySelectorAll('.library-tools .btn').forEach(b=>b.classList.remove('active')); const active=document.getElementById('view-'+view); if(active)active.classList.add('active'); document.querySelector('.pager').style.display=view==='all'?'flex':'none'; if(view==='all'){document.getElementById('clear-history').style.display='none';state.page=1;loadList();}else renderLibraryView(); }
function clearWatchHistory() { if(!confirm('هل تريد مسح سجل المشاهدة بالكامل؟'))return; writeStore(HISTORY_KEY,[]); renderLibraryView(); toast('تم مسح سجل المشاهدة'); }
let plyr = null, hls = null;

const RESUME_KEY = 'alameeere_drama_resume_v1';
let pendingResumeResolve = null;
function readResume(realid) {
  try { return Number(JSON.parse(localStorage.getItem(RESUME_KEY) || '{}')[String(realid)] || 0); }
  catch { return 0; }
}
function saveResume(realid, seconds) {
  if (!realid || !Number.isFinite(seconds) || seconds < 5) return;
  try {
    const all = JSON.parse(localStorage.getItem(RESUME_KEY) || '{}');
    all[String(realid)] = seconds;
    localStorage.setItem(RESUME_KEY, JSON.stringify(all));
  } catch {}
}
function chooseResume(realid, title) {
  const previous = readResume(realid);
  if (previous < 30) return Promise.resolve(0);
  document.getElementById('resumeMessage').textContent =
    `لديك مشاهدة سابقة عند ${formatPlaybackTime(previous)}. ماذا تريد؟`;
  const modal = document.getElementById('resumeModal');
  modal.style.display = 'flex';
  return new Promise(resolve => {
    pendingResumeResolve = resolve;
    document.getElementById('resumeContinue').onclick = () => {
      modal.style.display = 'none'; pendingResumeResolve = null; resolve(previous);
    };
    document.getElementById('resumeRestart').onclick = () => {
      modal.style.display = 'none'; pendingResumeResolve = null; resolve(0);
    };
  });
}
function formatPlaybackTime(seconds) {
  const n = Math.floor(seconds || 0), h = Math.floor(n/3600), m = Math.floor((n%3600)/60), s = n%60;
  return h ? `${h}:${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}` : `${m}:${String(s).padStart(2,'0')}`;
}
function toggleQualityMenu() {
  const select = document.getElementById('qualitySelect');
  if (!select || select.disabled) { toast('لا توجد جودات إضافية لهذا المصدر'); return; }
  select.focus();
  if (typeof select.showPicker === 'function') { try { select.showPicker(); } catch {} }
}
let currentExtractedLinks = [];
let currentEpisodes = [];

function toast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.style.display = 'block';
  clearTimeout(window.__tt);
  window.__tt = setTimeout(() => t.style.display = 'none', 2200);
}

async function copyVal(text, btn) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select();
      document.execCommand('copy'); ta.remove();
    }
    if (btn) {
      const old = btn.textContent;
      btn.classList.add('copied');
      btn.textContent = '✅ تم النسخ';
      setTimeout(() => { btn.classList.remove('copied'); btn.textContent = old; }, 1400);
    }
    toast('✅ تم نسخ الرابط بنجاح!');
  } catch {
    toast('❌ تعذر النسخ التلقائي');
  }
}

function copyAllLinks() {
  if (!currentExtractedLinks.length) return toast('لا توجد روابط مستخرجة حالياً');
  copyVal(currentExtractedLinks.map(x => `${x.label}: ${x.url}`).join('\n'), null);
}

async function copySeasonLinks() {
  if (!currentEpisodes.length) return;
  const btn = document.getElementById('copySeasonBtn');
  btn.disabled = true;
  btn.textContent = '⏳ جاري استخراج كل الحلقات...';
  try {
    const ids = currentEpisodes.map(e => e.realid || e.id).join(',');
    const res = await api('/api/bulk-streams?ids=' + encodeURIComponent(ids));
    const lines = res.map((x, idx) => {
      const ep = currentEpisodes[idx];
      return `${ep ? ep.title : x.realid} -> ${x.url || 'لا يوجد رابط'}`;
    });
    await copyVal(lines.join('\n'), btn);
    toast(`✅ تم نسخ روابط ${lines.length} حلقة دفعة واحدة!`);
  } finally {
    btn.disabled = false;
    btn.textContent = '📋 نسخ روابط كل حلقات الموسم';
  }
}

async function api(path) {
  const r = await fetch(path, { headers: { 'Accept': 'application/json' } });
  const type = r.headers.get('content-type') || '';
  if (!type.includes('application/json')) throw new Error(`استجابة غير متوقعة من الخادم (${r.status})`);
  const payload = await r.json();
  if (!r.ok || (payload && payload.error)) {
    const detail = payload && (payload.detail || payload.error);
    throw new Error(detail || `تعذر الاتصال بالخادم (${r.status})`);
  }
  return payload;
}

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, ch => ({
    '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
  }[ch]));
}

function posterUrl(raw) {
  return raw ? `/img-proxy?url=${encodeURIComponent(raw)}` : '';
}

function closeTheater() {
  if (hls) { hls.destroy(); hls = null; }
  const video = document.getElementById('video');
  if (video) { video.pause(); video.removeAttribute('src'); }
  document.getElementById('theater').style.display = 'none';
}

async function loadCategories() {
  try {
    const cats = await api('/api/categories');
    const sel = document.getElementById('catSelect');
    const bar = document.getElementById('catBar');
    bar.innerHTML = '';
    (cats || []).forEach(c => {
      const slug = c.slug || c.id || '';
      const name = c.name || c.title || slug;
      const opt = document.createElement('option');
      opt.value = slug; opt.textContent = name;
      sel.appendChild(opt);

      const pill = document.createElement('button');
      pill.className = 'cat-pill';
      pill.textContent = '📁 ' + name;
      pill.onclick = () => {
        bar.querySelectorAll('.cat-pill').forEach(x => x.classList.remove('active'));
        pill.classList.add('active');
        sel.value = slug;
        state.category = slug; state.search = ''; state.page = 1;
        loadList();
      };
      bar.appendChild(pill);
    });
  } catch (err) {
    document.getElementById('status').textContent = '⚠️ تعذر تحميل الأقسام حالياً';
  }
}

function setType(t) {
  state.libraryView = 'all';
  document.querySelectorAll('.library-tools .btn').forEach(b => b.classList.remove('active'));
  document.getElementById('view-all').classList.add('active');
  document.querySelector('.pager').style.display = 'flex';
  state.type = t; state.category = ''; state.search = ''; state.page = 1;
  document.getElementById('catSelect').value = '';
  document.getElementById('searchInput').value = '';
  document.querySelectorAll('.cat-pill').forEach(x => x.classList.remove('active'));
  ['all', 'movie', 'series'].forEach(k => document.getElementById('tab-' + k).classList.toggle('active', k === t));
  loadList();
}

function renderPostCards(posts, append=false) {
  const grid=document.getElementById('grid');
  if(!append) grid.innerHTML='';
  if(!posts.length && !append){grid.innerHTML='<div class="empty-state">لا توجد عناصر هنا حتى الآن.</div>';return;}
  const favorites=readStore(FAVORITES_KEY);
  posts.forEach(p=>{
    const card=document.createElement('div'); card.className='card';
    const imgSrc=posterUrl(p.thumbnail), title=escapeHtml(p.title||'بدون عنوان'), year=escapeHtml(p.year||'');
    const saved=favorites.some(x=>itemKey(x)===itemKey(p));
    card.innerHTML=`<div class="poster-box">${imgSrc?`<img src="${escapeHtml(imgSrc)}" loading="lazy" decoding="async" alt="${title}">`:`<div style="height:100%;display:flex;align-items:center;justify-content:center;color:#777;">🎬 لا توجد صورة</div>`}<button class="fav-btn ${saved?'saved':''}" type="button" aria-label="${saved?'إزالة من المفضلة':'إضافة للمفضلة'}" title="${saved?'إزالة من المفضلة':'إضافة للمفضلة'}">${saved?'♥':'♡'}</button><span class="card-badge ${p.is_series?'ser':''}">${p.is_series?'مسلسل':'فيلم'}</span>${year?`<span class="card-year">${year}</span>`:''}</div><div class="card-info"><div class="card-title">${title}</div></div>`;
    const image=card.querySelector('img'); if(image)image.addEventListener('error',()=>image.replaceWith(Object.assign(document.createElement('div'),{textContent:'🎬 لا توجد صورة',className:'image-fallback'})));
    card.onclick=()=>openItem(p); card.querySelector('.fav-btn').onclick=e=>{e.stopPropagation();toggleFavorite(p,e.currentTarget);}; grid.appendChild(card);
  });
}

let listRequestId = 0;
async function loadList(append = false) {
  if(state.libraryView!=='all'){renderLibraryView();return;}
  const requestId = ++listRequestId;
  const status = document.getElementById('status');
  const grid = document.getElementById('grid');
  status.textContent = '⏳ جاري تحميل القائمة...';
  if (!append) grid.innerHTML = '<div class="loading-state">⏳ لحظات... يتم تجهيز الأفلام والمسلسلات</div>';
  const qs = new URLSearchParams({ page: state.page, type: state.type });
  if (state.search) qs.set('search', state.search);
  else if (state.category) qs.set('category', state.category);

  try {
    const data = await api('/api/posts?' + qs.toString());
    if (requestId !== listRequestId) return; // تجاهل أي طلب قديم وصل متأخراً
    const posts = data.posts || [];
    state.totalPages = Number(data.total_pages || 1);
    document.getElementById('pageInfo').textContent = `صفحة ${state.page} من ${state.totalPages}`;
    renderPostCards(posts, append);
    status.textContent = `✅ المعروض: ${grid.querySelectorAll('.card').length} • الإجمالي: ${data.total || posts.length}`;
  } catch (err) {
    if (requestId !== listRequestId) return;
    if (!append) grid.innerHTML = '<div class="empty-state">تعذر تحميل المحتوى حالياً.<br>تحقق من اتصال الإنترنت ثم أعد المحاولة.</div>';
    status.textContent = '⚠️ ' + (err.message || 'حدث خطأ أثناء التحميل');
  }
}
function loadMore() {
  if (state.page < state.totalPages) { state.page++; loadList(true); }
  else toast('وصلت إلى نهاية القائمة');
}
function onCatChange() { state.libraryView='all'; document.querySelectorAll('.library-tools .btn').forEach(b=>b.classList.remove('active')); document.getElementById('view-all').classList.add('active'); document.querySelector('.pager').style.display='flex'; state.category = document.getElementById('catSelect').value; state.search = ''; state.page = 1; loadList(); }
function doSearch() { state.libraryView='all'; document.querySelectorAll('.library-tools .btn').forEach(b=>b.classList.remove('active')); document.getElementById('view-all').classList.add('active'); document.querySelector('.pager').style.display='flex'; state.search = document.getElementById('searchInput').value.trim(); state.page = 1; loadList(); }
let searchTimer = null;
document.getElementById('searchInput').addEventListener('input', () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    const value = document.getElementById('searchInput').value.trim();
    if (value.length >= 2 || value.length === 0) { state.search = value; state.page = 1; loadList(); }
  }, 500);
});
function prevPage() { if (state.page > 1) { state.page--; loadList(); window.scrollTo({top:0,behavior:'smooth'}); } }
function nextPage() { if (state.page < state.totalPages) { state.page++; loadList(); window.scrollTo({top:0,behavior:'smooth'}); } }

async function copyEpLink(realid, btn) {
  const old = btn.textContent;
  btn.textContent = '⏳...';
  try {
    const data = await api('/api/stream?realid=' + encodeURIComponent(realid));
    if (data && data.url) await copyVal(data.url, btn);
    else { toast('❌ لا يوجد رابط بث لهذه الحلقة'); btn.textContent = old; }
  } catch { btn.textContent = old; toast('❌ تعذر الاستخراج'); }
}

async function dlEpLink(realid, title) {
  toast('⏳ جاري تجهيز رابط التحميل...');
  try {
    const data = await api('/api/stream?realid=' + encodeURIComponent(realid));
    if (data && data.url) location.href = `/download?url=${encodeURIComponent(data.url)}&title=${encodeURIComponent(title)}`;
    else toast('❌ لا يوجد رابط تحميل');
  } catch { toast('❌ تعذر التحميل'); }
}

async function openItem(p) {
  rememberHistory(p);
  updateLibraryCounts();
  const theater = document.getElementById('theater');
  const sBox = document.getElementById('seasonsBox');
  const strip = document.getElementById('seasonStrip');
  const epsCards = document.getElementById('epsCards');
  const csb = document.getElementById('copySeasonBtn');

  theater.style.display = 'block';
  document.getElementById('nowPlaying').textContent = p.title;
  document.getElementById('streamInfo').textContent = '⏳ جاري التحميل...';
  window.scrollTo({ top: 0, behavior: 'smooth' });

  let det;
  try { det = await api('/api/detail?id=' + encodeURIComponent(p.id)); }
  catch (err) { document.getElementById('streamInfo').textContent = '⚠️ تعذر تحميل التفاصيل. حاول مرة أخرى.'; return; }
  const post = det.post || p;
  let seasons = det.seasons || [];
  if (!seasons.length && (post.season_slug || p.season_slug)) {
    seasons = [{ slug: post.season_slug || p.season_slug, name: 'الموسم الحالي' }];
  }

  if (seasons.length) {
    sBox.style.display = 'block';
    document.getElementById('seriesTitle').textContent = post.title || p.title;
    strip.innerHTML = '';
    epsCards.innerHTML = '';
    if (csb) csb.style.display = 'none';

    if (seasons.length > 1 && (post.series_slug || p.series_slug)) {
      const rootSlug = post.series_slug || p.series_slug;
      const allTab = document.createElement('button');
      allTab.className = 'season-tab';
      allTab.textContent = `📁 كل المواسم (${seasons.length})`;
      allTab.onclick = () => {
        strip.querySelectorAll('.season-tab').forEach(x => x.classList.remove('active'));
        allTab.classList.add('active');
        loadAllSeasonsEpisodes(rootSlug);
      };
      strip.appendChild(allTab);
    }

    seasons.forEach((s, idx) => {
      const sSlug = s.slug || s.season_slug || '';
      const sName = s.title || s.name || sSlug;
      const tab = document.createElement('button');
      tab.className = 'season-tab' + (idx === 0 ? ' active' : '');
      tab.textContent = '📁 ' + sName;
      tab.onclick = () => {
        strip.querySelectorAll('.season-tab').forEach(x => x.classList.remove('active'));
        tab.classList.add('active');
        loadEpisodes(sSlug);
      };
      strip.appendChild(tab);
    });

    await loadEpisodes(seasons[0].slug || seasons[0].season_slug);
  } else {
    sBox.style.display = 'none';
    await playStream(post.realid || post.id, post.title);
  }
}

async function loadAllSeasonsEpisodes(seriesSlug) {
  const epsCards = document.getElementById('epsCards');
  epsCards.innerHTML = '<span style="color:#94a3b8;font-size:13px;">⏳ جاري سحب كل المواسم والحلقات...</span>';
  try { const eps = await api('/api/all-seasons-episodes?series_slug=' + encodeURIComponent(seriesSlug)); renderEpisodesCards(eps || []); }
  catch (err) { epsCards.innerHTML = `<div class="empty-state">تعذر تحميل الحلقات.<br><small>${escapeHtml(err.message || 'خطأ غير معروف')}</small></div>`; }
}

async function loadEpisodes(slug) {
  const epsCards = document.getElementById('epsCards');
  epsCards.innerHTML = '<span style="color:#94a3b8;font-size:13px;">⏳ جاري سحب كارتات الحلقات...</span>';
  try { const eps = await api('/api/episodes?season_slug=' + encodeURIComponent(slug)); renderEpisodesCards(eps || []); }
  catch (err) { epsCards.innerHTML = `<div class="empty-state">تعذر تحميل الحلقات.<br><small>${escapeHtml(err.message || 'خطأ غير معروف')}</small></div>`; }
}

function renderEpisodesCards(eps) {
  const epsCards = document.getElementById('epsCards');
  const csb = document.getElementById('copySeasonBtn');
  currentEpisodes = eps || [];
  document.getElementById('epCount').textContent = `(${currentEpisodes.length} حلقة)`;
  if (csb) csb.style.display = 'none';
  epsCards.innerHTML = '';

  currentEpisodes.forEach((ep, idx) => {
    const rid = ep.realid || ep.id;
    const episodeNumber = (ep.meta && ep.meta.number) ? ep.meta.number : (idx + 1);
    const epTitle = ep.title || `الحلقة ${episodeNumber}`;
    const card = document.createElement('button');
    card.type = 'button';
    card.className = 'ep-card' + (idx === 0 ? ' active' : '');
    card.textContent = String(episodeNumber);
    card.title = epTitle;
    card.setAttribute('aria-label', `تشغيل الحلقة ${episodeNumber}: ${epTitle}`);
    const selectAndPlay = () => {
      epsCards.querySelectorAll('.ep-card').forEach(x => x.classList.remove('active'));
      card.classList.add('active');
      playStream(rid, epTitle);
    };
    card.onclick = selectAndPlay;
    epsCards.appendChild(card);
  });

  if (currentEpisodes.length) {
    playStream(currentEpisodes[0].realid || currentEpisodes[0].id, currentEpisodes[0].title);
  }
}

async function playStream(realid, title) {
  rememberHistory({id:realid,realid,title,thumbnail:'',is_series:true});
  updateLibraryCounts();
  document.getElementById('nowPlaying').textContent = title;
  document.getElementById('streamInfo').textContent = '⏳ جاري استخراج الروابط...';
  let data;
  try { data = await api('/api/stream?realid=' + encodeURIComponent(realid)); }
  catch (err) { document.getElementById('streamInfo').textContent = '⚠️ تعذر استخراج رابط التشغيل. حاول مرة أخرى.'; return; }
  const ua = data.user_agent || '';
  const sources = [];
  const extracted = [];
  const addSource = (url, label) => {
    if (!url) return;
    const isHls = /\.m3u8(?:$|[?#])/i.test(url);
    const prox = `/proxy?url=${encodeURIComponent(url)}&ua=${encodeURIComponent(ua)}`;
    sources.push({label, url, proxied:prox, type:isHls ? 'hls' : 'file'});
    extracted.push({label, url});
  };
  addSource(data.url, 'تلقائي');
  (data.download_links_list || []).forEach(dl => addSource(dl.url || dl.link || '', dl.quality || dl.label || 'مصدر إضافي'));
  currentExtractedLinks = extracted;
  renderLinksBox(extracted, title);
  if (!sources.length) {
    document.getElementById('streamInfo').textContent = '❌ لا توجد مصادر بث متاحة.';
    return;
  }
  const select = document.getElementById('qualitySelect');
  select.innerHTML = '';
  sources.forEach((src, i) => {
    const option = document.createElement('option');
    option.value = String(i);
    option.textContent = i === 0 ? 'تلقائي' : src.label;
    select.appendChild(option);
  });
  select.disabled = sources.length < 2;
  select.onchange = () => startVideo(sources[Number(select.value)]);
  select.value = '0';
  const resumeAt = await chooseResume(realid, title);
  startVideo(sources[0], resumeAt, realid);
}

function renderLinksBox(links, titleNow) {
  const box = document.getElementById('linksContainer');
  // The copy/download links panel was intentionally removed from the UI.
  // Do not let its missing container interrupt episode playback.
  if (!box) return;
  box.innerHTML = '';
  if (!links.length) {
    box.innerHTML = '<div style="color:#94a3b8;font-size:13px;">لا توجد روابط متاحة.</div>';
    return;
  }
  links.forEach(item => {
    const row = document.createElement('div');
    row.className = 'link-row';
    const safeUrl = item.url.replace(/"/g, '&quot;');
    const dlUrl = item.url.startsWith('/') ? item.url : `/download?url=${encodeURIComponent(item.url)}&title=${encodeURIComponent(titleNow || 'video')}`;
    row.innerHTML = `
      <div class="link-label" title="${escapeHtml(item.label)}">${escapeHtml(item.label)}</div>
      <input class="link-input" type="text" readonly value="${safeUrl}" onclick="this.select()" />
      <button type="button" class="copy-btn">📋 نسخ الرابط</button>
      <a class="dl-btn" href="${dlUrl}">⬇️ تحميل</a>
    `;
    row.querySelector('.copy-btn').onclick = function() { copyVal(item.url, this); };
    box.appendChild(row);
  });
}

let videoFitMode = 0;
function toggleVideoFit() {
  const video = document.getElementById('video');
  const btn = document.getElementById('videoFitBtn');
  const modes = [
    { fit: 'contain', label: 'احتواء' },
    { fit: 'cover', label: 'ملء الشاشة' },
    { fit: 'fill', label: 'تمديد' }
  ];
  videoFitMode = (videoFitMode + 1) % modes.length;
  video.style.objectFit = modes[videoFitMode].fit;
  btn.textContent = '▣';
  btn.title = `قياس الفيديو: ${modes[videoFitMode].label}`;
}

function startVideo(src, resumeAt = 0, resumeId = '') {
  const video = document.getElementById('video');
  const select = document.getElementById('qualitySelect');
  const actual = document.getElementById('actualQuality');
  document.getElementById('streamInfo').textContent = `▶ ${src.label}`;
  if (hls) { hls.destroy(); hls = null; }
  video.pause();
  video.removeAttribute('src');
  video.load();
  select.innerHTML = '<option value="auto">تلقائي</option>';
  select.value = 'auto';
  select.onchange = null;
  actual.textContent = '—p';
  video.style.objectFit = 'contain';
  videoFitMode = 0;
  document.getElementById('videoFitBtn').textContent = '▣';
  document.getElementById('videoFitBtn').title = 'قياس الفيديو: احتواء';

  let resumeApplied = false;
  video.onloadedmetadata = () => {
    if (video.videoHeight > 0) actual.textContent = `${video.videoHeight}p`;
    if (!resumeApplied && resumeAt > 0 && Number.isFinite(video.duration) && resumeAt < video.duration - 8) {
      video.currentTime = resumeAt;
      resumeApplied = true;
    }
  };
  video.ontimeupdate = () => {
    if (resumeId && video.currentTime > 5) {
      if (Number.isFinite(video.duration) && video.duration - video.currentTime < 45) {
        try {
          const all = JSON.parse(localStorage.getItem(RESUME_KEY) || '{}');
          delete all[String(resumeId)];
          localStorage.setItem(RESUME_KEY, JSON.stringify(all));
        } catch {}
      } else saveResume(resumeId, video.currentTime);
    }
  };
  video.onerror = () => {
    const err = video.error;
    document.getElementById('streamInfo').textContent =
      err ? `تعذر تشغيل المصدر (خطأ ${err.code})` : 'تعذر تشغيل هذا المصدر';
  };

  if (src.type === 'hls' && window.Hls && Hls.isSupported()) {
    hls = new Hls({
      enableWorker: true,
      capLevelToPlayerSize: false,
      startLevel: 0,
      autoStartLoad: true
    });
    const active = hls;
    active.loadSource(src.proxied);
    active.attachMedia(video);

    active.on(Hls.Events.MANIFEST_PARSED, () => {
      const levels = active.levels || [];
      const entries = levels
        .map((level, index) => ({ index, height: Number(level.height || 0), bitrate: Number(level.bitrate || 0) }))
        .filter(x => x.height > 0)
        .sort((a, b) => a.height - b.height || a.bitrate - b.bitrate);

      select.innerHTML = '<option value="auto">تلقائي</option>';
      const seen = new Set();
      entries.forEach(item => {
        if (seen.has(item.height)) return;
        seen.add(item.height);
        const opt = document.createElement('option');
        opt.value = String(item.index);
        opt.textContent = `${item.height}p`;
        select.appendChild(opt);
      });

      if (entries.length) {
        const lowest = entries[0];
        active.currentLevel = lowest.index;
        select.value = String(lowest.index);
        actual.textContent = `${lowest.height}p`;
        select.onchange = () => {
          active.currentLevel = select.value === 'auto' ? -1 : Number(select.value);
        };
      } else {
        actual.textContent = video.videoHeight ? `${video.videoHeight}p` : '—p';
      }
      video.play().catch(() => {
        document.getElementById('streamInfo').textContent = 'اضغط تشغيل لبدء الفيديو';
      });
    });

    active.on(Hls.Events.LEVEL_SWITCHED, (_e, info) => {
      const level = active.levels[info.level];
      if (level && level.height) actual.textContent = `${level.height}p`;
    });
    active.on(Hls.Events.ERROR, (_e, info) => {
      if (info.fatal) document.getElementById('streamInfo').textContent =
        'فشل تحميل البث؛ تحقق من الرابط أو صلاحية المصدر';
    });
  } else if (src.type === 'hls' && video.canPlayType('application/vnd.apple.mpegurl')) {
    video.src = src.proxied;
    video.play().catch(() => {
      document.getElementById('streamInfo').textContent = 'اضغط تشغيل لبدء الفيديو';
    });
  } else {
    video.src = src.proxied;
    video.play().catch(() => {
      document.getElementById('streamInfo').textContent = 'اضغط تشغيل لبدء الفيديو';
    });
  }
}

updateLibraryCounts();
loadCategories().then(loadList);
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTTP Server Handler
# ---------------------------------------------------------------------------
class HackersIQHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/":
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        try:
            if parsed.path == "/api/categories":
                return self._send_json(api_get({"action": "categories"}))

            if parsed.path == "/api/posts":
                ui_page = max(1, int(qs.get("page", ["1"])[0]))
                mtype = qs.get("type", ["all"])[0]
                cat = qs.get("category", [""])[0].strip()
                search = qs.get("search", [""])[0].strip()
                return self._send_json(fetch_bulk_posts(mtype, cat, search, ui_page))

            if parsed.path == "/api/detail":
                pid = qs.get("id", [""])[0]
                data = api_get({"action": "posts", "id": pid}, use_cache=False)
                arr = response_posts(data)
                direct = data if isinstance(data, dict) and (data.get("id") or data.get("realid")) else {}
                source_post = arr[0] if arr else direct
                post = normalize_post(source_post) if source_post else {}
                seasons = []
                series_slug = post.get("series_slug") or post.get("meta", {}).get("series_slug") or ""
                if series_slug:
                    season_data = api_get({"action": "seasons", "series_slug": series_slug}, use_cache=False)
                    if isinstance(season_data, list):
                        seasons = season_data
                    elif isinstance(season_data, dict):
                        seasons = season_data.get("seasons") or season_data.get("data") or []
                return self._send_json({"post": post, "seasons": seasons if isinstance(seasons, list) else []})

            if parsed.path == "/api/episodes":
                slug = qs.get("season_slug", [""])[0].strip()
                try:
                    return self._send_json(fetch_season_episodes(slug))
                except Exception as exc:
                    return self._send_json({"error": "تعذر جلب حلقات الموسم", "detail": str(exc)}, 502)

            if parsed.path == "/api/all-seasons-episodes":
                series_slug = qs.get("series_slug", [""])[0]
                if not series_slug:
                    return self._send_json({"error": "رابط المسلسل غير موجود"}, 400)
                seasons_data = api_get({"action": "seasons", "series_slug": series_slug}, use_cache=False)
                seasons = seasons_data if isinstance(seasons_data, list) else (seasons_data.get("seasons") or seasons_data.get("data") or [] if isinstance(seasons_data, dict) else [])

                def fetch_season_all(s_obj: dict):
                    s_slug = s_obj.get("slug") or s_obj.get("season_slug") or ""
                    s_name = s_obj.get("name") or s_obj.get("title") or s_slug
                    if not s_slug:
                        return []
                    eps = fetch_season_episodes(s_slug)
                    for e in eps:
                        e["season_label"] = s_name
                    return eps

                all_eps: list[dict] = []
                with ThreadPoolExecutor(max_workers=8) as pool:
                    for chunk in pool.map(fetch_season_all, seasons):
                        all_eps.extend(chunk)
                return self._send_json(all_eps)

            if parsed.path == "/api/stream":
                rid = qs.get("realid", [""])[0]
                return self._send_json(api_get({"action": "stream", "realid": rid}, use_cache=False))

            if parsed.path == "/api/bulk-streams":
                ids = [x.strip() for x in qs.get("ids", [""])[0].split(",") if x.strip()][:50]

                def fetch_s(rid: str):
                    try:
                        d = api_get({"action": "stream", "realid": rid}, use_cache=False)
                        return {"realid": rid, "url": d.get("url", "")}
                    except Exception:
                        return {"realid": rid, "url": ""}

                with ThreadPoolExecutor(max_workers=8) as pool:
                    out = list(pool.map(fetch_s, ids))
                return self._send_json(out)

            if parsed.path == "/img-proxy":
                target = qs.get("url", [""])[0]
                try:
                    target = validate_public_http_url(target)
                except ValueError as exc:
                    self.send_error(400, str(exc))
                    return
                cached_img = cache_get(f"img:{target}")
                if cached_img is not None:
                    ctype, data = cached_img
                else:
                    req = urllib.request.Request(target, headers={"User-Agent": API_HEADERS["User-Agent"]})
                    with urllib.request.urlopen(req, timeout=10, context=SSL_CTX) as resp:
                        ctype = resp.headers.get("Content-Type", "image/jpeg")
                        data = resp.read()
                    cache_set(f"img:{target}", (ctype, data))
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "public, max-age=86400")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if parsed.path == "/download":
                target = qs.get("url", [""])[0]
                title = qs.get("title", ["video"])[0]
                ua = qs.get("ua", [""])[0] or API_HEADERS["User-Agent"]
                try:
                    target = validate_public_http_url(target)
                except ValueError as exc:
                    self.send_error(400, str(exc))
                    return
                safe_name = "".join(ch if ch.isalnum() or ch in " _-" else "_" for ch in title).strip()[:60] or "video"
                ext = ".m3u8" if ".m3u8" in target.lower() else ".mp4"
                req = urllib.request.Request(target, headers={"User-Agent": ua})
                with urllib.request.urlopen(req, timeout=30, context=SSL_CTX) as resp:
                    self.send_response(200)
                    self.send_header("Content-Type", resp.headers.get("Content-Type", "application/octet-stream"))
                    if resp.headers.get("Content-Length"):
                        self.send_header("Content-Length", resp.headers.get("Content-Length"))
                    self.send_header("Content-Disposition", f'attachment; filename="{safe_name}{ext}"')
                    self.end_headers()
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                return

            if parsed.path == "/proxy":
                target = qs.get("url", [""])[0]
                ua = qs.get("ua", [""])[0] or API_HEADERS["User-Agent"]
                try:
                    target = validate_public_http_url(target)
                except ValueError as exc:
                    self.send_error(400, str(exc))
                    return
                headers = {"User-Agent": ua}
                if "Range" in self.headers:
                    headers["Range"] = self.headers["Range"]
                req = urllib.request.Request(target, headers=headers)
                with urllib.request.urlopen(req, timeout=25, context=SSL_CTX) as resp:
                    ctype = resp.headers.get("Content-Type", "application/octet-stream")
                    if "mpegurl" in ctype.lower() or ".m3u8" in target.lower():
                        text = resp.read().decode("utf-8", errors="ignore")
                        rewritten = []
                        def proxy_url(raw_url: str) -> str:
                            absolute = urllib.parse.urljoin(target, raw_url.strip())
                            return (f"/proxy?url={urllib.parse.quote(absolute, safe='')}"
                                    f"&ua={urllib.parse.quote(ua, safe='')}")

                        for line in text.splitlines():
                            stripped = line.strip()
                            if stripped and not stripped.startswith("#"):
                                rewritten.append(proxy_url(stripped))
                            elif stripped.startswith("#") and 'URI="' in stripped.upper():
                                # Rewrite key/map/iframe URI attributes as well as
                                # ordinary segment lines (AES keys, init maps, etc.).
                                rewritten.append(re.sub(
                                    r'URI="([^"]+)"',
                                    lambda m: 'URI="' + proxy_url(m.group(1)) + '"',
                                    line, flags=re.IGNORECASE
                                ))
                            else:
                                rewritten.append(line)
                        out = "\n".join(rewritten).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                        self.send_header("Content-Length", str(len(out)))
                        self.end_headers()
                        self.wfile.write(out)
                        return

                    self.send_response(resp.status)
                    for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                        v = resp.headers.get(h)
                        if v:
                            self.send_header(h, v)
                    self.end_headers()
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                return

        except urllib.error.HTTPError as e:
            self.send_error(e.code, str(e))
            return
        except Exception as e:
            self._send_json({"error": str(e)}, 500)
            return

        self.send_error(404)


if __name__ == "__main__":
    threading.Thread(target=warmup_cache, daemon=True).start()
    print("=" * 54)
    print("  دراما الاميري — منصة الأفلام والمسلسلات")
    print(f"  Server listening on {HOST}:{PORT}")
    print("  لا يحتاج تثبيت أي مكتبات خارجية")
    print("=" * 54)
    ThreadingHTTPServer((HOST, PORT), HackersIQHandler).serve_forever()
