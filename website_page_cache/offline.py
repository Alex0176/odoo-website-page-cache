# Copyright 2026 Biricon IT Services GmbH
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
"""Offline package: what ``tools/offline_server.py`` needs to serve the cached pages while Odoo is
stopped (maintenance, update). No database access is needed to read it.

Layout below ``<data_dir>/page_cache_offline/<db>/``::

    manifest.json   hosts -> website, where the cache entries are, URL -> asset file
    assets/<sha1>   answers of /web/assets/..., /web/image/..., /web/content/... found in the pages

The pages are not copied: the offline server reads the entries of the store itself (files on disk,
or the RAM backend and its disk mirror) and builds its index from their header lines.

The manifest is written last and atomically, so a reader never sees a half-written package.
"""
import hashlib
import html
import json
import logging
import os
import re
import shutil
import time
import zlib
from urllib.parse import urlparse

from odoo.tools import config

from . import store

_logger = logging.getLogger(__name__)

OFFLINE_DIR = "page_cache_offline"
MANIFEST = "manifest.json"
MAX_ASSET = 25 * 1024 * 1024
ASSET_REFRESH = 24 * 3600          # URLs without a version in them are fetched again after a day
CSRF_PLACEHOLDER = "@@website_page_cache:csrf@@"
RE_ASSET = re.compile(r"""["'(=,\s](/web/(?:assets|image|content)/[^"'()\s<>\\]+)""")
RE_VERSIONED = re.compile(r"^/web/assets/|[?&]unique=|/web/image/[^?]*-[0-9a-f]{7,}/")
BANNER = {
    "de": "Wartungsarbeiten: Anmeldung, Warenkorb und Formulare sind in wenigen Minuten wieder verfügbar.",
    "en": "Maintenance in progress: sign-in, cart and forms will be available again in a few minutes.",
}


def root(dbname):
    return os.path.join(config["data_dir"], OFFLINE_DIR, dbname)


def clear(dbname):
    shutil.rmtree(root(dbname), ignore_errors=True)


def _digest(text):
    return hashlib.sha1(text.encode()).hexdigest()


def _write(path, data):
    tmp = "%s.%s.tmp" % (path, os.getpid())
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(tmp, "wb") as handle:
        handle.write(data)
    os.replace(tmp, path)


def hosts_of(domain):
    """Host names a website answers to: its domain with and without ``www.``."""
    text = (domain or "").strip()
    if not text:
        return []
    host = (urlparse(text if "//" in text else "//" + text).hostname or "").lower()
    if not host:
        return []
    bare = host[4:] if host.startswith("www.") else host
    return sorted({bare, "www." + bare})


def page_rank(key):
    """Which of several entries of one path a visitor without cookies would get: the canonical
    host first, no cookie consent first."""
    host = key[1] if len(key) > 1 else ""
    consent = bool(key[6]) if len(key) > 6 else False
    return (0 if host == "canonical" else 1 if host == "other:1" else 2, 1 if consent else 0)


def pick_pages(metas, languages):
    """``metas``: iterable of ``(key, created, source path)``; ``languages``: ``{website id:
    {"default": lang code, "codes": {url code: lang code}}}``. Returns ``{"<wid>|<lang>|<path>":
    source}`` with one entry per website, language and path. The path is the one without the
    language prefix (Odoo removes the prefix before the page is rendered; a key that still has it is
    normalised here)."""
    best = {}
    for key, created, source in metas:
        if not isinstance(key, list) or len(key) < 4:
            continue
        website_id, lang, path = key[0], key[2], key[3]
        if not isinstance(path, str) or not path.startswith("/") or not isinstance(lang, str):
            continue
        codes = languages.get(website_id, {}).get("codes", {})
        for url_code, code in codes.items():
            if code == lang and (path == "/" + url_code or path.startswith("/" + url_code + "/")):
                path = path[len(url_code) + 1:] or "/"
                break
        slot = "%s|%s|%s" % (website_id, lang, path)
        rank = (page_rank(key), -created)
        if slot not in best or rank < best[slot][0]:
            best[slot] = (rank, source)
    return {slot: value[1] for slot, value in best.items()}


def asset_urls(body):
    """URLs of bundles, images and documents a page refers to (as written in the page)."""
    text = html.unescape(body.decode("utf-8", "replace"))
    found = []
    for url in RE_ASSET.findall(text):
        url = url.rstrip(".,;")
        if url not in found and len(url) < 2000:
            found.append(url)
    return found


def read_body(path):
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
        _head, _sep, payload = raw.partition(b"\n")
        return zlib.decompress(payload)
    except (OSError, zlib.error):
        return b""


