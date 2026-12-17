# Facebook group album downloader

> [!WARNING]
> This project is vibcoded with Sonet 5.5

Downloads the full-resolution photos of every album in one or more **private Facebook groups you belong to**, using your own logged-in browser session. It is built for large archives (roughly 200 albums / 30,000 photos per group) and can be stopped and restarted at any time without redoing work.

What you get:

- every album in its own folder, named `YY-MM-DD <album name>`
- photos named `<folder name> 001.jpg`, `<folder name> 002.jpg`, ...
- the album's Facebook upload date written to each file's modified time and, for JPEGs, to the EXIF date fields
- a resumable, cached run: finished albums are never visited again
- a sleep lock that keeps the computer awake for the whole run
- a timestamped log file of every run

> The examples use the script name `declic_fb.py`. If your copy is called `fb_group_albums.py`, use that name instead.

---

## How it works

Facebook's group pages need a login, but the image files on Facebook's CDN do not. So the script:

1. opens a real Chromium window with a saved login (you log in once by hand),
2. scrolls the group's album list, then each album, to collect every photo link,
3. opens each photo's viewer page, which is the only place the full-resolution image URL appears (album thumbnails are smaller copies),
4. downloads that URL directly, right away, because the signed CDN URLs expire.

---

## Requirements

- Python 3.9+
- Google Chromium installed through Playwright (below)
- membership of the groups you want to download

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install playwright requests piexif
playwright install chromium
```

`piexif` is optional but needed to write EXIF dates into JPEGs. Without it only the file modification time is set.

On Linux, Playwright may warn about missing system libraries. Those warnings usually concern Firefox or WebKit and can be ignored, since the script only uses Chromium. If Chromium itself fails to start, run:

```bash
sudo "$(which playwright)" install-deps chromium
```

---

## Configuration

Edit the constants at the top of the script.

| Setting | Default | Meaning |
| --- | --- | --- |
| `GROUP_IDS` | one ID | Group IDs to process. The ID is the number in `facebook.com/groups/<ID>/...`. |
| `OUT_DIR` | `photos` | Where everything is saved. |
| `PROFILE_DIR` | `fb_profile` | Browser profile that keeps your login between runs. |
| `HEADLESS` | `False` | Keep `False` so you can log in and watch. |
| `DELAY` | `(0.8, 2.0)` | Random pause in seconds between photos. Don't shrink this much. |
| `NUM_SEP` | `" "` | Text between folder name and number in file names. |
| `NO_DATE_PREFIX` | `00-00-00` | Folder prefix used when no album date could be found. |
| `MAX_CONSEC_FAIL` | `6` | Stop the run after this many photos fail in a row. |
| `LISTING_RETRIES` | `3` | Scans of one album before accepting fewer photos than Facebook announces. |

---

## Recommended workflow

Do it in stages, so problems show up on one album rather than after hours of downloading.

**1. Check that all albums are found.** The first run opens a browser; log in to Facebook, then press Enter in the terminal. The login is remembered afterwards.

```bash
python3 declic_fb.py --list-albums --group 459605726821281
```

Compare the album count with what you see on the group's albums page. The list is saved to `photos/_albums_<group>.txt`.

**2. Test one album.**

```bash
python3 declic_fb.py --album "https://www.facebook.com/media/set/?set=oa.1872101790030086&type=3" --limit 5
```

Check the folder name, the file names, the image resolution, and the album date printed in the log (see [Dates](#dates)). Then run it again without `--limit` to finish that album.

**3. Run everything.**

```bash
python3 declic_fb.py
```

Stop it with Ctrl-C whenever you like and run the same command again to continue. Check progress at any time, without a browser:

```bash
python3 declic_fb.py --status
```

---

## Command reference

| Command | What it does |
| --- | --- |
| `python3 declic_fb.py` | Download all groups in `GROUP_IDS`. Completed albums are skipped. |
| `--group ID` | Only this group instead of `GROUP_IDS`. |
| `--status` | Progress report from local files. No browser. |
| `--list-albums` | Scan the album list(s), update the cache, download nothing. |
| `--refresh-albums` | Re-scan the album list(s) for new albums, then download. |
| `--album URL` | Process a single album (saved under `photos/single/`). |
| `--limit N` | With `--album`: only the first N photos. |
| `--force` | Ignore "complete" flags and cached photo lists; re-check the album(s). Photos already on disk are not downloaded again. |
| `--date YYYY-MM-DD` | Force the album date (also accepts `"YYYY-MM-DD HH:MM"`). |
| `--dump-html` | Save the album and photo page HTML to `photos/_debug/`, for diagnosing date detection. |
| `--log-file PATH` | Write the log to `PATH` instead of `photos/_logs/run_<date>_<time>.log`. |
| `--no-sleep-lock` | Don't keep the computer awake while running. |

---

## Output layout

```text
photos/
  _albums_<group_id>.txt                       album list, status, and cache
  <group_id>/
    24-05-23 Emoty:S ~ Simon x Antoine/
      24-05-23 Emoty_S ~ Simon x Antoine 001.jpg
      24-05-23 Emoty_S ~ Simon x Antoine 002.jpg
      _manifest.json                           progress for this album
  single/                                      albums downloaded with --album
  _logs/
    run_20261110_203259.log                    one log per run
