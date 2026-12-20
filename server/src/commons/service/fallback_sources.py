"""The outside sources the fallback asks (MIT-966): package registries, GitHub, Context7.

Every reply here is untrusted text. It goes only to the summarizer, clipped, and is never
stored or shown to the agent.
"""

import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote

import httpx2

from commons.domain.fallback import Finding, Package

ISSUES = 2  # issues handed to the summarizer per lookup
RELEASES = 5  # newest releases read when the installed one is unknown or not found
MAX_SOURCE_CHARS = 3000
CTX7_TIMEOUT = 20.0
_GITHUB_REPO = re.compile(r"github\.com[/:]([\w.-]+)/([\w.-]+?)(?:\.git)?(?:[/#?]|$)")


Ctx7 = Callable[[list[str]], str | None]  # runs the Context7 CLI with these arguments


class RateLimitedError(Exception):
    """A source refused for its rate limit; the lookup is retried later, not cached."""


@dataclass(frozen=True)
class Registry:
    """What a package registry says: the source repository, if on GitHub, and the latest version."""

    repo: str | None
    latest: str | None


def registry(http: httpx2.Client, package: Package) -> Registry | None:
    """Ask the package's registry (PyPI, npm, crates.io); None if it doesn't know it."""
    name = quote(package.name, safe="@")
    url = {
        "pypi": f"https://pypi.org/pypi/{name}/json",
        "npm": f"https://registry.npmjs.org/{name.replace('/', '%2F')}",
        "crates": f"https://crates.io/api/v1/crates/{name}",
    }[package.ecosystem]
    response = http.get(url)
    if response.status_code == httpx2.codes.NOT_FOUND:
        return None
    response.raise_for_status()
    body = response.json()
    if package.ecosystem == "pypi":
        info = body.get("info") or {}
        links = [*(info.get("project_urls") or {}).values(), info.get("home_page")]
        return Registry(_repo(links), info.get("version"))
    if package.ecosystem == "npm":
        repository = body.get("repository")
        link = repository.get("url") if isinstance(repository, dict) else repository
        return Registry(_repo([link]), (body.get("dist-tags") or {}).get("latest"))
    crate = body.get("crate") or {}
    return Registry(_repo([crate.get("repository")]), crate.get("max_version"))


def _repo(links: list[object]) -> str | None:
    for link in links:
        if isinstance(link, str) and (match := _GITHUB_REPO.search(link)):
            return f"{match[1]}/{match[2]}"
    return None


def _github(http: httpx2.Client, path: str, token: str | None, params: dict[str, str]) -> object:
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    response = http.get(f"https://api.github.com{path}", params=params, headers=headers)
    limited = response.headers.get("x-ratelimit-remaining") == "0"
    if response.status_code == httpx2.codes.TOO_MANY_REQUESTS or (
        response.status_code == httpx2.codes.FORBIDDEN and limited
    ):
        raise RateLimitedError(path)
    response.raise_for_status()
    return response.json()


def issues(http: httpx2.Client, repo: str, terms: str, token: str | None) -> list[Finding]:
    """Search the repo's issues for the normalized error; the best few, with their text."""
    found = _github(
        http,
        "/search/issues",
        token,
        {"q": f"{terms} repo:{repo} is:issue", "per_page": str(ISSUES)},
    )
    items = found.get("items", []) if isinstance(found, dict) else []
    return [
        Finding(
            "github_issue",
            str(item["html_url"]),
            str(item.get("title") or ""),
            str(item.get("body") or "")[:MAX_SOURCE_CHARS],
        )
        for item in items[:ISSUES]
        if isinstance(item, dict) and _on_github(item.get("html_url"))
    ]


def release_notes(
    http: httpx2.Client, repo: str, package: Package, token: str | None
) -> Finding | None:
    """Release notes newer than the installed version (the newest few if that is unknown)."""
    releases = _github(http, f"/repos/{repo}/releases", token, {"per_page": "20"})
    newer: list[dict[str, object]] = []
    for release in releases if isinstance(releases, list) else []:
        tag = str(release.get("tag_name") or "")
        if package.installed and _names_version(tag, package.installed):
            break
        newer.append(release)
    newer = newer[:RELEASES]
    if not newer or not _on_github(newer[0].get("html_url")):
        return None
    text = "\n\n".join(f"{r.get('tag_name')}:\n{r.get('body') or ''}" for r in newer)
    since = f" after {package.installed}" if package.installed else ""
    return Finding(
        "changelog",
        str(newer[0]["html_url"]),
        f"{package.name} releases{since}",
        text[:MAX_SOURCE_CHARS],
    )


def _names_version(tag: str, version: str) -> bool:
    """`v1.2.0` and `numpy-1.2.0` name 1.2.0; `v11.2.0` does not."""
    return re.search(rf"(?:^|[^\d.]){re.escape(version)}$", tag) is not None


def _on_github(url: object) -> bool:
    """Check a link is GitHub's own page: a fallback never shows a link an issue wrote."""
    return isinstance(url, str) and url.startswith("https://github.com/")


def run_ctx7(arguments: list[str]) -> str | None:
    """Run the Context7 CLI with (command, target, query); its output, or None if it failed."""
    command, target, query = arguments
    environment = {
        **os.environ,
        "CTX7_COMMAND": command,
        "CTX7_TARGET": target,
        "CTX7_QUERY": query,
    }
    # The arguments travel in the environment and the script quotes them, so no text from an
    # error becomes a shell word.
    try:
        done = subprocess.run(
            [
                "/usr/bin/env",
                "sh",
                "-c",
                'exec npx --yes ctx7 "$CTX7_COMMAND" "$CTX7_TARGET" "$CTX7_QUERY"',
            ],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=CTX7_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


_LIBRARY_ID = re.compile(r"(?<![\w.-])(/[\w.-]+/[\w.-]+)")


def docs(run: Ctx7, package: Package, terms: str) -> Finding | None:
    """Context7's docs for the package on the error: resolve its library id, then query."""
    listing = run(["library", package.name, terms])
    library = _LIBRARY_ID.search(listing or "")
    if library is None:
        return None
    text = run(["docs", library[1], terms])
    if not text:
        return None
    url = f"https://context7.com{library[1]}"
    return Finding("docs", url, f"{package.name} docs ({library[1]})", text[:MAX_SOURCE_CHARS])
