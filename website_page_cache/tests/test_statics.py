# Copyright 2026 Biricon IT Services GmbH
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
import gzip
import os
import re
import shutil
import tempfile
from unittest.mock import patch

from odoo.tests import BaseCase, HttpCase, tagged

from .. import settings, statics, store

CSS_FILE = ("web", "lib/odoo_ui_icons/style.css")


@tagged("post_install", "-at_install")
class TestStaticHelpers(BaseCase):
    def setUp(self):
        super().setUp()
        statics._stat_cache.clear()
        self.token = statics.version_of(*CSS_FILE)

    def test_version_token_is_mtime_hex(self):
        self.assertTrue(statics.VERSION_TOKEN.match(self.token))
        self.assertIsNone(statics.version_of("web", "lib/does/not/exist.png"))
        self.assertIsNone(statics.version_of("no_such_module", "a.png"))
        self.assertIsNone(statics.version_of("web", "../../../etc/passwd.css"))

    def test_html_gets_version(self):
        page = b'<link href="/web/static/lib/odoo_ui_icons/style.css"/><img src=\'/web/static/lib/odoo_ui_icons/style.css\'>' \
               b'<img srcset="/web/static/lib/odoo_ui_icons/style.css 1x, /web/static/lib/odoo_ui_icons/style.css 2x">' \
               b'<div style="background:url(/web/static/lib/odoo_ui_icons/style.css)"></div>'
        out = statics.version_html(page)
        self.assertEqual(out.count(b"?v=" + self.token.encode()), 5)

    def test_html_leaves_the_rest_alone(self):
        page = (b'<img src="/web/static/lib/odoo_ui_icons/style.css?v=4.7.0"/>'      # already has a query
                b'<img src="/web/static/img/not-there.png"/>'                          # no such file
                b'<img src="https://x.example/web/static/lib/odoo_ui_icons/style.css"/>'  # foreign host
                b'<a href="/web/static/lib/odoo_ui_icons/readme.txt">text</a>'         # extension not versioned
                b'<p>plain text /web/static/lib/odoo_ui_icons/style.css and more</p>')
        out = statics.version_html(page)
        # only the mention in running text qualifies (white space before and after it); harmless there
        self.assertEqual(out.count(b"?v=" + self.token.encode()), 1)
        self.assertEqual(out.count(b"?v="), 2)  # the other one is the old "?v=4.7.0", untouched
        self.assertIn(b"style.css?v=4.7.0", out)

    def test_html_unchanged_returns_same_object(self):
        page = b"<p>nothing to do</p>"
        self.assertIs(statics.version_html(page), page)

    def test_css_urls(self):
        css = ('a{background:url("/web/static/lib/odoo_ui_icons/style.css")} b{background:url(/web/static/lib/odoo_ui_icons/style.css)}'
               ' c{background:url(/web/static/lib/odoo_ui_icons/style.css?x=1)} d{background:url(data:image/png;base64,AAAA)}')
        out, deps = statics.version_css(css)
        self.assertEqual(out.count("?v=" + self.token), 2)
        self.assertEqual(deps, {"web/lib/odoo_ui_icons/style.css": self.token})
        self.assertIn("url(data:image/png;base64,AAAA)", out)
        self.assertTrue(statics.deps_current(deps))
        self.assertFalse(statics.deps_current({"web/lib/odoo_ui_icons/style.css": "0"}))

    def test_cache_control(self):
        immutable = statics.cache_control(self.token, self.token, "a.png")
        self.assertIn("immutable", immutable)
        self.assertIn("max-age=31536000", immutable)
        # outdated or foreign version: Odoo's own header stays
        self.assertIsNone(statics.cache_control(self.token, "0000000", "a.png"))
        self.assertIsNone(statics.cache_control(self.token, "4.7.0", "a.woff2"))
        # no version: only fonts get a longer time
        self.assertIsNone(statics.cache_control(self.token, None, "a.png"))
        with patch.dict(os.environ, {"PAGE_CACHE_FONT_DAYS": "10"}):
            self.assertEqual(statics.cache_control(self.token, None, "A.TTF"), "public, max-age=864000")
        with patch.dict(os.environ, {"PAGE_CACHE_FONT_DAYS": "0"}):
            self.assertIsNone(statics.cache_control(self.token, None, "a.ttf"))

    def test_compressible(self):
        self.assertTrue(statics.is_compressible("text/css; charset=utf-8", "a.css"))
        self.assertTrue(statics.is_compressible("application/octet-stream", "Montserrat.ttf"))
        self.assertTrue(statics.is_compressible("image/svg+xml", "a.svg"))
        for mime, name in (("font/woff2", "a.woff2"), ("image/png", "a.png"), ("video/mp4", "a.mp4")):
            self.assertFalse(statics.is_compressible(mime, name))

    def test_gzip_copy_follows_the_file(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        src = os.path.join(tmp, "a.css")
        with open(src, "w") as fh:
            fh.write("a  {  color : red ; }\n" * 200)
        with patch.object(statics, "gz_root", lambda: os.path.join(tmp, "gz")):
            st = os.stat(src)
            first = statics.gz_copy(src, st.st_size, st.st_mtime_ns, minify_css=True)
            self.assertNotIn(b"  ", gzip.decompress(first))  # minified
            self.assertEqual(statics.gz_copy(src, st.st_size, st.st_mtime_ns, minify_css=True), first)  # from disk
            with open(src, "w") as fh:
                fh.write("b  {  color : blue ; }\n" * 300)
            st = os.stat(src)
            second = statics.gz_copy(src, st.st_size, st.st_mtime_ns, minify_css=True)
            self.assertIn(b"blue", gzip.decompress(second))  # replaced file: new copy
            plain = statics.gz_copy(src, st.st_size, st.st_mtime_ns, minify_css=False)
            self.assertIn(b"  ", gzip.decompress(plain))
            tiny = os.path.join(tmp, "t.css")
            with open(tiny, "w") as fh:
                fh.write("a{}")
            self.assertIsNone(statics.gz_copy(tiny, 3, os.stat(tiny).st_mtime_ns))


@tagged("post_install", "-at_install")
class TestStaticAnswers(HttpCase):
    URL = "/web/static/lib/odoo_ui_icons/style.css"

    def setUp(self):
        super().setUp()
        statics._stat_cache.clear()
        self.token = statics.version_of(*CSS_FILE)

    def test_plain_request_keeps_seven_days_and_gets_gzip(self):
        res = self.url_open(self.URL, headers={"Accept-Encoding": "gzip"})
        self.assertEqual(res.status_code, 200)
        self.assertIn("max-age=604800", res.headers["Cache-Control"])
        self.assertEqual(res.headers.get("Content-Encoding"), "gzip")
        self.assertIn("Accept-Encoding", res.headers["Vary"])
        self.assertTrue(res.headers["ETag"].startswith("W/"))
        raw = self.url_open(self.URL, headers={"Accept-Encoding": "identity"})
        self.assertIsNone(raw.headers.get("Content-Encoding"))
        self.assertNotIn("\n", res.text)  # stylesheets are minified in the gzip copy ...
        self.assertIn("\n", raw.text)  # ... and left alone for clients without gzip
        self.assertLess(int(res.headers["Content-Length"]), len(raw.content))

    def test_current_version_is_immutable(self):
        res = self.url_open(f"{self.URL}?v={self.token}")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers["Cache-Control"], "public, max-age=31536000, immutable")

    def test_outdated_version_gets_the_short_time(self):
        res = self.url_open(f"{self.URL}?v=1")
        self.assertIn("max-age=604800", res.headers["Cache-Control"])

    def test_conditional_request_still_answers_304(self):
        first = self.url_open(self.URL, headers={"Accept-Encoding": "gzip"})
        second = self.url_open(self.URL, headers={"Accept-Encoding": "gzip", "If-None-Match": first.headers["ETag"]})
        self.assertEqual(second.status_code, 304)

    def test_missing_file_is_404(self):
        self.assertEqual(self.url_open("/web/static/lib/nothing-here.css").status_code, 404)

    def test_switch_off(self):
        with patch.dict(os.environ, {"PAGE_CACHE_STATIC": "0"}):
            res = self.url_open(f"{self.URL}?v={self.token}", headers={"Accept-Encoding": "gzip"})
        self.assertIn("max-age=604800", res.headers["Cache-Control"])
        self.assertIsNone(res.headers.get("Content-Encoding"))


