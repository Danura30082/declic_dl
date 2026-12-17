#!/usr/bin/env python3
"""
Download all album photos (full-res) from private Facebook groups you belong to.

Output:
    photos/<group_id>/<YY-MM-DD> <album name>/<YY-MM-DD> <album name> 001.jpg ...
    photos/_albums_<group_id>.txt     album index + progress (also used as a cache)

Resume model (built for ~200 albums / 30k photos per group):
  * The albums list is cached in photos/_albums_<group>.txt and is only re-scanned
    with --refresh-albums.
  * Every album folder has a _manifest.json: the frozen photo list, the album date
    and which photos are saved.
  * An album that finished is marked complete and never touched again (no page loads).
  * An interrupted album continues from its cached photo list (no re-scrolling).
  * Files are written as .part and renamed, the manifest is written atomically,
    so Ctrl-C / crashes / power loss never leave a half-written state.

Setup:
    pip install playwright requests piexif
    playwright install chromium

Usage:
    python fb_group_albums.py                         # everything in GROUP_IDS
    python fb_group_albums.py --group 123             # one group
    python fb_group_albums.py --status                # progress report, no browser
    python fb_group_albums.py --list-albums           # (re)scan album lists only, no downloads
    python fb_group_albums.py --refresh-albums        # re-scan album lists, then download
    python fb_group_albums.py --album URL [--limit 5] # test one album
    python fb_group_albums.py --album URL --force     # re-check an album marked complete
    python fb_group_albums.py --album URL --date 2025-05-24   # force the date
    python fb_group_albums.py --album URL --dump-html          # debug date detection
    python fb_group_albums.py --no-sleep-lock         # don't keep the computer awake
    python fb_group_albums.py --log-file run.log      # log somewhere else than photos/_logs/

First run: log in to Facebook in the browser window, then press Enter.
The session is saved in ./fb_profile.

Every run keeps the computer awake (sleep lock) and writes a timestamped log to
photos/_logs/run_<date>_<time>.log  (follow it live with:  tail -f photos/_logs/*.log).
"""

import argparse
import datetime as dt
import json
import os
import platform
import random
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback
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
    "1356838289932799",
     
]
OUT_DIR = Path("photos")
PROFILE_DIR = Path("fb_profile")
HEADLESS = False
DELAY = (0.8, 2.0)          # random pause (seconds) between photos
SCROLL_PAUSE = 1.5
STABLE_ROUNDS = 6           # photo grids: stop after N scroll rounds with nothing new
ALBUM_STABLE_ROUNDS = 8     # albums list: a bit more patient (one-time cost)
NUM_SEP = " "               # between folder name and number in file names
NO_DATE_PREFIX = "00-00-00" # used if no album date could be determined
MAX_CONSEC_FAIL = 6         # stop the run if this many photos fail in a row
LISTING_RETRIES = 3         # scans of one album when fewer photos than the tile says
# ---------------------------------------------------------------------------

VIEWER_IMG = 'img[data-visualcompletion="media-vc-image"]'
PHOTO_LINK = 'a[href*="/photo/?fbid="]'
MANIFEST = "_manifest.json"
DATE_OVERRIDE = None        # unix timestamp from --date
DUMP_HTML = False
STATS = {"photos": 0, "seconds": 0.0}
_warned = set()
_consec_fail = 0

SESSION = requests.Session()
SESSION.headers["User-Agent"] = "Mozilla/5.0"

TS_RE = re.compile(r'"(?:creation_time|created_time|publish_time|upload_time)"\s*:\s*(\d{10})')


class Blocked(Exception):
    """Facebook logged us out / shows a checkpoint / everything suddenly fails."""


def pause(a=None, b=None):
    time.sleep(random.uniform(a or DELAY[0], b or DELAY[1]))


def safe_name(s, maxlen=80):
    s = re.sub(r'[\\/:*?"<>|\n\r\t]+', "_", s).strip(" ._")
    return s[:maxlen] or "untitled"


def album_id(url):
    return parse_qs(urlparse(url).query).get("set", ["album"])[0].replace("oa.", "")


def photo_id(url):
    return parse_qs(urlparse(url).query).get("fbid", [None])[0]


