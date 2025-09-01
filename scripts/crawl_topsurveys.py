#!/usr/bin/env python3
import asyncio
import json
import os
import re
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional, Set, Tuple
from urllib.parse import urljoin, urlparse
import hashlib

from scrapling.fetchers import Fetcher
from scrapling.engines import AsyncDynamicSession


BASE = "https://app.topsurveys.app"
SEED = f"{BASE}/surveys"
OUTPUT_ROOT = Path("data")
TS = time.strftime("%Y%m%d-%H%M%S")
OUT_DIR = OUTPUT_ROOT / f"crawl-{TS}" / urlparse(BASE).netloc
INDEX_FILE = OUT_DIR / "index.jsonl"
SCREEN_DIR = OUT_DIR / "screenshots"
LINK_DIR = OUT_DIR / "link-dumps"

# Defaults (can be overridden via env vars)
MAX_DEPTH = int(os.getenv("CRAWL_MAX_DEPTH", "3"))
CONCURRENCY = int(os.getenv("CRAWL_CONCURRENCY", "3"))
REQUEST_DELAY = float(os.getenv("CRAWL_DELAY_S", "0.75"))
RESPECT_ROBOTS = os.getenv("CRAWL_RESPECT_ROBOTS", "1") not in ("0", "false", "False")

EMAIL = os.getenv("TOPSURVEYS_EMAIL")
PASSWORD = os.getenv("TOPSURVEYS_PASSWORD")


@dataclass
class PageRecord:
    url: str
    status: int
    depth: int
    path: str


def sanitize_path(u: str) -> str:
    """Generate a filesystem path for a URL under OUT_DIR."""
    p = urlparse(u)
    path = p.path
    if not path or path.endswith("/"):
        path = path + "index"
    # Keep directory structure under surveys/
    # Ensure safe characters
    safe = re.sub(r"[^A-Za-z0-9._\-/]", "_", path)
    # Ensure it begins with a slash
    if not safe.startswith("/"):
        safe = "/" + safe
    return safe + ".html"


def in_scope(u: str) -> bool:
    try:
        pu = urlparse(u)
        pb = urlparse(BASE)
        return (pu.scheme in ("http", "https") and pu.netloc == pb.netloc and pu.path.startswith("/surveys"))
    except Exception:
        return False


def _link_dump_path(u: str) -> Path:
    h = hashlib.sha1(u.encode("utf-8")).hexdigest()
    return LINK_DIR / f"{h}.json"


def write_link_dump(u: str, links: Set[str]) -> None:
    try:
        LINK_DIR.mkdir(parents=True, exist_ok=True)
        with open(_link_dump_path(u), "w", encoding="utf-8") as f:
            json.dump(sorted(list(links)), f, ensure_ascii=False)
    except Exception:
        pass


def read_link_dump(u: str) -> Set[str]:
    try:
        p = _link_dump_path(u)
        if p.exists():
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
                return {s for s in data if isinstance(s, str) and in_scope(s)}
    except Exception:
        return set()
    return set()


async def check_robots() -> bool:
    if not RESPECT_ROBOTS:
        return True
    robots_url = urljoin(BASE + "/", "robots.txt")
    try:
        resp = Fetcher.get(robots_url, follow_redirects=True)
        if resp.status != 200:
            return True
        txt = resp.text
        # Very simple Disallow check for /surveys
        ua_blocks = []
        current_user_agent = None
        for line in txt.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.lower().startswith("user-agent:"):
                current_user_agent = line.split(":", 1)[1].strip()
            elif line.lower().startswith("disallow:"):
                path = line.split(":", 1)[1].strip() or "/"
                ua_blocks.append((current_user_agent, path))
        # If any Disallow specifically blocks /surveys or / for *
        for agent, path in ua_blocks:
            if agent in ("*", None):
                if path == "/" or "/surveys".startswith(path.rstrip("*")):
                    return False
        return True
    except Exception:
        return True


