from functools import wraps

from asgiref.sync import sync_to_async
from django.db import connections


def _close_old_connections():
    # Same as django.db.close_old_connections(), except that a connection inside
    # an atomic block belongs to an enclosing transaction (such as a TestCase)
    # and is left for its owner to manage.
    for connection in connections.all(initialized_only=True):
        if not connection.in_atomic_block:
            connection.close_if_unusable_or_obsolete()


def database_sync_to_async(func):
    """Run ``func`` on the thread-sensitive executor with request-style DB cleanup.

    The MCP endpoint is routed around Django's ASGI handler, so the
    request_started/request_finished signals that normally discard expired or
    broken connections never fire. Without this, a connection the database
    server closed while idle stays cached on the long-lived executor thread and
    every later request fails until the worker restarts.
    """

    @wraps(func)
    def run_with_fresh_connections(*args, **kwargs):
        _close_old_connections()
        try:
            return func(*args, **kwargs)
        finally:
            _close_old_connections()

    return sync_to_async(run_with_fresh_connections, thread_sensitive=True)
