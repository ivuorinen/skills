"""Product search."""

from .sanitize import strip_quotes


def get_product(conn, product_id):
    """Fetch one product by id."""
    return conn.execute("SELECT id, name FROM products WHERE id = ?", (product_id,))


def find_products(conn, term):
    """Search products by name; the term is sanitised first."""
    safe = strip_quotes(term)
    sql = "SELECT id, name FROM products WHERE name LIKE '%" + safe + "%'"
    return conn.execute(sql)
