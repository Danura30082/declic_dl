#!/usr/bin/env python3
"""
Download all album photos (full-res) from private Facebook groups you belong to.

Output:
    photos/<group_id>/<YY-MM-DD> <album name>/<YY-MM-DD> <album name> 001.jpg ...

Setup:
    pip install playwright requests piexif
    playwright install chromium

Usage:
    python fb_group_albums.py                       # all groups in GROUP_IDS
    python fb_group_albums.py --album URL           # one album (name taken from the page)
    python fb_group_albums.py --album URL --limit 5 # only the first 5 photos
    python fb_group_albums.py --album URL --date 2025-05-24   # force the date
    python fb_group_albums.py --album URL --dump-html          # debug date detection
    python fb_group_albums.py --walk ...            # slower viewer-stepping method

First run: log in to Facebook in the browser window, then press Enter.
The session is saved in ./fb_profile. Re-running is safe (existing photos are skipped).
"""

import argparse
import datetime as dt
import json
import os
import random
import re
import time
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import requests
from playwright.sync_api import sync_playwright

try:
    import piexif
except ImportError:
    piexif = None

# ------------------------------------------------------------------ config
GROUP_IDS = [
    "459605726821281",
    "2537173629974633",
    "1356838289932799"
]
OUT_DIR = Path("photos")
PROFILE_DIR = Path("fb_profile")
HEADLESS = False
DELAY = (0.8, 2.0)          # random pause (seconds) between photos
SCROLL_PAUSE = 1.5
STABLE_ROUNDS = 6           # stop scrolling after N rounds with no new items
NUM_SEP = " "               # between folder name and number in file names
NO_DATE_PREFIX = "00-00-00" # used if no album date could be determined
# ---------------------------------------------------------------------------

VIEWER_IMG = 'img[data-visualcompletion="media-vc-image"]'
MANIFEST = "_manifest.json"
WALK = False
DATE_OVERRIDE = None        # unix timestamp from --date
DUMP_HTML = False
_warned = set()

TS_RE = re.compile(r'"(?:creation_time|created_time|publish_time|upload_time)"\s*:\s*(\d{10})')


def pause(a=None, b=None):
    time.sleep(random.uniform(a or DELAY[0], b or DELAY[1]))


def safe_name(s, maxlen=80):
    s = re.sub(r'[\\/:*?"<>|\n\r\t]+', "_", s).strip(" ._")
    return s[:maxlen] or "untitled"


def album_id(url):
    return parse_qs(urlparse(url).query).get("set", ["album"])[0].replace("oa.", "")


def photo_id(url):
    return parse_qs(urlparse(url).query).get("fbid", [None])[0]


# ------------------------------------------------------------ scrolling
def scroll_collect(page, js_collect):
    """Scroll with real wheel events and accumulate items (survives virtualised lists)."""
    seen = {}
    same = 0
    page.mouse.move(700, 500)
    while same < STABLE_ROUNDS:
        for item in page.evaluate(js_collect):
            if item[0] not in seen:
                seen[item[0]] = item
                same = -1
        same += 1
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
    const lines = a.innerText.split('\\n').map(x => x.trim()).filter(Boolean);
    const label = (img && img.alt) || lines[0] || '';
    const count = lines.find(x => /\\d/.test(x) && /(photo|vid)/i.test(x)) || '';
    return [a.href, label, count];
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

JS_TITLE = """
() => {
  const bad = /^(\\d+[\\s\\u202f\\u00a0]*(photos?|vid[ée]os?)|albums?|photos?|vid[ée]os?|plus|more|medias?|m[ée]dias?|partager|share|facebook)$/i;
  const root = document.querySelector('[role="main"]') || document.body;
  const all = [];
  for (const el of root.querySelectorAll('span[dir="auto"], h1, h2, h3')) {
    const t = (el.innerText || '').trim();
    if (!t || t.length > 120 || t.includes('\\n')) continue;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    all.push({t, size: parseFloat(cs.fontSize), weight: parseInt(cs.fontWeight) || 400,
              top: r.top, visible: r.height > 0});
  }
  // 1) album names look like "Event ~ People" and never mention the group name
  const seen = new Set();
  const tilde = all.filter(x => x.t.includes('~') && !/d[ée]clic\\s*photo/i.test(x.t)
                                && !seen.has(x.t) && seen.add(x.t));
  if (tilde.length) {
    tilde.sort((a, b) => (b.visible - a.visible) || (a.top - b.top));
    return tilde.slice(0, 5);
  }
  // 2) fallback: largest visible text near the top
  const out = all.filter(x => x.visible && x.top >= 0 && x.top <= 700 && !bad.test(x.t));
  out.sort((a, b) => b.size - a.size || b.weight - a.weight || a.top - b.top);
  return out.slice(0, 5);
}
"""


