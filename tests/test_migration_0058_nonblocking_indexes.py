"""0058b/0058c must not take a write-blocking lock on big tables.

Plain CREATE INDEX on `orders` / `stock_movements` blocks writes for the whole
build. These indexes must be created CONCURRENTLY inside an autocommit block
(unapplied anywhere but local, so editing is safe; the rollback-bridge
branches carry byte-identical copies).
"""
import pathlib
import re

VERSIONS = pathlib.Path(__file__).resolve().parents[1] / "shared" / "migrations" / "versions"


def _src(name):
    return (VERSIONS / name).read_text(encoding="utf-8")


def _upgrade_body(src):
    return src.split("def upgrade()")[1].split("def downgrade()")[0]


def test_0058b_orders_index_is_concurrent_in_autocommit():
    body = _upgrade_body(_src("0058b_multi_location.py"))
    m = re.search(r"autocommit_block\(\):(.*?)(?:\n    op\.|\Z)", body, re.S)
    assert m and 'ix_orders_location_id' in m.group(1)
    assert "postgresql_concurrently=True" in m.group(1)
    assert 'op.create_index("ix_orders_location_id"' not in body.replace(m.group(0), "")


def test_0058c_stock_movements_index_is_concurrent_in_autocommit():
    body = _upgrade_body(_src("0058c_multi_location_pos.py"))
    m = re.search(r"autocommit_block\(\):(.*?)(?:\n    op\.|\Z)", body, re.S)
    assert m and "ix_stock_movements_business_location_ingredient" in m.group(1)
    assert "postgresql_concurrently=True" in m.group(1)


def test_downgrades_drop_those_indexes_concurrently():
    for name, idx in (("0058b_multi_location.py", "ix_orders_location_id"),
                      ("0058c_multi_location_pos.py", "ix_stock_movements_business_location_ingredient")):
        down = _src(name).split("def downgrade()")[1]
        assert "autocommit_block" in down and idx in down and "postgresql_concurrently=True" in down