def photo_url(aid, pid):
    return f"https://www.facebook.com/photo/?fbid={pid}&set=oa.{aid}"


def canon_url(aid):
    return f"https://www.facebook.com/media/set/?set=oa.{aid}&type=3"


def parse_count(text):
    m = re.search(r"\d[\d\s\u202f\u00a0.,]*", text or "")
    digits = re.sub(r"\D", "", m.group(0)) if m else ""
    return int(digits) if digits else None


def atomic_write(path, text):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def check_blocked(page):
    if re.search(r"facebook\.com/(login|checkpoint|recover)", page.url):
        raise Blocked(f"Facebook sent the browser to {page.url}")


# ------------------------------------------------------------ logging
_LOG = None
_ORIG_STREAMS = None


class _LogFile:
    def __init__(self, path):
        self.f = open(path, "a", encoding="utf-8", buffering=1)   # line-buffered: tail -f works

    def emit(self, line, tag=""):
        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.f.write(f"{ts} {tag}{line}\n")

    def close(self):
        try:
            self.f.close()
        except Exception:
            pass


class _Tee:
    """Console output stays exactly as it was; every finished line is also written to the
    log file with a timestamp. '\\r' progress lines ("scrolling... 40 items") are left out."""

    def __init__(self, stream, logfile, tag=""):
        self.stream, self.logfile, self.tag, self.buf = stream, logfile, tag, ""

    def write(self, s):
        self.stream.write(s)
        for tok in re.split(r"(\r|\n)", s):
            if tok == "\n":
                if self.buf.strip():
                    self.logfile.emit(self.buf.rstrip(), self.tag)
                self.buf = ""
            elif tok == "\r":
                self.buf = ""
            else:
                self.buf += tok
        return len(s)

    def flush(self):
        self.stream.flush()

    def __getattr__(self, name):          # isatty(), encoding, fileno()...
        return getattr(self.stream, name)


def log_only(text):
    """Write to the log file only (e.g. tracebacks that would clutter the console)."""
    if _LOG:
        for line in str(text).splitlines():
            _LOG.emit(line)


def setup_logging(path=None):
    global _LOG, _ORIG_STREAMS
    p = Path(path) if path else OUT_DIR / "_logs" / f"run_{dt.datetime.now():%Y%m%d_%H%M%S}.log"
    p.parent.mkdir(parents=True, exist_ok=True)
    _LOG = _LogFile(p)
    _ORIG_STREAMS = (sys.stdout, sys.stderr)
    sys.stdout = _Tee(sys.stdout, _LOG)
    sys.stderr = _Tee(sys.stderr, _LOG, "ERR ")
    _LOG.emit(f"=== run started | python {platform.python_version()} | {platform.platform()} ===")
    _LOG.emit("command: " + " ".join(sys.argv))
    print(f"Logging to {p}")
    return p


def teardown_logging():
    global _LOG, _ORIG_STREAMS
    if _ORIG_STREAMS:
        sys.stdout, sys.stderr = _ORIG_STREAMS
        _ORIG_STREAMS = None
    if _LOG:
        _LOG.close()
        _LOG = None