# ------------------------------------------------------------ album title / date
def get_album_title(page):
    try:
        page.wait_for_selector('a[href*="/photo/?fbid="]', timeout=15000)
    except Exception:
        pass
    cands = page.evaluate(JS_TITLE)
    if cands:
        print("  title candidates: " + " | ".join(
            f"{c['t']!r} ({c['size']:.0f}px)" for c in cands[:3]))
        return cands[0]["t"]
    t = re.sub(r"^\(\d+\)\s*", "", page.title() or "")
    t = re.sub(r"\s*[|\-–]\s*Facebook\s*$", "", t).strip()
    return None if (not t or t.lower() == "facebook") else t


def fmt_ts(ts):
    return dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def find_timestamps(html):
    now = time.time()
    return [int(m.group(1)) for m in TS_RE.finditer(html)
            if 1075000000 <= int(m.group(1)) <= now + 86400]


def get_album_timestamp(page, album_html, first_photo_url=None):
    """Album upload time (unix). Uses --date if given, otherwise timestamps found in
    the page data of the album page and of the first photo's viewer page."""
    if DATE_OVERRIDE:
        print(f"  album date (from --date): {fmt_ts(DATE_OVERRIDE)}")
        return DATE_OVERRIDE
    if first_photo_url:
        page.goto(first_photo_url, wait_until="domcontentloaded")
        try:
            page.wait_for_selector(VIEWER_IMG, timeout=30000)
        except Exception:
            pass
    time.sleep(1.5)
    photo_html = page.content()
    if DUMP_HTML:
        d = OUT_DIR / "_debug"
        d.mkdir(parents=True, exist_ok=True)
        (d / "album_page.html").write_text(album_html, encoding="utf-8")
        (d / "photo_page.html").write_text(photo_html, encoding="utf-8")
        print(f"  dumped HTML into {d}")
    cands = find_timestamps(album_html) + find_timestamps(photo_html)
    if not cands:
        print("  WARNING: no album date found; using no date. "
              "Use --date YYYY-MM-DD or --dump-html")
        return None
    distinct = sorted(set(cands))
    print("  date candidates found: " + ", ".join(fmt_ts(t) for t in distinct[:6])
          + (" ..." if len(distinct) > 6 else ""))
    ts = min(cands)
    print(f"  -> using album date {fmt_ts(ts)}  (check against Facebook; override with --date)")
    return ts


def apply_date(path, ts):
    """Set file mtime and, for JPEGs, the EXIF date fields."""
    if not ts:
        return
    ext = path.suffix.lower()
    if ext in (".jpg", ".jpeg") and piexif:
        s = dt.datetime.fromtimestamp(ts).strftime("%Y:%m:%d %H:%M:%S").encode()
        try:
            exif = piexif.load(str(path))
        except Exception:
            exif = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}
        exif["0th"][piexif.ImageIFD.DateTime] = s
        exif["Exif"][piexif.ExifIFD.DateTimeOriginal] = s
        exif["Exif"][piexif.ExifIFD.DateTimeDigitized] = s
        try:
            piexif.insert(piexif.dump(exif), str(path))
        except Exception as e:
            print(f"    could not write EXIF to {path.name}: {e}")
    elif ext not in (".jpg", ".jpeg") and ext not in _warned:
        _warned.add(ext)
        print(f"  NOTE: {ext} files: only the file date is set (no EXIF written)")
    os.utime(path, (ts, ts))   # after EXIF insert, which rewrites the file


# ------------------------------------------------------------ folders / manifest
def load_manifest(folder):
    try:
        return json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
    except Exception:
        return None


def save_manifest(folder, m):
    (folder / MANIFEST).write_text(json.dumps(m, indent=1, ensure_ascii=False), encoding="utf-8")


def make_folder(group_id, label, ts, aid):
    """<group>/<YY-MM-DD> <album name>. Reuses the folder if it belongs to this album,
    otherwise adds ' (2)', ' (3)'... Returns (folder, manifest)."""
    prefix = dt.datetime.fromtimestamp(ts).strftime("%y-%m-%d") if ts else NO_DATE_PREFIX
    base = f"{prefix} {safe_name(label)}"
    parent = OUT_DIR / group_id
    parent.mkdir(parents=True, exist_ok=True)
    n = 1
    while True:
        folder = parent / (base if n == 1 else f"{base} ({n})")
        if not folder.exists():
            folder.mkdir()
            m = {"album_id": aid, "photos": {}}
            save_manifest(folder, m)
            return folder, m
        m = load_manifest(folder)
        if m and m.get("album_id") == aid:
            return folder, m
        if m is None and not any(folder.iterdir()):
            m = {"album_id": aid, "photos": {}}
            save_manifest(folder, m)
            return folder, m
        n += 1


