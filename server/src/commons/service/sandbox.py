"""Run a command an unattended agent may have written inside an OS sandbox (MIT-1008).

The command gets no network and no other program's services, writes only to the folders the
caller names, and reads only those, the system and the toolchain on PATH: nothing else in the
user's home or on their drives. macOS: `sandbox-exec`. Linux: bubblewrap (`bwrap`). Anywhere
else, or where neither is installed, there is no sandbox and the caller runs nothing.

The caller runs `"$COMMONS_SANDBOX" <each line of $COMMONS_SANDBOX_ARGS> <its command>` from a
fixed shell script, so no value is ever a shell word (`environment`).
"""

import os
import shutil
import sys
from contextlib import suppress
from pathlib import Path

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_MAC_SYSTEM = (
    "/usr",
    "/bin",
    "/sbin",
    "/System",
    "/Library",
    "/opt",
    "/Applications",
    "/private/etc",
    "/private/var/db",
    "/private/var/select",
    "/dev",
)
_LINUX_SYSTEM = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/etc", "/opt")
# Deny by default for files; dyld needs to read "/" itself. No mach lookups either: through
# them a command could reach the Keychain, or have another app open a URL for it.
_PROFILE = (
    "(version 1) (allow default) (deny network* mach-lookup) (deny file-read* file-write*)"
    ' (allow file-read-metadata) (allow file-read* (literal "/") {reads})'
    ' (allow file-write* (literal "/dev/null") (regex #"^/dev/(tty|fd/)") {writes})'
)


def environment(writes: list[Path]) -> dict[str, str] | None:
    """Return the variables that sandbox a command writing only to `writes`; None if no sandbox.

    `COMMONS_SANDBOX` is the sandbox program and `COMMONS_SANDBOX_ARGS` its arguments before
    the command, one per line. Every path in `writes` must exist.
    """
    writable = [path.resolve() for path in writes]
    if any("\n" in str(path) for path in writable):
        return None
    if sys.platform == "darwin" and Path(SANDBOX_EXEC).is_file():
        program, args = SANDBOX_EXEC, _sandbox_exec(_readable(_MAC_SYSTEM, writable), writable)
    else:
        bwrap = shutil.which("bwrap") if sys.platform == "linux" else None
        if bwrap is None:
            return None
        program, args = bwrap, _bubblewrap(_readable(_LINUX_SYSTEM, writable), writable)
    return {"COMMONS_SANDBOX": program, "COMMONS_SANDBOX_ARGS": "\n".join(args)}


def _sandbox_exec(reads: list[Path], writes: list[Path]) -> list[str]:
    # Paths travel as parameters, so no path is ever spliced into the profile's text.
    params = [f"R{n}={path}" for n, path in enumerate(reads)]
    params += [f"W{n}={path}" for n, path in enumerate(writes)]
    profile = _PROFILE.format(
        reads=" ".join(f'(subpath (param "R{n}"))' for n in range(len(reads))),
        writes=" ".join(f'(subpath (param "W{n}"))' for n in range(len(writes))),
    )
    return [*(part for param in params for part in ("-D", param)), "-p", profile]


def _bubblewrap(reads: list[Path], writes: list[Path]) -> list[str]:
    mounts = sorted(
        [("--ro-bind-try", path) for path in reads] + [("--bind", path) for path in writes],
        key=lambda mount: len(mount[1].parts),  # a folder before what is mounted inside it
    )
    return [
        *("--unshare-all", "--die-with-parent", "--new-session"),
        *("--proc", "/proc", "--dev", "/dev"),
        *(part for flag, path in mounts for part in (flag, str(path), str(path))),
        "--",
    ]


def _readable(system: tuple[str, ...], writes: list[Path]) -> list[Path]:
    """Return what the command may read: the system, the toolchain and its own folders."""
    roots = [Path(path) for path in system]
    toolchain = [path for path in toolchain_dirs() if not _inside(path, roots)]
    return [path for path in dict.fromkeys([*roots, *toolchain, *writes]) if "\n" not in str(path)]


def toolchain_dirs() -> list[Path]:
    """Return PATH's folders and the folders their linked programs live in.

    shortcut: a linked program is taken to live in its target's grandparent (`<prefix>/bin/x`),
    which covers uv's and Homebrew's interpreters, and a virtualenv's `bin` brings the
    virtualenv; widen it if a toolchain needs more. A folder that holds the whole home folder
    is never one.
    """
    home = Path.home().resolve()
    found = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        folder = Path(entry)
        if not folder.is_absolute() or not folder.is_dir():
            continue
        found.append(folder.resolve())
        if (folder.parent / "pyvenv.cfg").is_file():  # a virtualenv's bin brings the virtualenv
            found.append(folder.parent.resolve())
        with suppress(OSError):
            found += [
                program.resolve().parent.parent
                for program in folder.iterdir()
                if program.is_symlink()
            ]
    return [path for path in dict.fromkeys(found) if not home.is_relative_to(path)]


def _inside(path: Path, roots: list[Path]) -> bool:
    return any(path.is_relative_to(root) for root in roots)