@tagged("post_install", "-at_install")
class TestStaticInPages(HttpCase):
    def _home(self, **override):
        self.env["website"].search([]).write({"cookies_bar": True})  # adds /website/static/.../cookie_watcher.js
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        dbname = self.env.cr.dbname
        self.addCleanup(settings.reset, dbname)
        values = dict(settings.DEFAULTS, backend="file", **override)
        with patch.object(store, "root", lambda backend, dbname=None: f"{tmp}/{backend}/{dbname or ''}"), \
                patch.object(settings, "read_params", lambda cr: values):
            settings.reset(dbname)
            res = self.url_open("/")
        self.assertEqual(res.headers.get("X-Page-Cache"), "MISS")
        return res.content

    def test_pages_carry_versions_of_existing_files(self):
        body = self._home()
        refs = statics.HTML_REF.findall(body)  # still plain references (no query) to files that exist
        self.assertFalse([r for r in refs if statics.version_of(r[2].decode(), r[3].decode())], refs[:5])
        self.assertRegex(body, rb"/[a-z_]+/static/[^\"' ]+\.(?:png|svg|jpg|webp|css|js)\?v=[0-9a-f]{6,12}")

    def test_switch_in_settings(self):
        body = self._home(static_versions="0")
        self.assertIn(b"cookie_watcher.js", body)  # a static reference is on the page, and it stays plain
        self.assertNotIn(b"cookie_watcher.js?v=", body)
        self.assertNotRegex(body, rb"/static/[^\"' ]+\?v=[0-9a-f]{8}[\"' )]")

    def test_stylesheet_bundle_gets_versions_and_follows_replaced_fonts(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        dbname = self.env.cr.dbname
        self.addCleanup(settings.reset, dbname)
        values = dict(settings.DEFAULTS, backend="file")
        with patch.object(store, "root", lambda backend, dbname=None: f"{tmp}/{backend}/{dbname or ''}"), \
                patch.object(settings, "read_params", lambda cr: values):
            settings.reset(dbname)
            home = self.url_open("/", headers={"Accept-Encoding": "identity"}).text
            match = re.search(r'(/web/assets/[^"\' ]+?\.css)', home)
            self.assertTrue(match, "no stylesheet bundle in the home page")
            headers = {"Accept-Encoding": "gzip"}
            first = self.url_open(match.group(1), headers=headers)
            self.assertEqual(first.status_code, 200)
            css = first.text  # the HTTP client has already unpacked the gzip
            self.assertRegex(css, r"url\([\"']?/[a-z_]+/static/[^)\"'?]+\.(?:woff2?|ttf|svg|png)\?v=[0-9a-f]{6,12}")
            second = self.url_open(match.group(1), headers=headers)
            self.assertEqual(second.headers.get("X-Page-Cache"), "GZ")
            self.assertEqual(second.headers.get("Content-Encoding"), "gzip")
