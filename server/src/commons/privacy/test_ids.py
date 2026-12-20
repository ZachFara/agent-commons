"""What leaves the machine about a test run's test ids, in each privacy mode (MIT-944).

Test ids name the user's code (`tests/billing/test_acme_invoice.py::test_refund`), so only
full_trace keeps them readable, redacted. Every other mode keeps a SHA-256 of each id, which
still tells whether the same test failed and later passed. Hashing is idempotent, so the
hosted client and the server can both apply it.
"""

import hashlib
import re

from commons.domain.reporters import PrivacyDefault
from commons.privacy.redaction import scrub

TEST_ID_KEYS = ("failed_tests", "passed_tests")
_HASHED = re.compile(r"sha256:[0-9a-f]{64}")


def shared_test_run(run: dict[str, object], mode: PrivacyDefault) -> dict[str, object]:
    """Return the test run with its test ids as this privacy mode keeps them."""
    shared = dict(run)
    for key in TEST_ID_KEYS:
        ids = run.get(key)
        if isinstance(ids, list):
            shared[key] = sorted({_shared(str(test), mode) for test in ids})
    return shared


def _shared(test_id: str, mode: PrivacyDefault) -> str:
    if _HASHED.fullmatch(test_id):
        return test_id
    if mode == "full_trace":
        return scrub(test_id)
    return "sha256:" + hashlib.sha256(test_id.encode()).hexdigest()
