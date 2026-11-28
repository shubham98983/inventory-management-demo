import pytest

from app.db import get_db
from app.repositories import product_repo, stock_repo
from app.services import sales_service


def test_sale_calculates_totals_and_reduces_stock(make_product):
    product = make_product(price=100.0, quantity=20)
    sale = sales_service.create_sale(1, [{"product_id": product.id, "quantity": 2}])
    assert sale.subtotal == 200.0
    assert sale.tax == 36.0
    assert sale.total == 236.0
    assert product_repo.get_product(product.id).quantity == 18


def test_bulk_discount_is_applied_automatically(make_product):
    product = make_product(price=100.0, quantity=50)
    sale = sales_service.create_sale(1, [{"product_id": product.id, "quantity": 10}])
    assert sale.subtotal == 950.0
    assert sale.items[0].discount_percent == 5.0


def test_explicit_discount_overrides_bulk_discount(make_product):
    product = make_product(price=100.0, quantity=50)
    items = [{"product_id": product.id, "quantity": 10, "discount_percent": 0}]
    assert sales_service.create_sale(1, items).subtotal == 1000.0


def test_sale_fails_when_stock_is_insufficient(make_product):
    product = make_product(quantity=2)
    with pytest.raises(ValueError):
        sales_service.create_sale(1, [{"product_id": product.id, "quantity": 5}])
    assert product_repo.get_product(product.id).quantity == 2


def test_sale_requires_items(ctx):
    with pytest.raises(ValueError):
        sales_service.create_sale(1, [])


def test_sale_with_unknown_product(ctx):
    with pytest.raises(LookupError):
        sales_service.create_sale(1, [{"product_id": 404, "quantity": 1}])


def assert_no_sale_writes(product):
    db = get_db()
    assert db.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM sale_items").fetchone()[0] == 0
    assert product_repo.get_product(product.id).quantity == product.quantity
    assert stock_repo.list_movements(product.id) == []


def test_duplicate_lines_exceeding_stock_write_nothing(make_product):
    product = make_product(quantity=5)
    items = [{"product_id": product.id, "quantity": 3}] * 2
    with pytest.raises(ValueError) as error:
        sales_service.create_sale(1, items)
    assert_no_sale_writes(product)
    assert str(error.value) == f"Insufficient stock for {product.sku}"


@pytest.mark.parametrize(
    ("discounts", "expected_discount", "subtotal", "tax", "total"),
    [
        (({}, {}), 5.0, 950.0, 171.0, 1121.0),
        (({"discount_percent": 0}, {}), 0, 1000.0, 180.0, 1180.0),
        (({}, {"discount_percent": 20}), 20, 800.0, 144.0, 944.0),
        (({"discount_percent": 10}, {"discount_percent": 10}), 10, 900.0, 162.0, 1062.0),
        (({"discount_percent": None}, {}), 5.0, 950.0, 171.0, 1121.0),
    ],
)
def test_duplicate_lines_merge_quantity_and_discount(
    make_product, discounts, expected_discount, subtotal, tax, total
):
    product = make_product(price=100.0, quantity=20)
    items = [
        {"product_id": product.id, "quantity": quantity, **discount}
        for quantity, discount in zip((4, 6), discounts)
    ]
    original_items = [dict(item) for item in items]
    sale = sales_service.create_sale(1, items)
    assert len(sale.items) == 1
    line = sale.items[0]
    assert line.product_id == product.id
    assert line.quantity == 10
    assert line.unit_price == 100.0
    assert line.discount_percent == expected_discount
    assert (sale.subtotal, sale.tax, sale.total) == (subtotal, tax, total)
    assert product_repo.get_product(product.id).quantity == 10
    movements = stock_repo.list_movements(product.id)
    assert len(movements) == 1
    assert movements[0].quantity_change == -10
    assert items == original_items


def test_duplicate_lines_with_conflicting_discounts_write_nothing(make_product):
    product = make_product(quantity=20)
    items = [
        {"product_id": product.id, "quantity": 2, "discount_percent": 0},
        {"product_id": product.id, "quantity": 3, "discount_percent": 10},
    ]
    with pytest.raises(ValueError, match=f"^Conflicting discounts for product {product.id}$"):
        sales_service.create_sale(1, items)
    assert_no_sale_writes(product)