def load_manifest(dbname):
    try:
        with open(os.path.join(root(dbname), MANIFEST), encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def page_roots(dbname, backend):
    """Folders that hold the cache entries, best first: the active store, then (for the RAM
    backend) its mirror on disk, which is what is left after a host reboot."""
    roots = [store.root(backend, dbname)]
    if backend == "ram":
        roots.append(store.mirror_root(dbname))
    return roots


def build(dbname, backend, websites, addons_paths, fetch, max_bytes, page_status=200, budget=60.0, banner=True,
          ttl=0, merge_roots=False):
    """Write the package. ``websites``: ``[{id, domain, default, codes: {url code: lang code}}]``.
    ``fetch(website, url)`` returns ``(status, content type, bytes)`` of one asset or raises.

    The pages themselves are NOT copied: the offline server reads the cache entries where the
    store already keeps them (``page_roots``). Only what cannot be read without the database is
    written here: the manifest and the bundles and pictures the pages refer to. Assets already in
    the package are kept, new ones are fetched until ``budget`` seconds are used (the next run goes
    on), and a page that did not change since the last run is not read again. Returns counters."""
    base = root(dbname)
    started = time.monotonic()
    old = load_manifest(dbname)
    by_id = {w["id"]: w for w in websites}
    metas = []
    for path, _size, _mtime in store.entries(backend, dbname):
        meta = store.read_meta(path)
        if meta and meta.get("key") and meta["key"][0] in by_id:
            metas.append((meta["key"], meta.get("created", 0), path))
    chosen = pick_pages(metas, {w["id"]: {"default": w["default"], "codes": w["codes"]} for w in websites})

    seen_old = old.get("seen", {})
    seen, wanted_assets = {}, {}
    for slot, source in chosen.items():
        try:
            mtime = os.path.getmtime(source)
        except OSError:
            continue
        known = seen_old.get(source)
        urls = known[1] if known and known[0] == mtime else asset_urls(read_body(source))
        seen[source] = [mtime, urls]
        website_id = int(slot.split("|", 1)[0])
        for url in urls:
            wanted_assets.setdefault(url, website_id)

    assets = {}
    known = old.get("assets", {})
    total = fetched = failed = skipped = 0
    now = time.time()
    for url, website_id in wanted_assets.items():
        entry = known.get(url)
        file_path = os.path.join(base, entry["file"]) if entry else None
        fresh = bool(entry) and os.path.exists(file_path) and (
            RE_VERSIONED.search(url) or now - entry.get("fetched", 0) < ASSET_REFRESH)
        if fresh:
            assets[url] = entry
            total += entry.get("size", 0)
            continue
        if time.monotonic() - started > budget or total >= max_bytes:
            if entry and os.path.exists(file_path):   # an older copy is better than none
                assets[url] = entry
                total += entry.get("size", 0)
            skipped += 1
            continue
        try:
            status, content_type, data = fetch(by_id[website_id], url)
        except Exception as exc:  # noqa: BLE001 - one broken asset must not stop the package
            _logger.debug("page cache offline: %s not fetched (%s)", url, type(exc).__name__)
            failed += 1
            continue
        if status != 200 or not data or len(data) > MAX_ASSET or total + len(data) > max_bytes:
            failed += 1
            continue
        name = "assets/" + _digest(url)
        _write(os.path.join(base, name), data)
        assets[url] = {"file": name, "type": content_type or "application/octet-stream",
                       "size": len(data), "fetched": now}
        total += len(data)
        fetched += 1

    hosts = {}
    for website in websites:
        for host in website.get("hosts") or hosts_of(website.get("domain")):
            hosts[host] = website["id"]
    manifest = {
        "version": 2, "created": now, "db": dbname, "page_status": int(page_status),
        "csrf_placeholder": CSRF_PLACEHOLDER, "banner": BANNER if banner else {},
        "hosts": hosts,
        "websites": {str(w["id"]): {"default": w["default"], "codes": w["codes"]} for w in websites},
        "addons_paths": list(addons_paths), "page_roots": page_roots(dbname, backend),
        "page_count": len(chosen), "ttl": int(ttl), "merge_roots": bool(merge_roots), "assets": assets, "seen": seen,
    }
    _write(os.path.join(base, MANIFEST), json.dumps(manifest, ensure_ascii=False).encode())
    removed = _prune(base, {a["file"] for a in assets.values()})
    return {"pages": len(chosen), "assets": len(assets), "asset_bytes": total, "fetched": fetched,
            "failed": failed, "pending": skipped, "removed": removed}


def _prune(base, keep):
    removed = 0
    for folder in ("pages", "assets"):
        try:
            names = os.listdir(os.path.join(base, folder))
        except FileNotFoundError:
            continue
        for name in names:
            if "%s/%s" % (folder, name) not in keep:
                try:
                    os.unlink(os.path.join(base, folder, name))
                    removed += 1
                except OSError:
                    pass
    return removed
