# Copyright 2026 Biricon IT Services GmbH
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl).
from odoo.addons.website_page_cache import triggers


def migrate(cr, version):
    """The journal trigger of ir_attachment ignores backend bundles now: recreate the triggers."""
    triggers.ensure_triggers(cr, force=True)
