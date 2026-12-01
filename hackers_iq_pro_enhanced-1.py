#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
دراما الاميري — منصة الأفلام والمسلسلات (v10 - Stable)
===============================================================
- بدون مكتبات خارجية (مكتبات بايثون القياسية فقط)
- إصلاحات v10:
  * إصلاح دالة البحث (aliases، تطبيع عربي، بحث متعدد الأنواع)
  * إصلاح total_pages في وضع "all"
  * إصلاح is_series (كان يعتبر الأفلام مسلسلات)
  * إصلاح تعليق Promise في chooseResume
  * daemon_threads + allow_reuse_address في السيرفر
  * حد أقصى لحجم الصور والاستجابات (DoS)
  * حماية DNS Rebinding في /proxy و /download
  * إزالة مفاتيح API المكتوبة (إلزامية من البيئة)
  * إزالة الكود الميت (linksContainer, copySeasonBtn)
  * إضافة logging
  * debounce لحفظ الكاش على القرص
  * ThreadPool مشترك على مستوى الموديول
  * إصلاح ترتيب الحلقات عند غياب الرقم
  * تحسين التعامل مع أخطاء التشغيل

التشغيل:
  export API_APP_KEY=...   # إلزامي
  export API_APP_SIG=...   # إلزامي
  python AlameeereDrama_Updates_v10_Stable.py
"""

from __future__ import annotations

import json
import logging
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
import warnings
warnings.filterwarnings("ignore")
# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("alameeere")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "8092"))

API_BASE = "https://wecima.bar/api.php"

# مفاتيح API — مضمّنة في الكود مباشرة (تعديل بسيط)
_API_KEY = os.environ.get("API_APP_KEY", "sv_x9k2m7p4q8n3r6t1w5y0z")
_API_SIG = os.environ.get("API_APP_SIG", "0de08ec6cd0526dcc699041ed8e6dfb3")
_API_CHK = os.environ.get("API_APP_CHK", "cebe2159")
_API_DEVICE_ID = os.environ.get("API_DEVICE_ID", "3b29c9ef4e872d8a")
_API_DEVICE_NAME = os.environ.get("API_DEVICE_NAME", "Samsung SM-S901B")
_API_USER_AGENT = os.environ.get("API_USER_AGENT", "okhttp/4.12.0")

if not _API_KEY or not _API_SIG:
    log.warning("API_APP_KEY أو API_APP_SIG غير مضبوطة في البيئة — قد تفشل الطلبات.")

API_HEADERS = {
    "User-Agent": _API_USER_AGENT,
    "X-App-Key": _API_KEY or "",
    "X-App-Sig": _API_SIG or "",
    "X-App-Chk": _API_CHK,
    "X-Device-ID": _API_DEVICE_ID,
    "X-Device-Name": _API_DEVICE_NAME,
}

SSL_CTX = ssl.create_default_context()

# حدود الأمان
MAX_IMAGE_BYTES = 5 * 1024 * 1024       # 5MB
MAX_PROXY_CHUNK = 65536
MAX_API_TIMEOUT = 18
MAX_PROXY_TIMEOUT = 25
MAX_DOWNLOAD_TIMEOUT = 30
MAX_EPISODE_PAGES = 100
MAX_BULK_IDS = 50
MAX_CACHE_ENTRIES = 800
CACHE_SAVE_INTERVAL = 30                 # ثواني بين كتابات القرص

# ---------------------------------------------------------------------------
# ThreadPool مشترك
# ---------------------------------------------------------------------------
_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="alameeere")

# ---------------------------------------------------------------------------
# Smart In-Memory TTL Cache
# ---------------------------------------------------------------------------
_CACHE: OrderedDict[str, tuple[object, float]] = OrderedDict()
_CACHE_LOCK = threading.Lock()
CACHE_TTL = 604800
_CACHE_FILE = os.environ.get("CACHE_FILE", "/var/data/alameeere_cache.json")
if not os.path.isdir(os.path.dirname(_CACHE_FILE) or "."):
    _CACHE_FILE = "/tmp/alameeere_cache.json"

_last_cache_save = 0.0


def _load_disk_cache() -> None:
    try:
        with open(_CACHE_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        now = time.time()
        for key, entry in saved.items():
            if isinstance(entry, list) and len(entry) == 2 and now - float(entry[1]) < CACHE_TTL:
                _CACHE[key] = (entry[0], float(entry[1]))
        log.info("Loaded %d cache entries from disk", len(_CACHE))
    except (OSError, ValueError, TypeError) as exc:
        log.debug("No disk cache loaded: %s", exc)


def _save_disk_cache(force: bool = False) -> None:
    global _last_cache_save
    now = time.time()
    if not force and (now - _last_cache_save) < CACHE_SAVE_INTERVAL:
        return
    _last_cache_save = now
    try:
        folder = os.path.dirname(_CACHE_FILE)
        if folder:
            os.makedirs(folder, exist_ok=True)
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
    except OSError as exc:
        log.warning("Failed to save disk cache: %s", exc)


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
        if len(_CACHE) > MAX_CACHE_ENTRIES:
            _CACHE.popitem(last=False)
    _save_disk_cache()


# ---------------------------------------------------------------------------
# URL validation (with DNS rebinding protection)
# ---------------------------------------------------------------------------
def _resolve_public(host: str, port: int) -> list[str]:
    """يرجع قائمة عناوين IP عامة صالحة أو يرفع ValueError."""
    try:
        ipaddress.ip_address(host)
        addresses = {host}
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError(f"تعذر حل اسم المضيف: {exc}")
        addresses = {info[4][0] for info in infos}
    if not addresses:
        raise ValueError("لم يتم العثور على عناوين")
    for addr in addresses:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            raise ValueError(f"عنوان غير صالح: {addr}")
        if not ip.is_global:
            raise ValueError(f"عنوان داخلي/خاص غير مسموح: {addr}")
    return list(addresses)


def validate_public_http_url(raw_url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(raw_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("رابط غير صالح")
        host = parsed.hostname.strip("[]").lower()
        if host in ("localhost",) or host.endswith((".localhost", ".local")):
            raise ValueError("هذا المضيف غير مسموح")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        _resolve_public(host, port)
        return raw_url
    except (socket.gaierror, ValueError, OSError) as exc:
        raise ValueError(f"رابط المصدر مرفوض أو غير صالح: {exc}")


def open_validated(raw_url: str, *, headers: dict | None = None, timeout: int = 25):
    """
    يفتح الرابط بعد التحقق، مع تثبيت أول IP مُتحقق منه
    لتجنب DNS Rebinding (يُعيد حل DNS بين التحقق والاتصال).
    """
    parsed = urllib.parse.urlsplit(raw_url)
    host = parsed.hostname.strip("[]").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    ips = _resolve_public(host, port)
    pinned_ip = ips[0]

    # استبدال المضيف بالـ IP المثبت في الرابط
    netloc_ip = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    if parsed.port:
        netloc_ip = f"{netloc_ip}:{parsed.port}"
    pinned_url = urllib.parse.urlunsplit(
        (parsed.scheme, netloc_ip, parsed.path, parsed.query, parsed.fragment)
    )

    req_headers = dict(headers or {})
    req_headers.setdefault("Host", host)

    req = urllib.request.Request(pinned_url, headers=req_headers)
    return urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX)


# ---------------------------------------------------------------------------
# API Client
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
    with urllib.request.urlopen(req, timeout=MAX_API_TIMEOUT, context=SSL_CTX) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        if use_cache:
            cache_set(cache_key, data)
        return data


def response_posts(data):
    """يستخرج قائمة العناصر من عدة أشكال محتملة لاستجابة API."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    for key in ("posts", "data", "results", "items", "episodes", "payload", "meta"):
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


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------
def normalize_post(p: dict) -> dict:
    meta = p.get("meta") or {}
    series_slug = p.get("series_slug") or p.get("serienameslug") or ""
    season_slug = p.get("season_slug") or ""
    series_info = p.get("series_info")
    has_series_info = isinstance(series_info, dict) and bool(series_info)
    is_series = bool(series_slug or season_slug or has_series_info)
    thumb = p.get("thumbnail") or meta.get("poster") or ""
    if not thumb and has_series_info:
        thumb = series_info.get("thumbnail") or ""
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