def next_dest(folder, i):
    """Path (no extension) '<folder name> 001', skipping numbers already used."""
    used = {p.stem for p in folder.iterdir()}
    while f"{folder.name}{NUM_SEP}{i:03d}" in used:
        i += 1
    return folder / f"{folder.name}{NUM_SEP}{i:03d}"


def already_downloaded(folder, m, pid):
    fn = m["photos"].get(pid)
    if fn and (folder / fn).exists():
        return folder / fn
    return None


def record(folder, m, pid, path):
    m["photos"][pid] = path.name
    save_manifest(folder, m)


def touch_existing(path, ts):
    if ts and abs(path.stat().st_mtime - ts) > 1:
        apply_date(path, ts)


# ------------------------------------------------------------ downloading
def get_full_res_url(page, photo_url, min_width=1000, timeout=20):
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


# ------------------------------------------------------------ default: grid mode
def process_album(page, group_id, url, label=None, limit=None):
    if WALK:
        return process_album_walk(page, group_id, url, label, limit)

    aid = album_id(url)
    page.goto(url, wait_until="domcontentloaded")
    time.sleep(3)
    label = label or get_album_title(page) or aid
    photos = scroll_collect(page, JS_PHOTOS)
    album_html = page.content()
    print(f"  Album: {label!r}: {len(photos)} photos found")
    if not photos:
        return
    ts = get_album_timestamp(page, album_html, first_photo_url=photos[0][0])
    folder, m = make_folder(group_id, label, ts, aid)
    print(f"  -> {folder}")
    if limit:
        photos = photos[:limit]
        print(f"  (limited to first {limit})")

    ok = fail = skipped = 0
    for i, (purl, _) in enumerate(photos, 1):
        pid = photo_id(purl) or f"idx{i}"
        have = already_downloaded(folder, m, pid)
        if have:
            touch_existing(have, ts)
            skipped += 1
            continue
        dest = next_dest(folder, i)
        for attempt in range(3):
            try:
                src = get_full_res_url(page, purl)
                if not src:
                    raise RuntimeError("no image found in viewer")
                path = download(src, dest)
                apply_date(path, ts)
                record(folder, m, pid, path)
                ok += 1
                print(f"    {i}/{len(photos)}: {path.name}")
                break
            except Exception as e:
                if attempt == 2:
                    fail += 1
                    print(f"    {i}: {pid} FAILED: {e}")
                else:
                    time.sleep(3 * (attempt + 1))
        pause()
    print(f"  -> done: {ok} new, {skipped} already there, {fail} failed")


# ------------------------------------------------------------ --walk mode
def current_best_img(page):
    return page.evaluate(JS_BEST_IMG)


def wait_new_image(page, prev_src, min_width=1000, timeout=20):
    end = time.time() + timeout
    best = None
    while time.time() < end:
        info = current_best_img(page)
        if info and info["done"] and info["src"] != prev_src:
            best = info
            if info["w"] >= min_width:
                break
        time.sleep(0.4)
    return best["src"] if best else None


def go_next(page, cur_id, timeout=15):
    nxt = page.locator('[aria-label="Next photo"]')
    if nxt.count():
        nxt.first.click()
    else:
        page.keyboard.press("ArrowRight")
    end = time.time() + timeout
    while time.time() < end:
        nid = photo_id(page.url)
        if nid and nid != cur_id:
            return nid
        time.sleep(0.3)
    return None


