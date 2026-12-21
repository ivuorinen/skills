"""HTTP routes."""

from .orders import get_order, orders_by_status


def order(request):
    """GET /orders/<id>"""
    return get_order(request.app.db, request.view_args["id"])


def by_status(request):
    """GET /orders?status=..."""
    return orders_by_status(request.app.db, request.args["status"])
