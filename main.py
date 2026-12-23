#!/usr/bin/env python3
"""tg-scraper — isang run bawat execution (para sa GitHub Actions cron).

Flow:
  discover (listing API / WP REST / RSS / HTML fallback) -> queue sa SQLite
  -> pick N pending posts (newest first) -> title message -> isang album
  (JPEG pictures + MP4 videos; max 10 items bawat album) -> mark sent.

Tumatakbo rin sa PC:  python main.py   (dry run: DRY_RUN=1 o sa config)
"""
import asyncio
import base64
import hashlib
import html as html_mod
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import urlparse, urljoin, parse_qs

import requests
import yaml
from PIL import Image, ImageDraw, ImageFont

from cf_bypass import CloudflareGuard

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(HERE, "state")
STATE_DB = os.path.join(STATE_DIR, "posts.db")
OUT_DIR = os.path.join(HERE, "out")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

HTTP = requests.Session()
HTTP.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})

# Telethon initConnection identity — pareho dapat sa tools/make_session.py para
# consistent ang "device" sa bawat run (nakaka-less ng Telegram session flags).
# Pwedeng palitan via env vars kung kinakailangan.
TG_DEVICE_MODEL = os.environ.get("TG_DEVICE_MODEL", "Desktop")
TG_SYSTEM_VERSION = os.environ.get("TG_SYSTEM_VERSION", "Windows 10")
TG_APP_VERSION = os.environ.get("TG_APP_VERSION", "5.5.0 x64")
TG_LANG_CODE = "en"
TG_SYSTEM_LANG_CODE = "en-US"

SITE_GUARDS = {}

FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/arial.ttf",
]

# Iisang target lang: hunkypinoy.com (WordPress + Bunny Stream) — walang ibang CDN mapping.
FALLBACK_CDN = {}


def log(msg):
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _env_int(name, default):
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def only_sites():
    raw = (os.environ.get("ONLY_SITES") or "").strip()
    return {x.strip().lower() for x in raw.split(",") if x.strip()}


