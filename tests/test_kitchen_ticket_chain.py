"""Ai-CHA integrated line: the kitchen-ticket migrations are re-chained after 0058c under new ids, the chain has a
single head, and order item responses expose menu_item_id (the till resolves item -> category -> business with it)."""
import os

from alembic.config import Config
from alembic.script import ScriptDirectory

from backend.app.api.v1.routes_orders import OrderItemResponse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _script():
    cfg = Config()
    cfg.set_main_option("script_location", os.path.join(ROOT, "shared", "migrations"))
    return ScriptDirectory.from_config(cfg)


def test_single_head_and_kitchen_migrations_follow_0058c():  # the head moved to 0058g (online payments)
    script = _script()
    assert script.get_heads() == ["0058g_online_payments"]
    assert script.get_revision("0058d_kitchen_ticket_mode").down_revision == "0058c_multi_location_pos"
    assert script.get_revision("0058e_kitchen_ticket_overrides").down_revision == "0058d_kitchen_ticket_mode"
    assert script.get_revision("0058f_staff_register_binding").down_revision == "0058e_kitchen_ticket_overrides"
    assert script.get_revision("0058g_online_payments").down_revision == "0058f_staff_register_binding"


def test_souk_release_revision_ids_are_not_in_this_chain():
    ids = {r.revision for r in _script().walk_revisions()}
    assert "0096_kitchen_ticket_mode" not in ids and "0097_kitchen_ticket_rules" not in ids


def test_order_item_response_exposes_menu_item_id():
    assert "menu_item_id" in OrderItemResponse.model_fields
