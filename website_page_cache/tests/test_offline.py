# Copyright 2026 Biricon IT Services GmbH
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
import importlib.util
import os
import shutil
import tempfile
import time
from unittest.mock import patch

from odoo.tests import BaseCase, tagged

from .. import offline, store

SERVER = os.path.join(os.path.dirname(os.path.dirname(__file__)), "tools", "offline_server.py")
spec = importlib.util.spec_from_file_location("page_cache_offline_server", SERVER)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

SITES = [{"id": 1, "domain": "https://www.example.org", "default": "de_DE",
          "codes": {"de": "de_DE", "en": "en_GB"}}]
HOME = (b'<html><head><link href="/web/assets/1/abc/web.assets_frontend.min.css"/></head>'
        b'<body class="x"><img src="/web/image/7-deadbeef/logo.png"/>'
        b'<input value="@@website_page_cache:csrf@@"/><p>Startseite</p></body></html>')


@tagged("post_install", "-at_install")
class TestOffline(BaseCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for target, attr, value in (
            (store, "root", lambda backend, dbname=None: f"{self.tmp}/{backend}/{dbname or ''}"),
            (offline, "root", lambda dbname: f"{self.tmp}/offline/{dbname}"),
            (store, "mirror_root", lambda dbname: f"{self.tmp}/mirror/{dbname}"),
        ):
            patcher = patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addons = os.path.join(self.tmp, "addons")
        os.makedirs(os.path.join(self.addons, "mod", "static", "src"))
        with open(os.path.join(self.addons, "mod", "static", "src", "a.css"), "w") as handle:
            handle.write("body{}")
        with open(os.path.join(self.addons, "mod", "secret.py"), "w") as handle:
            handle.write("SECRET")
        self.fetched = []

    def _page(self, path, lang="de_DE", host="canonical", consent=False, body=HOME, website=1):
        key = [website, host, lang, path, 0, 0, consent]
        self.assertTrue(store.save("file", "db", key, {"headers": [["Content-Type", "text/html; charset=utf-8"]],
                                                       "created": time.time()}, body))

    def _fetch(self, website, url):
        self.fetched.append(url)
        if "missing" in url:
            return 404, "text/html", b"no"
        return 200, "text/css" if url.endswith(".css") else "image/png", b"DATA:" + url.encode()

    def _build(self, **kw):
        return offline.build("db", "file", SITES, [self.addons], self._fetch, 10**7, **kw)

    def _package(self, **kw):
        return server.Package(offline.root("db"), **kw)

    def test_pure_helpers(self):
        self.assertEqual(offline.hosts_of("https://www.example.org/"), ["example.org", "www.example.org"])
        self.assertEqual(offline.hosts_of("shop.example.org"), ["shop.example.org", "www.shop.example.org"])
        self.assertEqual(offline.asset_urls(
            b'<a style="background:url(&quot;/web/image/5/x.jpg&quot;)" data-src="/web/assets/1/a/b.js"></a>'),
            ["/web/image/5/x.jpg", "/web/assets/1/a/b.js"])
        picked = offline.pick_pages([
            ([1, "other:0", "de_DE", "/shop", 0, 0, False], 5, "foreign"),
            ([1, "canonical", "de_DE", "/shop", 0, 0, True], 9, "consent"),
            ([1, "canonical", "de_DE", "/shop", 0, 0, False], 1, "plain"),
            ([1, "canonical", "en_GB", "/shop", 0, 0, False], 9, "english"),
            ([1, "canonical", "en_GB", "/en/blog", 0, 0, False], 2, "prefix in the key"),
            ([1, "canonical", "en_GB", "/en", 0, 0, False], 2, "english home"),
        ], {1: {"default": "de_DE", "codes": {"de": "de_DE", "en": "en_GB"}}})
        self.assertEqual(picked, {"1|de_DE|/shop": "plain", "1|en_GB|/shop": "english",
                                  "1|en_GB|/blog": "prefix in the key", "1|en_GB|/": "english home"})

    def test_build_and_serve(self):
        self._page("/")
        self._page("/shop", lang="en_GB", body=HOME.replace(b"Startseite", b"Shop"))
        result = self._build()
        self.assertEqual((result["pages"], result["assets"], result["failed"]), (2, 2, 0))
        again = self._build()
        self.assertEqual((again["fetched"], len(self.fetched)), (0, 2))   # versioned files are kept
        package = self._package()
        fallback = b"MAINT"

        status, headers, body = server.answer(package, "GET", "www.example.org:443", "/", fallback)
        self.assertEqual(status, 200)
        self.assertIn(("X-Page-Cache", "OFFLINE"), headers)
        self.assertIn(b"Startseite", body)
        self.assertNotIn(b"@@website_page_cache", body)
        self.assertIn("Wartungsarbeiten".encode(), body)                  # the notice, in German
        self.assertLess(body.index(b'<body class="x">'), body.index(b"Wartungsarbeiten"))
        self.assertIn(b"Maintenance in progress", server.answer(package, "GET", "example.org", "/en/shop", fallback)[2])
        self.assertEqual(server.answer(package, "HEAD", "example.org", "/en/shop/", fallback)[0], 200)
        self.assertEqual(server.answer(package, "GET", "example.org", "/shop", fallback)[0], 503)   # not cached in German

        css = server.answer(package, "GET", "www.example.org", "/web/assets/1/abc/web.assets_frontend.min.css", fallback)
        self.assertEqual((css[0], dict(css[1])["Content-Type"]), (200, "text/css"))
        self.assertEqual(server.answer(package, "GET", "www.example.org", "/web/image/7-deadbeef/logo.png?x=1", fallback)[0], 200)
        self.assertEqual(server.answer(package, "GET", "www.example.org", "/web/image/999", fallback)[0], 404)
        self.assertEqual(server.answer(package, "GET", "www.example.org", "/mod/static/src/a.css", fallback)[2], b"body{}")

        for method, host, target in (
            ("POST", "www.example.org", "/"), ("GET", "unknown.example.com", "/"),
            ("GET", "www.example.org", "/web/login"), ("GET", "www.example.org", "/en/my/orders"),
            ("GET", "www.example.org", "/shop/cart"), ("GET", "www.example.org", "/not-cached"),
            ("GET", "www.example.org", "/?debug=1"), ("GET", "www.example.org", "/odoo"),
        ):
            status, headers, body = server.answer(package, method, host, target, fallback)
            self.assertEqual((status, body), (503, fallback), (method, host, target))
            self.assertEqual(dict(headers)["Retry-After"], "120")

    def test_health_check_and_maximum_age(self):
        self._page("/")
        self._build(ttl=3600)
        package = self._package()
        for host, target, method in (("www.example.org", "/web/health", "GET"), ("10.0.0.1:8069", "/web/health", "GET"),
                                     ("", "/web/health?x=1", "HEAD")):
            status, headers, body = server.answer(package, method, host, target, b"M")
            self.assertEqual((status, body), (200, b'{"status": "pass"}'), (host, target))
        self.assertEqual(server.answer(None, "GET", "", "/web/health", b"M")[0], 200)       # even without a package
        self.assertEqual(server.answer(package, "POST", "www.example.org", "/web/health", b"M")[0], 503)
        self.assertEqual(server.answer(package, "GET", "www.example.org", "/web/healthx", b"M")[0], 503)
        # switch-over to a standby server: the check fails, the pages are still served
        status, headers, body = server.answer(package, "GET", "www.example.org", "/web/health", b"M", health_ok=False)
        self.assertEqual((status, body), (503, b'{"status": "fail"}'))
        self.assertEqual(server.answer(package, "GET", "www.example.org", "/", b"M", health_ok=False)[0], 200)
        flag = os.path.join(self.tmp, "standby-takes-over")
        handler = server.Handler.__new__(server.Handler)
        handler.health_fail_files = (flag,)
        self.assertTrue(handler._health_ok())
        open(flag, "w").close()
        self.assertFalse(handler._health_ok())
        os.unlink(flag)
        self.assertTrue(handler._health_ok())          # looked up for every request, no restart needed
        # an entry past the maximum age of the cache is not served
        self.assertIsNotNone(self._package().page(1, "/"))
        with self.assertRaises(server.PackageError):
            server.Package(offline.root("db"), max_age_hours=0, now=time.time() + 7200)

    def test_static_files_stay_inside_static(self):
        self._page("/")
        self._build()
        package = self._package()
        for target in ("/mod/static/../secret.py", "/mod/static/%2e%2e/secret.py", "/mod/static/src/../../secret.py",
                       "/mod/static//etc/passwd", "/mod/static/src/missing.css"):
            status, _headers, body = server.answer(package, "GET", "www.example.org", target, b"M")
            self.assertIn(status, (404, 503), target)
            self.assertNotIn(b"SECRET", body)

    def test_switches_and_age(self):
        self._page("/")
        self._build(page_status=503, banner=False)
        package = self._package()
        status, headers, body = server.answer(package, "GET", "www.example.org", "/", b"M")
        self.assertEqual((status, dict(headers)["Retry-After"]), (503, "120"))
        self.assertIn(b"Startseite", body)
        self.assertNotIn(b"Wartungsarbeiten", body)
        self.assertEqual(self._package(page_status=200).page_status, 200)   # the command line wins
        with self.assertRaises(server.PackageError):
            server.Package(offline.root("db"), max_age_hours=1, now=time.time() + 7200)
        with self.assertRaises(server.PackageError):
            server.Package(os.path.join(self.tmp, "nothing"))
        self.assertEqual(server.main(["--package", os.path.join(self.tmp, "nothing"), "--port", "1"]), 3)

    def test_pages_are_read_from_the_store_not_copied(self):
        self._page("/")
        self._build()
        self.assertFalse(os.path.exists(os.path.join(offline.root("db"), "pages")))
        self._page("/spaeter")                                  # cached after the last package run
        self.assertIsNotNone(self._package().page(1, "/spaeter"))
        # RAM backend: the store is preferred, its disk mirror is used when the RAM is empty (reboot)
        key = [1, "canonical", "de_DE", "/ram", 0, 0, False]
        store.save("ram", "db", key, {"headers": [], "created": time.time()}, HOME)
        offline.build("db", "ram", SITES, [self.addons], self._fetch, 10**7)
        self.assertIsNotNone(self._package().page(1, "/ram"))
        store.mirror_sync("db", 10**7)
        store.clear("ram", "db")
        self.assertIsNotNone(self._package().page(1, "/ram"))
        store.mirror_clear("db")
        with self.assertRaises(server.PackageError):
            self._package()

    def test_more_pages_with_older_versions_is_a_switch(self):
        def ram_page(path, text):
            key = [1, "canonical", "de_DE", path, 0, 0, False]
            store.save("ram", "db", key, {"headers": [], "created": time.time()}, text)
            return store._path("ram", "db", key)

        old = ram_page("/alt", b"<html><body>alte Fassung</body></html>")
        ram_page("/bleibt", b"<html><body>bleibt</body></html>")
        self.assertEqual(store.mirror_sync("db", 10**7, keep_gone=3600), (2, 0))
        store.drop(old)                                       # the page changed: gone from the live cache
        self.assertEqual(store.mirror_sync("db", 10**7, keep_gone=3600), (0, 0))   # the mirror keeps it
        offline.build("db", "ram", SITES, [self.addons], self._fetch, 10**7)
        self.assertIsNone(self._package().page(1, "/alt"))    # switch off: only the live cache counts
        offline.build("db", "ram", SITES, [self.addons], self._fetch, 10**7, merge_roots=True)
        package = self._package()
        self.assertIn(b"alte Fassung", package.page(1, "/alt")[1])
        self.assertIn(b"bleibt", package.page(1, "/bleibt")[1])
        time.sleep(0.02)
        ram_page("/alt", b"<html><body>neue Fassung</body></html>")   # rendered again: the new one wins
        self.assertIn(b"neue Fassung", self._package().page(1, "/alt")[1])
        # without the switch the mirror follows deletions at once; kept versions expire and give way
        store.clear("ram", "db")
        ram_page("/bleibt", b"<html><body>bleibt</body></html>")
        self.assertEqual(store.mirror_sync("db", 10**7, keep_gone=0)[1], 1)
        store.clear("ram", "db")
        self.assertEqual(store.mirror_sync("db", 10**7, keep_gone=3600)[1], 0)
        ram_page("/voll", b"x" * 200)
        self.assertEqual(store.mirror_sync("db", 150, keep_gone=3600), (1, 1))   # full: the kept one goes

    def test_budget_and_broken_assets(self):
        self._page("/", body=HOME + b'<img src="/web/image/8/missing.png"/>')
        result = self._build()
        self.assertEqual((result["assets"], result["failed"]), (2, 1))
        self._page("/neu", body=b'<html><body><img src="/web/image/9-cafe0000/n.png"/></body></html>')
        late = self._build(budget=0.0)
        self.assertEqual((late["fetched"], late["pending"]), (0, 2))           # out of time: next run
        self.assertEqual(late["assets"], 2)                                    # what was there stays
        self.assertEqual(self._build()["fetched"], 1)
        store.clear("file", "db")
        self._page("/")
        self.assertEqual(self._build()["pages"], 1)                            # dropped pages are gone at once
        self.assertIsNone(self._package().page(1, "/neu"))
        self.assertIsNone(self._package().page(1, "/en/"))                     # no English home page cached