def load_config():
    with open(os.path.join(HERE, "config.yaml"), encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    run = cfg.setdefault("run", {}) or {}
    media = cfg.setdefault("media", {}) or {}
    if (os.environ.get("MAX_POSTS_PER_RUN") or "").strip():
        run["max_posts_per_run"] = _env_int("MAX_POSTS_PER_RUN", run.get("max_posts_per_run", 3))
    if (os.environ.get("MAX_VIDEOS_PER_POST") or "").strip():
        media["max_videos_per_post"] = _env_int("MAX_VIDEOS_PER_POST", media.get("max_videos_per_post", 10))
    if (os.environ.get("MAX_IMAGES_PER_POST") or "").strip():
        media["max_images_per_post"] = _env_int("MAX_IMAGES_PER_POST", media.get("max_images_per_post", 20))
    if (os.environ.get("TIME_BUDGET_MINUTES") or "").strip():
        run["time_budget_minutes"] = _env_int("TIME_BUDGET_MINUTES", run.get("time_budget_minutes", 40))
    return cfg


def is_dry(cfg):
    env = str(os.environ.get("DRY_RUN", "")).strip().lower()
    if env in ("1", "true", "yes"):
        return True
    return bool((cfg.get("run") or {}).get("dry_run"))


SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
  site TEXT NOT NULL,
  post_id INTEGER NOT NULL,
  url TEXT,
  title TEXT,
  date TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  discovered_at TEXT,
  queue_type TEXT NOT NULL DEFAULT 'backfill',
  sent_at TEXT,
  PRIMARY KEY (site, post_id)
);
CREATE TABLE IF NOT EXISTS site_state (
  site TEXT PRIMARY KEY,
  backfill_page INTEGER NOT NULL DEFAULT 2,
  last_scan TEXT
);
CREATE TABLE IF NOT EXISTS titles (
  title_hash TEXT PRIMARY KEY,
  site TEXT,
  post_id INTEGER,
  at TEXT
);
CREATE TABLE IF NOT EXISTS post_steps (
  site TEXT NOT NULL,
  post_id INTEGER NOT NULL,
  step_key TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  message_ids TEXT,
  updated_at TEXT,
  error TEXT,
  PRIMARY KEY (site, post_id, step_key)
);
"""


def init_db(conn):
    # Additive migration only: huwag burahin o i-reset ang lumang posts/titles data.
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(posts)").fetchall()}
    if "queue_type" not in columns:
        # Existing queue rows are conservatively classified as backlog.
        conn.execute("ALTER TABLE posts ADD COLUMN queue_type TEXT NOT NULL DEFAULT 'backfill'")
    conn.commit()


def clean_title(title):
    """Remove generic SEO boilerplate from the outgoing title."""
    title = clean_text(str(title or ""))
    # Strip known generic SEO phrases and the standalone "Alter" label.
    title = re.sub(
        r"(?i)\bJakol\s+Video\s+Online\s+Watch\s+Free\s+Pinoy\s+Salsal\b",
        " ",
        title,
    )
    title = re.sub(
        r"(?i)\bJakol\s+Content\s+Videos\s+Watch\s+Free\s+Pinoy\s+Porn\b",
        " ",
        title,
    )
    title = re.sub(r"(?i)\bAlter\b", " ", title)
    title = re.sub(r"(?i)\bleak(?:s|ed|ing)?\b", " ", title)
    title = re.sub(r"\s+", " ", title)
    title = re.sub(r"\s+([,.;:!?])", r"\1", title)
    title = re.sub(r"([,.;:!?]){2,}", r"\1", title)
    return title.strip(" -|–—,.;:!?")


def hidden_marker(marker):
    """Encode internal retry markers using invisible zero-width characters."""
    bits = "".join(f"{byte:08b}" for byte in marker.encode("utf-8"))
    return "\u2063" + "".join("\u200b" if bit == "0" else "\u200c" for bit in bits) + "\u2063"

def title_hash(title):
    norm = re.sub(r"[^a-z0-9]+", "", (title or "").lower())
    if len(norm) < 8:
        return None
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()

def recent_title_hashes(messages):
    """Exact normalized title hashes from Telegram history (first line only)."""
    hashes = set()
    for message in messages or []:
        first_line = (message or "").splitlines()[0].strip() if message else ""
        h = title_hash(first_line)
        if h:
            hashes.add(h)
    return hashes


def count_pending(conn):
    return conn.execute("SELECT COUNT(*) FROM posts WHERE status='pending'").fetchone()[0]


def site_cfg(cfg, name):
    for s in cfg.get("sites") or []:
        if s.get("name") == name:
            return s
    return {"name": name, "base_url": ""}


def is_wp(site):
    return (site.get("type") or "").strip().lower() in ("wordpress", "wp")


def is_cf(site):
    return bool(site.get("cloudflare"))


def setup_guards(cfg):
    SITE_GUARDS.clear()
    for s in cfg.get("sites") or []:
        if is_cf(s):
            base = (s.get("base_url") or "").rstrip("/")
            if base:
                SITE_GUARDS[s.get("name")] = CloudflareGuard(base, log=log)


def http_get(url, **kwargs):
    for g in SITE_GUARDS.values():
        if g.matches(url):
            return g.get(url, **kwargs)
    return HTTP.get(url, **kwargs)


def is_guarded(url):
    return any(g.matches(url) for g in SITE_GUARDS.values())


def api_list(base, page):
    r = http_get(f"{base}/api/posts?page={page}", headers={"Accept": "application/json"}, timeout=40)
    r.raise_for_status()
    d = (r.json() or {}).get("data") or {}
    return d.get("videos") or [], d.get("pagination") or {}


def _parse_rss_items(xml_text):
    items = []
    try:
        root = ET.fromstring(xml_text)
    except Exception:
        return items
    for idx, item in enumerate(root.findall(".//item"), start=1):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        if not link:
            continue
        pid = int(hashlib.sha1(link.encode("utf-8")).hexdigest()[:8], 16)
        slug = urlparse(link).path.strip("/").split("/")[-1]
        items.append({"id": pid, "title": title, "link": link, "date": pub_date, "slug": slug})
    return items


def _parse_html_listing(html_text, base):
    items = []
    seen = set()
    host = (urlparse(base).hostname or "").lower()
    for m in re.finditer(r'href=["\']([^"\']+)["\']', html_text or "", re.I):
        href = html_mod.unescape(m.group(1)).strip()
        full = urljoin(base + "/", href)
        p = urlparse(full)
        if p.netloc.lower() != host:
            continue
        path = p.path.rstrip("/")
        if not path or path in ("/feed", "/wp-login.php", "/wp-admin", "/xmlrpc.php"):
            continue
        if any(k in path.lower() for k in ("/category/", "/tag/", "/page/", "/author/", "/wp-content/")):
            continue
        if not re.search(r"/[a-z0-9-]+-[a-z0-9-]+", path.lower()):
            continue
        clean_url = p._replace(query="", fragment="").geturl()
        if clean_url in seen:
            continue
        seen.add(clean_url)
        pid = int(hashlib.sha1(clean_url.encode("utf-8")).hexdigest()[:8], 16)
        slug = path.split("/")[-1]
        title = slug.replace("-", " ").strip().title()
        items.append({"id": pid, "title": title, "link": clean_url, "date": "", "slug": slug})
        if len(items) >= 50:
            break
    return items


def _fetch_html_via_guard(base, url):
    for g in SITE_GUARDS.values():
        if g.matches(base) or g.matches(url):
            try:
                res = g.browser_fetch_text(url, accept="text/html,application/xhtml+xml,*/*")
                if res.get("status") == 200:
                    return res.get("text") or ""
            except Exception as e:
                log(f"  [wp] browser html fetch err ({url[:80]}): {e}")
    try:
        r = http_get(url, headers={"Accept": "text/html,*/*", "Referer": base + "/"}, timeout=45)
        return r.text if r.ok else ""
    except Exception:
        return ""


def _wp_fallback_discover(base, guard=None):
    if guard:
        feed_res = guard.browser_fetch_text(f"{base}/feed/", accept="application/rss+xml, application/xml, text/xml")
        if feed_res.get("status") == 200:
            rss_items = _parse_rss_items(feed_res.get("text") or "")
            if rss_items:
                log(f"  [wp] /feed/ fallback ok ({len(rss_items)} items)")
                return rss_items, {"totalPages": 1}
        html_text = _fetch_html_via_guard(base, base + "/")
    else:
        r_feed = http_get(f"{base}/feed/", headers={"Accept": "application/rss+xml,application/xml,*/*"}, timeout=30)
        if r_feed.ok:
            rss_items = _parse_rss_items(r_feed.text or "")
            if rss_items:
                log(f"  [wp] /feed/ fallback ok ({len(rss_items)} items)")
                return rss_items, {"totalPages": 1}
        html_text = _fetch_html_via_guard(base, base + "/")

    html_items = _parse_html_listing(html_text, base)
    if html_items:
        log(f"  [wp] HTML listing fallback ok ({len(html_items)} items)")
        return html_items, {"totalPages": 1}

    log(f"  [wp] naka-block ang /wp-json/, /feed/, at HTML listing sa {base}")
    return [], {"totalPages": 1}


def wp_list(base, page, per_page=100):
    """WordPress REST: /wp-json/wp/v2/posts?per_page=100&page=N with RSS/HTML fallback."""
    url = f"{base}/wp-json/wp/v2/posts"
    params = {"per_page": per_page, "page": page, "_fields": "id,date,slug,link,title"}
    headers = {"Accept": "application/json", "Referer": base + "/"}
    r = http_get(url, params=params, headers=headers, timeout=60)
    if r.status_code == 400:
        if page == 1:
            # Huwag itago ang bad request bilang "0 bagong posts" — malinaw na error ito.
            raise RuntimeError(f"WordPress REST returned HTTP 400 on first page: {r.text[:300]}")
        return [], {"totalPages": max(1, page - 1)}
    if r.status_code == 403:
        guard = next((g for g in SITE_GUARDS.values() if g.matches(url)), None)
        if guard:
            log(f"  [wp] 403 sa requests -> fallback sa Camoufox in-page fetch (page {page})")
            full_url = f"{url}?per_page={per_page}&page={page}&_fields=id,date,slug,link,title"
            status, items, total = guard.browser_fetch_json(full_url)
            if status == 400:
                return [], {"totalPages": max(1, page - 1)}
            if status == 200:
                if not total:
                    total = page if len(items) >= per_page else max(1, page - 1)
                return items, {"totalPages": total}
        if page == 1:
            return _wp_fallback_discover(base, guard=guard)
        return [], {"totalPages": 1}
    r.raise_for_status()
    items = r.json() or []
    total = int(r.headers.get("X-WP-TotalPages") or 0)
    if not total:
        total = page if len(items) >= per_page else max(1, page - 1)
    log(f"  [wp] REST page {page}: {len(items)} source items; totalPages={total}")
    return items, {"totalPages": total}


def site_list(site, base, page):
    if is_wp(site):
        return wp_list(base, page)
    return api_list(base, page)


def clean_text(s):
    return html_mod.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


def enqueue(conn, site_name, base, items, queue_type="backfill"):
    added = 0
    stamp = now_iso()
    for it in items:
        pid = it.get("id")
        if not isinstance(pid, int):
            continue
        raw_title = it.get("title")
        if isinstance(raw_title, dict):
            raw_title = raw_title.get("rendered") or raw_title.get("raw") or ""
        title = clean_title(raw_title)
        date = it.get("date") or ""
        url = (it.get("link") or "").strip()
        if not url:
            model = it.get("primaryModelSlug") or it.get("slug") or ""
            slug = it.get("slug") or ""
            url = f"{base}/{model}/post/{slug}" if (model and slug) else base
        cur = conn.execute(
            "INSERT OR IGNORE INTO posts(site, post_id, url, title, date, status, discovered_at, queue_type) "
            "VALUES(?,?,?,?,?, 'pending', ?, ?)",
            (site_name, pid, url, title, date, stamp, queue_type),
        )
        added += 1 if cur.rowcount and cur.rowcount > 0 else 0
    return added


def discover(conn, site, cfg):
    name = site["name"]
    base = site["base_url"].rstrip("/")
    run = cfg.get("run") or {}
    queue_limit = int(run.get("queue_limit", 1500))
    backfill_pages = int(run.get("backfill_pages_per_run", 1))

    added = 0
    vids, pg = site_list(site, base, 1)
    page_one_added = enqueue(conn, name, base, vids, queue_type="new")
    added += page_one_added
    log(f"[discover-detail] {name}: source_items={len(vids)}, newly_queued={page_one_added}")
    total_pages = int(pg.get("totalPages") or 0)

    if run.get("backfill_enabled", True) and total_pages > 1 and backfill_pages > 0:
        row = conn.execute("SELECT backfill_page FROM site_state WHERE site=?", (name,)).fetchone()
        page = max(2, int(row[0]) if row and row[0] else 2)
        for _ in range(backfill_pages):
            if page > total_pages:
                page = 2
            if count_pending(conn) >= queue_limit:
                break
            v2, _p2 = site_list(site, base, page)
            added += enqueue(conn, name, base, v2, queue_type="backfill")
            page += 1
        if not is_dry(cfg):
            conn.execute(
                "INSERT INTO site_state(site, backfill_page, last_scan) VALUES(?,?,?) "
                "ON CONFLICT(site) DO UPDATE SET backfill_page=excluded.backfill_page, "
                "last_scan=excluded.last_scan",
                (name, page, now_iso()),
            )
    conn.commit()
    return added


def find_font(cfg):
    cand = [((cfg.get("media") or {}).get("font_path") or "").strip()] + FONT_CANDIDATES
    for p in cand:
        if p and os.path.exists(p):
            return p
    return None


def download(url, dst, referer=None):
    headers = {}
    if referer:
        headers["Referer"] = referer
    with http_get(url, headers=headers, stream=True, timeout=120) as r:
        r.raise_for_status()
        with open(dst, "wb") as f:
            for chunk in r.iter_content(1 << 16):
                if chunk:
                    f.write(chunk)


def image_out_format(cfg):
    """(ext, PIL format, save kwargs) para sa pictures — default: JPEG."""
    m = cfg.get("media") or {}
    mode = str(m.get("image_mode") or "jpeg").strip().lower()
    if mode in ("jpg", "jpeg"):
        try:
            q = int(m.get("image_quality", 90) or 90)
        except (TypeError, ValueError):
            q = 90
        q = max(50, min(95, q))
        return ".jpg", "JPEG", {"quality": q, "optimize": True}
    return ".png", "PNG", {"compress_level": 6}


def save_image(im, dst, fmt, save_kw):
    """I-save ang image; kung JPEG, i-flatten muna sa RGB (walang alpha ang JPEG)."""
    if fmt == "JPEG" and im.mode != "RGB":
        if im.mode == "RGBA":
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.getchannel("A"))
            im = bg
        else:
            im = im.convert("RGB")
    im.save(dst, fmt, **save_kw)


def watermark_image(src, dst, text, cfg):
    im = Image.open(src).convert("RGBA")
    w, h = im.size
    size = max(10, int(round(h * 0.03)))
    size = min(size, max(10, int(round(w * 0.045))))
    fp = find_font(cfg)
    try:
        font = ImageFont.truetype(fp, size) if fp else ImageFont.load_default()
    except Exception:
        font = ImageFont.load_default()
    stroke = max(1, size // 14)
    overlay = Image.new("RGBA", im.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    bbox = d.textbbox((0, 0), text, font=font, stroke_width=stroke)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x = (w - tw) // 2 - bbox[0]
    y = h - th - int(round(h * 0.03)) - bbox[1]
    d.text(
        (x, y), text, font=font, fill=(255, 255, 255, 191),
        stroke_width=stroke, stroke_fill=(0, 0, 0, 153),
    )
    out = Image.alpha_composite(im, overlay)
    _, fmt, save_kw = image_out_format(cfg)
    save_image(out, dst, fmt, save_kw)


def fetch_images(cfg, base, detail, tmp, prefix):
    out = []
    imgs = detail.get("images") or []
    max_n = int((cfg.get("media") or {}).get("max_images_per_post", 20))
    wm = (cfg.get("telegram") or {}).get("watermark", "") if (cfg.get("media") or {}).get("watermark", True) else ""
    ext, fmt, save_kw = image_out_format(cfg)
    for i, it in enumerate(imgs[:max_n]):
        u = it.get("url") if isinstance(it, dict) else None
        if not u:
            continue
        try:
            absu = urljoin(base + "/", u)
            src = os.path.join(tmp, f"img_{i:02d}.src")
            dst = os.path.join(tmp, f"{prefix}_{i + 1:02d}{ext}")
            download(absu, src, referer=base + "/")
            if wm:
                watermark_image(src, dst, wm, cfg)
            else:
                save_image(Image.open(src), dst, fmt, save_kw)
            out.append(dst)
        except Exception as e:
            log(f"  image {i + 1} failed: {e}")
    return out


def decode_embedded_src(code):
    try:
        pad = "=" * (-len(code) % 4)
        raw = base64.b64decode(code + pad).decode("utf-8", "ignore")
        if "src=" not in raw:
            return None
        qs = parse_qs(raw)
        tag = (qs.get("tag") or [""])[0]
        m = re.search(r'src="([^"]+)"', tag) or re.search(r"src='([^']+)'", tag)
        if m and m.group(1).startswith("http"):
            return m.group(1)
    except Exception:
        return None
    return None


def _bunny_playlist(embed, referer=None):
    """Bunny Stream (player.mediadelivery.net) -> playlist.m3u8 mula sa embed/play page."""
    try:
        p = urlparse(embed)
        parts = [x for x in (p.path or "").split("/") if x]
        guid = parts[-1] if parts else ""
        ref = referer or f"{p.scheme}://{p.netloc}/"
        pages = [embed]
        if len(parts) >= 3:
            pages.append(f"{p.scheme}://{p.netloc}/play/{parts[-2]}/{parts[-1]}")
        for u in pages:
            html = ""
            try:
                r = http_get(u, headers={"Referer": ref, "Accept": "text/html,*/*"}, timeout=30)
                if r.ok:
                    html = r.text
            except Exception:
                html = ""
            if not html:
                continue
            m = re.search(r"https?://[A-Za-z0-9.\-]+\.b-cdn\.net/[A-Za-z0-9\-]+/playlist\.m3u8", html)
            if m:
                return m.group(0)
            if guid:
                m = re.search(r"https?://[A-Za-z0-9.\-]+\.b-cdn\.net/" + re.escape(guid) + r"/", html)
                if m:
                    return m.group(0).rstrip("/") + "/playlist.m3u8"
        return None
    except Exception:
        return None


def resolve_video_url(embed, referer=None):
    try:
        p = urlparse(embed)
        host = (p.hostname or "").lower()
        if host.endswith("mediadelivery.net"):
            # Bunny Stream (embed/play page) -> HLS playlist
            return _bunny_playlist(embed, referer=referer)
        path = p.path or ""
        if path.lower().endswith((".mp4", ".m3u8", ".ts")):
            return embed
        parts = [x for x in path.split("/") if x]
        if len(parts) < 2:
            return None
        site, code = parts[0], parts[1]

        direct = decode_embedded_src(code)
        if direct:
            return direct

        html = ""
        try:
            r = http_get(embed, timeout=30)
            if r.ok:
                html = r.text
        except Exception:
            html = ""

        if html:
            hm = re.search(r"HLS_SITES\s*=\s*new Set\(\[(.*?)\]\)", html, re.S)
            hls = set(re.findall(r"[\"']([A-Za-z0-9_]+)[\"']", hm.group(1))) if hm else set()
            mapping = {}
            for pat in (
                r"first\s*===\s*'([^']+)'\s*\)\s*\{\s*finalSrc\s*=\s*`([^`]+)`",
                r'first\s*===\s*"([^"]+)"\s*\)\s*\{\s*finalSrc\s*=\s*`([^`]+)`',
            ):
                for k, v in re.findall(pat, html, re.S):
                    mapping[k] = v
            if site in mapping:
                url = mapping[site].replace("${code}", code).replace("${first}", site)
                if url.startswith("http"):
                    return url
            if "_" in site:
                s, srv = site.split("_", 1)
                host = "cdn2.geopf.com" if srv == "2" else "cdn.geopf.com"
                return f"https://{host}/{s}/{code}.mp4"
            if site in hls:
                return f"https://cdn.geopf.com/cdn-downloads/{site}/{code}/master.m3u8"
            if not hm and site in FALLBACK_CDN:
                return FALLBACK_CDN[site].format(code=code)
            if hm and site not in hls:
                return f"https://cdn.geopf.com/{site}/{code}.mp4"

        if site in FALLBACK_CDN:
            return FALLBACK_CDN[site].format(code=code)
        return None
    except Exception:
        return None


def ffprobe_ok(path):
    p = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name", "-of", "csv=p=0", path,
        ],
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
    )
    return p.returncode == 0 and bool(p.stdout.strip())


_HLS_COMPAT_OPTS = None


def hls_compat_opts():
    """Bagong ffmpeg (9+) ay hindi tumatanggap ng .dts segments ng Bunny Stream.

    Sa lumang ffmpeg (6.x sa ubuntu-latest) ay wala ang mga option na ito, kaya
    chine-check muna ang `ffmpeg -h demuxer=hls` bago idagdag sa command.
    """
    global _HLS_COMPAT_OPTS
    if _HLS_COMPAT_OPTS is not None:
        return _HLS_COMPAT_OPTS
    opts = []
    try:
        p = subprocess.run(
            ["ffmpeg", "-hide_banner", "-h", "demuxer=hls"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
        )
        txt = p.stdout or ""
        if "allowed_segment_extensions" in txt:
            opts += ["-allowed_segment_extensions", "ALL"]
        elif "allowed_extensions" in txt:
            opts += ["-allowed_extensions", "ALL"]
        if "extension_picky" in txt:
            opts += ["-extension_picky", "false"]
    except Exception:
        pass
    _HLS_COMPAT_OPTS = opts
    return opts


def make_video(url, dst, wm, cfg, referer=None):
    m = cfg.get("media") or {}
    font = find_font(cfg)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    if str(url).lower().startswith(("http://", "https://")):
        cmd += ["-user_agent", UA]
        if referer:
            cmd += ["-referer", referer]
        if ".m3u8" in str(url).lower():
            cmd += hls_compat_opts()
    cmd += ["-i", url]
    max_s = int(m.get("max_video_seconds") or 0)
    if max_s > 0:
        cmd += ["-t", str(max_s)]
    if wm and font:
        esc_text = (
            wm.replace("\\", "\\\\").replace(":", "\\:")
            .replace("'", "\\'").replace("%", "\\%")
        )
        ff = font.replace("\\", "/").replace(":", "\\:")
        cmd += [
            "-vf",
            f"drawtext=fontfile='{ff}':text='{esc_text}':fontcolor=white@0.75:"
            f"fontsize=h*0.03:x=(w-text_w)/2:y=h-text_h-h*0.03:"
            f"borderw=1:bordercolor=black@0.6",
        ]
    cmd += [
        "-c:v", "libx264", "-preset", str(m.get("video_preset", "faster")),
        "-crf", str(m.get("video_crf", 18)), "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", dst,
    ]
    p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if p.returncode != 0:
        log(f"  ffmpeg error: {(p.stderr or '')[:300]}")
        return False
    return ffprobe_ok(dst)


def fetch_videos(cfg, base, detail, tmp, prefix):
    out = []
    srcs = detail.get("sources") or []
    max_n = int((cfg.get("media") or {}).get("max_videos_per_post", 10))
    wm = (cfg.get("telegram") or {}).get("watermark", "") if (cfg.get("media") or {}).get("watermark", True) else ""
    seen = set()
    for i, s in enumerate(srcs):
        if len(out) >= max_n:
            break
        eu = (s.get("embedUrl") or "").strip() if isinstance(s, dict) else ""
        if not eu or eu in seen:
            continue
        seen.add(eu)
        try:
            man = resolve_video_url(eu, referer=base + "/")
            if not man:
                log(f"  video {i + 1}: walang manifest ({eu[:80]})")
                continue
            dst = os.path.join(tmp, f"{prefix}_{len(out) + 1:02d}.mp4")
            src_input, src_file = man, None
            if man.lower().startswith("http") and is_guarded(man):
                src_file = os.path.join(tmp, f"{prefix}_src_{i + 1:02d}.mp4")
                download(man, src_file, referer=base + "/")
                src_input = src_file
            if src_file:
                ref = None
            elif ".m3u8" in man.lower():
                # HLS (Bunny Stream): ang site ang referer ng player/segment requests
                ref = base + "/"
            else:
                ref = eu
            try:
                ok = make_video(src_input, dst, wm, cfg, referer=ref)
            finally:
                if src_file:
                    try:
                        os.remove(src_file)
                    except OSError:
                        pass
            if ok and os.path.getsize(dst) > 2048:
                out.append(dst)
            else:
                log(f"  video {i + 1}: invalid output ({man[:80]})")
        except Exception as e:
            log(f"  video {i + 1} failed: {e}")
    return out


async def resolve_chat(client, chat):
    try:
        return await client.get_input_entity(chat)
    except (ValueError, TypeError):
        pass
    target = chat if isinstance(chat, int) else None
    want = "" if target is not None else str(chat).strip().lstrip("@").lower()
    async for d in client.iter_dialogs():
        if target is not None and d.id == target:
            return d.entity
        if target is None and want:
            uname = (getattr(d.entity, "username", None) or "").lower()
            if uname == want or str(d.name or "").strip().lower() == want:
                return d.entity
    raise ValueError(
        f"Hindi nakita ang chat {chat!r} sa dialogs ng account. "
        "Para sa channel o supergroup, gamitin ang -100... na ID "
        "o ang @username ng channel."
    )


async def connect_telegram(cfg):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    session = os.environ.get("TG_SESSION", "").strip()
    chat = (
        os.environ.get("TG_CHAT_ID", "").strip()
        or os.environ.get("TG_CHANNEL_ID", "").strip()
        or os.environ.get("TG_GROUP_ID", "").strip()
        or str((cfg.get("telegram") or {}).get("group") or "").strip()
    )
    if not (api_id and api_hash and session and chat):
        sys.exit("Kulang ang TG_API_ID / TG_API_HASH / TG_SESSION / TG_CHAT_ID.")
    if re.fullmatch(r"-?\d+", chat):
        chat = int(chat)
    client = TelegramClient(
        StringSession(session),
        int(api_id),
        api_hash,
        device_model=TG_DEVICE_MODEL,
        system_version=TG_SYSTEM_VERSION,
        app_version=TG_APP_VERSION,
        lang_code=TG_LANG_CODE,
        system_lang_code=TG_SYSTEM_LANG_CODE,
    )
    await client.connect()
    if not await client.is_user_authorized():
        sys.exit(
            "Hindi authorized ang TG_SESSION (revoked/expired). "
            "Gumawa ng bagong session sa PC: python tools/make_session.py, "
            "tapos i-update ang TG_SESSION secret sa GitHub."
        )
    try:
        chat = await resolve_chat(client, chat)
    except ValueError as e:
        await client.disconnect()
        sys.exit(str(e))
    log(f"[chat] nahanap ang entity ({type(chat).__name__})")
    return client, chat


async def load_recent_texts(client, chat, limit=500):
    """Read history successfully before relying on it for duplicate checks.

    Fail closed: a Telegram history error must stop this run, not look like
    an empty history and accidentally allow a resend.
    """
    out = []
    try:
        async for m in client.iter_messages(chat, limit=limit):
            t = m.message or ""
            if t:
                out.append(t)
    except Exception as e:
        log(f"[error] hindi ma-verify ang recent Telegram messages: {type(e).__name__}: {e}")
        raise RuntimeError(
            "Hindi ma-verify ang Telegram history; ihihinto ang run para maiwasan ang duplicate."
        ) from e
    return out


def chunks(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def step_marker(site, pid, step_key):
    # Stable, searchable marker. It makes a retry after an uncertain RPC result
    # reconcilable against Telegram history instead of blindly sending again.
    safe_site = re.sub(r"[^a-zA-Z0-9_-]", "_", str(site))[:40]
    safe_step = re.sub(r"[^a-zA-Z0-9_-]", "_", str(step_key))[:40]
    return f"[tg-scraper:{safe_site}:{int(pid)}:{safe_step}]"


def get_step(conn, site, pid, step_key):
    return conn.execute(
        "SELECT status FROM post_steps WHERE site=? AND post_id=? AND step_key=?",
        (site, pid, step_key),
    ).fetchone()


def set_step(conn, site, pid, step_key, status, message_ids=None, error=None):
    conn.execute(
        "INSERT INTO post_steps(site,post_id,step_key,status,message_ids,updated_at,error) "
        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(site,post_id,step_key) DO UPDATE SET "
        "status=excluded.status,message_ids=excluded.message_ids,updated_at=excluded.updated_at,error=excluded.error",
        (site, pid, step_key, status, ",".join(str(x) for x in (message_ids or [])), now_iso(), (error or "")[:500]),
    )
    conn.commit()


async def find_marker_message(client, chat, marker, limit=500):
    """Return a matching message; return None only after a successful history scan.

    Fail closed if Telegram history cannot be checked, so a temporary API error
    is never mistaken for proof that sending the post again is safe.
    """
    try:
        async for msg in client.iter_messages(chat, limit=limit):
            body = (msg.message or "")
            # Accept old visible markers for recovery, plus new invisible markers.
            if marker in body or hidden_marker(marker) in body:
                return msg
    except Exception as e:
        log(f"[error] marker reconciliation could not verify chat history: {type(e).__name__}: {e}")
        raise RuntimeError(
            "Hindi ma-verify ang Telegram history para sa duplicate protection; "
            "hindi magre-resend para maiwasan ang duplicate."
        ) from e
    return None


def bot_api_request(token, method, data=None, files=None, timeout=180):
    """Call Telegram Bot API without ever logging the bot token."""
    api_base = os.environ.get("BOT_API_BASE_URL", "https://api.telegram.org").strip().rstrip("/")
    if not api_base:
        api_base = "https://api.telegram.org"
    local_mode = os.environ.get("BOT_API_LOCAL", "").strip().lower() in ("1", "true", "yes")
    if local_mode and api_base != "http://127.0.0.1:8081":
        raise RuntimeError(
            "BOT_API_LOCAL=true pero hindi naka-point sa Local Bot API "
            "(BOT_API_BASE_URL must be http://127.0.0.1:8081); fail-closed para hindi mag-cloud fallback."
        )
    url = f"{api_base}/bot{token}/{method}"
    max_429_retries = 5
    max_429_wait_seconds = 900
    total_429_wait = 0
    for attempt in range(max_429_retries + 1):
        try:
            response = requests.post(url, data=data or {}, files=files, timeout=timeout)
        except Exception as e:
            # Requests exceptions may include the request URL, which contains the bot token.
            safe_error = str(e).replace(token, "[redacted]")
            raise RuntimeError(f"Telegram Bot API {method} request error: {safe_error}") from None

        # Telegram explicitly rejected this request with 429, so retrying after
        # retry_after is safe. Do not retry timeouts or other ambiguous failures.
        if response.status_code == 429:
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            parameters = payload.get("parameters") or {}
            retry_after = parameters.get("retry_after")
            if not isinstance(retry_after, (int, float)) or retry_after < 0:
                raise RuntimeError(
                    f"Telegram Bot API {method} rate limited (HTTP 429) without a valid retry_after."
                )
            if total_429_wait + retry_after > max_429_wait_seconds:
                raise RuntimeError(
                    f"Telegram Bot API {method} rate limited; retry_after={retry_after}s would exceed "
                    "the 15-minute total safety wait. Stopping this request."
                )
            if attempt >= max_429_retries:
                raise RuntimeError(
                    f"Telegram Bot API {method} remained rate limited after {max_429_retries} retries."
                )
            log(
                f"[tg-bot] {method} rate limited (429); waiting {retry_after:g}s "
                f"before retry {attempt + 1}/{max_429_retries}"
            )
            # Rewind multipart uploads before resubmitting the same rejected request.
            for value in (files or {}).values():
                file_obj = value[1] if isinstance(value, tuple) and len(value) > 1 else value
                if hasattr(file_obj, "seek"):
                    file_obj.seek(0)
            time.sleep(retry_after)
            total_429_wait += retry_after
            continue

        try:
            payload = response.json()
        except ValueError as e:
            raise RuntimeError(f"Telegram Bot API {method}: invalid response (HTTP {response.status_code})") from e
        if not response.ok or not payload.get("ok"):
            description = payload.get("description") or f"HTTP {response.status_code}"
            raise RuntimeError(f"Telegram Bot API {method} failed: {description}")
        return payload.get("result")


def bot_api_preflight(token, chat_id):
    """Read-only validation: verify token and that the bot can post as channel admin."""
    me = bot_api_request(token, "getMe")
    member = bot_api_request(
        token, "getChatMember",
        data={"chat_id": str(chat_id), "user_id": str(me["id"])},
    )
    status = (member or {}).get("status")
    if status not in ("administrator", "creator"):
        raise RuntimeError(
            f"Telegram bot @{me.get('username', 'unknown')} is not an admin "
            f"in destination chat (status={status or 'unknown'})."
        )
    log(f"[tg-bot] token valid; @{me.get('username', 'unknown')} is {status} in destination")


def _bot_send_title(token, chat_id, title, marker, cfg=None):
    tg = (cfg or {}).get("telegram") or {}
    wm = str(tg.get("watermark") or "").strip()
    link = str(tg.get("watermark_link") or "").strip()
    title = clean_title(title)
    body = f'<b>{html_mod.escape(title or "")}</b>'
    if wm:
        if link:
            body += f'\n<a href="{html_mod.escape(link)}">{html_mod.escape(wm)}</a>'
        else:
            body += f"\n{html_mod.escape(wm)}"
    body += hidden_marker(marker)
    return bot_api_request(
        token, "sendMessage",
        data={
            "chat_id": str(chat_id),
            "text": body,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        },
    )


async def tg_send_title(token, chat_id, title, marker, cfg=None):
    return await asyncio.to_thread(_bot_send_title, token, chat_id, title, marker, cfg)


def _bot_media_type(path, force_document=False):
    if force_document:
        return "document"
    ext = os.path.splitext(path)[1].lower()
    if ext in (".jpg", ".jpeg", ".png", ".webp"):
        return "photo"
    if ext in (".mp4", ".m4v", ".mov"):
        return "video"
    return "document"


def _bot_send_media_group(token, chat_id, paths, force_document, caption):
    media = []
    files = {}
    handles = []
    try:
        for i, path in enumerate(paths):
            kind = _bot_media_type(path, force_document=force_document)
            size = os.path.getsize(path)
            local_api = os.environ.get("BOT_API_LOCAL", "").strip().lower() in ("1", "true", "yes")
            limit = 2000 * 1024 * 1024 if local_api else (10 * 1024 * 1024 if kind == "photo" else 50 * 1024 * 1024)
            if size > limit:
                raise RuntimeError(
                    f"File too large for Telegram Bot API ({size / 1024 / 1024:.1f} MB; "
                    f"limit {limit / 1024 / 1024:.0f} MB): {os.path.basename(path)}"
                )
            fh = open(path, "rb")
            handles.append(fh)
            attach_name = f"file{i}"
            item = {"type": kind, "media": f"attach://{attach_name}"}
            if i == 0:
                item["caption"] = caption
            media.append(item)
            mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
            files[attach_name] = (os.path.basename(path), fh, mime)

        result = bot_api_request(
            token, "sendMediaGroup",
            data={"chat_id": str(chat_id), "media": json.dumps(media)},
            files=files,
            timeout=300,
        )
        return result
    finally:
        for fh in handles:
            try:
                fh.close()
            except Exception:
                pass


def _bot_send_single_media(token, chat_id, path, force_document, caption):
    kind = _bot_media_type(path, force_document=force_document)
    size = os.path.getsize(path)
    local_api = os.environ.get("BOT_API_LOCAL", "").strip().lower() in ("1", "true", "yes")
    limit = 2000 * 1024 * 1024 if local_api else (10 * 1024 * 1024 if kind == "photo" else 50 * 1024 * 1024)
    if size > limit:
        raise RuntimeError(
            f"File too large for Telegram Bot API ({size / 1024 / 1024:.1f} MB; "
            f"limit {limit / 1024 / 1024:.0f} MB): {os.path.basename(path)}"
        )
    method = {"photo": "sendPhoto", "video": "sendVideo", "document": "sendDocument"}[kind]
    field = {"photo": "photo", "video": "video", "document": "document"}[kind]
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    with open(path, "rb") as fh:
        result = bot_api_request(
            token, method,
            data={"chat_id": str(chat_id), "caption": caption},
            files={field: (os.path.basename(path), fh, mime)},
            timeout=300,
        )
    return [result]


async def tg_send_media(token, chat_id, paths, delay=0.0, force_document=False, marker_prefix="media"):
    # Isang stable marker bawat chunk para ma-reconcile ang uncertain sends sa history.
    groups = list(chunks(paths, 10))
    sent = []
    for i, group in enumerate(groups):
        if i and delay:
            await asyncio.sleep(delay)
        batch_label = f"({i + 1}/{len(groups)}) " if len(groups) > 1 else ""
        caption = batch_label + hidden_marker(marker_prefix) + hidden_marker(f":{i + 1}")
        started = time.monotonic()
        if len(group) == 1:
            result = await asyncio.to_thread(
                _bot_send_single_media, token, chat_id, group[0], force_document, caption
            )
        else:
            result = await asyncio.to_thread(
                _bot_send_media_group, token, chat_id, group, force_document, caption
            )
        sent.extend(int(item["message_id"]) for item in result)
        log(f"  [tg-bot] media chunk {i + 1}/{len(groups)}: {len(group)} items, {time.monotonic() - started:.0f}s")
    return sent

def _srcset_best(tag):
    m = re.search(r'srcset=["\']([^"\']+)["\']', tag, re.I)
    if not m:
        return None
    best, best_w = None, -1
    for part in m.group(1).split(","):
        bits = part.strip().split()
        if not bits:
            continue
        w = 0
        if len(bits) > 1 and bits[-1].endswith("w") and bits[-1][:-1].isdigit():
            w = int(bits[-1][:-1])
        if w > best_w:
            best, best_w = bits[0], w
    return best


def wp_media_url(media):
    md = media.get("media_details") or {}
    best, best_score = "", -1
    for v in (md.get("sizes") or {}).values():
        w = int(v.get("width") or 0)
        h = int(v.get("height") or 0)
        if v.get("source_url") and w * h > best_score:
            best, best_score = v["source_url"], w * h
    src = media.get("source_url") or ""
    if src:
        sw, sh = int(md.get("width") or 0), int(md.get("height") or 0)
        if not best or sw * sh >= best_score:
            best = src
    return best


def wp_normalize_post(post):
    t = post.get("title")
    if isinstance(t, dict):
        t = t.get("rendered") or ""
    title = clean_text(str(t or ""))
    c = post.get("content")
    content = (c.get("rendered") if isinstance(c, dict) else (c or "")) or ""

    sources, seen_v = [], set()
    for u in (
        re.findall(r'<source[^>]+src=["\']([^"\']+)["\']', content, re.I)
        + re.findall(r'<video[^>]+src=["\']([^"\']+)["\']', content, re.I)
        + re.findall(r'<iframe[^>]+src=["\']([^"\']+)["\']', content, re.I)
    ):
        u = html_mod.unescape(u).strip()
        if not u.lower().startswith("http"):
            continue
        key = urlparse(u)._replace(query="").geturl()
        if key in seen_v:
            continue
        seen_v.add(key)
        sources.append({"embedUrl": u})

    images, seen_i = [], set()
    for tag in re.findall(r"<img[^>]+>", content, re.I):
        u = _srcset_best(tag)
        if not u:
            m = re.search(r'(?:data-src|src)=["\']([^"\']+)["\']', tag, re.I)
            u = m.group(1) if m else None
        if not u:
            continue
        u = html_mod.unescape(u).strip()
        if not u.lower().startswith("http"):
            continue
        wm_ = re.search(r'width=["\']?(\d+)', tag, re.I)
        hm_ = re.search(r'height=["\']?(\d+)', tag, re.I)
        if wm_ and hm_ and int(wm_.group(1)) < 60 and int(hm_.group(1)) < 60:
            continue
        key = urlparse(u)._replace(query="").geturl()
        if key in seen_i:
            continue
        seen_i.add(key)
        images.append({"url": u})

    return {
        "id": post.get("id"),
        "title": title,
        "slug": post.get("slug") or "",
        "link": post.get("link") or "",
        "primaryModelSlug": "",
        "images": images,
        "sources": sources,
    }


def wp_fetch_detail_html(base, url, pid=None):
    html_text = _fetch_html_via_guard(base, url)
    title_m = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.S | re.I)
    title = clean_text(title_m.group(1)) if title_m else ""
    title = re.sub(r"\s*[-|–]\s*hunkypinoy.*$", "", title, flags=re.I).strip()
    post_obj = {
        "id": pid if isinstance(pid, int) else int(hashlib.sha1(url.encode("utf-8")).hexdigest()[:8], 16),
        "title": title,
        "slug": urlparse(url).path.strip("/").split("/")[-1],
        "link": url,
        "content": html_text,
    }
    return wp_normalize_post(post_obj)


def wp_fetch_detail(base, pid, url=""):
    r = http_get(f"{base}/wp-json/wp/v2/posts/{pid}", headers={"Accept": "application/json"}, timeout=60)
    if r.status_code == 403 and url:
        log(f"  [wp] detail #{pid} 403 -> HTML fallback ({url[:80]})")
        return wp_fetch_detail_html(base, url, pid=pid)
    r.raise_for_status()
    post = r.json() or {}
    d = wp_normalize_post(post)
    fm = post.get("featured_media")
    if fm:
        try:
            r2 = http_get(
                f"{base}/wp-json/wp/v2/media/{fm}",
                params={"_fields": "id,source_url,media_details"},
                headers={"Accept": "application/json"},
                timeout=40,
            )
            if r2.ok:
                u = wp_media_url(r2.json() or {})
                if u and all(urlparse(x["url"]).path != urlparse(u).path for x in d["images"]):
                    d["images"].insert(0, {"url": urljoin(base + "/", u)})
        except Exception as e:
            log(f"  [wp] featured media {fm} failed: {e}")
    return d


def fetch_detail(site, base, pid, url=""):
    if is_wp(site):
        return wp_fetch_detail(base, pid, url=url)
    r = http_get(f"{base}/api/posts/{pid}", headers={"Accept": "application/json"}, timeout=40)
    r.raise_for_status()
    return (r.json() or {}).get("data") or {}


def site_base(cfg, name):
    for s in cfg.get("sites") or []:
        if s.get("name") == name:
            return s["base_url"].rstrip("/")
    return ""


def claim_next(conn, cfg):
    max_posts = max(1, int((cfg.get("run") or {}).get("max_posts_per_run", 3)))
    # Mag-scan ng mas maraming candidates kaysa send budget: ang duplicate/already-sent
    # skips ay hindi dapat umubos sa slots para sa valid na pending backlog.
    scan_limit = max(max_posts, min(max_posts * 25, 250))
    # I-recover ang interrupted posts. Per-step records below prevent re-sending
    # already-confirmed Telegram messages; ambiguous sends are checked by marker.
    want = only_sites()
    # Both queues are eligible; new posts always take priority over backlog.
    sql = "SELECT site, post_id, url, title, date, attempts FROM posts WHERE status IN ('pending','sending')"
    params = []
    if want:
        sql += " AND site IN (%s)" % ",".join("?" for _ in want)
        params += sorted(want)
    sql += " ORDER BY CASE WHEN queue_type='new' THEN 0 ELSE 1 END, date DESC, post_id DESC LIMIT ?"
    params.append(scan_limit)
    rows = conn.execute(sql, params).fetchall()
    for r in rows:
        conn.execute("UPDATE posts SET status='sending' WHERE site=? AND post_id=?", (r[0], r[1]))
    conn.commit()
    return rows


def mark_sent(conn, site, pid, title, note=None):
    stamp = now_iso()
    conn.execute(
        "UPDATE posts SET status='sent', sent_at=?, error=? WHERE site=? AND post_id=?",
        (stamp, note, site, pid),
    )
    h = title_hash(title)
    if h:
        conn.execute(
            "INSERT OR IGNORE INTO titles(title_hash, site, post_id, at) VALUES(?,?,?,?)",
            (h, site, pid, stamp),
        )
    conn.commit()


def mark_skipped(conn, site, pid, reason):
    conn.execute(
        "UPDATE posts SET status='skipped', error=? WHERE site=? AND post_id=?",
        (reason, site, pid),
    )
    conn.commit()


def mark_failed(conn, site, pid, err, max_attempts):
    row = conn.execute("SELECT attempts FROM posts WHERE site=? AND post_id=?", (site, pid)).fetchone()
    attempts = (row[0] if row else 0) + 1
    status = "failed" if attempts >= max_attempts else "pending"
    conn.execute(
        "UPDATE posts SET attempts=?, status=?, error=? WHERE site=? AND post_id=?",
        (attempts, status, (err or "")[:500], site, pid),
    )
    conn.commit()


def is_dup_title(conn, title):
    h = title_hash(title)
    if not h:
        return False
    return conn.execute("SELECT 1 FROM titles WHERE title_hash=?", (h,)).fetchone() is not None


async def process_post(conn, cfg, row, base, dry, client, chat, bot_token, bot_chat_id):
    site_name, pid, url, title, date, attempts = row
    site = site_cfg(cfg, site_name)
    d = await asyncio.to_thread(fetch_detail, site, base, pid, url or "")
    title = clean_title(d.get("title") or title or "")
    if is_wp(site):
        url = d.get("link") or url
    else:
        model = d.get("primaryModelSlug") or ""
        slug = d.get("slug") or ""
        if model and slug:
            url = f"{base}/{model}/post/{slug}"

    prefix = f"{site_name}_{pid}"
    tmp = tempfile.mkdtemp(prefix=f"post_{prefix}_")
    try:
        log(f"  [{site_name}#{pid}] {title[:70]}")
        t_media = time.monotonic()
        images = await asyncio.to_thread(fetch_images, cfg, base, d, tmp, prefix)
        videos = await asyncio.to_thread(fetch_videos, cfg, base, d, tmp, prefix)
        log(f"  [{site_name}#{pid}] media: {len(images)} images, {len(videos)} videos ({time.monotonic() - t_media:.0f}s)")
        if not images and not videos:
            raise RuntimeError("walang na-process na media")

        if dry:
            outdir = os.path.join(OUT_DIR, prefix)
            os.makedirs(outdir, exist_ok=True)
            with open(os.path.join(outdir, "title.txt"), "w", encoding="utf-8") as f:
                f.write(f"{title}\n{url}\n")
            for pth in images + videos:
                shutil.copy2(pth, outdir)
            log(f"  [dry-run] saved -> {outdir}")
            return True, url

        delay = float((cfg.get("telegram") or {}).get("delay_between_messages", 3) or 0)
        mode = str((cfg.get("media") or {}).get("image_mode") or "jpeg").strip().lower()

        # TITLE step: skip if DB says sent; if DB write was interrupted after
        # Telegram accepted the send, locate the stable marker in chat history.
        title_key = "title"
        title_marker = step_marker(site_name, pid, title_key)
        step = get_step(conn, site_name, pid, title_key)
        if not step or step[0] != "sent":
            existing = await find_marker_message(client, chat, title_marker)
            if existing:
                set_step(conn, site_name, pid, title_key, "sent", [existing.id])
                log(f"  [recover] title already exists (message {existing.id})")
            else:
                set_step(conn, site_name, pid, title_key, "sending")
                try:
                    msg = await tg_send_title(bot_token, bot_chat_id, title, title_marker, cfg=cfg)
                    set_step(conn, site_name, pid, title_key, "sent", [int(msg["message_id"])])
                except Exception as e:
                    # Do not immediately resend: next run first reconciles marker.
                    set_step(conn, site_name, pid, title_key, "uncertain", error=str(e))
                    raise

        groups = []
        if mode in ("jpg", "jpeg"):
            if images or videos:
                groups.append(("media", images + videos, False))
        else:
            if images:
                groups.append(("images", images, True))
            if videos:
                groups.append(("videos", videos, False))

        for group_key, paths, force_doc in groups:
            for idx, path_group in enumerate(chunks(paths, 10), start=1):
                step_key = f"{group_key}_{idx}"
                marker = step_marker(site_name, pid, step_key)
                step = get_step(conn, site_name, pid, step_key)
                if step and step[0] == "sent":
                    continue
                existing = await find_marker_message(client, chat, marker)
                if existing:
                    set_step(conn, site_name, pid, step_key, "sent", [existing.id])
                    log(f"  [recover] {step_key} already exists (message {existing.id})")
                    continue
                set_step(conn, site_name, pid, step_key, "sending")
                try:
                    sent_ids = await tg_send_media(
                        bot_token, bot_chat_id, path_group, delay=delay, force_document=force_doc,
                        marker_prefix=marker,
                    )
                    set_step(conn, site_name, pid, step_key, "sent", sent_ids)
                except Exception as e:
                    set_step(conn, site_name, pid, step_key, "uncertain", error=str(e))
                    raise
        return True, url
    finally:
        await asyncio.to_thread(shutil.rmtree, tmp, ignore_errors=True)


async def run_all(cfg):
    os.makedirs(STATE_DIR, exist_ok=True)
    conn = sqlite3.connect(STATE_DB)
    init_db(conn)
    dry = is_dry(cfg)
    budget_min = float((cfg.get("run") or {}).get("time_budget_minutes", 0) or 0)
    start_ts = time.monotonic()
    setup_guards(cfg)
    want = only_sites()
    sites = [s for s in (cfg.get("sites") or []) if not want or (s.get("name") or "").lower() in want]
    log(f"start — dry_run={dry}, sites={len(sites)}" + (f" (ONLY_SITES={','.join(sorted(want))})" if want else ""))

    # Read-only queue diagnostics: explain why discovered posts are not claimable.
    try:
        log("[db-diagnostic] records by status and queue_type:")
        for status, queue_type, total in conn.execute(
            "SELECT status, queue_type, COUNT(*) FROM posts GROUP BY status, queue_type ORDER BY status, queue_type"
        ).fetchall():
            log(f"[db-diagnostic] status={status} queue_type={queue_type} count={total}")
        pending_new = conn.execute(
            "SELECT COUNT(*) FROM posts WHERE status IN ('pending','sending') AND queue_type='new'"
        ).fetchone()[0]
        pending_backfill = conn.execute(
            "SELECT COUNT(*) FROM posts WHERE status IN ('pending','sending') AND queue_type='backfill'"
        ).fetchone()[0]
        log(f"[db-diagnostic] claimable_new={pending_new}; excluded_backfill={pending_backfill}; new_posts_only={bool((cfg.get('run') or {}).get('new_posts_only', True))}")
        for site_name, post_id, date, status, queue_type, title in conn.execute(
            "SELECT site, post_id, date, status, queue_type, title FROM posts "
            "WHERE status IN ('pending','sending') ORDER BY date DESC, post_id DESC LIMIT 10"
        ).fetchall():
            log(f"[db-diagnostic] pending_sample site={site_name} id={post_id} date={date} status={status} type={queue_type} title={(title or '')[:90]}")
    except Exception as diagnostic_error:
        log(f"[db-diagnostic] ERROR: {type(diagnostic_error).__name__}: {diagnostic_error}")

    for site in sites:
        try:
            n = discover(conn, site, cfg)
            log(f"[discover] {site.get('name')}: +{n} bago sa queue")
        except Exception as e:
            log(f"[discover] {site.get('name')} ERROR: {type(e).__name__}: {e}")

    rows = claim_next(conn, cfg)
    log(f"[queue] {len(rows)} post ang ipoproseso ngayong run")

    client = None
    chat = None
    recent = []
    recent_titles = set()
    bot_token = (os.environ.get("BOT_TOKEN") or "").strip()
    bot_chat_id = (
        os.environ.get("TG_CHAT_ID", "").strip()
        or os.environ.get("TG_CHANNEL_ID", "").strip()
        or os.environ.get("TG_GROUP_ID", "").strip()
        or str((cfg.get("telegram") or {}).get("group") or "").strip()
    )
    if not dry:
        if not bot_token:
            raise RuntimeError("Kulang ang BOT_TOKEN secret; hindi maaaring mag-send gamit ang Bot API.")
        if not bot_chat_id:
            raise RuntimeError("Kulang ang TG_CHAT_ID/TG_GROUP_ID destination para sa Bot API.")
        await asyncio.to_thread(bot_api_preflight, bot_token, bot_chat_id)
        client, chat = await connect_telegram(cfg)
        recent = await load_recent_texts(client, chat, limit=500)
        recent_titles = recent_title_hashes(recent)

    max_attempts = int((cfg.get("run") or {}).get("max_attempts", 3))
    delay_posts = float((cfg.get("telegram") or {}).get("delay_between_posts", 20) or 0)

    max_posts = max(1, int((cfg.get("run") or {}).get("max_posts_per_run", 3)))
    completed_posts = 0

    try:
        for idx, row in enumerate(rows):
            if completed_posts >= max_posts:
                remaining = rows[idx:]
                for r2 in remaining:
                    conn.execute("UPDATE posts SET status='pending' WHERE site=? AND post_id=?", (r2[0], r2[1]))
                conn.commit()
                log(f"[queue] naabot ang limit na {max_posts} successful posts; {len(remaining)} candidates ibinalik sa pending")
                break
            site_name, pid, url, title, date, attempts = row
            if budget_min and (time.monotonic() - start_ts) > budget_min * 60:
                rest = rows[idx:]
                for r2 in rest:
                    conn.execute("UPDATE posts SET status='pending' WHERE site=? AND post_id=?", (r2[0], r2[1]))
                conn.commit()
                log(f"[budget] lumagpas sa {budget_min:g} min — {len(rest)} post itinabi sa susunod na run")
                break
            base = site_base(cfg, site_name)
            current_title_hash = title_hash(title)
            if is_dup_title(conn, title) or (current_title_hash and current_title_hash in recent_titles):
                mark_skipped(conn, site_name, pid, "duplicate title (database or Telegram history)")
                log(f"[skip] {site_name}#{pid} duplicate title (database or Telegram history)")
                continue
            if url and any(url in t for t in recent):
                mark_sent(conn, site_name, pid, title, note="already in chat")
                log(f"[skip] {site_name}#{pid} nakita na sa chat (recent messages)")
                continue
            try:
                ok, final_url = await process_post(conn, cfg, row, base, dry, client, chat, bot_token, bot_chat_id)
                err = ""
            except Exception as e:
                ok, err = False, f"{type(e).__name__}: {e}"
                log(f"[error] {site_name}#{pid}: {err}")
            if ok:
                completed_posts += 1
                if dry:
                    conn.execute("UPDATE posts SET status='pending' WHERE site=? AND post_id=?", (site_name, pid))
                    conn.commit()
                    log(f"[dry] {site_name}#{pid} OK (nanatiling pending; {completed_posts}/{max_posts})")
                else:
                    mark_sent(conn, site_name, pid, title)
                    if current_title_hash:
                        recent_titles.add(current_title_hash)
                    recent.append(final_url or url or "")
                    log(f"[sent] {site_name}#{pid} ({completed_posts}/{max_posts})")
            elif dry:
                conn.execute("UPDATE posts SET status='pending' WHERE site=? AND post_id=?", (site_name, pid))
                conn.commit()
                log(f"[dry-fail] {site_name}#{pid}: {err}")
            else:
                mark_failed(conn, site_name, pid, err, max_attempts)
                log(f"[failed] {site_name}#{pid} (attempt {attempts + 1}/{max_attempts})")
            if delay_posts and idx < len(rows) - 1:
                await asyncio.sleep(delay_posts)
    finally:
        if client:
            await client.disconnect()
        conn.close()
    log("done")


def main():
    cfg = load_config()
    asyncio.run(run_all(cfg))


if __name__ == "__main__":
    main()