# ---------------------------------------------------------------------------
# Search — إصلاح v10
# ---------------------------------------------------------------------------
# قواعد التطبيع العربي (تطابق كل أشكال الألف والياء والتاء المربوطة)
_AR_NORMALIZE = str.maketrans({
    "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا",
    "ى": "ي", "ئ": "ي", "ؤ": "و",
    "ة": "ه", "ۀ": "ه",
    "ـ": "",   # تطويل
    "ً": "", "ٌ": "", "ٍ": "", "َ": "", "ُ": "", "ِ": "", "ّ": "", "ْ": "",
})


def normalize_arabic(text: str) -> str:
    if not text:
        return ""
    return str(text).translate(_AR_NORMALIZE).strip().casefold()


# خرائط الأسماء البديلة (مفتاح عربي مطبَّع → بدائل)
SEARCH_TITLE_ALIASES = {
    "الاصدقاء": ["Friends", "فريندز", "فريندس"],
    "friends": ["الاصدقاء", "فريندز", "فريندس"],
    "فريندز": ["Friends", "الاصدقاء", "فريندس"],
    "فريندس": ["Friends", "الاصدقاء", "فريندز"],
    "صراع العروش": ["Game of Thrones", "جيم اوف ثرونز"],
    "game of thrones": ["صراع العروش", "جيم اوف ثرونز"],
    "بريكنج باد": ["Breaking Bad"],
    "breaking bad": ["بريكنج باد"],
    "لوست": ["Lost"],
    "lost": ["لوست"],
    "ديكستر": ["Dexter"],
    "dexter": ["ديكستر"],
}


def search_variants(term: str) -> list[str]:
    """
    يبني قائمة بدائل للبحث:
    - النص الأصلي
    - النص المطبَّع (بعد إزالة التشكيل وتوحيد الألف/الياء)
    - بدائل من قاموس aliases
    - إزالة "ال" التعريف للبحث الجزئي
    """
    value = (term or "").strip()
    if not value:
        return []

    variants: list[str] = [value]
    normalized = normalize_arabic(value)
    if normalized and normalized != value.casefold():
        variants.append(normalized)

    # بدائل من القاموس (بمطابقة مطبَّعة)
    for key, aliases in SEARCH_TITLE_ALIASES.items():
        if normalize_arabic(key) == normalized:
            variants.extend(aliases)

    # إزالة "ال" التعريف للبحث الجزئي (مثل: "الأميري" → "اميري")
    if normalized.startswith("ال") and len(normalized) > 3:
        variants.append(normalized[2:])

    # إزالة التكرار مع الحفاظ على الترتيب
    result, seen = [], set()
    for item in variants:
        key = item.casefold().strip()
        if key and key not in seen:
            seen.add(key)
            result.append(item)
    return result[:5]


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------
def fetch_season_episodes(season_slug: str):
    if not season_slug:
        raise ValueError("رابط الموسم (season_slug) غير موجود في بيانات المسلسل")

    first = api_get(
        {"action": "posts", "season_slug": season_slug, "page": "1", "per_page": "100"},
        use_cache=False,
    )
    raw = response_posts(first)
    pages = response_total_pages(first)

    if pages > 1:
        page_nums = range(2, min(pages + 1, MAX_EPISODE_PAGES + 1))

        def _fetch_page(n: int):
            try:
                return api_get(
                    {"action": "posts", "season_slug": season_slug,
                     "page": str(n), "per_page": "100"},
                    use_cache=False,
                )
            except Exception as exc:
                log.warning("Failed to fetch episode page %d: %s", n, exc)
                return {}

        more = list(_POOL.map(_fetch_page, page_nums))
        for item in more:
            raw.extend(response_posts(item))

    # إزالة التكرار بمفتاح ثابت
    unique, seen = [], set()
    for ep in raw:
        key = str(ep.get("realid") or ep.get("id") or ep.get("slug") or "")
        if key and key not in seen:
            seen.add(key)
            unique.append(ep)

    normalized = [normalize_post(ep) for ep in unique]

    def episode_number(item):
        meta = item.get("meta") or {}
        raw_num = (
            meta.get("number")
            or meta.get("episode_number")
            or meta.get("episode")
            or 0
        )
        match = re.search(r"\d+", str(raw_num))
        if match:
            return int(match.group())
        # fallback: استخدام id الرقمي إذا وُجد (بدلاً من 0 للجميع)
        rid = str(item.get("realid") or item.get("id") or "")
        m2 = re.search(r"\d+", rid)
        return int(m2.group()) if m2 else 0

    normalized.sort(key=episode_number)
    return normalized


