"""Loyalty awards."""

from .client import post_points, retry


@retry(times=3)
def award_points(customer_id, points):
    """Add points to a customer's balance after an order."""
    post_points(customer_id, delta=points)
