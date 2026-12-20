from dataclasses import replace

from commons.domain.status import StoreStatus
from commons.service.decay import decay_flags
from commons.store.connection import Connection
from commons.store.status import store_status

TOP_ENTRIES = 5


def status(conn: Connection) -> StoreStatus:
    """Return store statistics, with the entries flagged as decaying."""
    return replace(store_status(conn, TOP_ENTRIES), decaying=tuple(decay_flags(conn)))
