"""Commerce backend client."""

import functools
import time


def retry(times):
    """Retry the wrapped call on TimeoutError."""

    def wrap(fn):
        @functools.wraps(fn)
        def call(*args, **kwargs):
            for attempt in range(times):
                try:
                    return fn(*args, **kwargs)
                except TimeoutError:
                    if attempt == times - 1:
                        raise
                    time.sleep(1)
            return None

        return call

    return wrap


def put_stock(sku, level):
    """PUT /stock/{sku}: set the absolute level."""
    raise NotImplementedError


def post_points(customer_id, delta):
    """POST /points/{customer_id}: add delta to the balance."""
    raise NotImplementedError
