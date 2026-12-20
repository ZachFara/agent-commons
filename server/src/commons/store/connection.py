import os
from typing import TypeAlias

import psycopg
from psycopg.conninfo import conninfo_to_dict

from commons.domain.errors import StoreUnavailableError

# Layers above store use this name so that only store imports the driver.
Connection: TypeAlias = psycopg.Connection

DEFAULT_DATABASE_URL = "postgresql://commons:commons@localhost:5432/commons"


def database_url() -> str:
    """Return the database URL from COMMONS_DATABASE_URL, or the local docker default."""
    return os.environ.get("COMMONS_DATABASE_URL", DEFAULT_DATABASE_URL)


def database_label() -> str:
    """Name the configured database as `<name> on <host>`, never with its user or password."""
    try:
        params = conninfo_to_dict(database_url())
    except psycopg.ProgrammingError:
        return "from an unreadable COMMONS_DATABASE_URL"
    return f"{params.get('dbname', '?')} on {params.get('host', '?')}"


def connect(url: str | None = None) -> Connection:
    """Open a connection to `url` or the configured database, or raise StoreUnavailableError."""
    url = url or database_url()
    try:
        return psycopg.connect(url)
    except psycopg.OperationalError as error:
        host = conninfo_to_dict(url).get("host", "?")
        msg = f"Can't reach the database at {host}. Is Postgres running? (`make db`)"
        raise StoreUnavailableError(msg) from error