# ------------------------------------------------------------ sleep lock
class SleepLock:
    """Keeps the computer awake while the script runs.

    Linux:   systemd-inhibit (logind: sleep + idle) and, if present, gnome-session-inhibit
             (GNOME idle/suspend). Each runs `tail --pid=<this script>`, so the lock exists
             exactly as long as this script does - even if the script is killed.
    macOS:   caffeinate -i -s -w <pid>
    Windows: SetThreadExecutionState
    """

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.procs = []
        self.names = []
        self.win = False

    def __enter__(self):
        if self.enabled:
            self.acquire()
        else:
            print("Sleep lock disabled (--no-sleep-lock)")
        return self

    def __exit__(self, *exc):
        self.release()
        return False

    def _hold(self, name, argv):
        try:
            p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.PIPE, start_new_session=True)
        except OSError as e:
            print(f"  sleep lock via {name} failed: {e}")
            return False
        time.sleep(0.7)                       # a refused lock exits immediately
        if p.poll() is not None:
            err = p.stderr.read().decode(errors="replace").strip()
            print(f"  sleep lock via {name} failed: {err or 'exited immediately'}")
            return False
        self.procs.append(p)
        self.names.append(name)
        return True

    def acquire(self):
        pid = os.getpid()
        if sys.platform.startswith("linux") and shutil.which("tail"):
            hold = ["tail", f"--pid={pid}", "-f", "/dev/null"]
            why = "Downloading Facebook albums"
            if shutil.which("systemd-inhibit"):
                self._hold("systemd-inhibit", ["systemd-inhibit", "--what=sleep:idle",
                                               "--who=fb_group_albums", f"--why={why}",
                                               "--mode=block"] + hold)
            if shutil.which("gnome-session-inhibit"):
                self._hold("gnome-session-inhibit", ["gnome-session-inhibit", "--inhibit",
                                                     "suspend:idle", "--reason", why] + hold)
        elif sys.platform == "darwin" and shutil.which("caffeinate"):
            self._hold("caffeinate", ["caffeinate", "-i", "-s", "-w", str(pid)])
        elif sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x1 | 0x2)
                self.win = True
                self.names.append("SetThreadExecutionState")
            except Exception as e:
                print(f"  sleep lock via SetThreadExecutionState failed: {e}")
        if self.names:
            hint = "  (check: systemd-inhibit --list)" if sys.platform.startswith("linux") else ""
            print(f"Sleep lock active via {', '.join(self.names)}{hint}")
        else:
            print("WARNING: could not acquire a sleep lock - the computer may suspend during a "
                  "long run. (Over SSH this is normal; run inside tmux and disable suspend, "
                  "or start the script with: systemd-inhibit --what=sleep:idle python3 ...)")

    def release(self):
        for p in self.procs:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except Exception:
                pass
            try:
                p.wait(timeout=3)
            except Exception:
                pass
            try:
                p.stderr.close()
            except Exception:
                pass
        self.procs = []
        if self.win:
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
            except Exception:
                pass
            self.win = False


# ------------------------------------------------------------ scrolling
def scroll_collect(page, js_collect, stable=STABLE_ROUNDS, target=None):
    """Scroll with real wheel events and accumulate items (survives virtualised lists).
    Stops after `stable` rounds with nothing new, or as soon as `target` items are seen."""
    seen = {}
    same = 0
    page.mouse.move(700, 500)
    while True:
        grew = False
        for item in page.evaluate(js_collect):
            if item[0] not in seen:
                seen[item[0]] = item
                grew = True
        same = 0 if grew else same + 1
        print(f"    scrolling... {len(seen)} items", end="\r", flush=True)
        if same >= stable or (target and len(seen) >= target):
            break
        for _ in range(4):
            page.mouse.wheel(0, 1200)
            time.sleep(0.4)
        page.keyboard.press("End")
        time.sleep(SCROLL_PAUSE)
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
        check_blocked(page)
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


# ------------------------------------------------------------ manifests / folders
def new_manifest(aid):
    return {"album_id": aid, "label": None, "ts": None, "expected": None,
            "photo_ids": [], "listing_ok": False, "listing_attempts": 0,
            "photos": {}, "complete": False}


def load_manifest(folder):
    p = folder / MANIFEST
    if not p.exists():
        return None
    m = json.loads(p.read_text(encoding="utf-8"))
    for k, v in new_manifest(m.get("album_id")).items():
        m.setdefault(k, v)          # manifests written by older versions
    return m


def save_manifest(folder, m):
    atomic_write(folder / MANIFEST, json.dumps(m, indent=1, ensure_ascii=False))


def build_index(gid):
    """{album_id: (folder, manifest)} for everything already on disk for this group."""
    idx = {}
    parent = OUT_DIR / gid
    if parent.is_dir():
        for d in sorted(parent.iterdir()):
            if not d.is_dir():
                continue
            try:
                m = load_manifest(d)
            except Exception as e:
                print(f"  WARNING: unreadable manifest in {d.name} ({e}); "
                      f"this album will be downloaded again into a new folder")
                continue
            if m and m.get("album_id"):
                idx[m["album_id"]] = (d, m)
    return idx


