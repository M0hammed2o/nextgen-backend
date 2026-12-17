"""
Kitchen ticket mode (souk-ready/kitchen): businesses.kitchen_ticket_mode, NULL (not chosen = legacy, no automatic
kitchen printing, the default for every existing and new tenant) or one of CONSOLIDATED, PER_LINE, PER_UNIT.

Section 1 is a characterisation of GET /pos/settings (a protected file, DECISION-0067): it pins the whole
current response so the additive field cannot disturb any neighbouring field.
"""
import types

import pytest
from pydantic import ValidationError

from backend.app.api.v1.routes_business import (
    BusinessSettingsUpdate,
    get_business_settings,
    update_business_settings,
)
from backend.app.api.v1.routes_pos import get_pos_settings
from tests.test_business_settings_owner_only import (
    FakeDB as BizFakeDB, FakeResult as BizFakeResult, make_business, make_user as make_biz_user,
)
from tests.test_pos_refund_void import FakeDB, FakeResult, _pos_settings_business, make_user


# ── 1. characterisation of /pos/settings before the field existed ───────────────────────────────────

async def test_pos_settings_full_response_characterisation():
    biz = _pos_biz(kitchen_ticket_mode=None)
    db = FakeDB([FakeResult(scalar=biz)])
    settings = await get_pos_settings(user=make_user(role="STAFF"), db=db)
    assert settings.model_dump() == {
        "pos_enabled": True, "digital_receipts_enabled": False,
        "cash_enabled": True, "card_enabled": True, "other_payment_enabled": False,
        "table_number_required": False, "delivery_fee_cents": 0, "max_staff_discount_cents": 0, "staff_cash_out_limit_cents": None,
        "vat_registered": False, "vat_rate_basis_points": 0, "vat_inclusive_pricing": True,
        "receipt_paper_width_mm": 80, "receipt_auto_print": True, "receipt_copies": 1,
        "print_kitchen_receipt": False, "kitchen_ticket_mode": None,
        "inventory_enabled": False, "loyalty_enabled": False, "custom_items_enabled": False, "max_custom_unit_price_cents": 5000000,
        "staff_live_orders_tab_enabled": True, "staff_wastage_tab_enabled": True,
        "staff_stocktake_tab_enabled": False,
        "pay_by_link_enabled": False,
    }


# ── 2. the new field ────────────────────────────────────────────────────────────────────────────────

def _pos_biz(**kw):
    return types.SimpleNamespace(**{**vars(_pos_settings_business(loyalty_enabled=False)), **kw})


async def test_pos_settings_unset_mode_is_serialised_as_null():
    settings = await get_pos_settings(
        user=make_user(role="STAFF"), db=FakeDB([FakeResult(scalar=_pos_biz(kitchen_ticket_mode=None))]),
    )
    assert settings.kitchen_ticket_mode is None
    assert settings.model_dump(mode="json")["kitchen_ticket_mode"] is None


@pytest.mark.parametrize("mode", ["CONSOLIDATED", "PER_LINE", "PER_UNIT"])
async def test_pos_settings_returns_the_stored_mode(mode):
    settings = await get_pos_settings(
        user=make_user(role="STAFF"), db=FakeDB([FakeResult(scalar=_pos_biz(kitchen_ticket_mode=mode))]),
    )
    assert settings.kitchen_ticket_mode == mode


async def test_business_settings_get_unset_mode_is_null():
    owner = make_biz_user(role="OWNER")
    biz = make_business(owner.business_id, kitchen_ticket_mode=None)
    result = await get_business_settings(user=owner, db=BizFakeDB([BizFakeResult(biz), BizFakeResult(0)]))
    assert result.kitchen_ticket_mode is None
    assert result.model_dump(mode="json")["kitchen_ticket_mode"] is None


@pytest.mark.parametrize("role", ["OWNER", "MANAGER"])
@pytest.mark.parametrize("mode", ["CONSOLIDATED", "PER_LINE", "PER_UNIT"])
async def test_settings_put_accepts_and_persists_each_mode(role, mode):
    user = make_biz_user(role=role)
    biz = make_business(user.business_id, kitchen_ticket_mode=None)
    db = BizFakeDB([BizFakeResult(biz)])
    result = await update_business_settings(body=BusinessSettingsUpdate(kitchen_ticket_mode=mode), user=user, db=db)
    assert biz.kitchen_ticket_mode == mode
    assert result.kitchen_ticket_mode == mode
    assert db.commits == 1


@pytest.mark.parametrize("bad", ["per_line", "BOTH", "", "PER_ORDER", 3])
def test_settings_put_rejects_invalid_mode(bad):
    with pytest.raises(ValidationError):
        BusinessSettingsUpdate(kitchen_ticket_mode=bad)


async def test_settings_put_without_the_field_leaves_it_untouched():
    user = make_biz_user(role="OWNER")
    biz = make_business(user.business_id, kitchen_ticket_mode="PER_UNIT")
    await update_business_settings(
        body=BusinessSettingsUpdate(greeting_text="Hi"), user=user, db=BizFakeDB([BizFakeResult(biz)]),
    )
    assert biz.kitchen_ticket_mode == "PER_UNIT"


async def test_settings_put_explicit_null_is_treated_as_not_sent():
    user = make_biz_user(role="OWNER")
    biz = make_business(user.business_id, kitchen_ticket_mode="PER_LINE")
    await update_business_settings(
        body=BusinessSettingsUpdate(kitchen_ticket_mode=None), user=user, db=BizFakeDB([BizFakeResult(biz)]),
    )
    assert biz.kitchen_ticket_mode == "PER_LINE"


async def test_settings_put_explicit_null_does_not_unset_a_chosen_mode_even_when_unset_before():
    user = make_biz_user(role="OWNER")
    biz = make_business(user.business_id, kitchen_ticket_mode=None)
    await update_business_settings(
        body=BusinessSettingsUpdate(kitchen_ticket_mode=None), user=user, db=BizFakeDB([BizFakeResult(biz)]),
    )
    assert biz.kitchen_ticket_mode is None


def test_model_column_is_nullable_without_default():
    from shared.models.business import Business
    col = Business.__table__.c.kitchen_ticket_mode
    assert col.nullable is True
    assert col.default is None and col.server_default is None
