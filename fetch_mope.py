#!/usr/bin/env python3
"""Fetch files from s3.mope.io and the live mope.io site.

Usage:
    python fetch_mope.py                      # crawl both hosts' index pages
    python fetch_mope.py -o out path/a.png    # also fetch specific paths
    python fetch_mope.py --host s3 sprites/x.png
    python fetch_mope.py --host s3 --no-index -f s3_files.txt
    python fetch_mope.py --sprites            # all animal, item and avatar sprites
    python fetch_mope.py --sprites --bucket mope-beta   # same, from the beta bucket
    python fetch_mope.py --sprites --deep     # exhaustive (slow): every item part, subspecies, foods
    python fetch_mope.py -u https://s3.mope.io/some/file.js

Discovery: downloads each host's index page, extracts src/href/url(...)
references (and quoted asset-looking strings inside JS/CSS), then downloads
everything that lives on mope.io or s3.mope.io. Files are saved under
<out>/<host>/<path>.
"""
import argparse
import glob
import json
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
STR_RE = re.compile(r"""["'`]((?:https?:)?//[^"'`\s]+|/?[\w./-]+\.""" + ASSET_EXT + r"""(?:\?[^"'`\s]*)?)["'`]""", re.I)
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
                data, ctype = get(u)
                ext = os.path.splitext(urllib.parse.urlparse(u).path)[1].lower()
                if ctype.lower().startswith("text/html") and ext not in ("", ".html", ".htm"):
                    # mope.io answers unknown paths with its HTML shell and a 200
                    raise ValueError("got an HTML page instead of the file (probably missing)")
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


def head_ok(url):
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
    try:
        urllib.request.urlopen(req, timeout=20).close()
        return True
    except Exception:
        return False


ENUM_RE = re.compile(r"([\w$]+)=function\(e\)\{return ((?:e\[e\.\w+=\d+\]=`\w+`,?)+)")
SPECIES_RE = re.compile(r"(\w+):[\w$]+\(`\1`,\{")


def parse_game_js(texts):
    """Return (animals, species_enum, parts, food_names, carcass_names).

    animals maps species -> (biome, [subspecies folder names]). Minified names
    repeat across bundles, so enums are resolved per file.
    """
    animals, enums_all = {}, []
    for txt in texts:
        enums = {}
        for var, body in ENUM_RE.findall(txt):
            enums[var] = re.findall(r"=`(\w+)`", body)
            enums_all.append(enums[var])
        ms = list(SPECIES_RE.finditer(txt))
        for i, m in enumerate(ms):
            body = txt[m.end(): ms[i + 1].start() if i + 1 < len(ms) else m.end() + 6000]
            bm = re.search(r"biome:`(\w+)`", body)
            if not bm:
                continue
            em = re.search(r"subspeciesEnum:([\w$]+)", body)
            subs = [v.lower() for v in enums.get(em.group(1), []) if v != "DEFAULT"] if em else []
            animals[m.group(1)] = (bm.group(1), subs)
    species = next((v for v in enums_all if "mouse" in v and "shrimp" in v), [])
    foods = next((v for v in enums_all if "berry" in v and "mushroom" in v and "water" in v), [])
    carcass = next((v for v in enums_all if "BIG_FISH" in v and "DEFAULT" in v), [])
    js = "".join(texts)
    parts = sorted(set(re.findall(r"Ag\+`(\w+)`", js)) | {"body", "icon"} | {f"dynamic/{i}" for i in range(5)})
    return animals, species, parts, [f for f in foods if f != "water"], carcass


def live_part_urls(animals, parts, foods, carcass):
    """Candidate extra files on mope.io (it answers 200 + HTML for misses, so
    these must be downloaded and checked; fetch rejects HTML responses)."""
    norm = lambda x: x.replace("_", "").lower()
    # a part named after a species (toucan_head) is only tried on that species
    def owner(part):
        best = None
        for n in animals:
            if norm(part).startswith(norm(n)) and (best is None or len(n) > len(best)):
                best = n
        return best
    own = {p: owner(p) for p in parts}
    urls = []
    for sp, (biome, subs) in sorted(animals.items()):
        mine = [p for p in parts if own[p] in (None, sp)]
        for sub in [""] + [x + "/" for x in subs]:
            urls += [f"{HOSTS['live']}/assets/animals/{biome}/{sp}/{sub}{p}.webp" for p in mine]
    for f in foods:
        for sub in ["", "land/", "arctic/", "ocean/", "desert/", "volcano/"]:
            urls += [f"{HOSTS['live']}/assets/foods/{f}/{sub}{f}.webp",
                     f"{HOSTS['live']}/assets/foods/{f}/{sub}edible.webp"]
    urls += [f"{HOSTS['live']}/assets/foods/carcass/{c.lower()}.webp" for c in carcass if c != "DEFAULT"]
    return urls