def make_folder(gid, label, ts, aid):
    """New album folder '<YY-MM-DD> <album name>' (' (2)', ' (3)'... on a name clash)."""
    prefix = dt.datetime.fromtimestamp(ts).strftime("%y-%m-%d") if ts else NO_DATE_PREFIX
    base = f"{prefix} {safe_name(label)}"
    parent = OUT_DIR / gid
    parent.mkdir(parents=True, exist_ok=True)
    n = 1
    while True:
        folder = parent / (base if n == 1 else f"{base} ({n})")
        if not folder.exists():
            folder.mkdir()
            break
        if not any(folder.iterdir()):
            break
        n += 1
    m = new_manifest(aid)
    save_manifest(folder, m)
    return folder, m


def next_dest(folder, i):
    """Path WITHOUT extension: '<folder name> 001', skipping numbers already used."""
    used = {p.stem for p in folder.iterdir()}
    while f"{folder.name}{NUM_SEP}{i:03d}" in used:
        i += 1
    return folder / f"{folder.name}{NUM_SEP}{i:03d}"


def already_downloaded(folder, m, pid):
    fn = m["photos"].get(pid)
    return (folder / fn) if fn and (folder / fn).exists() else None


def touch_existing(path, ts):
    if ts and abs(path.stat().st_mtime - ts) > 1:
        apply_date(path, ts)


def album_status(m):
    if not m:
        return "todo"
    if m["complete"]:
        return "done"
    total = len(m["photo_ids"]) or m["expected"] or "?"
    return f"partial {len(m['photos'])}/{total}"


# ------------------------------------------------------------ albums index file
def albums_path(gid):
    return OUT_DIR / f"_albums_{gid}.txt"


def load_albums(gid):
    """{album_id: {aid,label,expected,url}} from the cache file (new TSV or old format)."""
    albums = {}
    p = albums_path(gid)
    if not p.exists():
        return albums
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        if "\t" in line:
            parts = (line.split("\t", 4) + [""] * 5)[:5]
            aid, exp, _status, label, url = parts
        else:                                   # old: "  1. name | 69 photos | https://..."
            try:
                label, exp, url = line.split(". ", 1)[1].rsplit(" | ", 2)
            except Exception:
                continue
            aid = album_id(url)
        aid = aid.strip()
        if not aid or aid == "album":
            continue
        albums[aid] = {"aid": aid, "label": label.strip(), "expected": parse_count(exp),
                       "url": url.strip() or canon_url(aid)}
    return albums


def write_albums(gid, albums, index):
    lines = ["# album_id\tphotos\tstatus\tname\turl   "
             "(cache + progress; safe to delete, albums are then re-scanned)"]
    for a in albums.values():
        m = index.get(a["aid"], (None, None))[1]
        label = re.sub(r"[\t\r\n]+", " ", a["label"] or "")
        lines.append("\t".join([a["aid"], str(a["expected"] or "?"), album_status(m),
                                label, a["url"]]))
    OUT_DIR.mkdir(exist_ok=True)
    atomic_write(albums_path(gid), "\n".join(lines) + "\n")


def scrape_albums(page, gid):
    page.goto(f"https://www.facebook.com/groups/{gid}/media/albums", wait_until="domcontentloaded")
    check_blocked(page)
    time.sleep(4)
    try:
        page.wait_for_selector('a[href*="/media/set/?set=oa."]', timeout=30000)
    except Exception:
        pass
    print("  scrolling the albums list...")
    found = {}
    for url, label, count in scroll_collect(page, JS_ALBUMS, stable=ALBUM_STABLE_ROUNDS):
        aid = album_id(url)
        if aid == "album":
            continue
        if aid not in found or (label and not found[aid]["label"]):
            found[aid] = {"aid": aid, "label": label, "expected": parse_count(count),
                          "url": canon_url(aid)}
    print(f"  found {len(found)} albums")
    return found


def get_albums(page, gid, refresh, index):
    """Cached album list; scans Facebook only if there is no cache or refresh=True."""
    albums = load_albums(gid)
    if albums and not refresh:
        print(f"Using cached album list: {len(albums)} albums ({albums_path(gid)}); "
              f"use --refresh-albums to re-scan")
        return albums
    found = scrape_albums(page, gid)
    new = 0
    for aid, a in found.items():
        if aid not in albums:
            albums[aid] = a
            new += 1
        else:
            old = albums[aid]
            old["label"] = old["label"] or a["label"]
            old["expected"] = old["expected"] or a["expected"]
    print(f"  {new} new album(s), {len(albums)} known in total")
    write_albums(gid, albums, index)
    return albums


