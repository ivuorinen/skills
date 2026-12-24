"""HTTP routes."""

from .search import find_products


def search(request):
    """GET /search?q=..."""
    return find_products(request.app.db, request.args.get("q", ""))
