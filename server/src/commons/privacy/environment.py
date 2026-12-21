"""Generalize an entry's environment before it is shared, and hide rare ones (MIT-970).

A combination of environment details (internal package names, unusual version mixes, paths)
can identify a company even with names stripped. Pure functions; the package list comes from
the caller. Decision: docs/decisions/2026-12-19-MIT-970-environment-generalization.md.
"""

import builtins
import re
import sys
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
# A release number: PEP 440's pre, dev and post parts, or a semver pre-release from a fixed list.
# No local `+suffix` and no free-form pre-release: either can name a company.
_RELEASE = (
    r"\d+(?:\.\d+)*(?:(?:a|b|rc|\.?dev|\.?post)\d*)?(?:-(?:alpha|beta|rc|next|pre)(?:\.\d+)*)?"
)
# A leading release, without a local suffix such as `+acme.internal`.
_EXACT = re.compile(rf"^[\s^~=<>!v]*({_RELEASE})", re.ASCII)
# One clause of a version spec: operators, then a release or a wildcard (`1.*`, `1.x`, `*`).
_CLAUSE = re.compile(rf"[\^~=<>!]*v?(?:{_RELEASE}(?:\.[*xX])?|\*)", re.ASCII)
_MAX_SPEC_LENGTH = 64


def plain_spec(spec: str) -> bool:
    """Whether `spec` is only a version spec, nothing a name could hide in (MIT-994, MIT-1044).

    Release clauses joined by `,`, `||` or spaces (`>=2.31,<3`, `^18.2.0`, `~= 1.4`), or
    `latest` or nothing. A URL, path, `@`, `git+`, `file:`, local `+suffix` or any other word
    fails.
    """
    text = re.sub(r"([\^~=<>!])\s+", r"\1", spec.strip())  # `~= 1.4` is one clause
    if text in {"", "latest"}:
        return True
    clauses = re.split(r"\s*(?:,|\|\|)\s*|\s+", text)
    return len(text) <= _MAX_SPEC_LENGTH and all(_CLAUSE.fullmatch(c) for c in clauses)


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
_ROOT = re.compile(r"\.|::")
# Names every Python or JavaScript program shares: builtins, standard library modules, globals.
PUBLIC_NAMES = (
    frozenset(dir(builtins))
    | frozenset(sys.stdlib_module_names)
    | BUILTIN_ERRORS
    | {"NoneType", "Array", "Object", "Promise", "Symbol", "globalThis", "null", "undefined"}
)
# The words error messages are written in (MIT-1006). An entry-mode error line keeps only these,
# builtin and public names; any other word may be an internal name, whatever its shape.
COMMON_WORDS = frozenset({
    "a", "abi", "abort", "aborted", "about", "above", "accepted", "access", "across", "after",
    "again", "against", "alias", "all", "allocate", "allocation", "allowed", "already", "also",
    "ambiguous", "an", "and", "any", "api", "are", "argument", "arguments", "array", "as",
    "assertion", "assign", "assigned", "async", "at", "attempt", "attempted", "attribute",
    "available", "await", "bad", "be", "because", "been", "before", "being", "below", "between",
    "binary", "blocked", "both", "bound", "broken", "buffer", "build", "built", "but", "by",
    "cache", "call", "called", "calling", "can", "cannot", "cause", "caused", "certificate",
    "change", "changed", "character", "check", "child", "circular", "class", "closed", "code",
    "column", "command", "compatible", "compilation", "compile", "compiled", "compiler",
    "compiling", "concurrent", "condition", "config", "configuration", "conflict", "conflicting",
    "connect", "connection", "constructor", "contain", "contains", "context", "convert", "copy",
    "corrupt", "corrupted", "could", "crash", "crashed", "create", "created", "cycle", "data",
    "declared", "decode", "default", "defined", "delete", "denied", "dependencies", "dependency",
    "deprecated", "depth", "descriptor", "detected", "device", "did", "directory", "disabled",
    "disk", "division", "do", "does", "done", "dumped", "duplicate", "during", "each", "element",
    "else", "empty", "encode", "encoding", "encountered", "end", "enough", "entry", "enum",
    "environment", "eof", "error", "errors", "event", "exceeded", "exception", "executable",
    "execute", "exist", "exists", "exit", "expected", "expecting", "export", "exported", "exports",
    "expression", "extension", "extra", "fail", "failed", "fails", "failure", "false", "fatal",
    "fetch", "field", "file", "files", "find", "finished", "first", "float", "for", "format",
    "found", "frame", "from", "frozen", "function", "functions", "future", "generator", "given",
    "global", "got", "handle", "handler", "has", "hash", "have", "header", "identifier", "if",
    "ignored", "illegal", "immutable", "implemented", "implicit", "import", "imported", "imports",
    "in", "include", "incompatible", "incorrect", "index", "infinite", "inherit", "initialization",
    "initialize", "initialized", "input", "install", "installed", "instance", "instruction",
    "integer", "interface", "internal", "interpreter", "interrupted", "into", "invalid", "is", "it",
    "item", "iterable", "iterator", "its", "kernel", "key", "keyword", "killed", "last", "level",
    "library", "limit", "line", "link", "linking", "list", "load", "loaded", "loading", "local",
    "lock", "long", "loop", "malformed", "mapping", "match", "matching", "maximum", "may", "member",
    "memory", "method", "minimum", "mismatch", "missing", "mode", "modified", "module", "modules",
    "more", "most", "multiple", "must", "mutable", "name", "named", "names", "native", "need",
    "needs", "negative", "nested", "network", "new", "no", "non", "none", "nonzero", "not", "null",
    "number", "object", "of", "on", "one", "only", "open", "operand", "operation", "operator",
    "option", "or", "ordered", "other", "out", "output", "overflow", "overload", "package",
    "packages", "panic", "panicked", "parameter", "parent", "parse", "parsing", "partially", "pass",
    "passed", "path", "peer", "pending", "permission", "permitted", "platform", "please", "pointer",
    "positional", "possible", "precision", "previous", "private", "process", "property", "protocol",
    "provide", "provided", "public", "query", "raise", "raised", "range", "reached", "read",
    "reading", "readonly", "received", "recompile", "recursion", "recursive", "redefinition",
    "reference", "referenced", "refused", "registered", "rejected", "release", "removed", "renamed",
    "request", "required", "requirement", "requires", "reserved", "resolve", "resolving",
    "response", "restricted", "result", "retry", "return", "returned", "root", "run", "running",
    "runtime", "same", "satisfies", "schema", "scope", "segmentation", "self", "sequence", "server",
    "set", "shape", "should", "signal", "signature", "size", "slice", "so", "socket", "solution",
    "some", "source", "space", "specified", "stack", "started", "statement", "static", "status",
    "still", "stopped", "stream", "string", "subscriptable", "success", "successfully", "such",
    "support", "supported", "symbol", "syntax", "system", "take", "takes", "target", "terminated",
    "than", "that", "the", "their", "then", "there", "these", "this", "thread", "through", "thrown",
    "timed", "timeout", "to", "token", "too", "trace", "traceback", "tried", "try", "tuple", "type",
    "types", "unable", "unbound", "uncaught", "undefined", "unexpected", "unhandled", "unicode",
    "unique", "unknown", "unpack", "unreachable", "unrecognized", "unresolved", "unsupported",
    "update", "upgrade", "usage", "use", "used", "using", "utf", "valid", "value", "values",
    "variable", "version", "versions", "violation", "void", "warning", "was", "wheel", "when",
    "where", "which", "while", "will", "with", "without", "would", "write", "writing", "wrong",
    "yet", "yield", "you", "zero",
})  # fmt: skip


