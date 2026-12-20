from uuid import UUID

from commons.domain.models import model_name
from commons.store.connection import Connection
from commons.store.rows import returned_id


def model_id(conn: Connection, name: str | None) -> UUID:
    """Return the id of the model row for this raw model string, creating it if new.

    Every model row is made here, so every stored name passes `model_name` (MIT-987).
    """
    cursor = conn.execute(
        "INSERT INTO models (name) VALUES (%s) "
        "ON CONFLICT (provider, name, version) DO UPDATE SET name = EXCLUDED.name RETURNING id",
        (model_name(name),),
    )
    return returned_id(cursor.fetchone())
