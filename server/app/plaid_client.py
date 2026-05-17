"""Plaid API client singleton."""

import logging
from functools import lru_cache

import plaid
from plaid.api import plaid_api

from .config import get_settings

logger = logging.getLogger(__name__)


@lru_cache
def get_plaid_client() -> plaid_api.PlaidApi:
    """Return a configured Plaid API client (cached singleton)."""
    settings = get_settings()
    configuration = plaid.Configuration(
        host=settings.plaid_host,
        api_key={
            "clientId": settings.plaid_client_id,
            "secret": settings.plaid_secret,
        },
    )
    api_client = plaid.ApiClient(configuration)
    return plaid_api.PlaidApi(api_client)
