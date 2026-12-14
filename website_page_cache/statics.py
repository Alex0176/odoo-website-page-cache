# Copyright 2026 Biricon IT Services GmbH
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
"""Static files of the modules (``/<module>/static/...``): version in the URL, long browser cache, gzip.

Odoo answers these with ``max-age`` of 7 days and without compression. Three changes here:

* **Version in the URL.** Cached pages (and the cached CSS bundles) get ``?v=<modification time of the file,
  hex>`` appended to every reference to a static file with a known extension. A request whose ``v`` equals the
  file's *current* modification time is answered with ``Cache-Control: public, max-age=31536000, immutable``.
  A replaced file has a new time, so pages written afterwards point to a new URL; a request with an outdated
  ``v`` gets the normal 7 days, so nobody is bound to an old copy for a year.
* **Fonts without version** (e.g. a reference inside a stylesheet that is not rewritten) get ``font_days``
  (default 30) instead of 7 days.
* **gzip** for text, SVG and the old font formats (TTF/OTF/EOT), made once per file version and kept on disk
  (``page_cache/static_gz``); stylesheets without ``.min`` in the name are also minified in that copy.
  WOFF/WOFF2, images and videos are already compressed and stay as they are.

Static files are served before a database is selected, so the switches are environment variables of the Odoo
process, not ``ir.config_parameter``: ``PAGE_CACHE_STATIC=0`` leaves the static answers untouched,
``PAGE_CACHE_FONT_DAYS`` sets the days for fonts without a version. Rewriting the pages and bundles is
controlled by the parameter ``website_page_cache.static_versions``.
"""
import hashlib
import json
import logging
import os
import random
import re
import threading
import time

import werkzeug.security

from odoo.tools import config

from . import compress, minify

_logger = logging.getLogger(__name__)

IMMUTABLE_SECONDS = 365 * 86400
DEFAULT_FONT_DAYS = 30
MAX_GZ_SOURCE = 8 * 1024 * 1024
MAX_MINIFY_SOURCE = 1024 * 1024
STATIC_GZ_DIR = "static_gz"
STATIC_GZ_MAX_DAYS = 30
STATIC_GZ_MAX_BYTES = 256 * 1024 * 1024
STAT_TTL = 30  # seconds a file's modification time is remembered

VERSIONED_EXT = (
    "png|jpe?g|gif|webp|avif|svg|ico|mp4|webm|ogv|mp3|ogg|wav|woff2?|ttf|otf|eot|css|js|mjs|json|pdf|wasm"
)
FONT_EXT = (".woff2", ".woff", ".ttf", ".otf", ".eot")
COMPRESSIBLE_MIME = {
    "application/javascript", "application/json", "application/xml", "application/x-javascript",
    "application/manifest+json", "application/vnd.ms-fontobject", "application/x-font-ttf",
    "application/x-font-truetype", "application/x-font-opentype", "application/font-sfnt",
    "image/svg+xml", "image/x-icon", "image/vnd.microsoft.icon", "font/ttf", "font/otf", "font/sfnt",
}
VERSION_TOKEN = re.compile(r"^[0-9a-f]{6,12}$")

# a reference in HTML: preceded by a quote, parenthesis, white space, comma or '=', followed by the end of the URL;
# a URL that already has a query or a fragment does not match
HTML_REF = re.compile(
    rb"""(?P<pre>["'(\s,=])(?P<url>/(?P<mod>[A-Za-z0-9_]+)/static/(?P<path>[A-Za-z0-9_./@%+~-]+?\.(?:EXT)))(?=["')\s,])""".replace(b"EXT", VERSIONED_EXT.encode()),
    re.I,
)
CSS_REF = re.compile(
    r"""url\(\s*(?P<q>["']?)(?P<url>/(?P<mod>[A-Za-z0-9_]+)/static/(?P<path>[^"')?#\s]+?\.(?:EXT)))(?P=q)\s*\)""".replace("EXT", VERSIONED_EXT),
    re.I,
)

_lock = threading.Lock()
_stat_cache = {}  # (module, path) -> (checked, version or None)