def term_roots(terms: str) -> set[str]:
    """Return the normalized root of each word in the error terms that only a list can vouch for."""
    return {_root(word) for word in _words(terms) if not _vouched(word)}


def generalize_terms(terms: str, known_public_packages: Collection[str]) -> str:
    """Return the error terms with every word dropped that isn't common, builtin or public.

    Kept: common error words (COMMON_WORDS), builtin and standard library names, known error
    codes, tokens with no letters or digits, and the public root of a name whose first part is
    builtin or in `known_public_packages` (`numpy.core.multiarray` -> `numpy`, `NumPy`,
    `asyncio.events` -> `asyncio`); its later parts
    may be internal (`requests.acme_internal`), so they are dropped. Everything else is dropped,
    whatever its shape: an internal module, class, host, variable or plain-looking word.
    """
    kept = []
    for token, word in zip(terms.split(), _words(terms), strict=True):
        root = _ROOT.split(word, maxsplit=1)[0]
        if _vouched(word):
            kept.append(token)
        elif not _HOST.search(word) and (
            root in PUBLIC_NAMES or package_name(root) in known_public_packages
        ):
            kept.append(root)
    return " ".join(kept)


def _vouched(word: str) -> bool:
    """Whether the word names no one on its own: no list lookup needed."""
    return (
        not any(c.isalnum() for c in word)
        or word.lower() in COMMON_WORDS
        or word in PUBLIC_NAMES
        or _public_code(word)
    )


def _public_code(word: str) -> bool:
    return word in PUBLIC_ERROR_CODES or _ERROR_CODE.fullmatch(word) is not None


def _words(terms: str) -> list[str]:
    # Error lines quote and bracket names: `cannot import name 'json' from 'numpy'`, `(not 'int')`.
    return [token.lstrip("'\"`([{").rstrip("'\"`)]}:,;.!?") for token in terms.split()]


def _root(word: str) -> str:
    return package_name(_ROOT.split(word, maxsplit=1)[0])


def shared_libraries(
    libraries: Mapping[object, object], known_public_packages: Collection[str] | None
) -> dict[str, str]:
    """Return the libraries a push cue may send a hosted server: names with plain version specs.

    A library whose spec isn't only a version spec (`plain_spec`) is dropped. With
    `known_public_packages` (normalized names; entry mode), only those names are kept: internal
    ones name a company.
    """
    return {
        name: " ".join(spec.split())
        for name, spec in libraries.items()
        if isinstance(name, str)
        and isinstance(spec, str)
        and plain_spec(spec)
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