fb_profile/                                    saved browser login
```

Characters that filesystems don't allow (such as `:` and `/`) are replaced with `_`. If two different albums would get the same folder name, the second one gets `(2)` appended.

---

## Resuming and caching

The design goal is that **nothing is ever done twice**.

- **Album list cache.** `photos/_albums_<group>.txt` is read on every run. Facebook's album list is only scanned again with `--refresh-albums` or `--list-albums`, and new albums are merged in. The file is tab-separated (`album_id`, photo count, status, name, URL). It is safe to delete; the albums are simply scanned again.
- **Per-album manifest.** Each album folder has a `_manifest.json` holding the frozen photo list, the album date, and which photo IDs are saved under which file names.
- **Completed albums are skipped without loading any page.** An album is marked complete when every photo in its list is on disk. Once an album exists on Facebook it is treated as final.
- **Interrupted albums continue from the cached photo list.** No re-scrolling; only missing photos are opened.
- **Short scans are retried.** If an album's grid yields fewer photos than Facebook announces for it, the album is not marked complete. It is scanned again on later runs, and after `LISTING_RETRIES` scans the lower count is accepted with a warning.
- **Crash safety.** Photos are written as `.part` and renamed once complete, the manifest is written atomically, and each photo is recorded before it is renamed. Ctrl-C, a crash or a power loss leaves a state the next run can continue from.
- **Folders are identified by album ID**, not by name, so changing a date or name never creates duplicates.

To redo something:

| Goal | How |
| --- | --- |
| Re-check one album | `--album URL --force` |
| Fully redo one album | delete its folder (the manifest goes with it) |
| Rediscover all albums | `--refresh-albums`, or delete `_albums_<group>.txt` |

---

## Sleep lock

A multi-day download is pointless if the computer suspends overnight, so every run takes a sleep lock and releases it when the script ends. The lock is tied to the script's process, so it also disappears by itself if the script is killed or crashes.

| Platform | How |
| --- | --- |
| Linux | `systemd-inhibit` (blocks sleep and idle through logind) and, when available, `gnome-session-inhibit` (GNOME's own idle and suspend handling). Both are started when the script starts. |
| macOS | `caffeinate -i -s` |
| Windows | `SetThreadExecutionState` |

The log and console say which method is active. On Linux you can verify it while the script runs:

```bash
systemd-inhibit --list
```

You should see an entry whose "why" is "Downloading Facebook albums". The idle part also stops the screen from blanking and locking from inactivity, which matters because a hidden or locked browser window can be throttled by Chromium. If you lock the screen yourself, that is not prevented.

If the lock cannot be acquired (for example over SSH, where the system refuses it), the script prints a warning and carries on without it. In that case run it inside `tmux` and disable suspend, or start it under your own inhibitor:

```bash
systemd-inhibit --what=sleep:idle python3 declic_fb.py
```

Use `--no-sleep-lock` to turn the feature off.

---

## Logs

Everything printed to the console is also written to a log file, one file per run, in `photos/_logs/`. Each line has a timestamp, and error output is tagged `ERR`. Follow a running download from a second terminal with:

```bash
tail -f photos/_logs/*.log
```

The log additionally contains what would clutter the console: the full Python traceback of every failed photo or album, plus a header (command line, Python and OS versions) and a footer (exit code, photos downloaded, run time). The live "scrolling... N items" counter is console-only. The log is line-buffered, so it is complete even if the script is killed. When reporting a problem, the relevant log file is the most useful thing to send.

---

## Dates

Facebook does not show a clean "album upload date" element, so the script reads the timestamps embedded in the page data of the album page and of its first photo's viewer page, and uses the **earliest** one. The candidates it found are printed so you can check them:

```text
date candidates found: 2024-05-23 21:33:20, ...
-> using album date 2024-05-23 21:33:20  (check against Facebook; override with --date)
```

The date is detected once per album and applied to every photo:

- file modified time, for all formats
- EXIF `DateTimeOriginal`, `DateTimeDigitized` and `DateTime`, for JPEGs (needs `piexif`)

Notes:

- Times are converted to your local timezone. EXIF has no timezone field here.
- Linux cannot set a file's creation (birth) time, only its modified time.
- If the detected date is wrong, rerun with `--date`, or use `--dump-html` and inspect the saved pages to see where the right timestamp lives.
- If no date is found, the folder prefix is `00-00-00` and the files keep today's date.

---

## Album names

In a group run, the name comes from the album's tile in the album list. With `--album`, it is read from the album page itself: the visible text containing a `~` that does **not** contain "Déclic Photo" is used, and if none exists, the largest visible text near the top. That rule matches this particular group's naming convention (`Event ~ People`). For another group, adjust the logic in `JS_TITLE` near the top of the script. The candidates considered are printed in the log.

---

## Troubleshooting

| Symptom | Likely cause and fix |
| --- | --- |
| Album found fewer photos than it has | The grid didn't finish loading. The album stays incomplete and is re-scanned next run. If it persists, watch the browser window during the scroll and tell whoever maintains the script. |
| `STOPPED: Facebook sent the browser to .../login` or `checkpoint` | You were logged out or Facebook wants a check. Fix it in the browser window and run the command again; everything done so far is kept. |
| `STOPPED: 6 photos failed in a row` | Facebook is blocking or throttling, or the network is down. Wait, check the browser, and re-run. |
| Album names show as `(no name)` | The tile had no name text. The name is then taken from the album page when it is downloaded. |
| `WARNING: unreadable manifest in ...` | A manifest file is damaged (this should be rare thanks to atomic writes). Delete that album's folder to redo it, or fix the JSON by hand. |
| Wrong or missing dates | See [Dates](#dates). |
| Computer went to sleep mid-run | Check the "Sleep lock active" line near the top of the log. If it says the lock could not be acquired, see [Sleep lock](#sleep-lock). Re-running continues where it stopped. |
| Very slow | Expected: each photo needs a page load plus a polite delay, roughly 5 seconds per photo. 30,000 photos is on the order of 40 hours. The script prints an ETA after the first 20 photos. |

---

## Limitations

- **Photos only.** Videos in an album are not downloaded. If an album contains videos, its announced count will exceed what is found; this is handled by the retry-then-accept rule above.
- **Selectors can break.** The script relies on Facebook's page structure (photo links, the viewer image, album tiles). Facebook changes this from time to time, and the selectors (`PHOTO_LINK`, `VIEWER_IMG`, `JS_ALBUMS`, `JS_PHOTOS`, `JS_TITLE`) may then need updating.
- **Numbering follows the order the album grid lists photos in**, which may not be identical to the order Facebook's own photo viewer steps through.
- **Albums are assumed final** once complete. Photos added to an album afterwards are not picked up unless you use `--force`.

---

## Use responsibly

Use this only for groups you belong to and content you are entitled to keep. Automated access can conflict with Facebook's terms of service, and rapid automated activity can get an account flagged or restricted, so keep the delays, run it for one account, and don't run several copies in parallel. Respect the people in the photos: don't republish downloaded material without permission.
