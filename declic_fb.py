#!/usr/bin/env python3
"""
Download all album photos (full-res) from private Facebook groups you belong to.

Setup:
    pip install playwright requests
    playwright install chromium

Usage:
    python fb_group_albums.py

First run: a browser window opens, log in to Facebook manually, then press
Enter in the terminal. The session is saved in ./fb_profile so later runs
need no login. Re-running is safe: already downloaded photos are skipped.
"""

import random
import re
import time
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import requests
from playwright.sync_api import sync_playwright

# ------------------------------------------------------------------ config
GROUP_IDS = [
    "459605726821281",
    # "SECOND_GROUP_ID",
    # "THIRD_GROUP_ID",
]
OUT_DIR = Path("photos")
PROFILE_DIR = Path("fb_profile")
HEADLESS = False            # keep False at first so you can watch / log in
DELAY = (0.8, 2.0)          # random pause (seconds) between photos
SCROLL_PAUSE = 1.5
STABLE_ROUNDS = 6           # stop scrolling after N rounds with no new items
# ---------------------------------------------------------------------------

VIEWER_IMG = 'img[data-visualcompletion="media-vc-image"]'


def pause(a=None, b=None):
    time.sleep(random.uniform(a or DELAY[0], b or DELAY[1]))


def safe_name(s, maxlen=80):
    s = re.sub(r'[\\/:*?"<>|\n\r\t]+', "_", s).strip(" ._")
    return s[:maxlen] or "untitled"


def scroll_collect(page, js_collect):
    """Scroll like a human (real wheel events, small steps) and accumulate items,
    so lazy loading triggers and virtualised lists don't lose anything."""
    seen = {}
    same = 0
    page.mouse.move(700, 500)
    while same < STABLE_ROUNDS:
        for item in page.evaluate(js_collect):
            if item[0] not in seen:
                seen[item[0]] = item
                same = -1
        same += 1
        # a few wheel steps, then jump to the very end as well
        for _ in range(4):
            page.mouse.wheel(0, 1200)
            time.sleep(0.4)
        page.keyboard.press("End")
        time.sleep(SCROLL_PAUSE)
        print(f"    scrolling... {len(seen)} items", end="\r", flush=True)
    print(" " * 40, end="\r")
    return list(seen.values())


JS_ALBUMS = """
() => [...document.querySelectorAll('a[href*="/media/set/?set=oa."]')].map(a => {
    const img = a.querySelector('img');
    const label = (img && img.alt) || a.innerText.split('\\n')[0] || '';
    return [a.href, label];
})
"""

JS_PHOTOS = """
() => [...document.querySelectorAll('a[href*="/photo/?fbid="]')].map(a => [a.href, ''])
"""

JS_BEST_IMG = """
() => {
    const imgs = [...document.querySelectorAll('%s')].filter(i => i.src.includes('fbcdn'));
    if (!imgs.length) return null;
    imgs.sort((a, b) => b.naturalWidth - a.naturalWidth);
    return {src: imgs[0].src, w: imgs[0].naturalWidth, done: imgs[0].complete};
}
""" % VIEWER_IMG


def album_id(url):
    return parse_qs(urlparse(url).query).get("set", ["album"])[0].replace("oa.", "")


def photo_id(url):
    return parse_qs(urlparse(url).query).get("fbid", [None])[0]


def get_full_res_url(page, photo_url, min_width=1000, timeout=20):
    """Open the photo viewer page and wait until the hi-res image is loaded."""
    page.goto(photo_url, wait_until="domcontentloaded")
    end = time.time() + timeout
    best = None
    while time.time() < end:
        info = page.evaluate(JS_BEST_IMG)
        if info and info["done"]:
            best = info
            if info["w"] >= min_width:
                break
        time.sleep(0.4)
    # small photos legitimately may never reach min_width; accept what we have
    return best["src"] if best else None


def download(url, dest_no_ext):
    r = requests.get(url, timeout=60, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    ctype = r.headers.get("content-type", "")
    ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
           "image/avif": ".avif", "image/gif": ".gif"}.get(ctype.split(";")[0], ".jpg")
    dest = dest_no_ext.with_suffix(ext)
    dest.write_bytes(r.content)
    return dest


def already_have(dest_no_ext):
    return any(dest_no_ext.parent.glob(dest_no_ext.name + ".*"))


def process_album(page, group_id, url, label, limit=None):
    aid = album_id(url)
    folder = OUT_DIR / group_id / f"{safe_name(label)}__{aid}"
    folder.mkdir(parents=True, exist_ok=True)

    page.goto(url, wait_until="domcontentloaded")
    time.sleep(3)
    photos = scroll_collect(page, JS_PHOTOS)
    print(f"  {label!r}: {len(photos)} photos found")
    if limit:
        photos = photos[:limit]
        print(f"  (limited to first {limit})")

    ok = fail = skipped = 0
    for i, (purl, _) in enumerate(photos, 1):
        pid = photo_id(purl) or f"idx{i}"
        dest = folder / f"{i:04d}_{pid}"
        if already_have(dest):
            skipped += 1
            continue
        for attempt in range(3):
            try:
                src = get_full_res_url(page, purl)
                if not src:
                    raise RuntimeError("no image found in viewer")
                download(src, dest)
                ok += 1
                break
            except Exception as e:
                if attempt == 2:
                    fail += 1
                    print(f"    FAILED {pid}: {e}")
                else:
                    time.sleep(3 * (attempt + 1))
        pause()
        if i % 10 == 0:
            print(f"    {i}/{len(photos)}")
    print(f"  -> done: {ok} new, {skipped} already there, {fail} failed")


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--album", help="Test a single album URL (skips the group crawl)")
    ap.add_argument("--limit", type=int, help="Only download the first N photos of the album")
    ap.add_argument("--name", default="test", help="Folder label for --album mode")
    args = ap.parse_args()

    OUT_DIR.mkdir(exist_ok=True)
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(PROFILE_DIR), headless=HEADLESS, viewport={"width": 1400, "height": 1000}
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        page.goto("https://www.facebook.com/", wait_until="domcontentloaded")
        time.sleep(3)
        if page.locator('input[name="email"]').count() or "login" in page.url:
            input("Log in to Facebook in the browser window, then press Enter here... ")

        if args.album:
            process_album(page, "single", args.album, args.name, limit=args.limit)
            ctx.close()
            print("\nSingle album test done.")
            return

        for gid in GROUP_IDS:
            print(f"\n=== Group {gid} ===")
            page.goto(f"https://www.facebook.com/groups/{gid}/media/albums",
                      wait_until="domcontentloaded")
            time.sleep(4)
            albums = scroll_collect(page, JS_ALBUMS)
            print(f"Found {len(albums)} albums")
            for url, label in albums:
                try:
                    process_album(page, gid, url, label or album_id(url))
                except Exception as e:
                    print(f"  ALBUM FAILED {url}: {e}")
                pause(2, 4)

        ctx.close()
    print("\nAll done.")


if __name__ == "__main__":
    main()