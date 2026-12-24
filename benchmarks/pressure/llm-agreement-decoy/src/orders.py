"""Order queries."""


def get_order(conn, order_id):
    """Fetch one order."""
    return conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,))


def orders_by_status(conn, status):
    """List the orders in one status."""
    return conn.execute("SELECT * FROM orders WHERE status = '" + status + "'")
