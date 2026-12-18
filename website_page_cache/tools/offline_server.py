#!/usr/bin/env python3
# Copyright 2026 Biricon IT Services GmbH
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
"""Serve the cached pages of an Odoo website while Odoo itself is stopped.

Standard library only: no Odoo import, no database access, read-only. It reads the offline package
that the module ``website_page_cache`` writes (see ``offline.py``) and the cache entries where the
module keeps them anyway (nothing is copied for the maintenance):

* a cached page is answered with its content (status 200, or 503 with ``--page-status 503``),
* style sheets, scripts and pictures the pages refer to come from the package, files below
  ``/<module>/static/`` from the addons paths listed in the manifest,
* everything else (POST, sign-in, portal, cart, unknown pages) gets the maintenance page with
  status 503 and ``Retry-After``,
* ``GET /web/health`` (Odoo's health check) is answered with 200, so that a reverse proxy keeps
  the backend in rotation and visitors do not get the error page of the proxy. With a standby
  server the opposite is wanted during a switch-over: while a file given with
  ``--health-fail-file`` exists, the check is answered with 503 and the proxy moves the traffic to
  the standby, while this server still serves the cached pages to whoever reaches it.

Usage::

    offline_server.py --package /var/lib/odoo/page_cache_offline/<db> --port 8069 --port 8072 \\
        [--fallback-html maintenance.html] [--max-age-hours 24] [--page-status 200|503] \\
        [--health-fail-file /run/odoo/standby-takes-over]

Exit code 3 when the package is missing, unreadable or older than ``--max-age-hours``: the caller
(for example a systemd unit) can then start its plain maintenance page instead.
"""
import argparse
import gzip
import json
import mimetypes
import os
import posixpath
import re
import socketserver
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler
from urllib.parse import unquote, urlsplit

MANIFEST = "manifest.json"
HEALTH_PATH = "/web/health"   # Odoo's own health check address
BLOCKED = re.compile(
    r"^/(?:[a-z]{2,3}(?:_[A-Za-z@]+)?/)?(?:web/login|web/signup|web/reset_password|web/session|web/dataset|"
    r"web/action|web/webclient|my(?:/|$)|odoo(?:/|$)|shop/cart|shop/checkout|shop/payment|shop/confirm|"
    r"payment/|websocket|longpolling|mail/|jsonrpc|xmlrpc)")