# ------------------------------------------------------------ downloading
def get_full_res_url(page, url, min_width=1000, timeout=20):
    page.goto(url, wait_until="domcontentloaded")
    check_blocked(page)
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


def fetch(url):
    r = SESSION.get(url, timeout=60)
    r.raise_for_status()
    ctype = r.headers.get("content-type", "").split(";")[0].strip()
    if "html" in ctype or "json" in ctype or not r.content:
        raise RuntimeError(f"unexpected response ({ctype or 'empty'})")
    ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
           "image/avif": ".avif", "image/gif": ".gif"}.get(ctype, ".jpg")
    return r.content, ext


def save_photo(folder, m, pid, src, dest_no_ext, ts):
    """Crash-safe: write .part, record it in the manifest, then rename into place."""
    data, ext = fetch(src)
    final = dest_no_ext.parent / (dest_no_ext.name + ext)     # NOT with_suffix(): names may contain dots
    part = final.parent / (final.name + ".part")
    part.write_bytes(data)
    m["photos"][pid] = final.name
    save_manifest(folder, m)
    os.replace(part, final)
    apply_date(final, ts)
    return final


def discover_album(page, gid, url, label, expected, m, folder):
    """Open the album page, scroll until every photo is listed, find the album date,
    create the folder and freeze the photo list in the manifest."""
    aid = album_id(url)
    page.goto(url, wait_until="domcontentloaded")
    check_blocked(page)
    try:                                   # wait until the grid has really rendered
        page.wait_for_selector(PHOTO_LINK, timeout=30000)
    except Exception:
        pass
    time.sleep(2)
    label = label or (m and m["label"]) or get_album_title(page) or aid
    links = scroll_collect(page, JS_PHOTOS, target=expected)
    album_html = page.content()
    ids = []
    for href, _ in links:
        pid = photo_id(href)
        if pid and pid not in ids:
            ids.append(pid)
    print(f"  Album: {label!r}: {len(ids)} photos found"
          + (f" (album says {expected})" if expected else ""))
    if not ids:
        raise RuntimeError("no photos found on the album page")

    ts = DATE_OVERRIDE or (m and m["ts"]) or get_album_timestamp(
        page, album_html, first_photo_url=photo_url(aid, ids[0]))
    if folder is None:
        folder, m = make_folder(gid, label, ts, aid)
    if m["photo_ids"]:                      # keep ids from an earlier scan that this one missed
        ids += [p for p in m["photo_ids"] if p not in ids]

    attempts = m["listing_attempts"] + 1
    expected = expected or m["expected"]
    if expected and len(ids) < expected:
        ok = attempts >= LISTING_RETRIES
        print(f"  WARNING: found {len(ids)} of {expected} photos - "
              + (f"accepting after {attempts} scans" if ok else "will re-scan on the next run"))
    else:
        ok = True
    m.update(label=label, ts=ts, expected=expected, photo_ids=ids,
             listing_ok=ok, listing_attempts=attempts)
    save_manifest(folder, m)
    return ids, label, ts, folder, m


