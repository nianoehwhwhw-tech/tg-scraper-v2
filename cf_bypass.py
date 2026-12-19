"""Cloudflare Managed Challenge helper (Camoufox / Camoucat Firefox)."""
from __future__ import annotations

import concurrent.futures
import json
import os
import sys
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
        self.proxy_url = (os.getenv("CF_PROXY") or "").strip()
        self.session = self._make_session(self.proxy_url)
        self.ua = ""
        self.solved_at = 0.0
        self.api_blocked = False
        self._lock = threading.Lock()
        self._resolve_attempts = 0

    @staticmethod
    def _make_session(proxy_url):
        s = requests.Session()
        if proxy_url:
            s.proxies.update({"http": proxy_url, "https": proxy_url})
        s.headers.update({
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
        })
        return s

    def matches(self, url):
        h = (urlparse(url).hostname or "").lower()
        return bool(h) and (h == self.host or h.endswith("." + self.host))

    def _camou_kwargs(self, proxy_url):
        headless_mode = "virtual" if sys.platform.startswith("linux") else True
        kwargs = dict(
            headless=headless_mode,
            telemetry=False,
            humanize=True,
            locale="en-US",
            disable_coop=True,
            geoip=False,
        )
        if proxy_url:
            ff_proxy = proxy_url.replace("socks5h://", "socks5://")
            kwargs["proxy"] = {"server": ff_proxy}
        return kwargs

    def _run_camoufox(self, proxy_url):
        warnings.filterwarnings("ignore")
        from camoufox.sync_api import Camoufox

        t0 = time.time()
        txt = ""
        with Camoufox(**self._camou_kwargs(proxy_url)) as browser:
            page = browser.new_page()
            resp = page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=60000)
            self.log(f"  [cf] homepage goto: status={getattr(resp, 'status', '?')} url={page.url[:90]}")

            ok = False
            clicks = 0
            api_tested = False
            while time.time() - t0 < self.max_wait:
                time.sleep(3)
                cookies = page.context.cookies()
                has_cf = any(c.get("name") == "cf_clearance" for c in cookies)

                try:
                    txt = page.evaluate("document.body ? document.body.innerText : ''") or ""
                    title = (page.title() or "").lower()
                except Exception:
                    txt = ""
                    title = ""

                if _looks_blocked(txt):
                    raise RuntimeError(f"Cloudflare block: {txt[:140]!r}")

                is_cf_page = (
                    "just a moment" in title
                    or "security verification" in title
                    or "verify you are human" in txt.lower()
                )

                if has_cf or (not is_cf_page and len(txt.strip()) > 100):
                    if not api_tested:
                        api_tested = True
                        try:
                            api_res = page.evaluate(
                                """async (u) => {
                                    const r = await fetch(u, {credentials: 'include'});
                                    return {status: r.status, text: (await r.text()).slice(0, 200)};
                                }""",
                                self.solve_url,
                            )
                            status = api_res.get("status")
                            self.log(f"  [cf] in-page api check: status={status}")
                            if status == 403:
                                self.api_blocked = True
                        except Exception as e:
                            self.log(f"  [cf] in-page api check err: {e}")
                    ok = True
                    break

                if clicks < 15:
                    clicks += self._try_click_checkbox(page)

            ua = page.evaluate("navigator.userAgent")
            cookies = page.context.cookies()
        if not ok:
            raise RuntimeError(
                f"CF challenge timeout pagkatapos ng {int(time.time() - t0)}s: {txt[:140]!r}"
            )
        return ua, cookies

    def _browser_solve(self):
        if self.proxy_url:
            try:
                return self._run_camoufox(self.proxy_url)
            except Exception as e:
                if "NS_ERROR_" in str(e) or "ERR_PROXY" in str(e) or "ERR_SOCKS" in str(e):
                    self.log(f"  [cf] proxy failed ({e}), fallback sa direct connection...")
                    self.proxy_url = ""
                    self.session = self._make_session("")
                else:
                    raise
        return self._run_camoufox("")

    @staticmethod
    def _try_click_checkbox(page):
        try:
            for selector in (
                "iframe[src*='cloudflare.com']",
                "iframe[title*='Cloudflare']",
                "iframe[title*='widget']",
            ):
                iframe = page.locator(selector).first
                if iframe.count() == 0:
                    continue
                box = iframe.bounding_box()
                if not box or box["width"] < 20 or box["height"] < 20:
                    continue
                page.mouse.click(box["x"] + 28, box["y"] + box["height"] / 2)
                return 1
        except Exception:
            pass
        return 0

    def ensure(self, force=False):
        with self._lock:
            fresh = self.ua and self.solved_at and (time.time() - self.solved_at) < self.ttl
            if fresh and not force:
                return
            if force and self._resolve_attempts >= 1:
                self.log("[cf] naabot na ang max re-solve limit (1) -> hindi na magre-re-solve")
                return
            if self.solved_at:
                self.log("[cf] cf_clearance expired o na-challenge ulit -> re-solve")
            t0 = time.time()
            self._resolve_attempts += 1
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
                        path=c.get("path") or "/",
                    )
                    kept += 1
                except Exception:
                    pass
            self.session.headers["User-Agent"] = ua
            self.solved_at = time.time()
            has_cf = any(c.name == "cf_clearance" for c in self.session.cookies)
            self.log(
                f"[cf] solved in {int(time.time() - t0)}s — {kept} cookies, "
                f"cf_clearance={has_cf}, UA={ua[:64]}..."
            )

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
                return (
                    "just a moment" in body
                    or "cloudflare.com" in body
                    or "verify you are human" in body
                )
        return False

    def request(self, method, url, **kwargs):
        if not self.solved_at:
            # Probe muna nang walang browser: kung 200/JSON agad (hal. hunkypinoy.com),
            # hindi na kailangan mag-Camoufox. Mag-so-solve lang kung may challenge.
            resp = self.session.request(method, url, **kwargs)
            if not self._is_challenge(resp, kwargs.get("stream", False)):
                return resp
            self.log(f"[cf] {resp.status_code} challenge sa {url[:90]} -> solve")
            try:
                resp.close()
            except Exception:
                pass
            self.ensure()
            return self.session.request(method, url, **kwargs)
        self.ensure()
        resp = self.session.request(method, url, **kwargs)
        if "/wp-json/" in url and resp.status_code == 403 and self.api_blocked:
            return resp
        if self._is_challenge(resp, kwargs.get("stream", False)) and self._resolve_attempts < 2:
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

    def browser_fetch_text(self, url, accept="application/json, text/plain, */*"):
        """Kunin ang response gamit mismo ang in-page fetch() ng Camoufox.

        Ang sync Playwright/Camoufox ay hindi pwedeng mag-start sa loob ng
        asyncio loop (nag-crash dati ang `[discover] hunkypinoy`), kaya laging
        sa worker thread ito pinapatakbo.
        """
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            return ex.submit(self._browser_fetch_text_sync, url, accept).result()

    def _browser_fetch_text_sync(self, url, accept="application/json, text/plain, */*"):
        warnings.filterwarnings("ignore")
        from camoufox.sync_api import Camoufox

        with Camoufox(**self._camou_kwargs(self.proxy_url)) as browser:
            page = browser.new_page()
            page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=60000)
            t0 = time.time()
            clicks = 0
            while time.time() - t0 < self.max_wait:
                time.sleep(3)
                cookies = page.context.cookies()
                has_cf = any(c.get("name") == "cf_clearance" for c in cookies)
                try:
                    txt = page.evaluate("document.body ? document.body.innerText : ''") or ""
                    title = (page.title() or "").lower()
                except Exception:
                    txt, title = "", ""
                is_cf_page = (
                    "just a moment" in title
                    or "security verification" in title
                    or "verify you are human" in txt.lower()
                )
                if has_cf or (not is_cf_page and len(txt.strip()) > 100):
                    break
                if clicks < 15:
                    clicks += self._try_click_checkbox(page)

            res = page.evaluate(
                """async ({u, acc}) => {
                    const r = await fetch(u, {
                        credentials: 'include',
                        headers: { 'Accept': acc }
                    });
                    return {
                        status: r.status,
                        totalPages: r.headers.get('X-WP-TotalPages') || '0',
                        text: await r.text()
                    };
                }""",
                {"u": url, "acc": accept},
            )
        return res

    def browser_fetch_json(self, url, timeout=60):
        """Kunin ang JSON gamit mismo ang in-page fetch() ng Camoufox (same TLS + cf_clearance)."""
        res = self.browser_fetch_text(url, accept="application/json")
        if res["status"] == 400:
            return 400, [], 0
        if res["status"] == 403:
            return 403, [], 0
        if res["status"] != 200:
            raise RuntimeError(f"in-page fetch HTTP {res['status']}: {res['text'][:200]!r}")
        return 200, json.loads(res["text"]), int(res.get("totalPages") or 0)
