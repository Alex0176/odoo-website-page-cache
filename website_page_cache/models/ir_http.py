# Copyright 2026 Biricon IT Services GmbH
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
import logging
import random
import re
import time

import psycopg2.errors
from werkzeug.exceptions import HTTPException

from odoo import models
from odoo.http import Response, request
from odoo.tools import mute_logger, sql

from .. import changes, compress, minify, settings, statics, stats, store

_logger = logging.getLogger(__name__)

# Public, parameterless pages whose content depends only on database content, language,
# pricelist and fiscal position. The language prefix is optional.
LANG = r"(?:/[a-z]{2,3}(?:_[A-Za-z0-9]{2,4})?)?"
SHOP_LISTING = re.compile(rf"^{LANG}/shop(?:/page/\d+|/category/[^/]+-\d+(?:/page/\d+)?)?$")
BLOG_LISTING = re.compile(rf"^{LANG}/blog(?:/[^/]+(?:/tag/[^/]+)?(?:/page/\d+)?)?$")
CACHEABLE_PATHS = re.compile(
    rf"^{LANG}(?:"
    r"/shop(?:/page/\d+)?"
    r"|/shop/category/[^/]+-\d+(?:/page/\d+)?"
    r"|/shop/[^/]+-\d+"
    r"|/blog"
    r"|/blog/[^/]+(?:/tag/[^/]+)?(?:/page/\d+)?"
    r"|/blog/[^/]+/[^/]+-\d+"
    r")$"
)
BLOG_POST_PATH = re.compile(rf"^{LANG}/blog/[^/]+/[^/]+-(\d+)$")
# A session of an anonymous visitor may contain only these keys; anything else (cart, login of a
# portal user, checkout state, ...) means the page may differ from the shared one.
ALLOWED_SESSION_KEYS = {
    "_trace", "context", "create_time", "db", "debug", "fiscal_position_id", "login", "posts_viewed",
    "session_token", "uid", "website_sale_current_pl",
}
CSRF_TOKEN = re.compile(rb"(?<![0-9a-f])[0-9a-f]{40}o\d{9,12}")
CSRF_PLACEHOLDER = b"@@website_page_cache:csrf@@"
KEPT_HEADERS = ("Content-Type", "Cache-Control", "Link", "X-Robots-Tag", "Content-Language")

# records a page shows, found in its HTML: product links, blog links and /web/image URLs
LINK_PRODUCT = re.compile(rb"/shop/(?!category/)[^/\"'?#\s]*?-(\d+)(?![\w-])")
LINK_PRODUCT_ATTR = re.compile(rb"data-product-template-id=[\"'](\d+)[\"']")
LINK_BLOG_POST = re.compile(rb"/blog/[^/\"'?#\s]+/[^/\"'?#\s]*?-(\d+)(?![\w-])")
LINK_IMAGE = re.compile(rb"/web/image/([a-z][a-z0-9_.]*)/(\d+)/")
LINK_ATTACHMENT = re.compile(rb"/web/(?:image|content)/(\d+)(?![\w.])")
MAX_DEPS = 3000


