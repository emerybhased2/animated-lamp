#!/usr/bin/env python3
"""Fetch files from s3.mope.io and the live mope.io site.

Usage:
    python fetch_mope.py                      # crawl both hosts' index pages
    python fetch_mope.py -o out path/a.png    # also fetch specific paths
    python fetch_mope.py --host s3 sprites/x.png
    python fetch_mope.py --host s3 --no-index -f s3_files.txt
    python fetch_mope.py -u https://s3.mope.io/some/file.js

Discovery: downloads each host's index page, extracts src/href/url(...)
references (and quoted asset-looking strings inside JS/CSS), then downloads
everything that lives on mope.io or s3.mope.io. Files are saved under
<out>/<host>/<path>.
"""
import argparse
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HOSTS = {"live": "https://mope.io", "s3": "https://s3.mope.io"}
ALLOWED = {"mope.io", "www.mope.io", "s3.mope.io"}
UA = "Mozilla/5.0 (compatible; mope-fetch/1.0)"
ASSET_EXT = r"(?:js|css|png|jpg|jpeg|gif|svg|webp|ico|mp3|ogg|wav|json|woff2?|ttf|mp4|webm|html|txt|wasm)"

ATTR_RE = re.compile(r"""(?:src|href|data-src)\s*=\s*["']([^"']+)["']""", re.I)
CSS_URL_RE = re.compile(r"""url\(\s*["']?([^"')]+)["']?\s*\)""", re.I)
STR_RE = re.compile(r"""["']((?:https?:)?//[^"'\s]+|/?[\w./-]+\.""" + ASSET_EXT + r"""(?:\?[^"'\s]*)?)["']""", re.I)
TEXTUAL = (".html", ".js", ".css", ".json", ".txt")


def get(url, timeout=30, retries=3):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read(), r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            if e.code in (404, 403, 410):
                raise
            err = e
        except Exception as e:  # network hiccup
            err = e
        time.sleep(1.5 * (attempt + 1))
    raise err


def local_path(out, url):
    p = urllib.parse.urlparse(url)
    path = urllib.parse.unquote(p.path)
    if path.endswith("/") or not path:
        path += "index.html"
    parts = [x for x in path.split("/") if x not in ("", ".", "..")]
    return os.path.join(out, p.netloc, *parts)


def normalize(base, ref):
    ref = ref.strip()
    if not ref or ref.startswith(("data:", "javascript:", "#", "mailto:", "blob:")):
        return None
    if re.search(r"[\s(),<>{}\\`$]", ref) or "/cdn-cgi/" in ref:
        return None
    url = urllib.parse.urljoin(base, ref)
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or p.netloc.lower() not in ALLOWED:
        return None
    return urllib.parse.urlunparse(p._replace(fragment=""))


def extract(base, text):
    found = set()
    for rx in (ATTR_RE, CSS_URL_RE, STR_RE):
        for m in rx.finditer(text):
            u = normalize(base, m.group(1))
            if u:
                found.add(u)
    return found


def save(out, url, data):
    dest = local_path(out, url)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "wb") as f:
        f.write(data)
    return dest


def crawl(urls, out, depth, workers, overwrite):
    seen, frontier, ok, failed = set(), list(urls), 0, []
    for level in range(depth + 1):
        frontier = [u for u in dict.fromkeys(frontier) if u not in seen]
        if not frontier:
            break
        seen.update(frontier)
        print(f"[level {level}] {len(frontier)} url(s)")

        def work(u):
            dest = local_path(out, u)
            if os.path.exists(dest) and not overwrite:
                data = open(dest, "rb").read()
                return u, data, "cached", None
            try:
                data, _ = get(u)
                save(out, u, data)
                return u, data, "ok", None
            except Exception as e:
                return u, None, "fail", e

        nxt = set()
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for u, data, status, err in ex.map(work, frontier):
                if status == "fail":
                    failed.append((u, err))
                    print(f"  FAIL {u}: {err}", file=sys.stderr)
                    continue
                ok += 1
                print(f"  {status:6} {u}")
                path = urllib.parse.urlparse(u).path.lower()
                if level < depth and (path.endswith(TEXTUAL) or path.endswith("/") or "." not in path.rsplit("/", 1)[-1]):
                    nxt |= extract(u, data.decode("utf-8", "replace"))
        frontier = list(nxt)
    return ok, failed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*", help="extra paths to fetch (relative to the chosen host(s))")
    ap.add_argument("-f", "--file-list", action="append", default=[], metavar="FILE",
                    help="text file with one path or URL per line (blank lines and # comments ignored; '-' = stdin). Repeatable")
    ap.add_argument("-u", "--url", action="append", default=[], help="full URL to fetch (repeatable)")
    ap.add_argument("--host", choices=["live", "s3", "both"], default="both", help="which host(s) to use (default: both)")
    ap.add_argument("-o", "--out", default="mope_dump", help="output directory (default: mope_dump)")
    ap.add_argument("-d", "--depth", type=int, default=1, help="link-follow depth from index pages (0 = no crawling)")
    ap.add_argument("-j", "--workers", type=int, default=8)
    ap.add_argument("--no-index", action="store_true", help="don't fetch index pages; only explicit paths/URLs")
    ap.add_argument("--overwrite", action="store_true", help="re-download files that already exist")
    a = ap.parse_args()

    paths = list(a.paths)
    for fl in a.file_list:
        f = sys.stdin if fl == "-" else open(fl, encoding="utf-8")
        with f:
            for line in f:
                line = line.split(" #", 1)[0].strip()
                if line and not line.startswith("#"):
                    paths.append(line)
    full = [p for p in paths if re.match(r"https?://", p)]
    paths = [p for p in paths if p not in full]
    a.url += full

    bases = [HOSTS[h] for h in (HOSTS if a.host == "both" else [a.host])]
    start = list(a.url)
    for b in bases:
        if not a.no_index:
            start.append(b + "/")
        for p in paths:
            start.append(urllib.parse.urljoin(b + "/", p.lstrip("/")))

    if not start:
        ap.error("nothing to fetch")
    ok, failed = crawl(start, a.out, a.depth, a.workers, a.overwrite)
    print(f"\nDone: {ok} saved/cached, {len(failed)} failed -> {os.path.abspath(a.out)}")
    return 1 if failed and not ok else 0


if __name__ == "__main__":
    sys.exit(main())