async def login_action(page):
    """A page_action callback that attempts login if a login form is present.

    It tries common selectors; if already logged in, it will be a no-op.
    """
    # If no credentials, nothing to do
    if not EMAIL or not PASSWORD:
        return page

    try:
        # If already on surveys or authenticated, do not return early; allow SPA link collection below
        # We'll still proceed to the rendering/screenshot/collection section.
        # If specific login UI isn't present, the fill/click logic will simply no-op.

        # Save initial screenshot for debugging
        try:
            ts = str(int(time.time()*1000))
            await page.screenshot(path=str(SCREEN_DIR / f"login_before_{ts}.png"), full_page=True)
        except Exception:
            pass

        # Give SPA time to hydrate
        try:
            await page.wait_for_load_state("networkidle")
        except Exception:
            pass
        await page.wait_for_timeout(500)  # small buffer for hydration

        # Prefer robust role/label based queries
        email_box = None
        password_box = None
        submit_btn = None

        # Try label-based
        try:
            email_box = page.get_by_label(re.compile(r"email", re.I)).first
        except Exception:
            email_box = None
        try:
            password_box = page.get_by_label(re.compile(r"password", re.I)).first
        except Exception:
            password_box = None

        # Try placeholder-based if needed
        if not email_box or await email_box.count() == 0:
            email_box = page.get_by_placeholder(re.compile(r"email|e-mail", re.I)).first
        if not password_box or await password_box.count() == 0:
            password_box = page.get_by_placeholder(re.compile(r"password|pass", re.I)).first

        # Fallback to attribute selectors
        if (not email_box) or (await email_box.count() == 0):
            email_box = page.locator('input[type="email"], input[name*="email" i], input#email, input[name="username" i], input[name*="user" i]').first
        if (not password_box) or (await password_box.count() == 0):
            password_box = page.locator('input[type="password"], input[name*="pass" i], input#password').first

        # As a last resort: pick visible text inputs
        if (not email_box) or (await email_box.count() == 0):
            email_box = page.locator('input[type="text"]:visible').first

        # Find submit button via role/name or attributes
        try:
            submit_btn = page.get_by_role("button", name=re.compile(r"(log.?in|sign.?in|continue|submit|next)", re.I)).first
        except Exception:
            submit_btn = None
        if (not submit_btn) or (await submit_btn.count() == 0):
            submit_btn = page.locator('button[type="submit"], input[type="submit"], button:has-text("Log in"), button:has-text("Sign in"), button:has-text("Continue"), button:has-text("Next")').first

        # If only email is visible (two-step flow), handle step 1 then step 2
        if email_box and (await email_box.count() > 0) and ((not password_box) or (await password_box.count() == 0)):
            try:
                await email_box.fill("")
            except Exception:
                pass
            await email_box.fill(EMAIL)
            # Prefer a 'Continue' button for step 1
            cont = page.get_by_role("button", name=re.compile(r"continue", re.I))
            if await cont.count() > 0:
                await cont.first.click()
            elif submit_btn and (await submit_btn.count() > 0):
                await submit_btn.click()
            else:
                await email_box.press("Enter")

            # Wait for password field to appear
            try:
                await page.wait_for_selector('input[type="password"], input[name*="pass" i], input#password', timeout=20000)
            except Exception:
                pass
            # Refresh references after navigation/change
            password_box = page.locator('input[type="password"], input[name*="pass" i], input#password').first
            if await password_box.count() == 0:
                try:
                    password_box = page.get_by_label(re.compile(r"password", re.I)).first
                except Exception:
                    pass

            # If password field is now visible, complete step 2
            if password_box and (await password_box.count() > 0):
                try:
                    await password_box.fill("")
                except Exception:
                    pass
                await password_box.fill(PASSWORD)
                # Refresh submit button on the new page
                try:
                    submit_btn = page.get_by_role("button", name=re.compile(r"(log.?in|sign.?in|submit)", re.I)).first
                except Exception:
                    submit_btn = page.locator('button[type="submit"], input[type="submit"], button:has-text("Log in"), button:has-text("Sign in")').first
                if submit_btn and (await submit_btn.count() > 0):
                    await submit_btn.click()
                else:
                    await password_box.press("Enter")

        # If we found both fields, try to login
        if email_box and password_box and (await email_box.count() > 0) and (await password_box.count() > 0):
            # Clear then fill to avoid autofill conflicts
            try:
                await email_box.fill("")
            except Exception:
                pass
            await email_box.fill(EMAIL)
            await password_box.fill(PASSWORD)
            if submit_btn and (await submit_btn.count() > 0):
                await submit_btn.click()
            else:
                await password_box.press("Enter")

            # Wait for redirect or availability of surveys
            try:
                await page.wait_for_url(re.compile(r".*/surveys.*"), timeout=25000)
            except Exception:
                try:
                    await page.wait_for_selector('a[href^="/surveys"]', timeout=25000)
                except Exception:
                    # Manually navigate in case the app doesn't redirect automatically
                    try:
                        await page.goto(f"{BASE}/surveys", wait_until="networkidle")
                    except Exception:
                        pass

        # Regardless of the path above, if we are on surveys now, render and collect SPA links
        try:
            if page.url and "/surveys" in page.url:
                try:
                    await page.wait_for_load_state("networkidle")
                except Exception:
                    pass
                try:
                    await page.wait_for_selector('a[href]', timeout=8000)
                except Exception:
                    await page.wait_for_timeout(1500)
                ts3 = str(int(time.time()*1000))
                try:
                    await page.screenshot(path=str(SCREEN_DIR / f"surveys_after_{ts3}.png"), full_page=True)
                except Exception:
                    pass
                js = """
                (() => {
                    const abs = u => { try { return new URL(u, location.href).href } catch { return null } };
                    const set = new Set();
                    document.querySelectorAll('a[href]').forEach(a => { const h=abs(a.getAttribute('href')); if (h) set.add(h) });
                    document.querySelectorAll('[data-href]').forEach(el => { const h=abs(el.getAttribute('data-href')); if (h) set.add(h) });
                    document.querySelectorAll('[role="link"],[role="button"]').forEach(el => {
                      ['href','data-href','to'].forEach(attr => { const v=el.getAttribute && el.getAttribute(attr); if (v) { const h=abs(v); if (h) set.add(h) }});
                      const oc = el.getAttribute && el.getAttribute('onclick');
                      if (oc) {
                        const m = oc.match(/['\"](\/[^'\"\s]+)['\"]/g) || [];
                        m.forEach(s => { const val=s.slice(1,-1); const h=abs(val); if (h) set.add(h) });
                      }
                    });
                    return Array.from(set);
                })()
                """
                try:
                    found = await page.evaluate(js)
                    if isinstance(found, list):
                        py_links = {str(x) for x in found if isinstance(x, str)}
                    else:
                        py_links = set()
                except Exception:
                    py_links = set()
                filtered = {x for x in py_links if in_scope(x)}
                try:
                    write_link_dump(page.url, filtered)
                except Exception:
                    pass
        except Exception:
            pass
        # Save after-attempt screenshot for debugging
        try:
            ts2 = str(int(time.time()*1000))
            await page.screenshot(path=str(SCREEN_DIR / f"login_after_{ts2}.png"), full_page=True)
        except Exception:
            pass
        return page
    except Exception:
        # Best effort; proceed
        return page


