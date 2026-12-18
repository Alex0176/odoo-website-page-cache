# Copyright 2026 Biricon IT Services GmbH
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
import json
import logging
import os
import re
import secrets
import time
from urllib.parse import urlparse

import requests

from odoo import api, fields, models
from odoo.tools import config

from .. import changes, fit, offline, settings, stats, store, triggers

_logger = logging.getLogger(__name__)

ADVISORY_LOCK = 7355608
JOURNAL_MIN_DAYS = 2
STATS_KEEP_DAYS = 90


class PageCacheService(models.AbstractModel):
    _name = "website.page.cache.service"
    _description = "Website page cache maintenance"

    def _register_hook(self):
        super()._register_hook()
        try:
            self._ensure_triggers()
        except Exception:
            _logger.exception("page cache: cannot check the change triggers")
        try:
            self._restore_mirror(seconds=3.0)
        except Exception:
            _logger.exception("page cache: cannot restore the RAM cache from its disk mirror")

    @api.model
    def _restore_mirror(self, seconds):
        """After a host reboot the tmpfs is empty: copy the mirrored entries back (validity is checked
        when an entry is loaded). Takes at most ``seconds``; the maintenance job finishes the rest."""
        cr = self.env.cr
        st = settings.get(cr, cr.dbname)
        if not (st["persist"] and st["backend"] == "ram" and st["ready"]):
            return 0
        copied = store.mirror_restore(cr.dbname, seconds)
        if copied:
            _logger.info("page cache: %d entries restored from the disk mirror", copied)
        return copied

    @api.model
    def _ensure_triggers(self, force=False):
        """Create the change journal and its triggers where missing. Cached pages from before a
        trigger existed cannot be trusted, so the cache is emptied when one is added."""
        cr = self.env.cr
        if not force and not triggers.missing_tables(cr) and self._journal_exists():
            return []
        cr.execute("SELECT pg_advisory_xact_lock(%s)", [ADVISORY_LOCK])  # one process creates, the rest wait
        created = triggers.ensure_triggers(cr, force=force)
        if created:
            _logger.info("page cache: change triggers created on %d tables", len(created))
            store.clear_all(cr.dbname)
            changes.forget(cr.dbname)
            settings.reset(cr.dbname)
        return created

    @api.model
    def _journal_exists(self):
        self.env.cr.execute("SELECT to_regclass(%s)", [triggers.LOG_TABLE])
        return self.env.cr.fetchone()[0] is not None

    @api.model
    def _params(self):
        return settings.read_params(self.env.cr)

    @api.model
    def _decide_backend(self):
        """For ``backend = auto``: RAM while the sites fit into it, otherwise files. Once on RAM the
        choice is kept while the verdict is "fits" or "tight" so it does not flap."""
        params = self._params()
        if params["backend"] != "auto":
            return
        budget = int(float(params["max_mb_ram"] or 0) * 1048576)
        verdict = fit.estimate(self.env, self.env.cr.dbname, budget)["verdict"]
        keep_ram = params["auto_backend"] == "ram" and verdict in ("fits", "tight")
        new = "ram" if verdict == "fits" or keep_ram else "file"
        if new != params["auto_backend"]:
            _logger.info("page cache: automatic backend %s -> %s (%s)", params["auto_backend"], new, verdict)
            self.env["ir.config_parameter"].sudo().set_param(settings.PREFIX + "auto_backend", new)
            settings.reset(self.env.cr.dbname)

    @api.model
    def _sweep(self):
        """Delete entries that are expired or stale, and everything held by an inactive backend."""
        cr = self.env.cr
        dbname = cr.dbname
        st = settings.get(cr, dbname)
        removed = {"inactive": 0, "stale": 0, "expired": 0, "trimmed": 0}
        for backend in store.BACKENDS:
            if backend != st["backend"]:
                removed["inactive"] += store.usage(backend, dbname)[0]
                store.clear(backend, dbname)
        removed["assets"] = store.asset_trim(dbname)
        if not st["ready"]:
            return removed
        index = changes.refresh(cr, dbname, st["ttl"] + 3600)
        now = time.time()
        per_website = {}
        for path, _size, _mtime in list(store.entries(st["backend"], dbname)):
            meta = store.read_meta(path)
            if not meta:
                store.drop(path)
                continue
            if now - meta.get("created", 0) > st["ttl"]:
                reason = "expired"
            elif index.stale(meta.get("deps", ()), changes.parse_snapshot(meta["snapshot"])):
                reason = "stale"
            else:
                continue
            if store.drop(path):
                removed[reason] += 1
                site = meta.get("website_id")
                if site:
                    per_website[site] = per_website.get(site, 0) + 1
        for site, number in per_website.items():
            stats.count(dbname, site, stale=number)
        removed["trimmed"] = store.trim(st["backend"], dbname, st["max_bytes"])
        return removed

    @api.model
    def _mirror(self):
        """Keep the disk mirror of the RAM backend current (or remove it when it is not wanted)."""
        cr = self.env.cr
        st = settings.get(cr, cr.dbname)
        if not (st["persist"] and st["backend"] == "ram" and st["ready"]):
            store.mirror_clear(cr.dbname)
            return "off"
        mirror = store.mirror_root(cr.dbname)
        # a RAM directory that does not exist at all means the host was rebooted: restore, don't prune
        if os.path.exists(os.path.join(mirror, store.RESTORE_MARKER)) or (
            os.path.isdir(mirror) and not os.path.isdir(store.root("ram", cr.dbname))
        ):
            return f"restored {store.mirror_restore(cr.dbname, 20.0)}"
        copied, removed = store.mirror_sync(
            cr.dbname, st["max_bytes"], keep_gone=st["ttl"] if self._offline_keep_old() else 0)
        return f"+{copied} -{removed}"

    @api.model
    def _prune(self):
        cr = self.env.cr
        ttl_days = settings.get(cr, cr.dbname)["ttl"] / 86400
        days = max(JOURNAL_MIN_DAYS, ttl_days * 2)
        cr.execute(
            f"DELETE FROM {triggers.LOG_TABLE} WHERE create_date < (now() AT TIME ZONE 'utc') - %s * interval '1 day'",
            [days])
        cr.execute(
            "DELETE FROM website_page_cache_stat WHERE date < (now() AT TIME ZONE 'utc')::date - %s", [STATS_KEEP_DAYS])

    @api.model
    def _cron_maintain(self):
        self._ensure_triggers()
        self._decide_backend()
        removed = self._sweep()
        removed["mirror"] = self._mirror()
        self._prune()
        stats.flush(self.env.cr.dbname)
        _logger.info("page cache maintenance: %s", removed)

    @api.model
    def _cron_sitemaps(self):
        """Renew the stored sitemap of the one website whose copy is the oldest and past
        ``website_page_cache.sitemap_refresh_hours`` (default 8). One website per run keeps the
        cron short; the job runs hourly. See ``controllers/sitemap.py``."""
        from ..controllers.sitemap import PARAM_SECRET, REFRESH_HEADER, sitemap_url

        icp = self.env["ir.config_parameter"].sudo()
        secret = icp.get_param(PARAM_SECRET)
        if not secret:
            secret = secrets.token_hex(16)
            icp.set_param(PARAM_SECRET, secret)
        try:
            refresh_hours = float(icp.get_param("website_page_cache.sitemap_refresh_hours", 8))
        except (TypeError, ValueError):
            refresh_hours = 8.0
        now = fields.Datetime.now()
        oldest = None
        for website in self.env["website"].sudo().search([("domain", "!=", False)]):
            base = (website.domain or "").strip().rstrip("/")
            if not base:
                continue
            if not base.startswith(("http://", "https://")):
                base = "https://" + base
            attachment = self.env["ir.attachment"].sudo().search(
                [("url", "=", sitemap_url(website.id, base + "/")), ("type", "=", "binary")], limit=1)
            age = (now - attachment.create_date).total_seconds() / 3600 if attachment else float("inf")
            if age >= refresh_hours and (oldest is None or age > oldest[0]):
                oldest = (age, website, base)
        if not oldest:
            return
        _age, website, base = oldest
        parsed = urlparse(base)
        started = time.monotonic()
        response = None
        for attempt in (1, 2, 3):
            try:
                response = requests.get(
                    "http://127.0.0.1:%s/sitemap.xml" % config["http_port"],
                    headers={"Host": parsed.netloc, "X-Forwarded-Host": parsed.netloc,
                             "X-Forwarded-Proto": parsed.scheme, REFRESH_HEADER: secret},
                    timeout=600)
                break
            except requests.ConnectionError as exc:
                # the loopback socket sometimes closes before any answer (about one run in five); the
                # request is a plain GET, so a short pause and another try cost nothing
                if attempt == 3:
                    _logger.exception("page cache: sitemap of website %s could not be renewed", website.id)
                    return
                _logger.warning("page cache: sitemap of website %s: connection failed (%s), try %s of 3",
                                website.id, exc.__class__.__name__, attempt + 1)
                time.sleep(5 * attempt)
            except requests.RequestException:
                _logger.exception("page cache: sitemap of website %s could not be renewed", website.id)
                return
        _logger.info("page cache: sitemap of website %s renewed (HTTP %s, %.0f s)",
                     website.id, response.status_code, time.monotonic() - started)

    # offline package (maintenance mode) -----------------------------------------------------

    @api.model
    def _offline_on(self):
        return self._params()["offline"].strip().lower() not in ("0", "false", "no", "")

    @api.model
    def _offline_keep_old(self):
        """Switch "more pages, possibly an older version": only with the offline package on."""
        return self._offline_on() and self._params()["offline_keep_old"].strip().lower() not in (
            "0", "false", "no", "")

    @api.model
    def _offline_websites(self):
        """Websites with a domain: what the offline server needs to map a request to a page."""
        result = []
        for website in self.env["website"].sudo().search([("domain", "!=", False)]):
            hosts = offline.hosts_of(website.domain)
            if not hosts:
                continue
            result.append({
                "id": website.id, "domain": website.domain.strip().rstrip("/"), "hosts": hosts,
                "default": website.default_lang_id.code,
                "codes": {lang.url_code: lang.code for lang in website.language_ids},
            })
        return result

    @api.model
    def _loopback(self, website, url, timeout=30):
        """GET ``url`` of ``website`` from this very server, as an anonymous visitor."""
        base = website["domain"] if "//" in website["domain"] else "https://" + website["domain"]
        parsed = urlparse(base)
        return requests.get(
            "http://127.0.0.1:%s%s" % (config["http_port"], url),
            headers={"Host": parsed.netloc, "X-Forwarded-Host": parsed.netloc,
                     "X-Forwarded-Proto": parsed.scheme or "https"},
            timeout=timeout, allow_redirects=False)

    @api.model
    def _offline_fetch(self, website, url):
        response = self._loopback(website, url)
        return response.status_code, response.headers.get("Content-Type", ""), response.content

    @api.model
    def _offline_export(self, budget=60.0):
        """Write the offline package (pages, their bundles and pictures, manifest)."""
        cr = self.env.cr
        params = self._params()
        st = settings.get(cr, cr.dbname)
        if not st["ready"]:
            return {}
        try:
            status = 503 if int(float(params["offline_page_status"])) == 503 else 200
        except (TypeError, ValueError):
            status = 200
        result = offline.build(
            cr.dbname, st["backend"], self._offline_websites(),
            [path for path in config["addons_path"] if os.path.isdir(path)],
            self._offline_fetch,
            int(settings._number(params["offline_max_mb"], 1024) * 1048576),
            page_status=status, budget=budget, ttl=st["ttl"], merge_roots=self._offline_keep_old(),
            banner=params["offline_banner"].strip().lower() not in ("0", "false", "no", ""))
        _logger.info("page cache offline package: %s", result)
        return result

    @api.model
    def _offline_sitemap_paths(self, website, limit):
        """Paths of the pages the sitemap of ``website`` lists (follows a sitemap index once)."""
        def locations(url):
            try:
                response = self._loopback(website, url, timeout=120)
            except requests.RequestException:
                return []
            if response.status_code != 200:
                return []
            return re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", response.text)

        paths = []
        for loc in locations("/sitemap.xml"):
            path = urlparse(loc).path or "/"
            if path.endswith(".xml"):
                for inner in locations(path):
                    paths.append(urlparse(inner).path or "/")
            else:
                paths.append(path)
            if len(paths) >= limit:
                break
        return list(dict.fromkeys(paths))[:limit]

    @api.model
    def _offline_warm(self, budget=120.0, pause=0.15):
        """Visit the sitemap pages so that they are in the cache before a planned maintenance. One
        website after the other and one page at a time, so the live sites are not slowed down; a run
        takes at most ``budget`` seconds and the next cron run goes on where it stopped."""
        icp = self.env["ir.config_parameter"].sudo()
        key = settings.PREFIX + "offline_warm_state"
        try:
            state = json.loads(icp.get_param(key) or "{}")
        except ValueError:
            state = {}
        pending = state.get("pending") or []
        if not pending:
            return "idle"
        websites = {w["id"]: w for w in self._offline_websites()}
        limit = int(settings._number(self._params()["offline_warm_max"], 3000))
        started = time.monotonic()
        visited = 0
        while pending and time.monotonic() - started < budget:
            website = websites.get(pending[0])
            paths = self._offline_sitemap_paths(website, limit) if website else []
            offset = state.get("offset", 0)
            while offset < len(paths) and time.monotonic() - started < budget:
                try:
                    self._loopback(website, paths[offset], timeout=60)
                except requests.RequestException:
                    pass
                offset += 1
                visited += 1
                time.sleep(pause)
            if offset >= len(paths):
                pending.pop(0)
                state["offset"] = 0
            else:
                state["offset"] = offset
        state["pending"] = pending
        state["visited"] = state.get("visited", 0) + visited
        if not pending:
            state["finished"] = fields.Datetime.to_string(fields.Datetime.now())
        icp.set_param(key, json.dumps(state))
        return "%s pages visited, %s websites left" % (visited, len(pending))

    @api.model
    def _offline_warm_request(self):
        """Queue all websites with a domain for warming (the offline cron does the work)."""
        ids = [w["id"] for w in self._offline_websites()]
        self.env["ir.config_parameter"].sudo().set_param(
            settings.PREFIX + "offline_warm_state", json.dumps({"pending": ids, "offset": 0, "visited": 0}))
        return len(ids)

    @api.model
    def _offline_auto_warm_due(self, before, now):
        """After an update of modules or a change of a view every page is rendered again, so the
        cache is nearly empty exactly when the next maintenance may follow. With the switch
        ``offline_auto_warm`` the sitemap pages are then queued again: when the number of pages
        fell below half of what it was (and it was at least 20) and no preload is running."""
        if self._params()["offline_auto_warm"].strip().lower() in ("0", "false", "no", ""):
            return False
        if before < 20 or now * 2 >= before:
            return False
        try:
            state = json.loads(self.env["ir.config_parameter"].sudo().get_param(
                settings.PREFIX + "offline_warm_state") or "{}")
        except ValueError:
            state = {}
        return not state.get("pending")

    @api.model
    def _cron_offline(self):
        if not self._offline_on():
            offline.clear(self.env.cr.dbname)
            return
        warm = self._offline_warm()
        self.env.cr.commit()  # the position is kept even if the export below runs out of time
        # entries of pages that changed (unpublished, edited) are removed first: the offline server
        # cannot check the change journal, it serves what is in the store
        self._sweep()
        before = offline.load_manifest(self.env.cr.dbname).get("page_count", 0)
        result = self._offline_export()
        if self._offline_auto_warm_due(before, result.get("pages", 0)):
            _logger.info("page cache offline: cache went from %s to %s pages, preloading all websites",
                         before, result.get("pages", 0))
            self._offline_warm_request()
        _logger.info("page cache offline: warm-up %s", warm)

    @api.model
    def _clear(self):
        store.clear_all(self.env.cr.dbname)
        changes.forget(self.env.cr.dbname)
        settings.reset(self.env.cr.dbname)
