"""Generalize an entry's environment before it is shared, and hide rare ones (MIT-970).

A combination of environment details (internal package names, unusual version mixes, paths)
can identify a company even with names stripped. Pure functions; the package list comes from
the caller. Decision: docs/decisions/2026-12-19-MIT-970-environment-generalization.md.
"""

import builtins
import re
from collections.abc import Collection, Mapping

DEFAULT_MIN_CONTRIBUTORS = 3

# Tools that aren't packages on PyPI or npm but are common enough to name no one. cronie is in
# the shipped propose example (agent_text.APP_EXAMPLE), so it must survive a shared store.
COMMON_TOOLS = frozenset({
    "bash", "bazel", "bun", "cargo", "clang", "cmake", "cron", "cronie", "deno", "docker", "gcc",
    "git", "go", "gradle", "helm", "java", "kubectl", "make", "maven", "node", "npm", "pnpm",
    "rustc", "terraform", "yarn", "zsh",
})  # fmt: skip

# Public languages and runtimes, as family_version names them. Any other 'language' (an
# internal DSL, say) can name a company, so it is dropped (MIT-984).
PUBLIC_LANGUAGES = frozenset({
    "bash", "bun", "c", "c#", "c++", "clojure", "crystal", "dart", "deno", "elixir", "erlang",
    "f#", "go", "golang", "groovy", "haskell", "java", "javascript", "julia", "kotlin", "lua",
    "nim", "node", "ocaml", "perl", "php", "pypy", "python", "r", "ruby", "rust", "scala", "sh",
    "swift", "typescript", "zig", "zsh",
})  # fmt: skip

_OS_FAMILIES = (
    ("macos", ("mac", "darwin", "osx")),
    ("windows", ("windows", "win32", "win64")),
    ("linux", ("linux", "ubuntu", "debian", "fedora", "alpine", "centos", "rhel")),
)
_SEPARATORS = re.compile(r"[-_.]+")
_NAME = re.compile(r"[a-z][a-z0-9+#._-]*")
# A language's name is stricter than a tool's: '.js' only so that 'Node.js' parses.
_LANGUAGE_NAME = re.compile(r"[a-z][a-z0-9+#]*(?:\.js)?")
# A name with its version glued on, the whole token: 'python3.12', 'gcc-13', 'go1.22'.
_GLUED = re.compile(r"([a-z][a-z+#]*)[-_@]?(\d+(?:\.\d+)*)")
_MAJOR_MINOR = re.compile(r"(\d+)(?:\.(\d+))?")
# A normalized registry name: PyPI's, or npm's with its scope. npm caps names at 214 characters.
_PUBLIC_NAME = re.compile(r"(?:@[a-z0-9][a-z0-9-]*/)?[a-z0-9][a-z0-9-]*", re.ASCII)
_MAX_NAME_LENGTH = 214
# A dependency's version spec with no direct reference: no URL (which can carry a token), path,
# `@`, `git+`, `file:` or local `+suffix`; anything else drops the library (MIT-994).
_PLAIN_SPEC = re.compile(r"[\w.*,<>=!~^| -]{0,64}", re.ASCII)
# A leading release, without a local suffix such as `+acme.internal`, which can name a company.
_EXACT = re.compile(r"^[\s^~=<>!v]*(\d+(?:\.\d+)*(?:(?:a|b|rc|\.?dev|\.?post)\d*)?)")


def package_name(name: str) -> str:
    """Return the name registries compare: lowercase, runs of `-_.` as one `-` (PEP 503)."""
    return _SEPARATORS.sub("-", name.strip().lower())


def public_names(value: object) -> frozenset[str] | None:
    """Return the normalized package names in a list from a store or a cache; None if no list.

    Items that aren't short normalized names are dropped (MIT-1003).
    """
    if not isinstance(value, list):
        return None
    return frozenset(
        name
        for name in value
        if isinstance(name, str) and len(name) <= _MAX_NAME_LENGTH and _PUBLIC_NAME.fullmatch(name)
    )


def fix_library(text: str, libraries: Collection[str]) -> str | None:
    """Return the library the fix is about: the one named earliest in `text`, or None."""
    named = []
    for library in libraries:
        found = re.search(rf"(?<![\w-]){re.escape(library)}(?![\w-])", text, re.IGNORECASE)
        if found:
            named.append((found.start(), library))
    return min(named)[1] if named else None