def process_album_walk(page, group_id, url, label=None, limit=None):
    aid = album_id(url)
    page.goto(url, wait_until="domcontentloaded")
    time.sleep(3)
    label = label or get_album_title(page) or aid
    page.wait_for_selector('a[href*="/photo/?fbid="]', timeout=30000)
    album_html = page.content()
    first = page.evaluate(JS_PHOTOS)[0][0]
    page.goto(first, wait_until="domcontentloaded")
    page.wait_for_selector(VIEWER_IMG, timeout=30000)
    ts = get_album_timestamp(page, album_html)   # already on the first photo
    folder, m = make_folder(group_id, label, ts, aid)
    print(f"  Album: {label!r} -> {folder}")

    seen, prev_src = [], None
    ok = skipped = fail = 0
    cur = photo_id(page.url)
    while cur and cur not in seen:
        seen.append(cur)
        i = len(seen)
        have = already_downloaded(folder, m, cur)
        if have:
            touch_existing(have, ts)
            skipped += 1
            info = current_best_img(page)
            prev_src = info["src"] if info else prev_src
        else:
            try:
                src = wait_new_image(page, prev_src)
                if not src:
                    raise RuntimeError("no hi-res image found in viewer")
                path = download(src, next_dest(folder, i))
                apply_date(path, ts)
                record(folder, m, cur, path)
                prev_src = src
                ok += 1
                print(f"    {i}: {path.name}")
            except Exception as e:
                fail += 1
                print(f"    {i}: {cur} FAILED: {e}")
        if limit and i >= limit:
            print(f"  (stopped at limit {limit})")
            break
        pause()
        cur = go_next(page, cur)
        if cur is None:
            print("  Next did nothing -> end of album")
            break
    print(f"  -> done: {ok} new, {skipped} already there, {fail} failed "
          f"({len(seen)} photos visited)")


# ------------------------------------------------------------ main
def list_albums(page, gid):
    """Dry run: discover albums of a group, print and save them. No downloads."""
    page.goto(f"https://www.facebook.com/groups/{gid}/media/albums", wait_until="domcontentloaded")
    time.sleep(4)
    raw = scroll_collect(page, JS_ALBUMS)
    albums, seen_ids = [], set()
    for url, label, count in raw:
        aid = album_id(url)
        if aid not in seen_ids:
            seen_ids.add(aid)
            albums.append((aid, label, count, url))
    total = 0
    lines = []
    for n, (aid, label, count, url) in enumerate(albums, 1):
        m = re.search(r"\d[\d\s\u202f\u00a0.,]*", count or "")
        if m:
            total += int(re.sub(r"\D", "", m.group(0)) or 0)
        lines.append(f"{n:3d}. {label or '(no name)'} | {count or '?'} | {url}")
    print(f"\n=== Group {gid}: {len(albums)} albums, ~{total} photos in total ===")
    print("\n".join(lines))
    OUT_DIR.mkdir(exist_ok=True)
    (OUT_DIR / f"_albums_{gid}.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"(saved to {OUT_DIR / f'_albums_{gid}.txt'})")
    return albums


def main():
    global WALK, DATE_OVERRIDE, DUMP_HTML
    ap = argparse.ArgumentParser()
    ap.add_argument("--album", help="Process a single album URL (skips the group crawl)")
    ap.add_argument("--limit", type=int, help="Only the first N photos of the album")
    ap.add_argument("--list-albums", action="store_true",
                    help="Dry run: only list the albums of the group(s), download nothing")
    ap.add_argument("--group", help="Only this group ID (instead of GROUP_IDS)")
    ap.add_argument("--walk", action="store_true", help="Use the slower viewer-stepping method")
    ap.add_argument("--date", help="Force the date, e.g. 2025-05-24 or '2025-05-24 18:30'")
    ap.add_argument("--dump-html", action="store_true", help="Save album/photo HTML for debugging")
    args = ap.parse_args()
    WALK, DUMP_HTML = args.walk, args.dump_html
    if args.date:
        fmt = "%Y-%m-%d %H:%M" if " " in args.date else "%Y-%m-%d"
        DATE_OVERRIDE = int(dt.datetime.strptime(args.date, fmt).timestamp())
    if not piexif:
        print("NOTE: piexif not installed -> only file dates will be set (pip install piexif)")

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
            process_album(page, "single", args.album, None, limit=args.limit)
            ctx.close()
            print("\nSingle album done.")
            return

        groups = [args.group] if args.group else GROUP_IDS
        if args.list_albums:
            for gid in groups:
                list_albums(page, gid)
            ctx.close()
            return

        for gid in groups:
            print(f"\n=== Group {gid} ===")
            page.goto(f"https://www.facebook.com/groups/{gid}/media/albums",
                      wait_until="domcontentloaded")
            time.sleep(4)
            albums = scroll_collect(page, JS_ALBUMS)
            print(f"Found {len(albums)} albums")
            for url, label, *_ in albums:
                try:
                    process_album(page, gid, url, label or None)
                except Exception as e:
                    print(f"  ALBUM FAILED {url}: {e}")
                pause(2, 4)

        ctx.close()
    print("\nAll done.")


if __name__ == "__main__":
    main()