def process_album(page, gid, url, label=None, expected=None, index=None, limit=None, force=False):
    global _consec_fail
    index = index if index is not None else {}
    aid = album_id(url)
    folder, m = index.get(aid, (None, None))

    if m and m["complete"] and not force:
        print(f"  already complete ({folder.name}); use --force to re-check")
        return "done"

    if m and m["listing_ok"] and m["photo_ids"] and not force:
        ids = m["photo_ids"]
        label = m["label"] or label or aid
        ts = DATE_OVERRIDE or m["ts"]
        if ts is None:                      # date detection failed earlier: try again
            ts = get_album_timestamp(page, "", first_photo_url=photo_url(aid, ids[0]))
        if ts != m["ts"]:
            m["ts"] = ts
            save_manifest(folder, m)
        print(f"  Album {label!r}: {len(ids)} photos (cached list, no scrolling) -> {folder}")
    else:
        ids, label, ts, folder, m = discover_album(page, gid, url, label, expected, m, folder)
        print(f"  -> {folder}")
    index[aid] = (folder, m)

    todo = ids[:limit] if limit else ids
    if limit:
        print(f"  (limited to first {limit})")
    ok_n = fail = skipped = 0
    err = None
    t0 = time.time()
    for i, pid in enumerate(todo, 1):
        have = already_downloaded(folder, m, pid)
        if have:
            touch_existing(have, ts)
            skipped += 1
            continue
        dest = next_dest(folder, i)
        saved = None
        for attempt in range(3):
            try:
                src = get_full_res_url(page, photo_url(aid, pid))
                if not src:
                    raise RuntimeError("no image found in viewer")
                saved = save_photo(folder, m, pid, src, dest, ts)
                break
            except Blocked:
                raise
            except Exception as e:
                err = e
                if attempt < 2:
                    time.sleep(3 * (attempt + 1))
        if saved:
            _consec_fail = 0
            ok_n += 1
            print(f"    {i}/{len(todo)}: {saved.name}")
        else:
            fail += 1
            _consec_fail += 1
            print(f"    {i}: {pid} FAILED: {err}")
            if err:
                log_only("".join(traceback.format_exception(type(err), err, err.__traceback__)))
            if _consec_fail >= MAX_CONSEC_FAIL:
                raise Blocked(f"{MAX_CONSEC_FAIL} photos failed in a row (last error: {err})")
        pause()
    STATS["photos"] += ok_n
    STATS["seconds"] += time.time() - t0

    missing = [p for p in ids if not already_downloaded(folder, m, p)]
    complete = not missing and m["listing_ok"]
    m["complete"] = complete
    save_manifest(folder, m)
    print(f"  -> {ok_n} new, {skipped} already there, {fail} failed"
          + ("  => ALBUM COMPLETE" if complete else f"  => {len(missing)} photos still missing"))
    return "done" if complete else "partial"


# ------------------------------------------------------------ commands
def list_albums(page, gid):
    albums = get_albums(page, gid, True, build_index(gid))
    index = build_index(gid)
    total = sum(a["expected"] or 0 for a in albums.values())
    print(f"\n=== Group {gid}: {len(albums)} albums, ~{total} photos in total ===")
    for n, a in enumerate(albums.values(), 1):
        status = album_status(index.get(a["aid"], (None, None))[1])
        print(f"{n:3d}. {a['label'] or '(no name)'} | {a['expected'] or '?'} photos | {status} | {a['url']}")
    print(f"(saved to {albums_path(gid)})")


def print_status(groups):
    for gid in groups:
        albums = load_albums(gid)
        index = build_index(gid)
        if not albums and not index:
            print(f"Group {gid}: nothing yet (run --list-albums first)")
            continue
        done = [a for a in albums if index.get(a, (0, None))[1] and index[a][1]["complete"]]
        saved = sum(len(m["photos"]) for _, m in index.values())
        expected = sum(a["expected"] or 0 for a in albums.values())
        print(f"Group {gid}: {len(albums)} albums | {len(done)} complete | "
              f"{len(albums) - len(done)} to do | {saved} photos saved of ~{expected}")
        todo = [a for aid, a in albums.items() if aid not in done]
        for a in todo[:40]:
            st = album_status(index.get(a["aid"], (None, None))[1])
            print(f"   {st:>16}  {a['label'] or a['aid']}")
        if len(todo) > 40:
            print(f"   ... and {len(todo) - 40} more")