async def fetch_and_save(session: AsyncDynamicSession, url: str, depth: int) -> Tuple[Optional[int], Optional[str], Optional[str]]:
    try:
        print(f"[crawl] fetching depth={depth} url={url}")
        resp = await session.fetch(url)
        # Ensure we land on /surveys after login redirects
        try:
            if url == SEED and (not getattr(resp, "url", "").startswith(SEED)):
                resp = await session.fetch(SEED)
        except Exception:
            pass
        status = getattr(resp, "status", 0)
        # Save HTML
        rel_path = sanitize_path(resp.url if getattr(resp, "url", None) else url)
        out_path = OUT_DIR / rel_path.lstrip("/")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(str(resp.html_content))
        print(f"[crawl] saved {out_path} (status={status})")
        # Index record
        rec = PageRecord(url=resp.url, status=status, depth=depth, path=str(out_path.relative_to(OUT_DIR)))
        with open(INDEX_FILE, "a", encoding="utf-8") as idx:
            idx.write(json.dumps(asdict(rec), ensure_ascii=False) + "\n")
        return status, resp.url, str(resp.html_content)
    except Exception as e:
        # Log minimal failure info
        rec = PageRecord(url=url, status=0, depth=depth, path="")
        with open(INDEX_FILE, "a", encoding="utf-8") as idx:
            idx.write(json.dumps({**asdict(rec), "error": str(e)}) + "\n")
        print(f"[crawl] ERROR url={url} depth={depth}: {e}")
        return None, None, None


def extract_links(html: str, base_url: str) -> Set[str]:
    from scrapling.parser import Selector

    sel = Selector(html)
    links = set()
    for href in sel.css('a::attr(href)'):
        absu = urljoin(base_url, href)
        if in_scope(absu):
            links.add(absu)
    return links


async def crawl():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    SCREEN_DIR.mkdir(parents=True, exist_ok=True)
    LINK_DIR.mkdir(parents=True, exist_ok=True)
    visited: Set[str] = set()
    queue: asyncio.Queue[Tuple[str, int]] = asyncio.Queue()
    await queue.put((SEED, 0))

    if RESPECT_ROBOTS:
        allowed = await check_robots()
        if not allowed:
            print("robots.txt disallows /surveys — aborting crawl per policy.")
            return

    sem = asyncio.Semaphore(CONCURRENCY)

    async with AsyncDynamicSession(headless=True, network_idle=True, timeout=30000, page_action=login_action) as session:
        async def worker():
            while True:
                try:
                    url, depth = await asyncio.wait_for(queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    return
                if url in visited:
                    queue.task_done()
                    continue
                visited.add(url)
                async with sem:
                    status, final_url, html = await fetch_and_save(session, url, depth)
                    await asyncio.sleep(REQUEST_DELAY)
                if html and depth < MAX_DEPTH:
                    new_links = extract_links(html, final_url or url)
                    # Merge in SPA-discovered links if present
                    try:
                        dump_links = read_link_dump(final_url or url)
                        if dump_links:
                            new_links |= dump_links
                    except Exception:
                        pass
                    print(f"[crawl] extracted {len(new_links)} links from {final_url or url}")
                    for link in new_links:
                        if link not in visited:
                            await queue.put((link, depth + 1))
                queue.task_done()

        workers = [asyncio.create_task(worker()) for _ in range(CONCURRENCY)]
        await queue.join()
        for w in workers:
            w.cancel()
        # Allow cancellations to propagate cleanly
        await asyncio.gather(*workers, return_exceptions=True)


if __name__ == "__main__":
    print(f"Output directory: {OUT_DIR}")
    if not EMAIL or not PASSWORD:
        print("WARNING: TOPSURVEYS_EMAIL or TOPSURVEYS_PASSWORD not set; login may fail if required.")
    asyncio.run(crawl())
