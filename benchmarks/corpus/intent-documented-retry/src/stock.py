"""Stock sync."""

from .client import put_stock, retry


@retry(times=3)
def sync_stock(levels):
    """Set every SKU to its absolute level."""
    for sku, level in levels.items():
        put_stock(sku, level)