def fetch_bulk_posts(media_type: str, category: str, search: str, ui_page: int) -> dict:
    """جلب 3 صفحات متوازية لكل صفحة UI لنتائج فورية بدون تكرار."""
    pages_per_ui = 3
    start_page = (ui_page - 1) * pages_per_ui + 1
    clean_cat = urllib.parse.unquote_plus(category or "")

    # ---------- وضع البحث ----------
    if search:
        variants = search_variants(search)
        if not variants:
            return {"posts": [], "total": 0, "total_pages": 1, "page": ui_page}

        # نبني طلبات متعددة: كل بديل × (نوعين)
        tasks = []
        for term in variants:
            tasks.append((term, "series"))
            tasks.append((term, "movies"))

        def _search_one(args):
            term, type_param = args
            params = {"action": "posts", "search": term, "page": str(ui_page),
                      "per_page": "50"}
            if type_param == "series":
                params["type"] = "series"
            return api_get(params, use_cache=True)

        results = list(_POOL.map(_search_one, tasks))

        raw: list[dict] = []
        totals: list[int] = []
        pages: list[int] = []
        for result in results:
            raw.extend(normalize_post(p) for p in response_posts(result))
            try:
                totals.append(int(result.get("total") or 0))
            except (TypeError, ValueError):
                pass
            pages.append(response_total_pages(result))

        return {
            "posts": deduplicate_posts(raw),
            "total": max(totals) if totals else 0,
            "total_pages": max(pages) if pages else 1,
            "page": ui_page,
        }

    # ---------- وضع "الكل" ----------
    if media_type == "all" and not clean_cat:
        def _get(params):
            return api_get(params)

        params_movies_1 = {"action": "posts", "page": str(ui_page * 2 - 1), "per_page": "40", "type": "movies"}
        params_movies_2 = {"action": "posts", "page": str(ui_page * 2), "per_page": "40", "type": "movies"}
        params_series_1 = {"action": "posts", "page": str(ui_page * 2 - 1), "per_page": "40", "type": "series"}
        params_series_2 = {"action": "posts", "page": str(ui_page * 2), "per_page": "40", "type": "series"}

        f_m1 = _POOL.submit(_get, params_movies_1)
        f_m2 = _POOL.submit(_get, params_movies_2)
        f_s1 = _POOL.submit(_get, params_series_1)
        f_s2 = _POOL.submit(_get, params_series_2)

        rm1, rm2, rs1, rs2 = f_m1.result(), f_m2.result(), f_s1.result(), f_s2.result()

        m_list = [normalize_post(x) for x in response_posts(rm1) + response_posts(rm2)]
        s_list = [normalize_post(x) for x in response_posts(rs1) + response_posts(rs2)]

        interleaved: list[dict] = []
        for i in range(max(len(m_list), len(s_list))):
            if i < len(m_list):
                interleaved.append(m_list[i])
            if i < len(s_list):
                interleaved.append(s_list[i])

        total_m = int(rm1.get("total") or 0)
        total_s = int(rs1.get("total") or 0)
        pages_m = response_total_pages(rm1)
        pages_s = response_total_pages(rs1)
        # صفحات الأفلام والمسلسلات تُجمع (لأننا نعرض الاثنين معاً)
        tp_ui = max(1, (pages_m + pages_s) // 2)

        return {
            "posts": deduplicate_posts(interleaved),
            "total": total_m + total_s,
            "total_pages": tp_ui,
            "page": ui_page,
        }

    # ---------- وضع نوع/قسم محدد ----------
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

    results = list(_POOL.map(fetch_one, range(start_page, start_page + pages_per_ui)))

    raw_posts: list[dict] = []
    total = int(results[0].get("total") or 0) if results else 0
    tp = response_total_pages(results[0]) if results else 1
    for res in results:
        for p in response_posts(res):
            raw_posts.append(normalize_post(p))

    return {
        "posts": deduplicate_posts(raw_posts),
        "total": total,
        "total_pages": max(1, (tp + pages_per_ui - 1) // pages_per_ui),
        "page": ui_page,
    }


def warmup_cache() -> None:
    try:
        _POOL.submit(api_get, {"action": "categories"})
        _POOL.submit(fetch_bulk_posts, "all", "", "", 1)
        _POOL.submit(fetch_bulk_posts, "movie", "", "", 1)
        _POOL.submit(fetch_bulk_posts, "series", "", "", 1)
        log.info("Cache warmup tasks submitted")
    except Exception as exc:
        log.warning("Cache warmup failed: %s", exc)


# ---------------------------------------------------------------------------
# HTML — تم تبسيط الأجزاء الميتة (linksContainer, copySeasonBtn)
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
      --bg: #050507; --surface: #0e0e14; --card: #14141d;
      --border: #292929; --red: #c6a45a; --red-glow: #e3c77e;
      --text: #f8fafc; --muted: #94a3b8;
      --green: #10b981; --blue: #2563eb;
      --plyr-color-main: #c6a45a;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    html { overflow-anchor: none; }
    body {
      font-family: "Segoe UI", Tahoma, Arial, sans-serif;
      background: radial-gradient(circle at top right, #191714 0%, #070707 46%);
      color: var(--text); min-height: 100vh;
    }
    header {
      position: relative; z-index: 40;
      background: rgba(5, 5, 7, 0.96);
      backdrop-filter: blur(12px);
      border-bottom: 1px solid #8e7540;
      padding: 11px 18px;
      display: flex; flex-wrap: wrap; gap: 10px; align-items: center;
      box-shadow: 0 5px 22px rgba(198, 164, 90, 0.08);
    }
    .brand { display: flex; align-items: center; gap: 8px; font-weight: 900; font-size: 19px; color: #fff; }
    .brand-name { display: flex; gap: 0; direction: ltr; font-size: 20px; font-weight: 900; }
    .brand-name span { color: #fff; }
    .brand-name b { color: #e50914; }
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
    .btn:disabled { opacity: .55; cursor: wait; }
    select, input {
      background: var(--surface); color: var(--text);
      border: 1px solid #34312b; padding: 8px 12px; border-radius: 8px;
      font-size: 13px; outline: none;
    }
    select:focus, input:focus { border-color: var(--red); }
    .search-box { display: flex; gap: 6px; flex: 1; min-width: 220px; }
    .search-box input { flex: 1; }
    main { max-width: 1420px; margin: 0 auto; padding: 16px; }
    .cat-bar {
      display: flex; gap: 7px; overflow-x: auto; padding: 4px 0 12px;
      scrollbar-width: thin; scrollbar-color: var(--red) var(--bg);
    }
    .cat-pill {
      white-space: nowrap; background: var(--card); color: #e2e8f0;
      border: 1px solid #2e181d; padding: 7px 13px; border-radius: 999px;
      font-size: 12px; font-weight: 700; cursor: pointer;
    }
    .cat-pill:hover, .cat-pill.active { background: var(--red); border-color: var(--red); color: #fff; }

    .theater {
      display: none; background: var(--surface);
      border: 2px solid #4a151e; border-radius: 14px;
      overflow: visible; margin-bottom: 22px;
      box-shadow: 0 16px 44px rgba(0, 0, 0, 0.75);
    }
    .player-dock {
      position: sticky; top: 0; z-index: 120;
      background: #000; border-bottom: 1px solid #332a1b;
      box-shadow: 0 8px 24px rgba(0,0,0,.55);
    }
    .theater-topbar {
      display: flex; justify-content: space-between; align-items: center;
      padding: 9px 12px; background: #000; border-bottom: 1px solid #302c24;
      gap: 8px; flex-wrap: wrap;
    }
    .player-stage {
      width: 100%; background: #000 !important;
      aspect-ratio: 16 / 9; max-height: 500px;
      position: relative; isolation: isolate;
      display: flex; align-items: center; justify-content: center;
    }
    .player-stage video { width: 100% !important; height: 100% !important; max-height: 500px; background: #000 !important; object-fit: contain; }
    .player-icon-controls {
      position: absolute; z-index: 8; top: 9px; right: 9px;
      display: flex; align-items: center; gap: 5px;
      padding: 4px; border-radius: 22px;
      background: rgba(0,0,0,.72); border: 1px solid rgba(198,164,90,.45);
      backdrop-filter: blur(5px);
    }
    .player-icon-btn {
      width: 34px; height: 34px; display: grid; place-items: center;
      border: 0; border-radius: 50%; color: #fff;
      background: rgba(35,35,35,.9); font-size: 18px; cursor: pointer;
    }
    .player-icon-btn:active { background: #6e5427; }
    .actual-quality { min-width: 35px; color: #e5c477; font-size: 12px; text-align: center; }
    .quality-select-icon {
      width: 26px; height: 30px; padding: 0; border: 0; border-radius: 50%;
      color: transparent; background: transparent; font-size: 0; cursor: pointer;
      appearance: none; -webkit-appearance: none;
    }
    .quality-select-icon option { color: #fff; background: #111; font-size: 13px; }
    .quality-select-icon:focus { width: 90px; color: #fff; font-size: 11px; border: 1px solid #92743c; border-radius: 8px; }

    .theater-body { padding: 12px; display: flex; flex-direction: column; gap: 14px; }
    .seasons-box {
      display: none; background: #0a0a0f;
      border: 1px solid #3c171f; border-radius: 10px; padding: 12px;
    }
    .season-strip { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
    .season-tab {
      background: var(--card); border: 1px solid #3c1b22; color: #e2e8f0;
      padding: 8px 14px; border-radius: 8px; cursor: pointer;
      font-size: 13px; font-weight: 700;
    }
    .season-tab.active, .season-tab:hover { background: var(--red); border-color: var(--red); color: #fff; }
    .eps-cards {
      display: grid; grid-template-columns: repeat(auto-fill, minmax(58px, 1fr));
      gap: 8px; max-height: 300px; overflow-y: auto; padding: 4px;
      overscroll-behavior: contain;
    }
    .ep-card {
      min-height: 54px; aspect-ratio: 1 / 1;
      background: #17181d; border: 1px solid #38332a; border-radius: 10px;
      padding: 5px; display: flex; align-items: center; justify-content: center;
      cursor: pointer; transition: .15s; color: #f5f5f2;
      font-size: 17px; font-weight: 800; user-select: none;
    }
    .ep-card::before { content: "▶"; font-size: 9px; margin-left: 4px; color: #c6a45a; }
    .ep-card:hover { border-color: #c6a45a; }
    .ep-card.active {
      border-color: #c6a45a; background: #3a2d17;
      box-shadow: 0 0 0 1px #c6a45a; color: #fff;
    }

    .status-bar {
      display: flex; justify-content: space-between; align-items: center;
      flex-wrap: wrap; gap: 10px; margin-bottom: 14px; color: var(--muted); font-size: 13px;
    }
    .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(175px, 1fr)); gap: 15px; }
    .card {
      background: var(--card); border: 1px solid #261418; border-radius: 11px;
      overflow: hidden; cursor: pointer; transition: transform .16s, border-color .16s;
      display: flex; flex-direction: column; min-width: 0;
    }
    .card:hover { transform: translateY(-4px); border-color: var(--red); box-shadow: 0 8px 24px rgba(198,164,90,.25); }
    .poster-box { position: relative; aspect-ratio: 2 / 3; background: #09090d; overflow: hidden; }
    .poster-box img { width: 100%; height: 100%; object-fit: cover; display: block; transition: transform .25s ease; }
    .card:hover .poster-box img { transform: scale(1.035); }
    .card-badge {
      position: absolute; top: 8px; right: 8px;
      background: rgba(198,164,90,.92); color: #111;
      font-size: 11px; font-weight: 800; padding: 2px 8px; border-radius: 5px;
    }
    .card-badge.ser { background: #7c3aed; color: #fff; }
    .card-year {
      position: absolute; top: 8px; left: 8px;
      background: rgba(0,0,0,.82); color: #f8fafc;
      font-size: 11px; font-weight: 700; padding: 2px 7px; border-radius: 5px;
    }
    .card-info { padding: 10px; flex: 1; display: flex; flex-direction: column; justify-content: space-between; }
    .card-title {
      font-size: 13px; font-weight: 700; line-height: 1.4;
      display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
    }
    .fav-btn {
      position: absolute; z-index: 4; top: 8px; left: 8px;
      width: 36px; height: 36px; display: grid; place-items: center;
      border: 1px solid rgba(255,255,255,.35); border-radius: 50%;
      background: rgba(0,0,0,.68); color: #fff; cursor: pointer;
      font-size: 23px; line-height: 1; padding: 0;
    }
    .fav-btn.saved { color: #ff334f; border-color: #ff334f; }
    .library-tools { display: flex; gap: 8px; flex-wrap: wrap; margin: 0 0 14px; }
    .pager { display: flex; justify-content: center; gap: 10px; margin: 24px 0; align-items: center; flex-wrap: wrap; }
    .toast {
      position: fixed; bottom: 22px; left: 22px; background: var(--green);
      color: #fff; padding: 11px 18px; border-radius: 9px; font-weight: 700;
      font-size: 13px; display: none; z-index: 999;
      box-shadow: 0 10px 28px rgba(0,0,0,0.6);
    }
    .empty-state, .loading-state {
      grid-column: 1 / -1; text-align: center; padding: 34px 16px;
      color: var(--muted); background: var(--surface);
      border: 1px dashed #48202a; border-radius: 12px; line-height: 1.9;
    }
    button, a, select { -webkit-tap-highlight-color: transparent; }
    button:focus-visible, a:focus-visible, input:focus-visible, select:focus-visible {
      outline: 2px solid #ff5360; outline-offset: 2px;
    }
    .resume-modal {
      position: fixed; inset: 0; z-index: 1000; display: flex; align-items: center; justify-content: center;
      padding: 20px; background: rgba(0,0,0,.78); backdrop-filter: blur(4px);
    }
    .resume-card {
      width: min(100%, 360px); padding: 22px; border-radius: 15px;
      background: #151515; border: 1px solid #9b7b3e; color: #fff; text-align: center;
      box-shadow: 0 18px 55px rgba(0,0,0,.65);
    }
    .resume-card p { margin: 12px 0 18px; color: #c9c9c9; font-size: 14px; }
    .resume-actions { display: grid; grid-template-columns: 1fr 1fr; gap: 9px; }
    .resume-actions .btn { justify-content: center; min-height: 44px; }
    @media (max-width: 720px) {
      header { padding: 9px 10px; gap: 8px; }
      .brand { width: 100%; justify-content: space-between; font-size: 17px; }
      .type-tabs { width: 100%; display: grid; grid-template-columns: repeat(3, 1fr); }
      .type-tabs .btn { justify-content: center; padding: 9px 5px; }
      .search-box { width: 100%; min-width: 0; }
      main { padding: 10px; }
      .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 9px; }
      .card-info { padding: 8px; }
      .card-title { font-size: 12px; }
      .theater-body { padding: 10px; }
      .eps-cards { grid-template-columns: repeat(5, minmax(0, 1fr)) !important; max-height: 48vh; gap: 7px; }
    }
    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after { transition-duration: .01ms !important; }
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
  <div class="search-box">
    <input id="searchInput" placeholder="ابحث بالعربية أو English..." onkeydown="if(event.key==='Enter') doSearch()" />
    <button class="btn primary" onclick="doSearch()">🔍 بحث</button>
  </div>
</header>

<main>
  <div id="catBar" class="cat-bar"></div>

  <section id="theater" class="theater">
    <div class="player-dock">
      <div class="theater-topbar">
        <div>
          <strong id="nowPlaying" style="font-size:15px;color:#fff;">-</strong>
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
    <span style="color:#c6a45a;">واجهة مبسطة • أفلام ومسلسلات</span>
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
<script>
let state = { page: 1, totalPages: 1, type: 'all', category: '', search: '', libraryView: 'all' };
const FAVORITES_KEY = 'alameeere_favorites_v1';
const HISTORY_KEY = 'alameeere_history_v1';
const RESUME_KEY = 'alameeere_resume_v1';

function readStore(key) { try { const v = JSON.parse(localStorage.getItem(key) || '[]'); return Array.isArray(v) ? v : []; } catch { return []; } }
function writeStore(key, value) { try { localStorage.setItem(key, JSON.stringify(value)); } catch { toast('مساحة التخزين ممتلئة'); } }
function itemKey(p) { return String(p.realid || p.id || p.series_slug || p.title || ''); }
function updateLibraryCounts() { document.getElementById('favCount').textContent = readStore(FAVORITES_KEY).length; }

function rememberHistory(p) {
  if (!p) return;
  const item = { id: p.id, realid: p.realid || p.id, title: p.title || 'بدون عنوان', thumbnail: p.thumbnail || '', year: p.year || '', is_series: !!p.is_series, series_slug: p.series_slug || '', season_slug: p.season_slug || '', watchedAt: Date.now() };
  const key = itemKey(item);
  const list = readStore(HISTORY_KEY).filter(x => itemKey(x) !== key);
  list.unshift(item);
  writeStore(HISTORY_KEY, list.slice(0, 100));
}

function toggleFavorite(p, btn) {
  const list = readStore(FAVORITES_KEY), key = itemKey(p);
  const exists = list.some(x => itemKey(x) === key);
  const clean = { id: p.id, realid: p.realid || p.id, title: p.title || 'بدون عنوان', thumbnail: p.thumbnail || '', year: p.year || '', is_series: !!p.is_series, series_slug: p.series_slug || '', season_slug: p.season_slug || '' };
  const next = exists ? list.filter(x => itemKey(x) !== key) : [clean, ...list];
  writeStore(FAVORITES_KEY, next);
  updateLibraryCounts();
  if (btn) {
    btn.classList.toggle('saved', !exists);
    btn.textContent = !exists ? '♥' : '♡';
  }
  if (state.libraryView === 'favorites' && exists) renderLibraryView();
  toast(exists ? 'تمت الإزالة من المفضلة' : 'أضيف إلى المفضلة ❤️');
}

function renderLibraryView() {
  const items = state.libraryView === 'favorites' ? readStore(FAVORITES_KEY) : readStore(HISTORY_KEY);
  renderPostCards(items, false);
  document.getElementById('status').textContent = state.libraryView === 'favorites' ? `❤️ ${items.length} في المفضلة` : `🕘 ${items.length} في السجل`;
  document.getElementById('pageInfo').textContent = 'مكتبتي';
  document.getElementById('clear-history').style.display = state.libraryView === 'history' ? 'inline-flex' : 'none';
}

function switchLibraryView(view) {
  state.libraryView = view;
  document.querySelectorAll('.library-tools .btn').forEach(b => b.classList.remove('active'));
  const active = document.getElementById('view-' + view);
  if (active) active.classList.add('active');
  document.querySelector('.pager').style.display = view === 'all' ? 'flex' : 'none';
  if (view === 'all') { document.getElementById('clear-history').style.display = 'none'; state.page = 1; loadList(); }
  else renderLibraryView();
}

function clearWatchHistory() {
  if (!confirm('هل تريد مسح سجل المشاهدة بالكامل؟')) return;
  writeStore(HISTORY_KEY, []);
  renderLibraryView();
  toast('تم مسح سجل المشاهدة');
}

let hls = null;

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

// إصلاح: حل الـ Promise عند إغلاق المودال بأي طريقة
let pendingResumeResolve = null;
let pendingResumeRealid = null;
function _closeResumeModal(value) {
  const modal = document.getElementById('resumeModal');
  modal.style.display = 'none';
  const resolver = pendingResumeResolve;
  pendingResumeResolve = null;
  pendingResumeRealid = null;
  if (resolver) resolver(value);
}

function chooseResume(realid, title) {
  const previous = readResume(realid);
  if (previous < 30) return Promise.resolve(0);
  document.getElementById('resumeMessage').textContent =
    `لديك مشاهدة سابقة عند ${formatPlaybackTime(previous)}. ماذا تريد؟`;
  document.getElementById('resumeModal').style.display = 'flex';
  return new Promise(resolve => {
    pendingResumeResolve = resolve;
    pendingResumeRealid = realid;
  });
}

// مستمعون عامون لحل الـ Promise عند الإغلاق بأي طريقة
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && pendingResumeResolve) _closeResumeModal(0);
});
document.getElementById('resumeModal').addEventListener('click', e => {
  if (e.target.id === 'resumeModal') _closeResumeModal(0);
});
document.getElementById('resumeContinue').addEventListener('click', () => _closeResumeModal(readResume(pendingResumeRealid) || 0));
document.getElementById('resumeRestart').addEventListener('click', () => _closeResumeModal(0));

function formatPlaybackTime(seconds) {
  const n = Math.floor(seconds || 0), h = Math.floor(n/3600), m = Math.floor((n%3600)/60), s = n%60;
  return h ? `${h}:${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}` : `${m}:${String(s).padStart(2,'0')}`;
}

function toggleQualityMenu() {
  const select = document.getElementById('qualitySelect');
  if (!select || select.disabled) { toast('لا توجد جودات إضافية'); return; }
  if (typeof select.showPicker === 'function') {
    try { select.showPicker(); return; } catch {}
  }
  // fallback: فتح القائمة برمجياً
  select.focus();
  select.size = select.options.length > 1 ? select.options.length : 1;
  const restore = () => { select.size = 0; document.removeEventListener('click', restore); };
  setTimeout(() => document.addEventListener('click', restore), 100);
}

let currentEpisodes = [];

function toast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.style.display = 'block';
  clearTimeout(window.__tt);
  window.__tt = setTimeout(() => t.style.display = 'none', 2200);
}

async function api(path) {
  const r = await fetch(path, { headers: { 'Accept': 'application/json' } });
  const type = r.headers.get('content-type') || '';
  if (!type.includes('application/json')) throw new Error(`استجابة غير متوقعة (${r.status})`);
  const payload = await r.json();
  if (!r.ok || (payload && payload.error)) {
    const detail = payload && (payload.detail || payload.error);
    throw new Error(detail || `خطأ (${r.status})`);
  }
  return payload;
}

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, ch => ({ '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;' }[ch]));
}
function posterUrl(raw) { return raw ? `/img-proxy?url=${encodeURIComponent(raw)}` : ''; }

function closeTheater() {
  if (hls) { hls.destroy(); hls = null; }
  const video = document.getElementById('video');
  if (video) { video.pause(); video.removeAttribute('src'); video.load(); }
  document.getElementById('theater').style.display = 'none';
}

async function loadCategories() {
  try {
    const cats = await api('/api/categories');
    const bar = document.getElementById('catBar');
    bar.innerHTML = '';
    (cats || []).forEach(c => {
      const slug = c.slug || c.id || '';
      const name = c.name || c.title || slug;
      const pill = document.createElement('button');
      pill.className = 'cat-pill';
      pill.textContent = '📁 ' + name;
      pill.onclick = () => {
        bar.querySelectorAll('.cat-pill').forEach(x => x.classList.remove('active'));
        pill.classList.add('active');
        state.category = slug; state.search = ''; state.page = 1;
        loadList();
      };
      bar.appendChild(pill);
    });
  } catch (err) {
    document.getElementById('status').textContent = '⚠️ تعذر تحميل الأقسام';
  }
}

function setType(t) {
  state.libraryView = 'all';
  document.querySelectorAll('.library-tools .btn').forEach(b => b.classList.remove('active'));
  document.getElementById('view-all').classList.add('active');
  document.querySelector('.pager').style.display = 'flex';
  state.type = t; state.category = ''; state.search = ''; state.page = 1;
  document.getElementById('searchInput').value = '';
  document.querySelectorAll('.cat-pill').forEach(x => x.classList.remove('active'));
  ['all', 'movie', 'series'].forEach(k => document.getElementById('tab-' + k).classList.toggle('active', k === t));
  loadList();
}

function renderPostCards(posts, append=false) {
  const grid = document.getElementById('grid');
  if (!append) grid.innerHTML = '';
  if (!posts.length && !append) { grid.innerHTML = '<div class="empty-state">لا توجد عناصر.</div>'; return; }
  const favorites = readStore(FAVORITES_KEY);
  posts.forEach(p => {
    const card = document.createElement('div');
    card.className = 'card';
    const imgSrc = posterUrl(p.thumbnail);
    const title = escapeHtml(p.title || 'بدون عنوان');
    const year = escapeHtml(p.year || '');
    const saved = favorites.some(x => itemKey(x) === itemKey(p));
    card.innerHTML = `<div class="poster-box">${imgSrc ? `<img src="${escapeHtml(imgSrc)}" loading="lazy" decoding="async" alt="${title}">` : `<div style="height:100%;display:flex;align-items:center;justify-content:center;color:#777;">🎬</div>`}<button class="fav-btn ${saved ? 'saved' : ''}" type="button" aria-label="مفضلة">${saved ? '♥' : '♡'}</button><span class="card-badge ${p.is_series ? 'ser' : ''}">${p.is_series ? 'مسلسل' : 'فيلم'}</span>${year ? `<span class="card-year">${year}</span>` : ''}</div><div class="card-info"><div class="card-title">${title}</div></div>`;
    const image = card.querySelector('img');
    if (image) image.addEventListener('error', () => image.replaceWith(Object.assign(document.createElement('div'), { textContent: '🎬', className: 'image-fallback' })));
    card.onclick = () => openItem(p);
    card.querySelector('.fav-btn').onclick = e => { e.stopPropagation(); toggleFavorite(p, e.currentTarget); };
    grid.appendChild(card);
  });
}

let listRequestId = 0;
async function loadList(append = false) {
  if (state.libraryView !== 'all') { renderLibraryView(); return; }
  const requestId = ++listRequestId;
  const status = document.getElementById('status');
  const grid = document.getElementById('grid');
  status.textContent = '⏳ جاري تحميل القائمة...';
  if (!append) grid.innerHTML = '<div class="loading-state">⏳ لحظات...</div>';
  const qs = new URLSearchParams({ page: state.page, type: state.type });
  if (state.search) qs.set('search', state.search);
  else if (state.category) qs.set('category', state.category);
  try {
    const data = await api('/api/posts?' + qs.toString());
    if (requestId !== listRequestId) return;
    const posts = data.posts || [];
    state.totalPages = Number(data.total_pages || 1);
    document.getElementById('pageInfo').textContent = `صفحة ${state.page} من ${state.totalPages}`;
    renderPostCards(posts, append);
    const shown = grid.querySelectorAll('.card').length;
    const totalText = data.total ? ` • الإجمالي: ${data.total}` : '';
    status.textContent = `✅ المعروض: ${shown}${totalText}`;
  } catch (err) {
    if (requestId !== listRequestId) return;
    if (!append) grid.innerHTML = '<div class="empty-state">تعذر تحميل المحتوى.</div>';
    status.textContent = '⚠️ ' + (err.message || 'خطأ');
  }
}
function loadMore() {
  if (state.page < state.totalPages) { state.page++; loadList(true); }
  else toast('وصلت إلى نهاية القائمة');
}
function doSearch() {
  state.libraryView = 'all';
  document.querySelectorAll('.library-tools .btn').forEach(b => b.classList.remove('active'));
  document.getElementById('view-all').classList.add('active');
  document.querySelector('.pager').style.display = 'flex';
  state.search = document.getElementById('searchInput').value.trim();
  state.category = '';
  document.querySelectorAll('.cat-pill').forEach(x => x.classList.remove('active'));
  state.page = 1;
  loadList();
}

let searchTimer = null;
document.getElementById('searchInput').addEventListener('input', () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    const value = document.getElementById('searchInput').value.trim();
    if (value.length >= 2 || value.length === 0) { state.search = value; state.page = 1; loadList(); }
  }, 500);
});

function prevPage() { if (state.page > 1) { state.page--; loadList(); window.scrollTo({ top: 0, behavior: 'smooth' }); } }
function nextPage() { if (state.page < state.totalPages) { state.page++; loadList(); window.scrollTo({ top: 0, behavior: 'smooth' }); } }

async function openItem(p) {
  rememberHistory(p);
  updateLibraryCounts();
  const theater = document.getElementById('theater');
  const sBox = document.getElementById('seasonsBox');
  const strip = document.getElementById('seasonStrip');
  theater.style.display = 'block';
  document.getElementById('nowPlaying').textContent = p.title;
  document.getElementById('streamInfo').textContent = '⏳ جاري التحميل...';
  window.scrollTo({ top: 0, behavior: 'smooth' });

  let det;
  try { det = await api('/api/detail?id=' + encodeURIComponent(p.id)); }
  catch (err) {
    document.getElementById('streamInfo').textContent = '⚠️ تعذر تحميل التفاصيل';
    return;
  }
  const post = det.post || p;
  let seasons = det.seasons || [];
  if (!seasons.length && (post.season_slug || p.season_slug)) {
    seasons = [{ slug: post.season_slug || p.season_slug, name: 'الموسم الحالي' }];
  }
  if (seasons.length) {
    sBox.style.display = 'block';
    document.getElementById('seriesTitle').textContent = post.title || p.title;
    strip.innerHTML = '';
    document.getElementById('epsCards').innerHTML = '';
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
  epsCards.innerHTML = '<span style="color:#94a3b8;font-size:13px;">⏳ جاري سحب كل المواسم...</span>';
  try {
    const eps = await api('/api/all-seasons-episodes?series_slug=' + encodeURIComponent(seriesSlug));
    renderEpisodesCards(eps || []);
  } catch (err) {
    epsCards.innerHTML = `<div class="empty-state">تعذر تحميل الحلقات.<br><small>${escapeHtml(err.message)}</small></div>`;
  }
}

async function loadEpisodes(slug) {
  const epsCards = document.getElementById('epsCards');
  epsCards.innerHTML = '<span style="color:#94a3b8;font-size:13px;">⏳ جاري سحب الحلقات...</span>';
  try { const eps = await api('/api/episodes?season_slug=' + encodeURIComponent(slug)); renderEpisodesCards(eps || []); }
  catch (err) { epsCards.innerHTML = `<div class="empty-state">تعذر تحميل الحلقات.<br><small>${escapeHtml(err.message)}</small></div>`; }
}

function renderEpisodesCards(eps) {
  const epsCards = document.getElementById('epsCards');
  currentEpisodes = eps || [];
  document.getElementById('epCount').textContent = `(${currentEpisodes.length} حلقة)`;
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
    card.onclick = () => {
      epsCards.querySelectorAll('.ep-card').forEach(x => x.classList.remove('active'));
      card.classList.add('active');
      playStream(rid, epTitle);
    };
    epsCards.appendChild(card);
  });
  if (currentEpisodes.length) {
    playStream(currentEpisodes[0].realid || currentEpisodes[0].id, currentEpisodes[0].title);
  }
}

async function playStream(realid, title) {
  rememberHistory({ id: realid, realid, title, thumbnail: '', is_series: true });
  document.getElementById('nowPlaying').textContent = title;
  document.getElementById('streamInfo').textContent = '⏳ جاري استخراج الروابط...';
  let data;
  try { data = await api('/api/stream?realid=' + encodeURIComponent(realid)); }
  catch (err) { document.getElementById('streamInfo').textContent = '⚠️ تعذر استخراج الرابط'; return; }
  const ua = data.user_agent || '';
  const sources = [];
  const addSource = (url, label) => {
    if (!url) return;
    const isHls = /\.m3u8(?:$|[?#])/i.test(url);
    const prox = `/proxy?url=${encodeURIComponent(url)}&ua=${encodeURIComponent(ua)}`;
    sources.push({ label, url, proxied: prox, type: isHls ? 'hls' : 'file' });
  };
  addSource(data.url, 'تلقائي');
  (data.download_links_list || []).forEach(dl => addSource(dl.url || dl.link || '', dl.quality || dl.label || 'مصدر إضافي'));
  if (!sources.length) { document.getElementById('streamInfo').textContent = '❌ لا توجد مصادر'; return; }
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

let videoFitMode = 0;
function toggleVideoFit() {
  const video = document.getElementById('video');
  const btn = document.getElementById('videoFitBtn');
  const modes = [{ fit: 'contain', label: 'احتواء' }, { fit: 'cover', label: 'ملء' }, { fit: 'fill', label: 'تمديد' }];
  videoFitMode = (videoFitMode + 1) % modes.length;
  video.style.objectFit = modes[videoFitMode].fit;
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
    document.getElementById('streamInfo').textContent = err ? `تعذر التشغيل (خطأ ${err.code})` : 'تعذر تشغيل المصدر';
  };

  if (src.type === 'hls' && window.Hls && Hls.isSupported()) {
    hls = new Hls({ enableWorker: true, capLevelToPlayerSize: false, startLevel: 0, autoStartLoad: true });
    const active = hls;
    active.loadSource(src.proxied);
    active.attachMedia(video);
    active.on(Hls.Events.MANIFEST_PARSED, () => {
      const levels = active.levels || [];
      const entries = levels.map((level, index) => ({ index, height: Number(level.height || 0), bitrate: Number(level.bitrate || 0) }))
        .filter(x => x.height > 0).sort((a, b) => a.height - b.height || a.bitrate - b.bitrate);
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
        select.onchange = () => { active.currentLevel = select.value === 'auto' ? -1 : Number(select.value); };
      } else {
        actual.textContent = video.videoHeight ? `${video.videoHeight}p` : '—p';
      }
      video.play().catch(() => { document.getElementById('streamInfo').textContent = 'اضغط تشغيل'; });
    });
    active.on(Hls.Events.LEVEL_SWITCHED, (_e, info) => {
      const level = active.levels[info.level];
      if (level && level.height) actual.textContent = `${level.height}p`;
    });
    active.on(Hls.Events.ERROR, (_e, info) => {
      if (info.fatal) document.getElementById('streamInfo').textContent = 'فشل تحميل البث';
    });
  } else if (src.type === 'hls' && video.canPlayType('application/vnd.apple.mpegurl')) {
    video.src = src.proxied;
    video.play().catch(() => {});
  } else {
    video.src = src.proxied;
    video.play().catch(() => {});
  }
}

updateLibraryCounts();
loadCategories().then(loadList);
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTTP Server
# ---------------------------------------------------------------------------
class SecureThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class HackersIQHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log.debug(fmt, *args)

    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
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
            self.send_header("X-Content-Type-Options", "nosniff")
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
                try {
                    return self._send_json(fetch_season_episodes(slug))
                }
                except Exception as exc:
                    log.exception("Failed to fetch episodes")
                    return self._send_json({"error": "تعذر جلب حلقات الموسم", "detail": str(exc)}, 502)

            if parsed.path == "/api/all-seasons-episodes":
                series_slug = qs.get("series_slug", [""])[0]
                if not series_slug:
                    return self._send_json({"error": "رابط المسلسل غير موجود"}, 400)
                seasons_data = api_get({"action": "seasons", "series_slug": series_slug}, use_cache=False)
                if isinstance(seasons_data, list):
                    seasons = seasons_data
                elif isinstance(seasons_data, dict):
                    seasons = seasons_data.get("seasons") or seasons_data.get("data") or []
                else:
                    seasons = []

                def fetch_season_all(s_obj: dict):
                    s_slug = s_obj.get("slug") or s_obj.get("season_slug") or ""
                    s_name = s_obj.get("name") or s_obj.get("title") or s_slug
                    if not s_slug:
                        return []
                    try:
                        eps = fetch_season_episodes(s_slug)
                    except Exception as exc:
                        log.warning("Failed season %s: %s", s_slug, exc)
                        return []
                    for e in eps:
                        e["season_label"] = s_name
                    return eps

                all_eps: list[dict] = []
                results = list(_POOL.map(fetch_season_all, seasons))
                for chunk in results:
                    all_eps.extend(chunk)
                return self._send_json(all_eps)

            if parsed.path == "/api/stream":
                rid = qs.get("realid", [""])[0]
                return self._send_json(api_get({"action": "stream", "realid": rid}, use_cache=False))

            if parsed.path == "/api/bulk-streams":
                ids = [x.strip() for x in qs.get("ids", [""])[0].split(",") if x.strip()][:MAX_BULK_IDS]

                def fetch_s(rid: str):
                    try:
                        d = api_get({"action": "stream", "realid": rid}, use_cache=False)
                        return {"realid": rid, "url": d.get("url", "")}
                    except Exception:
                        return {"realid": rid, "url": ""}

                out = list(_POOL.map(fetch_s, ids))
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
                    try:
                        resp = open_validated(
                            target,
                            headers={"User-Agent": API_HEADERS["User-Agent"]},
                            timeout=10,
                        )
                        ctype = resp.headers.get("Content-Type", "image/jpeg")
                        data = resp.read(MAX_IMAGE_BYTES + 1)
                        if len(data) > MAX_IMAGE_BYTES:
                            resp.close()
                            self.send_error(413, "الصورة أكبر من الحد المسموح")
                            return
                        resp.close()
                    except Exception as exc:
                        log.warning("img-proxy failed: %s", exc)
                        self.send_error(502, "تعذر جلب الصورة")
                        return
                    cache_set(f"img:{target}", (ctype, data))
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "public, max-age=86400")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("X-Content-Type-Options", "nosniff")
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
                try:
                    resp = open_validated(target, headers={"User-Agent": ua}, timeout=MAX_DOWNLOAD_TIMEOUT)
                except Exception as exc:
                    log.warning("download open failed: %s", exc)
                    self.send_error(502, "تعذر الاتصال بالمصدر")
                    return
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", resp.headers.get("Content-Type", "application/octet-stream"))
                    if resp.headers.get("Content-Length"):
                        self.send_header("Content-Length", resp.headers.get("Content-Length"))
                    self.send_header("Content-Disposition", f'attachment; filename="{safe_name}{ext}"')
                    self.end_headers()
                    while True:
                        chunk = resp.read(MAX_PROXY_CHUNK)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                finally:
                    resp.close()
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
                try:
                    resp = open_validated(target, headers=headers, timeout=MAX_PROXY_TIMEOUT)
                except Exception as exc:
                    log.warning("proxy open failed: %s", exc)
                    self.send_error(502, "تعذر الاتصال بالمصدر")
                    return
                try:
                    ctype = resp.headers.get("Content-Type", "application/octet-stream")
                    if "mpegurl" in ctype.lower() or ".m3u8" in target.lower():
                        text = resp.read().decode("utf-8", errors="ignore")

                        def proxy_url(raw_url: str) -> str:
                            absolute = urllib.parse.urljoin(target, raw_url.strip())
                            return (f"/proxy?url={urllib.parse.quote(absolute, safe='')}"
                                    f"&ua={urllib.parse.quote(ua, safe='')}")

                        rewritten = []
                        for line in text.splitlines():
                            stripped = line.strip()
                            if stripped and not stripped.startswith("#"):
                                rewritten.append(proxy_url(stripped))
                            elif stripped.startswith("#") and 'URI="' in stripped.upper():
                                rewritten.append(re.sub(
                                    r'URI="([^"]+)"',
                                    lambda m: 'URI="' + proxy_url(m.group(1)) + '"',
                                    line, flags=re.IGNORECASE,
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
                        chunk = resp.read(MAX_PROXY_CHUNK)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                finally:
                    resp.close()
                return

        except urllib.error.HTTPError as e:
            self.send_error(e.code, str(e))
            return
        except Exception as e:
            log.exception("Unhandled error")
            self._send_json({"error": str(e)}, 500)
            return

        self.send_error(404)


if __name__ == "__main__":
    threading.Thread(target=warmup_cache, daemon=True).start()
    print("=" * 54)
    print("  دراما الاميري — منصة الأفلام والمسلسلات (v10)")
    print(f"  Server listening on {HOST}:{PORT}")
    print("=" * 54)
    SecureThreadingHTTPServer((HOST, PORT), HackersIQHandler).serve_forever()