def run_group(page, gid, args):
    print(f"\n=== Group {gid} ===")
    index = build_index(gid)
    albums = get_albums(page, gid, args.refresh_albums, index)
    pending = [a for a in albums.values()
               if args.force or not (index.get(a["aid"]) and index[a["aid"]][1]["complete"])]
    print(f"{len(albums)} albums: {len(albums) - len(pending)} already complete, "
          f"{len(pending)} to do")
    failed = []
    try:
        for k, a in enumerate(pending, 1):
            print(f"\n[{k}/{len(pending)}] {a['label'] or a['aid']}")
            try:
                status = process_album(page, gid, a["url"], a["label"] or None, a["expected"],
                                       index, force=args.force)
            except (Blocked, KeyboardInterrupt):
                raise
            except Exception as e:
                status = "failed"
                print(f"  ALBUM FAILED: {e}")
                log_only(traceback.format_exc())
            if status != "done":
                failed.append(a["label"] or a["aid"])
            write_albums(gid, albums, index)
            if STATS["photos"] >= 20:
                per = STATS["seconds"] / STATS["photos"]
                left = sum(x["expected"] or 0 for x in pending[k:])
                print(f"  progress: {k}/{len(pending)} albums | ~{left} photos left | "
                      f"~{left * per / 3600:.1f} h at {per:.1f} s/photo")
            pause(2, 4)
    finally:
        write_albums(gid, albums, index)
    if failed:
        print(f"\nGroup {gid}: {len(failed)} album(s) not complete - re-run to retry them:")
        for name in failed:
            print(f"   - {name}")
    else:
        print(f"\nGroup {gid}: all albums complete.")


def main():
    global DATE_OVERRIDE, DUMP_HTML
    ap = argparse.ArgumentParser()
    ap.add_argument("--album", help="Process a single album URL (skips the group crawl)")
    ap.add_argument("--limit", type=int, help="With --album: only the first N photos")
    ap.add_argument("--group", help="Only this group ID (instead of GROUP_IDS)")
    ap.add_argument("--status", action="store_true", help="Show progress from local files, no browser")
    ap.add_argument("--list-albums", action="store_true",
                    help="Scan the album list(s) and update the cache; download nothing")
    ap.add_argument("--refresh-albums", action="store_true",
                    help="Re-scan the album list(s) for new albums before downloading")
    ap.add_argument("--force", action="store_true",
                    help="Ignore 'complete' flags and cached photo lists (re-check albums)")
    ap.add_argument("--date", help="Force the date, e.g. 2025-05-24 or '2025-05-24 18:30'")
    ap.add_argument("--dump-html", action="store_true", help="Save album/photo HTML for debugging")
    ap.add_argument("--log-file", help="Log file path (default: photos/_logs/run_<date>_<time>.log)")
    ap.add_argument("--no-sleep-lock", action="store_true",
                    help="Don't keep the computer awake while running")
    args = ap.parse_args()
    DUMP_HTML = args.dump_html
    if args.date:
        fmt = "%Y-%m-%d %H:%M" if " " in args.date else "%Y-%m-%d"
        DATE_OVERRIDE = int(dt.datetime.strptime(args.date, fmt).timestamp())
    groups = [args.group] if args.group else GROUP_IDS

    if args.status:
        print_status(groups)
        return
    OUT_DIR.mkdir(exist_ok=True)
    setup_logging(args.log_file)
    if not piexif:
        print("NOTE: piexif not installed -> only file dates will be set (pip install piexif)")

    code = 0
    t_start = time.time()
    with SleepLock(enabled=not args.no_sleep_lock), sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(PROFILE_DIR), headless=HEADLESS, viewport={"width": 1400, "height": 1000}
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto("https://www.facebook.com/", wait_until="domcontentloaded")
            time.sleep(3)
            if page.locator('input[name="email"]').count() or "login" in page.url:
                input("Log in to Facebook in the browser window, then press Enter here... ")

            if args.album:
                process_album(page, "single", args.album, None, None, build_index("single"),
                              limit=args.limit, force=args.force)
            elif args.list_albums:
                for gid in groups:
                    list_albums(page, gid)
            else:
                for gid in groups:
                    run_group(page, gid, args)
                print("\nAll done.")
        except Blocked as e:
            print(f"\nSTOPPED: {e}\nCheck the browser window (login / checkpoint / captcha), "
                  f"fix it, then re-run - everything done so far is kept.")
            code = 2
        except KeyboardInterrupt:
            print("\nInterrupted. Progress is saved; re-run to continue.")
            code = 130
        finally:
            ctx.close()
    log_only(f"=== run finished | exit code {code} | {STATS['photos']} photos downloaded | "
             f"{(time.time() - t_start) / 60:.1f} min ===")
    teardown_logging()
    sys.exit(code)


if __name__ == "__main__":
    main()