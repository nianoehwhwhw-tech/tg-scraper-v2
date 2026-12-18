"""Cloudflare Managed Challenge helper (Camoufox headless Firefox).

Para sa mga site na naka-Cloudflare challenge (hal. hunkypinoy.tv):

  1. Magbubukas ng headless Camoufox (Firefox-based stealth browser) sa WP REST
     JSON URL (https://<site>/wp-json/wp/v2/posts?per_page=1&_fields=id).
  2. Hihintayin na lumipas ang challenge (cf_clearance cookie). May click
     fallback kung lumabas ang "Verify you are human" checkbox.
  3. Kunin ang cookies + navigator.userAgent.
  4. Gagamitin sa requests.Session: parehong UA + cookies ang kailangan
     (ang cf_clearance ay IP + UA bound; sakop din ang mga subdomain gaya ng
     cdn2.<site> dahil .<site> ang domain ng cookie).
  5. Kapag 403 + "Cf-Mitigated: challenge" ulit (expired/nabago ang IP),
     automatic na mag-so-solve ulit at irereplay ang request.
"""
from __future__ import annotations

import concurrent.futures
import threading
import time
import warnings
from urllib.parse import urlparse

import requests

BLOCK_MARKERS = (
    "you have been blocked",
    "sorry, you have been blocked",
    "error 1020",
    "error 1009",
    "access denied",
)


def _looks_like_json(txt):
    s = (txt or "").lstrip()
    return s.startswith("[") or s.startswith("{")


def _looks_blocked(txt):
    low = (txt or "")[:800].lower()
    return any(m in low for m in BLOCK_MARKERS)


class CloudflareGuard:
    """CF challenge solver + requests session para sa isang site."""

    def __init__(self, base_url, log=print, ttl=1200, max_wait=240):
        self.base_url = base_url.rstrip("/")
        self.host = (urlparse(self.base_url).hostname or "").lower()
        self.solve_url = f"{self.base_url}/wp-json/wp/v2/posts?per_page=1&_fields=id"
        self.log = log
        self.ttl = ttl
        self.max_wait = max_wait
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
        })
        self.ua = ""
        self.solved_at = 0.0
        self._lock = threading.Lock()

    # -- host matching (kasama ang mga subdomain, hal. cdn2.<host>) ----------
    def matches(self, url):
        h = (urlparse(url).hostname or "").lower()
        return bool(h) and (h == self.host or h.endswith("." + self.host))

    # -- browser solve -------------------------------------------------------
    def _browser_solve(self):
        warnings.filterwarnings("ignore")
        from camoufox.sync_api import Camoufox  # lazy import: mabigat at may browser

        t0 = time.time()
        txt = ""
        with Camoufox(headless=True, telemetry=False, humanize=True, locale="en-US",
                      disable_coop=True, geoip=False) as browser:
            page = browser.new_page()
            resp = page.goto(self.solve_url, wait_until="domcontentloaded", timeout=90000)
            self.log(f"  [cf] browser goto: status={getattr(resp, 'status', '?')} url={page.url[:90]}")
            ok = False
            clicks = 0
            while time.time() - t0 < self.max_wait:
                time.sleep(3)
                try:
                    txt = page.evaluate("document.body ? document.body.innerText : ''") or ""
                except Exception:
                    txt = ""
                if _looks_like_json(txt):
                    ok = True
                    break
                if _looks_blocked(txt):
                    raise RuntimeError(f"Cloudflare block: {txt[:140]!r}")
                if clicks < 8:
                    clicks += self._try_click_checkbox(page)
            ua = page.evaluate("navigator.userAgent")
            cookies = page.context.cookies()
        if not ok:
            raise RuntimeError(
                f"CF challenge timeout pagkatapos ng {int(time.time() - t0)}s: {txt[:140]!r}")
        return ua, cookies

    @staticmethod
    def _try_click_checkbox(page):
        """Kung may 'Verify you are human' checkbox sa Turnstile iframe, i-click."""
        try:
            iframe = page.locator("iframe[src*='challenges.cloudflare.com']").first
            if iframe.count() == 0:
                return 0
            box = iframe.bounding_box()
            if not box:
                return 0
            for fr in page.frames:
                if "challenges.cloudflare.com" not in fr.url:
                    continue
                frag = ""
                has_cb = False
                try:
                    frag = fr.locator("body").inner_text(timeout=1500)
                except Exception:
                    pass
                try:
                    has_cb = fr.locator("input[type=checkbox]").count() > 0
                except Exception:
                    pass
                if has_cb or "verify you are human" in (frag or "").lower():
                    page.mouse.click(box["x"] + 32, box["y"] + box["height"] / 2)
                    return 1
        except Exception:
            pass
        return 0

    # -- session management --------------------------------------------------
    def ensure(self, force=False):
        with self._lock:
            fresh = self.ua and self.solved_at and (time.time() - self.solved_at) < self.ttl
            if fresh and not force:
                return
            if self.solved_at:
                self.log("[cf] cf_clearance expired o na-challenge ulit -> re-solve")
            t0 = time.time()
            # Ang sync Playwright/Camoufox ay hindi pwedeng mag-start sa loob ng
            # asyncio loop, kaya laging sa worker thread ito pinapatakbo.
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                ua, cookies = ex.submit(self._browser_solve).result()
            self.ua = ua
            self.session.cookies.clear()
            kept = 0
            for c in cookies:
                dom = (c.get("domain") or "").lstrip(".").lower()
                if not dom:
                    continue
                if not (self.host == dom or self.host.endswith("." + dom)):
                    continue
                try:
                    self.session.cookies.set(
                        c["name"], c.get("value", ""),
                        domain=c.get("domain") or self.host,
                        path=c.get("path") or "/")
                    kept += 1
                except Exception:
                    pass
            self.session.headers["User-Agent"] = ua
            self.solved_at = time.time()
            has_cf = any(c.name == "cf_clearance" for c in self.session.cookies)
            self.log(f"[cf] solved in {int(time.time() - t0)}s — {kept} cookies, "
                     f"cf_clearance={has_cf}, UA={ua[:64]}...")

    @staticmethod
    def _is_challenge(resp, stream=False):
        if (resp.headers.get("cf-mitigated") or "").lower() == "challenge":
            return True
        if resp.status_code in (403, 503) and not stream:
            ct = (resp.headers.get("content-type") or "").lower()
            if "text/html" in ct:
                try:
                    body = (resp.text or "")[:4000].lower()
                except Exception:
                    return False
                return ("just a moment" in body or "challenges.cloudflare.com" in body
                        or "verify you are human" in body)
        return False

    def request(self, method, url, **kwargs):
        self.ensure()
        resp = self.session.request(method, url, **kwargs)
        if self._is_challenge(resp, kwargs.get("stream", False)):
            self.log(f"[cf] {resp.status_code} challenge sa {url[:90]} -> re-solve")
            try:
                resp.close()
            except Exception:
                pass
            self.ensure(force=True)
            resp = self.session.request(method, url, **kwargs)
        return resp

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)