def enabled():
    return os.environ.get("PAGE_CACHE_STATIC", "1").strip().lower() not in ("0", "false", "no", "")


def font_days():
    try:
        return max(0.0, float(os.environ.get("PAGE_CACHE_FONT_DAYS", DEFAULT_FONT_DAYS)))
    except ValueError:
        return float(DEFAULT_FONT_DAYS)


def _static_dir(module):
    from odoo.http import root

    return root.static_path(module)


def file_path(module, path):
    """Absolute path of ``/<module>/static/<path>``, or ``None`` (unknown module, path outside the folder)."""
    directory = _static_dir(module)
    if not directory:
        return None
    try:
        return werkzeug.security.safe_join(directory, path)
    except Exception:
        return None


def version_of(module, path):
    """The version token of a static file (modification time in seconds, hex), ``None`` if there is no such file."""
    key = (module, path)
    now = time.monotonic()
    hit = _stat_cache.get(key)
    if hit and now - hit[0] < STAT_TTL:
        return hit[1]
    token = None
    filepath = file_path(module, path)
    if filepath:
        try:
            token = "%x" % int(os.stat(filepath).st_mtime)
        except OSError:
            token = None
    with _lock:
        if len(_stat_cache) > 20000:
            _stat_cache.clear()
        _stat_cache[key] = (now, token)
    return token


def version_html(body):
    """``bytes`` of a page with ``?v=`` on every reference to a static file; returns ``body`` itself if nothing changed."""

    def repl(match):
        try:
            module = match.group("mod").decode()
            path = match.group("path").decode()
            token = version_of(module, path)
        except Exception:
            token = None
        if not token:
            return match.group(0)
        return match.group("pre") + match.group("url") + b"?v=" + token.encode()

    result = HTML_REF.sub(repl, body)
    return body if result == body else result


def version_css(text):
    """``(css text, {"module/path": token})`` with ``?v=`` inside ``url(...)``; the dict lists what the text depends on."""
    deps = {}

    def repl(match):
        token = version_of(match.group("mod"), match.group("path"))
        if not token:
            return match.group(0)
        deps[f"{match.group('mod')}/{match.group('path')}"] = token
        q = match.group("q")
        return f"url({q}{match.group('url')}?v={token}{q})"

    return CSS_REF.sub(repl, text), deps


def deps_current(deps):
    """Do all files of a stylesheet's dependency list still have the modification time they had when it was written?"""
    for key, token in (deps or {}).items():
        module, _, path = key.partition("/")
        if version_of(module, path) != token:
            return False
    return True


def cache_control(token, wanted, filename):
    """The ``Cache-Control`` value for a static answer, or ``None`` to leave Odoo's header alone."""
    if token and wanted == token and VERSION_TOKEN.match(wanted):
        return f"public, max-age={IMMUTABLE_SECONDS}, immutable"
    if not wanted and filename.lower().endswith(FONT_EXT):
        days = font_days()
        if days > 0:
            return f"public, max-age={int(days * 86400)}"
    return None


def is_compressible(mimetype, filename):
    mimetype = (mimetype or "").split(";")[0].strip().lower()
    if mimetype.startswith("text/"):
        return True
    return mimetype in COMPRESSIBLE_MIME or filename.lower().endswith((".ttf", ".otf", ".eot"))


# --- gzip copies on disk ----------------------------------------------------------------------------------

def gz_root():
    return os.path.join(config["data_dir"], "page_cache", STATIC_GZ_DIR)


def _gz_path(filepath):
    digest = hashlib.sha1(filepath.encode()).hexdigest()
    return os.path.join(gz_root(), digest[:2], digest)


