"""Keyed hashes for what leaves a machine as a hash (MIT-983).

A plain SHA-256 of a test name or a quoted argument can be confirmed by hashing guesses. An
HMAC under a secret kept where the hash is made (this install's, or the reporter's on the
server) still matches the same text within that install, and nowhere else.
"""

import hashlib
import hmac


def keyed_hash(text: str, secret: bytes) -> str:
    """Return the HMAC-SHA256 of `text` under `secret`, as 64 hex digits."""
    return hmac.new(secret, text.encode(), hashlib.sha256).hexdigest()