def sprite_urls(out, workers, bucket=None, deep=False):
    """Work out sprite URLs from the live site's own JS.

    - animals:  mope.io/assets/animals/<biome>/<species>/{body,<species>.ui}.webp
    - items:    <s3>/items/<id>/<part>.webp and <species>.ui.webp
    - avatars:  <s3>/avatars/preset/<id>/icon.webp
    Item part files differ per species, so by default one representative item
    per species is probed (HEAD) against every part name seen in the JS, and
    the hits are applied to all items of that species.

    deep=True probes every item against every part name (~70k requests) and
    also tries extra animal parts, subspecies folders and food textures on the
    live site (~7k downloads).
    """
    print("[sprites] fetching live site JS")
    crawl([HOSTS["live"] + "/"], out, 2, workers, False)
    texts = [open(f, encoding="utf-8", errors="replace").read()
             for f in glob.glob(os.path.join(out, "mope.io", "**", "*.js"), recursive=True)]
    js = "".join(texts)
    if not js:
        sys.exit("no JS found; could not read the live site")

    m = re.search(r"production:\{[^}]*?s3PublicUrl:`([^`]+)`", js)
    s3 = (m.group(1) if m else HOSTS["s3"] + "/mope-prod").rstrip("/")
    if bucket:
        s3 = f"{HOSTS['s3']}/{bucket}"

    animals, species, parts, foods, carcass = parse_game_js(texts)
    if not species or not animals:
        sys.exit("could not parse species/animal config from the JS (site changed?)")
    species = sorted(species, key=len, reverse=True)

    urls = []
    for name, (biome, _) in sorted(animals.items()):
        urls += [f"{HOSTS['live']}/assets/animals/{biome}/{name}/body.webp",
                 f"{HOSTS['live']}/assets/animals/{biome}/{name}/{name}.ui.webp"]

    data, _ = get(f"{s3}/translations/items/en.json")
    items = sorted(json.loads(data))
    avatars = [i for i in items if i.startswith("avatar_")]
    items = [i for i in items if i not in avatars]
    urls += [f"{s3}/avatars/preset/{i}/icon.webp" for i in avatars]

    def species_of(i):
        hit = next((sp for sp in species if i == sp or i.startswith(sp + "_")), None)
        if hit:
            return hit
        ni = i.replace("_", "")  # jelly_fish_classic -> jellyfish
        return next((sp for sp in species if ni.startswith(sp.replace("_", ""))), None)

    def probe(pairs):
        with ThreadPoolExecutor(max_workers=workers) as ex:
            res = list(ex.map(lambda c: head_ok(f"{s3}/items/{c[0]}/{c[1]}.webp"), pairs))
        return [c for c, ok in zip(pairs, res) if ok]

    by = {}
    for i in items:
        by.setdefault(species_of(i), []).append(i)
    if deep:
        pairs = [(i, p) for i in items for p in parts]
        print(f"[sprites] {len(animals)} animals, {len(items)} items, {len(avatars)} avatars; "
              f"deep probe of {len(pairs)} item part files (slow)")
        found_item = {}
        for i, p in probe(pairs):
            found_item.setdefault(i, []).append(p)
        for i in items:
            urls += [f"{s3}/items/{i}/{p}.webp" for p in found_item.get(i, [])]
            urls.append(f"{s3}/items/{i}/{species_of(i) or i}.ui.webp")
        urls += live_part_urls(animals, parts, foods, carcass)
        return urls

    rep = {sp: v[0] for sp, v in by.items() if sp}
    print(f"[sprites] {len(animals)} animals, {len(items)} items, {len(avatars)} avatars; "
          f"probing {len(rep) * len(parts)} part files")
    found = {}
    for sp, p in probe([(rep[sp], p) for sp in rep for p in parts]):
        found.setdefault(next(k for k, v in rep.items() if v == sp), []).append(p)
    for i in items:
        sp = species_of(i)
        for p in found.get(sp, ["body"]):
            urls.append(f"{s3}/items/{i}/{p}.webp")
        urls.append(f"{s3}/items/{i}/{sp or i}.ui.webp")
    return urls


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
    ap.add_argument("--bucket", metavar="NAME",
                    help="with --sprites: s3 bucket to use instead of the one the site uses (e.g. mope-beta)")
    ap.add_argument("--sprites", action="store_true",
                    help="discover and download all animal, item and avatar sprites (implies --no-index)")
    ap.add_argument("--deep", action="store_true",
                    help="with --sprites: probe every item against every part name (~70k requests) and "
                         "try extra animal parts, subspecies folders and foods on mope.io")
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

    if a.sprites:
        a.no_index = True
        start = [u for u in start if not u.endswith("/")] + sprite_urls(a.out, a.workers, a.bucket, a.deep)
        a.depth = 0

    if not start:
        ap.error("nothing to fetch")
    ok, failed = crawl(start, a.out, a.depth, a.workers, a.overwrite)
    print(f"\nDone: {ok} saved/cached, {len(failed)} failed -> {os.path.abspath(a.out)}")
    return 1 if failed and not ok else 0


if __name__ == "__main__":
    sys.exit(main())