def generalize_environment(
    env: Mapping[str, object],
    known_public_packages: Collection[str],
    fix_library: str | None = None,
) -> dict[str, object]:
    """Return the environment with only what many people share.

    Keeps the language and tool family at major.minor and the OS family. Libraries keep
    major.minor; only `fix_library` keeps its exact release. Libraries not in
    `known_public_packages` (normalized names) are dropped, as are tools neither public nor
    common, and every other key (paths, hostnames, org names, harness details).
    """
    general: dict[str, object] = {}
    if (language := _language(env.get("language"))) is not None:
        general["language"] = language
    tool = family_version(env.get("tool"))
    if tool is not None and _common_tool(tool.split()[0], known_public_packages):
        general["tool"] = tool
    if (os_family := _os_family(env.get("os"))) is not None:
        general["os"] = os_family
    libraries = env.get("libraries")
    if isinstance(libraries, Mapping):
        kept = _libraries(libraries, known_public_packages, fix_library)
        if kept:
            general["libraries"] = kept
    return general


# Error classes every Python or JavaScript program shares, so naming one names no one.
BUILTIN_ERRORS = frozenset(
    name for name in dir(builtins) if name.endswith(("Error", "Exception", "Warning", "Exit"))
) | {"AggregateError", "EvalError", "RangeError", "ReferenceError", "URIError"}
# Numbered compiler codes (`E0432`, `TS2305`) name no one. `ERR_` codes are only kept from this
# list of Node.js and common client codes, since a custom one (`ERR_ACME_BILLING`) can name a
# company. shortcut: unlisted public codes are dropped; add them as lookups are seen missing one.
_ERROR_CODE = re.compile(r"(?:E|TS)\d+")
PUBLIC_ERROR_CODES = frozenset({
    "ERR_ASSERTION", "ERR_BAD_REQUEST", "ERR_BAD_RESPONSE", "ERR_BUFFER_OUT_OF_BOUNDS",
    "ERR_CANCELED", "ERR_CHILD_PROCESS_STDIO_MAXBUFFER", "ERR_DLOPEN_FAILED",
    "ERR_FS_FILE_TOO_LARGE", "ERR_HTTP2_STREAM_ERROR", "ERR_HTTP_HEADERS_SENT",
    "ERR_ILLEGAL_CONSTRUCTOR", "ERR_IMPORT_ASSERTION_TYPE_MISSING", "ERR_IMPORT_ATTRIBUTE_MISSING",
    "ERR_INVALID_ARG_TYPE", "ERR_INVALID_ARG_VALUE", "ERR_INVALID_CHAR", "ERR_INVALID_HTTP_TOKEN",
    "ERR_INVALID_MODULE_SPECIFIER", "ERR_INVALID_PACKAGE_CONFIG", "ERR_INVALID_PACKAGE_TARGET",
    "ERR_INVALID_RETURN_VALUE", "ERR_INVALID_STATE", "ERR_INVALID_THIS", "ERR_INVALID_URL",
    "ERR_METHOD_NOT_IMPLEMENTED", "ERR_MISSING_ARGS", "ERR_MODULE_NOT_FOUND", "ERR_NETWORK",
    "ERR_OSSL_EVP_UNSUPPORTED", "ERR_OUT_OF_RANGE", "ERR_PACKAGE_IMPORT_NOT_DEFINED",
    "ERR_PACKAGE_PATH_NOT_EXPORTED", "ERR_REQUIRE_ESM", "ERR_SERVER_ALREADY_LISTEN",
    "ERR_SOCKET_CLOSED", "ERR_SOCKET_TIMEOUT", "ERR_STREAM_DESTROYED",
    "ERR_STREAM_PREMATURE_CLOSE", "ERR_STREAM_WRITE_AFTER_END", "ERR_STRING_TOO_LONG",
    "ERR_TLS_CERT_ALTNAME_INVALID", "ERR_UNHANDLED_REJECTION", "ERR_UNKNOWN_FILE_EXTENSION",
    "ERR_UNSUPPORTED_DIR_IMPORT", "ERR_UNSUPPORTED_ESM_URL_SCHEME", "ERR_WORKER_OUT_OF_MEMORY",
})  # fmt: skip
# A hostname or address: a port, or a dotted name ending in a TLD or a private suffix.
_HOST = re.compile(
    r":\d+|\.(?:com|net|org|io|dev|app|co|ai|cloud|internal|local|localdomain|corp|lan|"
    r"intranet|home)$",
    re.IGNORECASE,
)
# What marks a word as a name in code: a separator, a digit or a camel hump.
_IN_CODE = re.compile(r"[._:\d-]|[a-z][A-Z]")
_ROOT = re.compile(r"\.|::")


def term_roots(terms: str) -> set[str]:
    """Return the normalized package each name in the error terms starts with."""
    return {_root(word) for word in _words(terms) if _IN_CODE.search(word)}