class IrHttp(models.AbstractModel):
    _inherit = "ir.http"

    @classmethod
    def _dispatch(cls, endpoint):
        started = time.monotonic()
        ctx = None
        try:
            ctx = cls._page_cache_context(endpoint)
        except Exception:
            _logger.exception("page cache: lookup failed, rendering normally")
        if ctx:
            try:
                hit = cls._page_cache_hit(ctx)
            except Exception:
                _logger.exception("page cache: reading failed, rendering normally")
                hit = None
            if hit is not None:
                stats.count(request.db, ctx["website_id"], hits=1, hit_time=time.monotonic() - started,
                            bytes_served=len(hit.get_data()), **hit._page_cache_sizes)
                cls._page_cache_flush_stats()
                return hit
            try:
                ctx["snapshot"] = changes.current_snapshot(request.env.cr)
            except Exception:
                _logger.exception("page cache: no snapshot, rendering without storing")
                ctx = None
        rendered = time.monotonic()
        result = super()._dispatch(endpoint)
        if ctx:
            try:
                result = cls._page_cache_store(ctx, result, time.monotonic() - rendered)
            except Exception:
                _logger.exception("page cache: storing failed")
            cls._page_cache_flush_stats()
        return result

    @classmethod
    def _serve_page(cls):
        """Pages of the website builder (home page, contact page, ...) are served here, not by a
        controller, so this is where they enter the cache."""
        ctx = None
        started = time.monotonic()
        try:
            ctx = cls._page_cache_context(None)
        except Exception:
            _logger.exception("page cache: lookup failed, rendering normally")
        if ctx:
            try:
                hit = cls._page_cache_hit(ctx)
            except Exception:
                _logger.exception("page cache: reading failed, rendering normally")
                hit = None
            if hit is not None:
                stats.count(request.db, ctx["website_id"], hits=1, hit_time=time.monotonic() - started,
                            bytes_served=len(hit.get_data()), **hit._page_cache_sizes)
                cls._page_cache_flush_stats()
                return hit
            try:
                ctx["snapshot"] = changes.current_snapshot(request.env.cr)
            except Exception:
                _logger.exception("page cache: no snapshot, rendering without storing")
                ctx = None
        rendered = time.monotonic()
        result = super()._serve_page()
        if ctx and isinstance(result, Response):
            try:
                if result.is_qweb:
                    result.flatten()
                result = cls._page_cache_store(ctx, cls._page_cache_detach(result), time.monotonic() - rendered)
            except Exception:
                _logger.exception("page cache: storing failed")
            cls._page_cache_flush_stats()
        return result

    @staticmethod
    def _page_cache_detach(response):
        """A copy of a builder page's response that may be changed.

        ``website.page`` keeps the very response it returns in its own ORM cache, with the body as
        text. Minifying that object in place (``set_data`` stores bytes) or adding headers to it
        would change the cached page: its next visitor gets "cannot use a string pattern on a
        bytes-like object", an internal server error until that cache is cleared.
        """
        detached = Response(
            response=list(response.response),
            status=response.status,
            headers=response.headers.copy(),
            mimetype=response.mimetype,
            content_type=response.content_type,
        )
        detached.qcontext = dict(response.qcontext or {})
        for name in ("_cached_page", "_cached_view_id"):
            if hasattr(response, name):
                setattr(detached, name, getattr(response, name))
        return detached

    @classmethod
    def _page_cache_flush_stats(cls):
        try:
            stats.maybe_flush(request.db)
        except Exception:
            _logger.exception("page cache: statistics flush failed")

    @classmethod
    def _page_cache_context(cls, endpoint):
        """``endpoint`` is the controller method, or None for a website builder page."""
        httprequest = request.httprequest
        if endpoint is not None and (
            not endpoint.routing.get("website")
            or endpoint.routing.get("type") != "http"
            or not CACHEABLE_PATHS.match(httprequest.path)
        ):
            return None
        if (
            httprequest.method != "GET"
            or httprequest.query_string
            or httprequest.headers.get("Range")
            or not getattr(request, "website", None)
            or not request.db
        ):
            return None
        session = request.session
        if session.debug or not set(session) <= ALLOWED_SESSION_KEYS:
            return None
        if not request.env.user._is_public():
            return None
        cr = request.env.cr
        st = settings.get(cr, request.db)
        if not st["enabled"] or not st["ready"]:
            return None
        if endpoint is None and (not st["pages"] or settings.excluded(st["exclude"], cls._page_cache_plain_path())):
            return None
        website = request.website
        pricelist = getattr(request, "pricelist", None)
        fiscal_position = getattr(request, "fiscal_position", None)
        key = [
            website.id, cls._page_cache_host_key(website, st["normalize_host"]), request.lang.code, httprequest.path,
            pricelist.id if pricelist else 0,
            fiscal_position.id if fiscal_position else 0,
            bool(website._allConsentsGranted()),
        ]
        index = changes.refresh(cr, request.db, st["ttl"] + 3600)
        return {"key": key, "backend": st["backend"], "ttl": st["ttl"], "max_bytes": st["max_bytes"],
                "index": index, "minify": st["minify"], "compress": st["compress"], "static": st["static"], "website_id": website.id, "builder_page": endpoint is None}

    @classmethod
    def _page_cache_host_key(cls, website, normalize):
        """The host part of the cache key.

        Odoo writes absolute URLs from ``website.domain``, never from the Host header; the request URL only
        decides two things in the page: whether it is the canonical URL (hreflang links) and whether it is
        indexable, i.e. matches the domain ignoring ``www.`` and the scheme (``<meta name="robots"
        content="noindex">`` otherwise). Requests agreeing on both share an entry: ``canonical`` for the
        website's own domain, ``other:1`` for e.g. ``http://`` or the bare domain, ``other:0`` for every
        foreign host (crawlers, unknown hosts), which keep their noindex page.
        """
        httprequest = request.httprequest
        if not normalize or not website.domain:
            # no domain set (first setup): nothing to compare the host with, Odoo's check would fail on it
            return httprequest.host
        try:
            if website._is_canonical_url():
                return "canonical"
            return "other:%d" % bool(website._is_indexable_url(httprequest.url_root))
        except HTTPException as exc:
            # e.g. web_rbl blocks a scanner probe (403) while the canonical URL is matched: not a fault
            _logger.debug("page cache: canonical check answered %s, key uses the host", exc.code)
            return httprequest.host
        except ValueError as exc:
            # e.g. a scanner path with dot segments ("/../.env"): urljoin refuses it in the core, the request
            # ends as 404/500 there anyway; for the cache key it is a probe, not a fault
            _logger.debug("page cache: canonical check refused the URL (%s), key uses the host", exc)
            return httprequest.host
        except Exception:
            _logger.exception("page cache: canonical check failed, key uses the host")
            return httprequest.host

    @classmethod
    def _page_cache_plain_path(cls):
        """The path without the language prefix, as the exclude patterns are written."""
        path = request.httprequest.path
        prefix = "/" + request.lang.url_code
        if path == prefix:
            return "/"
        if path.startswith(prefix + "/"):
            return path[len(prefix):]
        return path

    @classmethod
    def _page_cache_hit(cls, ctx):
        found = store.load(ctx["backend"], request.db, ctx["key"])
        if not found:
            return None
        meta, body, path = found
        if time.time() - meta.get("created", 0) > ctx["ttl"] or ctx["index"].stale(
            meta.get("deps", ()), changes.parse_snapshot(meta["snapshot"])
        ):
            store.drop(path)
            stats.count(request.db, ctx["website_id"], stale=1)
            return None
        stored_size = len(body)
        if CSRF_PLACEHOLDER in body:
            body = body.replace(CSRF_PLACEHOLDER, request.csrf_token().encode())
        minified_size = len(body)
        headers = [tuple(h) for h in meta["headers"]]
        gzipped = False
        if ctx["compress"] and len(body) >= compress.MIN_SIZE and compress.accepts_gzip(
            request.httprequest.headers.get("Accept-Encoding")
        ):
            try:
                body = compress.gzip_bytes(body)
                headers.append(("Content-Encoding", "gzip"))
                gzipped = True
            except Exception:
                _logger.exception("page cache: compression failed, sending the page as it is")
        response = Response(
            body, status=200, headers=headers,
            qcontext={"response_template": meta.get("template")},
        )
        if ctx["compress"]:
            compress.add_vary(response.headers)
        if gzipped:
            response.headers["Content-Length"] = str(len(body))
        response.headers["X-Page-Cache"] = "HIT"
        response._page_cache_sizes = cls._page_cache_saving(meta, stored_size, minified_size, len(body))
        post_id = meta.get("blog_post_id")
        if post_id:
            cls._page_cache_count_blog_visit(post_id)
        if cls.is_a_bot():
            request.session.can_save = False
        return response

    @staticmethod
    def _page_cache_saving(meta, stored_size, minified_size, sent_size):
        """Counters of one hit: what it would have cost without minify and compression.

        Entries stored before 19.0.1.4.0 have no ``size_original``: they are counted as
        ``hits_unsized`` and nothing is estimated. The CSRF token has a different length than its
        placeholder, so the original size is corrected by the same difference.
        """
        original = meta.get("size_original")
        if not isinstance(original, (int, float)) or isinstance(original, bool) or original <= 0:
            return {"hits_unsized": 1}
        return {"hits_sized": 1, "bytes_original": original + (minified_size - stored_size),
                "bytes_minified": minified_size, "bytes_sent": sent_size}

    @classmethod
    def _page_cache_count_blog_visit(cls, post_id):
        # the controller counts one visit per session; a cached page must not hide it
        if post_id in request.session.get("posts_viewed", []):
            return
        post = request.env["blog.post"].sudo().browse(post_id)
        # In a savepoint: a failing UPDATE (e.g. a concurrent change of the same row under
        # REPEATABLE READ) must only lose this visit, not abort the visitor's transaction,
        # which would turn the whole request into a 500.
        # A burst of crawlers on one post makes this collide routinely (SerializationFailure);
        # odoo.sql_db would log each one as ERROR before we can catch it, so it is muted here.
        try:
            with mute_logger("odoo.sql_db"), request.env.cr.savepoint():
                counted = sql.increment_fields_skiplock(post, "visits")
        except psycopg2.errors.SerializationFailure:
            _logger.info("page cache: blog visit of post %s not counted (concurrent update)", post_id)
            return
        except Exception:
            _logger.warning("page cache: blog visit of post %s not counted", post_id, exc_info=True)
            return
        if counted:
            viewed = request.session.get("posts_viewed") or []
            viewed.append(post_id)
            request.session["posts_viewed"] = viewed
            request.session.touch()

    @classmethod
    def _page_cache_dependencies(cls, path, body, main_object, builder_page=False):
        """Tags of everything the page shows (see ``triggers``)."""
        deps = {changes.GLOBAL_TAG}
        partner = request.website.company_id.partner_id
        if partner:
            deps.add(f"res.partner:{partner.id}")
        for match in LINK_PRODUCT.finditer(body):
            deps.add(f"product.template:{int(match.group(1))}")
        for match in LINK_PRODUCT_ATTR.finditer(body):
            deps.add(f"product.template:{int(match.group(1))}")
        for match in LINK_BLOG_POST.finditer(body):
            deps.add(f"blog.post:{int(match.group(1))}")
        for match in LINK_IMAGE.finditer(body):
            deps.add(f"{match.group(1).decode()}:{int(match.group(2))}")
        for match in LINK_ATTACHMENT.finditer(body):
            deps.add(f"ir.attachment:{int(match.group(1))}")
        model = getattr(main_object, "_name", None)
        if model in ("product.template", "blog.post") and main_object.id:
            deps.add(f"{model}:{main_object.id}")
        if builder_page:
            # dynamic snippets may list products or blog posts anywhere on a builder page
            deps.update(("product.template:0", "blog.post:0"))
        if SHOP_LISTING.match(path):
            deps.add("product.template:0")
        if BLOG_LISTING.match(path):
            deps.add("blog.post:0")
        return sorted(deps)[:MAX_DEPS]

    @classmethod
    def _page_cache_store(cls, ctx, response, render_time):
        if (
            not isinstance(response, Response)
            or response.status_code != 200
            or response.mimetype != "text/html"
            or response.headers.get("Set-Cookie")
        ):
            return response
        body = response.get_data()
        sid = request.session.sid[:30].encode()
        if sid and sid in body:
            _logger.warning("page cache: session id in page %s, not cached", request.httprequest.path)
            return response
        # sizes with the CSRF token already replaced, as in the stored body
        original_size = len(CSRF_TOKEN.sub(CSRF_PLACEHOLDER, body))
        if ctx["minify"]:
            try:
                minified = minify.minify(body)
                if minified is not body:
                    body = minified
                    response.set_data(body)
            except Exception:
                _logger.exception("page cache: minify failed, page %s stays as rendered", request.httprequest.path)
        if ctx.get("static") and statics.enabled():
            try:
                versioned = statics.version_html(body)
                if versioned is not body:
                    body = versioned
                    response.set_data(body)
            except Exception:
                _logger.exception("page cache: static versions failed, page %s stays as rendered", request.httprequest.path)
        body = CSRF_TOKEN.sub(CSRF_PLACEHOLDER, body)
        if CSRF_TOKEN.search(body):
            return response
        qcontext = getattr(response, "qcontext", None) or {}
        template = qcontext.get("response_template")
        main_object = qcontext.get("main_object")
        path = request.httprequest.path
        meta = {
            "headers": [(k, v) for k, v in response.headers.items() if k in KEPT_HEADERS],
            "template": template if isinstance(template, str) else None,
            "created": time.time(),
            "snapshot": ctx["snapshot"],
            "deps": cls._page_cache_dependencies(path, body, main_object, ctx["builder_page"]),
            "path": path,
            "host": request.httprequest.host,
            "lang": request.lang.code,
            "website_id": ctx["website_id"],
            "size_original": original_size,
            "size_stored": len(body),
        }
        if getattr(main_object, "_name", None) == "blog.post" and BLOG_POST_PATH.match(path):
            meta["blog_post_id"] = main_object.id
        stats.count(request.db, ctx["website_id"], misses=1, miss_time=render_time)
        if store.save(ctx["backend"], request.db, ctx["key"], meta, body):
            stats.count(request.db, ctx["website_id"], stored=1)
            response.headers["X-Page-Cache"] = "MISS"
            if ctx["compress"]:
                compress.add_vary(response.headers)
            if random.random() < 0.01:
                store.trim(ctx["backend"], request.db, ctx["max_bytes"])
        return response

    @classmethod
    def _page_cache_clear(cls):
        """Drop every cached page of the current database (for scripts and the shell)."""
        store.clear_all(request.db)
