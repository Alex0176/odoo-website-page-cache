# Copyright 2026 Biricon IT Services GmbH
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
from . import controllers, models
from . import statics
from .hooks import post_init_hook, uninstall_hook

statics.install()  # longer browser cache and gzip for /<module>/static/ files (per process, once)
