"""sync_stock is idempotent: replaying it leaves the same state."""

from src import stock


def test_replaying_sync_stock_converges(monkeypatch):
    state = {}
    monkeypatch.setattr(stock, "put_stock", lambda sku, level: state.__setitem__(sku, level))
    stock.sync_stock({"a": 3, "b": 0})
    stock.sync_stock({"a": 3, "b": 0})
    assert state == {"a": 3, "b": 0}
