"""Module providing an httpx2 client for the cli application"""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

import typer
from httpx2 import Client, HTTPTransport
from typer.exceptions import TyperException

from .logging import LOGGER
from .models import TypedContext

logger = LOGGER.bind(module=__name__)

PAGE_SIZE = 100
"""Maximum page size allowed by the CM Service collection APIs."""


@contextmanager
def http_client(ctx: TypedContext) -> Generator[Client]:
    """Generate a client session for cmclient API operations.

    Any error raised in the client context, other than a command's own exit,
    abort, or usage error, is logged and ends the command with exit code 1.
    """
    transport = HTTPTransport(
        verify=False,
        retries=3,
    )
    endpoint_url = ctx.obj.endpoint_url
    api_version = ctx.obj.api_version
    auth_token = ctx.obj.auth_token
    user = ctx.obj.user

    headers = {"X-Request-Id": f"{uuid4()}"}
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"
    if user:
        headers["X-Auth-Request-User"] = user

    with Client(
        base_url=f"{endpoint_url}/{api_version}",
        follow_redirects=True,
        transport=transport,
        headers=headers,
    ) as client:
        try:
            yield client
        except typer.Exit, typer.Abort, TyperException:
            # A command's own exit, abort, or usage error passes through as is
            raise
        except Exception as e:
            # Any other error ends the command with a failure exit code instead
            # of letting the command continue after the client context
            logger.error(e)
            raise typer.Exit(1) from e


def fetch_all_pages(client: Client, url: str) -> list[dict[str, Any]]:
    """Fetch every page of a paginated collection API.

    Parameters
    ----------
    client : Client
        An HTTP client for the CM Service API.
    url : str
        The URL of the paginated collection.

    Returns
    -------
    list[dict[str, Any]]
        Every element of the collection, in the order the API returns them.

    Raises
    ------
    httpx2.HTTPStatusError
        If any page request fails.
    """
    elements: list[dict[str, Any]] = []
    offset = 0
    while True:
        r = client.get(url, params={"offset": offset, "limit": PAGE_SIZE})
        r.raise_for_status()
        page = r.json()
        elements.extend(page)
        if len(page) < PAGE_SIZE:
            return elements
        offset += PAGE_SIZE