def gz_copy(filepath, size, mtime_ns, minify_css=False):
    """The gzip data of a file, from disk if the copy matches the file, else made and stored; ``None`` if it does not pay."""
    path = _gz_path(filepath)
    want = {"file": filepath, "size": size, "mtime_ns": mtime_ns, "minified": bool(minify_css)}
    try:
        with open(path, "rb") as fh:
            head, _, payload = fh.read().partition(b"\n")
        if json.loads(head) == want and payload:
            return payload
    except (OSError, ValueError):
        pass
    if size > MAX_GZ_SOURCE:
        return None
    with open(filepath, "rb") as fh:
        raw = fh.read()
    if minify_css and size <= MAX_MINIFY_SOURCE:
        try:
            raw = minify.minify_css(raw.decode("utf-8")).encode("utf-8")
        except UnicodeDecodeError:
            pass
    if len(raw) < compress.MIN_SIZE:
        return None
    data = compress.gzip_bytes(raw)
    if len(data) >= len(raw):
        return None
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "wb") as fh:
            fh.write(json.dumps(want).encode() + b"\n" + data)
        os.replace(tmp, path)
    except OSError:
        _logger.exception("page cache: cannot write %s", path)
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if random.random() < 0.01:
        trim()
    return data


def trim(max_days=STATIC_GZ_MAX_DAYS, max_bytes=STATIC_GZ_MAX_BYTES):
    """Remove copies older than ``max_days`` and, if still too large, the oldest ones; returns how many."""
    items, now, removed = [], time.time(), 0
    for dirpath, _dirs, files in os.walk(gz_root()):
        for name in files:
            path = os.path.join(dirpath, name)
            try:
                stat = os.stat(path)
            except OSError:
                continue
            if name.endswith(".tmp") and now - stat.st_mtime > 3600 or now - stat.st_mtime > max_days * 86400:
                try:
                    os.unlink(path)
                    removed += 1
                except OSError:
                    pass
            else:
                items.append((path, stat.st_size, stat.st_mtime))
    total = sum(item[1] for item in items)
    for path, size, _mtime in sorted(items, key=lambda item: item[2]):
        if total <= max_bytes:
            break
        try:
            os.unlink(path)
            total -= size
            removed += 1
        except OSError:
            pass
    return removed


# --- the wrapper around Odoo's static answer ------------------------------------------------------------------

def improve(request, response):
    """Change the answer of ``Request._serve_static`` (see the module description); ``response`` is changed in place."""
    httprequest = request.httprequest
    if httprequest.method not in ("GET", "HEAD") or response.status_code not in (200, 304):
        return response
    module, _, path = httprequest.path[1:].partition("/static/")
    filepath = file_path(module, path)
    if not filepath:
        return response
    try:
        stat = os.stat(filepath)
    except OSError:
        return response
    filename = os.path.basename(filepath)
    token = "%x" % int(stat.st_mtime)
    control = cache_control(token, httprequest.args.get("v"), filename)
    if control:
        response.headers["Cache-Control"] = control
    if (
        response.status_code == 200
        and httprequest.method == "GET"
        and not httprequest.headers.get("Range")
        and not response.headers.get("Content-Encoding")
        and compress.accepts_gzip(httprequest.headers.get("Accept-Encoding"))
        and is_compressible(response.mimetype, filename)
        and stat.st_size >= compress.MIN_SIZE
    ):
        data = gz_copy(filepath, stat.st_size, stat.st_mtime_ns,
                       minify_css=filename.lower().endswith(".css") and not filename.lower().endswith(".min.css"))
        if data:
            old = response.response
            response.direct_passthrough = False
            response.set_data(data)
            close = getattr(old, "close", None)
            if close:
                close()
            response.headers["Content-Encoding"] = "gzip"
            response.headers["Content-Length"] = str(len(data))
            etag = response.headers.get("ETag")
            if etag and not etag.startswith("W/"):
                response.headers["ETag"] = "W/" + etag
    if response.status_code in (200, 304):
        compress.add_vary(response.headers)
    return response


def install():
    """Wrap ``Request._serve_static`` once per process."""
    from odoo.http import Request

    if getattr(Request._serve_static, "_page_cache_wrapped", False):
        return
    original = Request._serve_static

    def _serve_static(self):
        response = original(self)
        if not enabled():
            return response
        try:
            return improve(self, response)
        except Exception:
            _logger.exception("page cache: static answer left as Odoo made it")
            return response

    _serve_static._page_cache_wrapped = True
    Request._serve_static = _serve_static