def generalize_terms(terms: str, known_public_packages: Collection[str]) -> str:
    """Return the error terms with every name dropped that isn't builtin or public.

    Kept: plain words, builtin error classes, known error codes, and the public root of a
    name whose first part is in `known_public_packages` (`numpy.core.multiarray` -> `numpy`,
    `NumPy`); its later parts may be internal (`requests.acme_internal`), so they are dropped.
    Dropped: host-like names and any other dotted, underscored, hyphenated, numbered or
    camel-case name, such as an internal module or class. shortcut: a plain lowercase word
    that is an internal name is kept, since it reads like English; upgrade if entry-mode
    lookups are seen carrying one.
    """
    kept = []
    for token, word in zip(terms.split(), _words(terms), strict=True):
        if not _IN_CODE.search(word) or word in BUILTIN_ERRORS or _public_code(word):
            kept.append(token)
        elif not _HOST.search(word) and _root(word) in known_public_packages:
            kept.append(_ROOT.split(word, maxsplit=1)[0])
    return " ".join(kept)


def _public_code(word: str) -> bool:
    return word in PUBLIC_ERROR_CODES or _ERROR_CODE.fullmatch(word) is not None


def _words(terms: str) -> list[str]:
    return [token.rstrip(":,;.!?") for token in terms.split()]


def _root(word: str) -> str:
    return package_name(_ROOT.split(word, maxsplit=1)[0])


def shared_libraries(
    libraries: Mapping[object, object], known_public_packages: Collection[str] | None
) -> dict[str, str]:
    """Return the libraries a push cue may send a hosted server: names with plain version specs.

    A library whose spec is a direct reference is dropped. With `known_public_packages`
    (normalized names; entry mode), only those names are kept: internal ones name a company.
    """
    return {
        name: " ".join(spec.split())
        for name, spec in libraries.items()
        if isinstance(name, str)
        and isinstance(spec, str)
        and _PLAIN_SPEC.fullmatch(spec)
        and (known_public_packages is None or package_name(name) in known_public_packages)
    }


def coarsen(env: Mapping[str, object]) -> dict[str, object]:
    """Return the coarser environment shown for a rare combination: language and OS families."""
    coarse: dict[str, object] = {}
    if (language := _language(env.get("language"))) is not None:
        coarse["language"] = language.split()[0]
    if (os_family := _os_family(env.get("os"))) is not None:
        coarse["os"] = os_family
    return coarse


def shown_environment(
    env: Mapping[str, object], reporters: int, minimum: int = DEFAULT_MIN_CONTRIBUTORS
) -> dict[str, object]:
    """Return `env` once `reporters` distinct reporters have it, else its coarser version."""
    return dict(env) if reporters >= minimum else coarsen(env)


def _libraries(
    libraries: Mapping[object, object], known: Collection[str], fix_library: str | None
) -> dict[str, str]:
    kept = {}
    for name, version in libraries.items():
        if not isinstance(name, str) or not isinstance(version, str):
            continue
        if fix_library is not None and package_name(name) == package_name(fix_library):
            # Its name is already in the shared fix text, so keeping it reveals nothing new.
            exact = _EXACT.match(version)
            if exact:
                kept[name] = exact[1]
        elif package_name(name) in known and (bucket := _major_minor(version)) is not None:
            kept[name] = bucket
    return kept


def _language(value: object) -> str | None:
    found = family_version(value, _LANGUAGE_NAME)
    return found if found is not None and found.split()[0] in PUBLIC_LANGUAGES else None


def family_version(value: object, name_pattern: re.Pattern[str] = _NAME) -> str | None:
    """Return the family and major.minor: 'Python 3.12.4 (CPython)' -> 'python 3.12'.

    Also 'Node.js 20.x' -> 'node 20', 'pre-commit 3.7.0' -> 'pre-commit 3.7' and 'python3.12'
    -> 'python 3.12'; None unless a plain name is followed by its version.
    """
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    name, _, rest = text.partition(" ")
    # Only the token right after the name: in 'javascript (node 18)' the 18 is node's.
    token = rest.split(maxsplit=1)[0].removeprefix("v") if rest.strip() else ""
    version = _major_minor(token) if _MAJOR_MINOR.match(token) else None
    if not (name_pattern.fullmatch(name) and version):
        glued = _GLUED.fullmatch(name)
        if glued is None:
            return None
        name, version = glued[1], _major_minor(glued[2])
    return f"{package_name(name.split('.')[0])} {version}"


def _major_minor(version: str) -> str | None:
    found = _MAJOR_MINOR.search(version)
    if found is None:
        return None
    return found[1] if found[2] is None else f"{found[1]}.{found[2]}"


def _common_tool(name: str, known: Collection[str]) -> bool:
    return name in COMMON_TOOLS or package_name(name) in known


def _os_family(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    lowered = value.lower()
    for family, markers in _OS_FAMILIES:
        if any(marker in lowered for marker in markers):
            return family
    return None
