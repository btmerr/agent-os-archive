"""Dispatch existing Library reviews and owner-controlled acceptance routes."""
from .library_agent_review_http import routes as library_routes
from .protected_acceptance_http import routes as acceptance_routes


def routes(method):
    return library_routes(method)+acceptance_routes(method)
