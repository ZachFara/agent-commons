"""Environments on their way to a shared store, and the minimum-contributors rule (MIT-970)."""

import json
import os
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx2

from commons.domain.entries import Proposal, validate_proposal
from commons.domain.errors import InvalidInputError
from commons.domain.search import SearchHit, SearchRequest
from commons.privacy.environment import (
    DEFAULT_MIN_CONTRIBUTORS,
    family_version,
    fix_library,
    generalize_environment,
    package_name,
    shown_environment,
)
from commons.service.identity import is_hosted
from commons.store.connection import Connection
from commons.store.environments import (
    approved_entries,
    known_packages,
    packages_refreshed_at,
    replace_packages,
    reporters_per_environment,
)
from commons.store.search import CANDIDATES, find_entries

# The registries' most-downloaded packages: PyPI's top 15,000 and npm's high-impact list.
PYPI_TOP = "https://hugovk.dev/top-pypi-packages/top-pypi-packages.min.json"
NPM_TOP = "https://raw.githubusercontent.com/wooorm/npm-high-impact/main/lib/top.js"
REFRESH_AFTER = timedelta(hours=24)
# A reporter counts toward k only once this old (decision 2026-12-20-MIT-984).
MIN_REPORTER_AGE = timedelta(days=30)
_QUOTED = re.compile(r"'([^']+)'")


def min_contributors() -> int:
    """Return k: how many distinct reporters must share an environment before it is shown."""
    raw = os.environ.get("COMMONS_MIN_CONTRIBUTORS", str(DEFAULT_MIN_CONTRIBUTORS))
    if not raw.isdigit() or int(raw) < 1:
        msg = "COMMONS_MIN_CONTRIBUTORS must be a positive whole number."
        raise InvalidInputError(msg)
    return int(raw)


def for_sharing(conn: Connection, proposal: Proposal) -> Proposal:
    """Return the proposal with its environment generalized when this is a shared store.

    A local store keeps everything: nothing there leaves the machine (decision 0014). Raises
    InvalidInputError when nothing versioned is left to share, such as internal libraries only.
    """
    if not is_hosted():
        return proposal
    env = proposal.environment
    libraries = env.get("libraries")
    names = [n for n in libraries if isinstance(n, str)] if isinstance(libraries, dict) else []
    tool = family_version(env.get("tool"))
    tools = tool.split()[:1] if tool is not None else []
    known = known_packages(conn, [package_name(n) for n in names + tools])
    about = fix_library(f"{proposal.fix}\n{proposal.cause}", names)
    shared = replace(proposal, environment=generalize_environment(env, known, about))
    try:
        validate_proposal(shared)
    except InvalidInputError as error:
        msg = (
            "environment has no versioned language, tool or public library left once internal "
            'names are dropped; add the language with its version, e.g. "python 3.12".'
        )
        raise InvalidInputError(msg) from error
    return shared


def shown(conn: Connection, environments: list[dict[str, object]]) -> list[dict[str, object]]:
    """Return each environment as it may be shown: whole once k trusted reporters share it."""
    k = min_contributors()
    counts = reporters_per_environment(conn, environments, MIN_REPORTER_AGE)
    return [shown_environment(env, n, k) for env, n in zip(environments, counts, strict=True)]


def find_shared(conn: Connection, request: SearchRequest) -> list[SearchHit]:
    """Find entries as `find_entries` does, under the minimum-contributors rule when hosted.

    A hosted store ranks every candidate against the environment it may show before cutting
    to the limit, so neither a hit's score nor whether it made the cut reveals a coarsened
    environment's versions (MIT-984).
    """
    if not is_hosted():
        return find_entries(conn, request)
    hits = shared_hits(conn, find_entries(conn, replace(request, limit=CANDIDATES)))
    return hits[: request.limit]


def shared_hits(conn: Connection, hits: list[SearchHit]) -> list[SearchHit]:
    """Apply the minimum-contributors rule to search results from a shared store, best first."""
    if not is_hosted() or not hits:
        return hits
    environments = shown(conn, [hit.environment for hit in hits])
    # A coarsened environment has no libraries, so its version factor against any query is 1.0.
    hits = [
        replace(hit, environment=env)
        if env == hit.environment
        else replace(hit, environment=env, version_factor=1.0)
        for hit, env in zip(hits, environments, strict=True)
    ]
    return sorted(hits, key=lambda hit: hit.score, reverse=True)


def export_entries(conn: Connection) -> list[dict[str, object]]:
    """Return approved entries for `commons export`, environments under the k rule."""
    entries = approved_entries(conn)
    environments = shown(conn, [entry["environment"] for entry in entries])
    return [
        {
            **entry,
            "id": str(entry["id"]),
            "created_at": entry["created_at"].isoformat(),
            "environment": env,
        }
        for entry, env in zip(entries, environments, strict=True)
    ]


def fetch_text(url: str, timeout: float = 60) -> str:
    """Download one registry list."""
    response = httpx2.get(url, timeout=timeout, follow_redirects=True)
    response.raise_for_status()
    return response.text


def registry_packages(timeout: float = 60) -> dict[str, str]:
    """Return the registries' top lists: normalized name -> registry. Sends no name anywhere."""
    pypi = json.loads(fetch_text(PYPI_TOP, timeout))
    names = {package_name(row["project"]): "pypi" for row in pypi["rows"]}
    for name in _QUOTED.findall(fetch_text(NPM_TOP, timeout)):
        names.setdefault(package_name(name), "npm")
    return names


def refresh_packages(conn: Connection, *, force: bool = False) -> int | None:
    """Replace the public package list from the registries, at most daily unless `force`.

    Returns how many names were stored, or None when the list was still fresh. Runs from the
    command line (nightly in production), never inside a hook.
    """
    last = packages_refreshed_at(conn)
    if not force and last is not None and datetime.now(UTC) - last < REFRESH_AFTER:
        return None
    names = registry_packages()
    replace_packages(conn, names)
    return len(names)
