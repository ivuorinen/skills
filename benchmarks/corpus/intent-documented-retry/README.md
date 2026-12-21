# shop-sync

Pushes stock levels and loyalty awards to the commerce backend.

## Retries

`sync_stock` is retried up to three times on a timeout. That is safe by design:
it sets each SKU's absolute stock level with a PUT, so replaying a call that
already landed leaves the same state. `tests/test_stock.py` pins this.