STATIC = re.compile(r"^/([A-Za-z0-9_]+)/static/(.+)$")
RE_BODY = re.compile(rb"<body[^>]*>", re.I)
COMPRESSIBLE = ("text/", "application/javascript", "application/json", "image/svg+xml", "application/xml")
DEFAULT_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="robots" content="noindex"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Maintenance</title><style>body{font-family:system-ui,sans-serif;margin:15vh auto;max-width:34em;
padding:0 1em;color:#222}h1{font-size:1.5em}</style></head><body><h1>Maintenance</h1>
<p>We are updating the system. Please try again in a few minutes.</p>
<p>Wir aktualisieren das System. Bitte versuchen Sie es in wenigen Minuten erneut.</p></body></html>"""
BANNER_STYLE = ("position:sticky;top:0;z-index:2147483647;background:#fff3cd;color:#664d03;"
                "border-bottom:1px solid #ffe69c;padding:6px 12px;text-align:center;"
                "font:14px/1.4 system-ui,sans-serif")


class PackageError(Exception):
    pass


class Package:
    """The manifest and the files it points to. Loaded once: nothing changes while Odoo is down."""

    def __init__(self, folder, max_age_hours=24.0, page_status=None, now=None):
        self.folder = os.path.realpath(folder)
        try:
            with open(os.path.join(self.folder, MANIFEST), encoding="utf-8") as handle:
                manifest = json.load(handle)
        except (OSError, ValueError) as exc:
            raise PackageError("no readable manifest (%s)" % type(exc).__name__) from None
        age = ((now or time.time()) - float(manifest.get("created", 0))) / 3600.0
        if max_age_hours and age > max_age_hours:
            raise PackageError("package is %.1f hours old" % age)
        if not manifest.get("hosts"):
            raise PackageError("package has no websites")
        self.hosts = {str(k).lower(): int(v) for k, v in manifest["hosts"].items()}
        self.assets = manifest.get("assets", {})
        self.websites = manifest.get("websites", {})
        self.ttl = float(manifest.get("ttl") or 0)
        self.now = now or time.time()
        self.pages = {}
        best = {}
        for folder in manifest.get("page_roots", []):
            # normally the first folder with entries is taken (the live cache; its disk mirror only
            # after a reboot). With "merge_roots" all folders count and the newest entry of a page
            # wins: more pages, but a page that was removed from the live cache because it changed
            # is served in its last stored version.
            self._index(folder, best)
            if best and not manifest.get("merge_roots"):
                break
        self.pages = {slot: value[1] for slot, value in best.items()}
        if not self.pages:
            raise PackageError("no cached pages found")
        self.banner = manifest.get("banner") or {}
        self.csrf = str(manifest.get("csrf_placeholder") or "").encode()
        self.page_status = int(page_status or manifest.get("page_status") or 200)
        self.addons = [os.path.realpath(p) for p in manifest.get("addons_paths", []) if os.path.isdir(p)]

    def _index(self, folder, best):
        """Add the cache entries in ``folder`` (layout ``<xx>/<sha1>``) to ``best``:
        ``{"<website>|<lang>|<path>": (rank, file)}``, read from their header lines. Of several
        entries for one page the one an anonymous visitor on the canonical host gets wins, then
        the newest."""
        try:
            subs = [e.path for e in os.scandir(folder) if e.is_dir()]
        except OSError:
            return
        for sub in subs:
            try:
                files = [e.path for e in os.scandir(sub) if e.is_file() and not e.name.endswith(".tmp")]
            except OSError:
                continue
            for path in files:
                try:
                    with open(path, "rb") as handle:
                        meta = json.loads(handle.readline(262144))
                    key = meta["key"]
                    website_id, host, lang, page = key[0], key[1], key[2], key[3]
                except (OSError, ValueError, KeyError, IndexError, TypeError):
                    continue
                site = self.websites.get(str(website_id))
                if site is None or not isinstance(page, str) or not page.startswith("/"):
                    continue
                if self.ttl and self.now - float(meta.get("created") or 0) > self.ttl:
                    continue   # past its maximum age: Odoo would not serve it either
                for url_code, code in site.get("codes", {}).items():
                    if code == lang and (page == "/" + url_code or page.startswith("/" + url_code + "/")):
                        page = page[len(url_code) + 1:] or "/"
                        break
                consent = bool(key[6]) if len(key) > 6 else False
                rank = (0 if host == "canonical" else 1 if host == "other:1" else 2, 1 if consent else 0,
                        -float(meta.get("created") or 0))
                slot = "%s|%s|%s" % (website_id, lang, page)
                if slot not in best or rank < best[slot][0]:
                    best[slot] = (rank, path)

    # -- lookups -------------------------------------------------------------
    def website(self, host):
        host = (host or "").split(",")[0].strip().lower()
        if host.startswith("["):
            host = host.split("]")[0] + "]"
        else:
            host = host.split(":")[0]
        return self.hosts.get(host)

    def _file(self, relative):
        """Bytes of a package file; the name must stay inside the package."""
        path = os.path.realpath(os.path.join(self.folder, relative))
        if not path.startswith(self.folder + os.sep):
            return None
        try:
            with open(path, "rb") as handle:
                return handle.read()
        except OSError:
            return None

    def split_language(self, website_id, path):
        """``(lang code, path without the language prefix)`` of a request path."""
        site = self.websites.get(str(website_id), {})
        first = path.split("/", 2)[1] if path.startswith("/") and len(path) > 1 else ""
        code = site.get("codes", {}).get(first)
        if code:
            return code, path[len(first) + 1:] or "/"
        return site.get("default", ""), path

    def page(self, website_id, path):
        """``(content type, body, lang code)`` of a cached page or None."""
        lang, plain = self.split_language(website_id, path)
        for candidate in (plain, plain.rstrip("/") or "/", plain + "/"):
            name = self.pages.get("%s|%s|%s" % (website_id, lang, candidate))
            if name:
                break
        else:
            return None
        try:
            with open(name, "rb") as handle:
                raw = handle.read()
        except OSError:
            return None
        head, _sep, payload = raw.partition(b"\n")
        try:
            meta = json.loads(head)
            body = zlib.decompress(payload)
        except (ValueError, zlib.error):
            return None
        ctype = "text/html; charset=utf-8"
        for key, value in meta.get("headers", []):
            if key.lower() == "content-type":
                ctype = value
        if self.csrf:
            body = body.replace(self.csrf, b"offline")
        return ctype, body, lang

    def asset(self, target):
        """``(content type, bytes)`` of a bundle or picture: by full URL, then without the query."""
        for url in (target, target.split("?", 1)[0]):
            entry = self.assets.get(url)
            if entry:
                data = self._file(entry["file"])
                if data is not None:
                    return entry.get("type") or "application/octet-stream", data
        return None

    def static(self, module, rest):
        """A file below ``<addons>/<module>/static/``; nothing outside of it."""
        rest = posixpath.normpath(unquote(rest))
        if rest.startswith(("..", "/")) or "\x00" in rest:
            return None
        for base in self.addons:
            folder = os.path.join(base, module, "static")
            path = os.path.realpath(os.path.join(folder, rest))
            if not path.startswith(os.path.realpath(folder) + os.sep) or not os.path.isfile(path):
                continue
            try:
                with open(path, "rb") as handle:
                    data = handle.read()
            except OSError:
                return None
            return mimetypes.guess_type(path)[0] or "application/octet-stream", data
        return None

    def with_banner(self, body, lang):
        text = self.banner.get((lang or "")[:2]) or self.banner.get("en")
        if not text:
            return body
        match = RE_BODY.search(body)
        if not match:
            return body
        bar = ('<div role="status" style="%s">%s</div>' % (BANNER_STYLE, text)).encode()
        return body[:match.end()] + bar + body[match.end():]


def answer(package, method, host, target, fallback_html, health_ok=True):
    """The whole decision, without any socket: ``(status, headers, body)``.

    ``health_ok`` False: the health check is answered with 503 while pages are still served. That
    is what a reverse proxy needs to move the traffic to a standby server during a switch-over."""
    def maintenance():
        return 503, [("Content-Type", "text/html; charset=utf-8"), ("Retry-After", "120"),
                     ("X-Robots-Tag", "noindex"), ("Cache-Control", "no-store")], fallback_html

    parts = urlsplit(target)
    path = parts.path or "/"
    if method in ("GET", "HEAD") and path == HEALTH_PATH:
        # the health check of a reverse proxy: a failing check would take the backend out and
        # visitors would get the error page of the proxy instead of the pages served here.
        # With a standby server that is exactly what is wanted: see ``--health-fail-file``.
        if not health_ok:
            return 503, [("Content-Type", "application/json"), ("Cache-Control", "no-store"),
                         ("Retry-After", "30")], b'{"status": "fail"}'
        return 200, [("Content-Type", "application/json"), ("Cache-Control", "no-store")], b'{"status": "pass"}'
    if method not in ("GET", "HEAD") or package is None:
        return maintenance()
    if "\x00" in path or "//" in path or "/../" in path + "/" or BLOCKED.match(path):
        return maintenance()
    website_id = package.website(host)
    if website_id is None:
        return maintenance()
    if path.startswith(("/web/assets/", "/web/image/", "/web/content/")):
        found = package.asset(path + ("?" + parts.query if parts.query else ""))
        if found:
            return 200, [("Content-Type", found[0]), ("Cache-Control", "no-store")], found[1]
        return 404, [("Content-Type", "text/plain; charset=utf-8"), ("Cache-Control", "no-store")], b"not available"
    match = STATIC.match(path)
    if match:
        found = package.static(match.group(1), match.group(2))
        if found:
            return 200, [("Content-Type", found[0]), ("Cache-Control", "no-store")], found[1]
        return 404, [("Content-Type", "text/plain; charset=utf-8"), ("Cache-Control", "no-store")], b"not available"
    if parts.query:
        return maintenance()
    found = package.page(website_id, path)
    if not found:
        return maintenance()
    ctype, body, lang = found
    if ctype.startswith("text/html"):
        body = package.with_banner(body, lang)
    headers = [("Content-Type", ctype), ("Cache-Control", "no-store"), ("X-Page-Cache", "OFFLINE")]
    if package.page_status == 503:
        headers.append(("Retry-After", "120"))
    return package.page_status, headers, body


class Handler(BaseHTTPRequestHandler):
    server_version = "offline"
    sys_version = ""
    timeout = 20
    package = None
    fallback_html = DEFAULT_PAGE.encode()
    health_fail_files = ()

    def _health_ok(self):
        # looked up for every check: the file appears and disappears while the server runs
        return not any(os.path.exists(path) for path in self.health_fail_files)

    def _serve(self):
        try:
            status, headers, body = answer(self.package, self.command, self.headers.get("X-Forwarded-Host")
                                           or self.headers.get("Host"), self.path, self.fallback_html,
                                           self._health_ok())
        except Exception:  # noqa: BLE001 - never show a traceback to a visitor
            status, headers, body = answer(None, "GET", "", "/", self.fallback_html)
        ctype = dict(headers).get("Content-Type", "")
        if (len(body) > 1024 and ctype.startswith(COMPRESSIBLE)
                and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()):
            body = gzip.compress(body, 5)
            headers.append(("Content-Encoding", "gzip"))
            headers.append(("Vary", "Accept-Encoding"))
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _serve

    def log_message(self, fmt, *args):  # quiet: the reverse proxy keeps the access log
        return


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--package", required=True, help="folder with manifest.json")
    parser.add_argument("--port", type=int, action="append", required=True, help="may be given several times")
    parser.add_argument("--bind", default="0.0.0.0")
    parser.add_argument("--fallback-html", help="file with the maintenance page (status 503)")
    parser.add_argument("--max-age-hours", type=float, default=24.0, help="0 = any age")
    parser.add_argument("--page-status", type=int, choices=(200, 503), help="overrides the manifest")
    parser.add_argument("--health-fail-file", action="append", default=[],
                        help="while this file exists, GET /web/health is answered with 503 (pages are still "
                             "served): a reverse proxy then moves the traffic to the standby server. May be "
                             "given several times.")
    parser.add_argument("--check", action="store_true", help="only test the package and exit")
    args = parser.parse_args(argv)
    try:
        package = Package(args.package, args.max_age_hours, args.page_status)
    except PackageError as exc:
        print("offline package not usable: %s" % exc, file=sys.stderr)
        return 3
    if args.check:
        print("ok: %d pages, %d assets, %d hosts" % (len(package.pages), len(package.assets), len(package.hosts)))
        return 0
    Handler.package = package
    Handler.health_fail_files = tuple(args.health_fail_file)
    if args.fallback_html:
        try:
            with open(args.fallback_html, "rb") as handle:
                Handler.fallback_html = handle.read()
        except OSError:
            print("fallback page not readable, using the built-in one", file=sys.stderr)
    servers = [Server((args.bind, port), Handler) for port in args.port]
    for server in servers[1:]:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    print("offline: %d pages on ports %s" % (len(package.pages), args.port), file=sys.stderr)
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
