# SPDX-License-Identifier: MIT
"""Package commands in a sandbox: one at a time, each recorded (Conda provisioning, CP-4, CP-11).

The worker copies this file beside the executor, which loads it; it depends only on
the standard library. The executor writes, in its state directory, a wrapper for each
package manager on ``PATH`` (pip, uv, conda, mamba, micromamba) and puts the wrappers
first on ``PATH``, in a directory laid out like the prefix's ``bin``. It also writes a
``sitecustomize`` hook that the environment's Python loads, for the same managers run as
modules: ``python -m pip``, which IPython's ``%pip`` runs, and ``python -m uv``.

A command that may change the environment takes the environment's lock, waiting its
turn, runs as a child of the wrapper, and leaves a record in a journal: who ran it,
the packages' fingerprint before and after, and a lockfile when they changed. Commands
that only read (``pip list``, ``conda info``) run at once, without the lock. The
executor waits while the lock is held before it starts an execution (CP-12), and turns
the journal into the environment's revisions; a change that no record explains is
unmanaged (docs/WORKER.md, "Package commands").

Research code shares the sandbox and can bypass all of this: by running a manager by
its full path, clearing ``PATH`` or ``PYTHONPATH``, or writing the journal itself. The
lock serializes cooperating commands; it is no security boundary.
"""

from __future__ import annotations

import contextlib
import csv
import errno
import fcntl
import hashlib
import ipaddress
import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import stat
import sys
import tempfile
import time
import urllib.parse
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from email.parser import HeaderParser
from pathlib import Path
from typing import Any, Final, NoReturn, cast

OWNER: Final = "SANDBOX_SCIENCE_OWNER"
"""The executor's mark: names the call or kernel that started a process."""
HOLDER: Final = "SANDBOX_SCIENCE_PACKAGE_LOCK"
"""Set for what a package command starts: the process holding the lock, ``pid:start``."""
LOCKFILE_FORMAT: Final = "sandbox-science-lockfile"
LOCKFILE_VERSION: Final = 1
RECORD_VERSION: Final = 2
MAX_ARGUMENTS: Final = 32
MAX_ARGUMENT: Final = 512
MAX_COMMAND: Final = 4096
"""Characters of a command line a record keeps, all arguments together."""
MAX_PACKAGES: Final = 20_000
"""Entries in each section of a lockfile."""
MAX_META_BYTES: Final = 64 * 1024 * 1024
"""The largest ``conda-meta`` record read; their file lists make some large."""
MAX_RECORD_BYTES: Final = 32 * 1024 * 1024
MAX_RECORDS: Final = 256
"""Journal records the executor reads at a time."""
MAX_ANCESTORS: Final = 64
SI_KERNEL: Final = 0x80
"""``si_code`` of a signal the kernel sent, such as a terminal's: the whole process group
gets it, the command too, so the wrapper does not pass it on again."""
PR_SET_PDEATHSIG: Final = 1
LEFTOVER_GRACE: Final = 2.0
"""Seconds a command's own steps get to end after the command did, before its turn ends
them."""
KILL_ROUNDS: Final = 5
KILL_WAIT: Final = 1.0

CHANGING: Final[Mapping[str, frozenset[str]]] = {
    "pip": frozenset({"install", "uninstall"}),
    "uv": frozenset({"install", "uninstall", "sync"}),
    "conda": frozenset({"install", "update", "upgrade", "remove", "uninstall"}),
}
"""Subcommands that change an environment, for each family of package managers."""
MODULES: Final = frozenset({"pip", "uv", "conda"})
"""Package managers that run as ``python -m <module>``."""
DRY_RUN: Final = "--dry-run"
"""The option with which every package manager here only reports what it would change."""
FORWARDED: Final = frozenset(
    {
        signal.SIGHUP,
        signal.SIGINT,
        signal.SIGQUIT,
        signal.SIGTERM,
        signal.SIGUSR1,
        signal.SIGUSR2,
        signal.SIGALRM,
        signal.SIGWINCH,
    }
)
"""Signals a wrapper passes on to its command."""
SUBDIRS: Final = {
    "x86_64": "linux-64",
    "aarch64": "linux-aarch64",
    "arm64": "linux-aarch64",
    "ppc64le": "linux-ppc64le",
    "s390x": "linux-s390x",
}
UPSTREAM_CONDA: Final = "conda.anaconda.org"
UPSTREAM_FILES: Final = "https://files.pythonhosted.org/"
CHANNEL_SCHEMES: Final = frozenset({"http", "https", "file"})
SOURCE_SCHEMES: Final = frozenset(
    {"http", "https", "file"}
    | {f"{vcs}+{scheme}" for vcs in ("git", "hg", "svn", "bzr") for scheme in ("http", "https")}
    | {f"{vcs}+{scheme}" for vcs in ("git", "hg", "svn", "bzr") for scheme in ("ssh", "file")}
)
PYTHONS: Final = ("python", "python3", f"python{sys.version_info[0]}.{sys.version_info[1]}")
"""What gets a stand-in beside the wrappers, for scripts that run the Python next to pip: a
Python started by a link there would take the link's directory for its own."""

# The lockfile's fields, as packages/contracts says them (sandbox_science.contracts.revisions).
_NAME: Final = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._+-]{0,255}")
_VERSION: Final = re.compile(r"[A-Za-z0-9_.+!-]{1,256}")
_BUILD: Final = re.compile(r"[A-Za-z0-9_.+]{1,256}")
_SUBDIR: Final = re.compile(r"[a-z0-9]+(?:-[a-z0-9_]+)?")
_FILE: Final = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._+!-]{0,250}\.(?:conda|tar\.bz2)")
_CHANNEL_NAME: Final = re.compile(
    r"[A-Za-z0-9_][A-Za-z0-9._-]{0,255}(?:/label/[A-Za-z0-9._-]{1,255})?"
)
_URL_TEXT: Final = re.compile(r"[a-z0-9+]+://[!-~]{1,2030}")
_INSTALLER: Final = re.compile(r"[A-Za-z0-9_.+-]{1,64}")
_LICENSE: Final = re.compile(r"[ -~]{1,256}")
_PIP: Final = re.compile(r"pip(?:[0-9]+(?:\.[0-9]+)?)?")
_FINGERPRINT: Final = re.compile(r"[0-9a-f]{32}")
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_TOKEN: Final = re.compile(r"^/t/[^/]+")
_LEGACY_IPV4: Final = re.compile(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+)){0,3}")
"""An IPv4 address as ``inet_aton`` reads it, in decimal, octal or hexadecimal parts."""
# What a command line must not keep: credentials in URLs, and the values of token options.
# Each pattern takes time linear in what it reads, and options are short.
_AUTHORITY_END: Final = re.compile(r"[/?#\s]")
_WORD: Final = re.compile(r"\S+")
_PASSWORD: Final = re.compile(r"[^:]*:(?![0-9]+$)")
"""The start of an authority that is ``user:password``, not ``host:port``."""
_LATE_USERINFO: Final = re.compile(r"@(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?(?=[/?#]|$)")
"""The ``@host`` that ends user information with a ``/``, ``?`` or ``#`` in its password:
a host name or a bracketed IPv6 address, and a port, before a path, a query, a fragment
or the end."""
_PATH_TOKEN: Final = re.compile(r"(://[^/?#\s]*/t/)[^/?#\s]+")
"""anaconda.org's token in a channel's path: ``https://conda.anaconda.org/t/<token>/…``."""
_HOST_TOKEN: Final = re.compile(
    r"(://(?:[^/?#@\s]*@)?(?:dl\.cloudsmith\.io|(?:[A-Za-z0-9-]+\.)*fury\.io)(?::[0-9]+)?/)"
    r"(?!(?:public|basic)/)[^/?#\s]+(?=/[^/?#\s])",
    re.IGNORECASE,
)
"""The token Cloudsmith and Gemfury take as an index URL's first path segment."""
_SECRET_PARAMETER: Final = re.compile(
    r"([?&;][A-Za-z0-9_.-]*(?:token|key|secret|password|passwd|auth|sig|signature)=)[^&;#\s]*",
    re.IGNORECASE,
)
_SECRET_OPTION: Final = re.compile(
    r"--?[A-Za-z0-9_-]*(?:token|password|passwd|secret|api-key|apikey)[A-Za-z0-9_-]*",
    re.IGNORECASE,
)
_MAX_OPTION: Final = 64
_NOTE: Final = re.compile(r"\[… [0-9]{1,10} more arguments\]")
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_UNSAFE: Final = re.compile(r"[\x00-\x20\x7f]")
"""What no URL a lockfile keeps may hold: spaces, line breaks and other controls."""

Message = dict[str, Any]

HOOK: Final = """\
# Written by the Sandbox Science executor, which rewrites it whenever it starts.
# Package managers run as modules (python -m pip, IPython's %pip) take their turn in
# this environment, as they do through its wrappers (docs/WORKER.md).
import sys


def _sandbox_science_turn():
    argv = getattr(sys, "orig_argv", None)
    if not argv or not sys.argv or sys.argv[0] != "-m" or len(argv) < len(sys.argv):
        return
    token = argv[len(argv) - len(sys.argv)]
    module = token[1:].partition("m")[2] if token.startswith("-") else token
    changing = @CHANGING@
    words = set(sys.argv[1:])
    if module not in changing or words.isdisjoint(changing[module]):
        return  # not a package manager, or one that only reads: no turn
    if module == "uv" and "pip" not in words:
        return
    import os

    if os.path.realpath(sys.prefix) != os.path.realpath(@PREFIX@):
        return
    import importlib.util

    spec = importlib.util.spec_from_file_location("_sandbox_science_provisioning", @SCRIPT@)
    if spec is None or spec.loader is None:
        return
    provisioning = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = provisioning
    spec.loader.exec_module(provisioning)
    provisioning.hook(@STATE@, module, list(argv), list(sys.argv[1:]))


def _sandbox_science_next():
    # The environment's own sitecustomize, which this one shadows on sys.path.
    import importlib.machinery
    import importlib.util
    import os

    here = os.path.dirname(os.path.abspath(__file__))
    rest = [entry for entry in sys.path if os.path.abspath(entry or os.curdir) != here]
    spec = importlib.machinery.PathFinder.find_spec("sitecustomize", rest)
    if spec is not None and spec.loader is not None:
        spec.loader.exec_module(importlib.util.module_from_spec(spec))


for _sandbox_science_step in (_sandbox_science_turn, _sandbox_science_next):
    try:
        _sandbox_science_step()
    except Exception as _sandbox_science_error:  # never stop Python from starting
        sys.stderr.write("sandbox-science: %s\\n" % (_sandbox_science_error,))
"""

WRAPPER: Final = """\
#!/bin/sh
# Written by the Sandbox Science executor, which rewrites it before each attempt. A
# package command that may change this environment takes its turn and is recorded;
# any other runs at once (docs/WORKER.md).
for argument do
  case $argument in
    @CHANGING@) exec @PYTHON@ -I -S @SCRIPT@ wrap @STATE@ @TOOL@ @REAL@ "$@" ;;
  esac
done
exec @REAL@ "$@"
"""
"""A wrapper for pip, conda, mamba or micromamba: any changing subcommand among its
arguments takes a turn, as changes_environment says."""

UV_WRAPPER: Final = """\
#!/bin/sh
# Written by the Sandbox Science executor, which rewrites it before each attempt. A
# package command that may change this environment takes its turn and is recorded;
# any other runs at once (docs/WORKER.md).
for argument do
  case $argument in
    pip)
      for word do
        case $word in
          @CHANGING@) exec @PYTHON@ -I -S @SCRIPT@ wrap @STATE@ @TOOL@ @REAL@ "$@" ;;
        esac
      done ;;
  esac
done
exec @REAL@ "$@"
"""
"""uv's wrapper: only its pip interface changes the environment."""

STAND_IN: Final = """\
#!/bin/sh
# Written by the Sandbox Science executor: the environment's own @NAME@, for scripts
# that run the Python beside the package managers (docs/WORKER.md).
exec @REAL@ "$@"
"""


# Commands.


def family(tool: str) -> str | None:
    """The package manager a command name runs: ``pip`` (``pip3``, ``pip3.14``), ``uv`` or
    ``conda`` (also mamba and micromamba); None for anything else."""
    if _PIP.fullmatch(tool):
        return "pip"
    if tool == "uv":
        return "uv"
    if tool in ("conda", "mamba", "micromamba"):
        return "conda"
    return None


def changes_environment(tool: str, args: Sequence[str]) -> bool:
    """Whether a package command may change the environment, and so needs its turn.

    Any argument that names a changing subcommand counts, wherever it stands: an
    option's value that happens to be ``install`` costs a turn, never a missed change.
    uv changes the environment only through its pip interface (``uv pip install``). A dry
    run only reads, as the provisioning tool's resolve step does (CP-7), and runs at once:
    ``install --dry-run`` as the command's first words, where ``--dry-run`` can be no other
    option's value (``pip install --no-binary --dry-run x`` installs).
    """
    kind = family(tool)
    if kind is None:
        return False
    words = set(args)
    if kind == "uv" and "pip" not in words:
        return False
    lead = list(args[1:3] if kind == "uv" else args[:2])
    if lead == ["install", DRY_RUN]:
        return False
    return not words.isdisjoint(CHANGING[kind])


def tool_names() -> tuple[str, ...]:
    """The commands that get a wrapper when they are on ``PATH``."""
    major, minor = sys.version_info[:2]
    return ("pip", f"pip{major}", f"pip{major}.{minor}", "uv", "conda", "mamba", "micromamba")


def redact(argument: str) -> str:
    """An argument without credentials: a URL's user information, the token some indexes
    take in a URL's path, and the values of parameters that name a token, key, secret or
    password become ``***``. Only what records keep is redacted, never what runs."""
    argument = _WORD.sub(lambda word: _without_userinfo(word.group()), argument)
    argument = _PATH_TOKEN.sub(r"\1***", argument)
    argument = _HOST_TOKEN.sub(r"\1***", argument)
    argument = _SECRET_PARAMETER.sub(r"\1***", argument)
    option, equals, _ = argument.partition("=")
    if equals and _secret_option(option):
        return f"{option}=***"
    return argument


def _without_userinfo(word: str) -> str:
    """``word`` with the user information of each URL in it replaced by ``***``: all that
    comes between ``://`` and the last ``@`` before the URL's path. A password with a
    ``/``, ``?`` or ``#`` in it ends the authority early; then user information runs to the
    ``@host`` after it."""
    kept: list[str] = []
    start = 0
    first = True
    while (index := word.find("://", start)) != -1:
        begin = index + 3
        end = _AUTHORITY_END.search(word, begin)
        stop = end.start() if end else len(word)
        at = word.rfind("@", begin, stop)
        if at == -1 and first and end is not None and _PASSWORD.match(word, begin, stop):
            late = _LATE_USERINFO.search(word, stop)
            at = late.start() if late else -1
        first = False
        kept.append(word[start:begin])
        if at != -1:
            kept.append("***")
            start = at
        else:
            start = begin
    kept.append(word[start:])
    return "".join(kept)


def _secret_option(option: str) -> bool:
    return len(option) <= _MAX_OPTION and _SECRET_OPTION.fullmatch(option) is not None


def _cut(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters. A URL whose user information the cut may have
    parted from its ``@`` keeps only its scheme."""
    text = text[:limit]
    index = text.rfind("://")
    if index != -1 and _AUTHORITY_END.search(text, index + 3) is None:
        text = text[: min(index + 3, limit - 3)] + "***"
    return text


def bounded_command(argv: Sequence[str], length: int | None = None) -> list[str]:
    """A command line as records keep it: control characters replaced by ``?``,
    credentials redacted, at most 32 arguments of 512 characters and 4,096 in all, and a
    note for what is left out. What it returns, it returns unchanged. ``length`` is the
    command line's, when ``argv`` is only its start."""
    whole = len(argv) if length is None else max(length, len(argv))
    kept: list[str] = []
    total = 0
    secret_next = False
    for index, argument in enumerate(argv):
        if index >= MAX_ARGUMENTS or total >= MAX_COMMAND:
            rest = whole - index
            kept.append(
                argument
                if rest == 1 and _NOTE.fullmatch(argument)
                else f"[… {rest} more arguments]"
            )
            break
        head = _CONTROL.sub("?", argument[:MAX_COMMAND])  # no pattern reads more than this
        shown = "***" if secret_next else redact(head)
        secret_next = _secret_option(head)
        limit = min(MAX_ARGUMENT, MAX_COMMAND - total)
        if len(shown) > limit or len(head) < len(argument):
            shown = _cut(shown, limit)
        total += len(shown)
        kept.append(shown)
    return kept


# The packages: where they are recorded, their fingerprint and their lockfile.


@dataclass(frozen=True, slots=True)
class Places:
    """Where an environment records its packages: Conda's ``conda-meta``, and pip's
    ``dist-info`` and ``egg-info`` directories in the prefix's and the user's site-packages.

    In a research image's workspace layer, a virtual environment over the image's read-only
    Conda environment (docs/IMAGES.md, "The environment outside the workspace"), the prefix
    is the layer, where runtime installs go, and ``base_conda_meta`` and ``base_site`` are
    the base's places, whose packages the layer's interpreter imports too."""

    conda_meta: str
    site: tuple[str, ...]
    user: str | None = None
    base_conda_meta: str | None = None
    base_site: tuple[str, ...] = ()

    @classmethod
    def here(cls) -> Places:
        """The places of the running interpreter's environment."""
        import site
        import sysconfig

        paths = sysconfig.get_paths()
        user: str | None = None
        with contextlib.suppress(Exception):
            user = site.getusersitepackages()
        site_paths = tuple(dict.fromkeys([paths["purelib"], paths["platlib"]]))
        base = layered_base()
        if base is None:
            return cls(os.path.join(sys.prefix, "conda-meta"), site_paths, user)
        variables = {"base": base, "platbase": sys.base_exec_prefix}
        below = sysconfig.get_paths(vars=variables)
        return cls(
            os.path.join(sys.prefix, "conda-meta"),
            site_paths,
            user,
            os.path.join(base, "conda-meta"),
            tuple(dict.fromkeys([below["purelib"], below["platlib"]])),
        )

    @property
    def base_prefix(self) -> str | None:
        """The base environment under a layer; None for a whole environment."""
        return None if self.base_conda_meta is None else os.path.dirname(self.base_conda_meta)

    def all(self) -> list[str]:
        user = [self.user] if self.user else []
        base = [self.base_conda_meta] if self.base_conda_meta else []
        return list(dict.fromkeys([self.conda_meta, *self.site, *user, *base, *self.base_site]))

    def to_json(self) -> Message:
        return {
            "conda_meta": self.conda_meta,
            "site": list(self.site),
            "user": self.user,
            "base_conda_meta": self.base_conda_meta,
            "base_site": list(self.base_site),
        }

    @classmethod
    def from_json(cls, value: object) -> Places:
        fields = cast(Message, value) if isinstance(value, dict) else {}
        conda_meta, site, user = fields.get("conda_meta"), fields.get("site"), fields.get("user")
        base_meta, base_site = fields.get("base_conda_meta"), fields.get("base_site", [])
        entries = cast(list[object], site) if isinstance(site, list) else []
        below = cast(list[object], base_site) if isinstance(base_site, list) else [None]
        if (
            not isinstance(conda_meta, str)
            or not all(isinstance(item, str) for item in [*entries, *below])
            or not (base_meta is None or isinstance(base_meta, str))
        ):
            raise ValueError("malformed places")
        return cls(
            conda_meta,
            tuple(str(item) for item in entries),
            user if isinstance(user, str) else None,
            base_meta,
            tuple(str(item) for item in below),
        )


def layered_base() -> str | None:
    """The read-only base environment under the running interpreter's workspace layer: a
    virtual environment over a Conda environment's interpreter (docs/IMAGES.md, "The
    environment outside the workspace"). None for a whole environment, such as a workspace
    prefix seeded from an earlier image, or a developer's virtual environment."""
    if sys.prefix == sys.base_prefix or not os.path.isdir(
        os.path.join(sys.base_prefix, "conda-meta")
    ):
        return None
    return sys.base_prefix


def fingerprint(places: Places) -> str:
    """A digest of the packages installed in an environment (W3).

    Conda records each package of the prefix in ``conda-meta``, and pip each
    distribution in a ``.dist-info`` or ``.egg-info`` directory. Installing, removing or
    upgrading one changes the digest. The files the packages own do not count, which
    keeps the scan cheap, and nor do ``conda-meta``'s ``history`` and ``pinned``, which
    record requests: an install that links nothing changes nothing (CP-16).

    Over a base environment the first half is the layer's digest and the second the
    base's identity, by its packages' names, never their files' times. The layer's half
    leaves out the copies of base records it can tell from the layer's own: those with the
    base's time, as an image writes them, or with ``COPY_TIME``. So another base under a
    layer changes only the second half, which the worker tells from a change in the layer
    (prefix_continuity.accept), except where a seed or a restored checkpoint gave the
    image's copies other times: there they count until the layer first moves, and the
    move's report says how the layer read before (``layer_move``).
    """
    if places.base_conda_meta is None:
        return _digest(places)
    return _layer_half(places) + base_identity(places)[:16]


def _layer_half(places: Places, copies: Collection[str] = ()) -> str:
    """The layer's half of the fingerprint; ``copies`` names more records to leave out."""
    layer = Places(places.conda_meta, places.site, places.user)
    return _digest(layer, _base_times(places.base_conda_meta or ""), copies)[:16]


def _digest(
    places: Places, times: Mapping[str, int] | None = None, copies: Collection[str] = ()
) -> str:
    """``fingerprint``'s digest. Over a base, ``times`` holds its records' times: the copies
    of base records are left out, which the base's identity covers and a new base rewrites
    (``rebase_layer``)."""
    digest = hashlib.sha256()
    for place in places.all():
        try:
            with os.scandir(place) as scan:
                entries = sorted((entry.name, entry) for entry in scan)
        except OSError:
            continue
        for name, entry in entries:
            if not name.endswith((".json", ".dist-info", ".egg-info")):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if (
                times is not None
                and place == places.conda_meta
                and (name in copies or info.st_mtime_ns in (times.get(name), COPY_TIME))
            ):
                continue
            line = f"{place}\0{name}\0{info.st_size}\0{info.st_mtime_ns}\n"
            digest.update(line.encode("utf-8", "surrogateescape"))
    return digest.hexdigest()[:32]


_BASE_TIMES: dict[str, dict[str, int]] = {}


def _base_times(conda_meta: str) -> dict[str, int]:
    """Each base record's time, by name, once a process: the base is read-only."""
    if conda_meta not in _BASE_TIMES:
        found: dict[str, int] = {}
        with contextlib.suppress(OSError), os.scandir(conda_meta) as scan:
            for entry in scan:
                if entry.name.endswith(".json"):
                    with contextlib.suppress(OSError):
                        found[entry.name] = entry.stat(follow_symlinks=False).st_mtime_ns
        _BASE_TIMES[conda_meta] = found
    return _BASE_TIMES[conda_meta]


_BASE_IDENTITIES: dict[tuple[str, tuple[str, ...]], str] = {}
"""Each base's identity, once a process: the base is read-only."""


def base_identity(places: Places) -> str:
    """The base's packages, by its Conda records' and distributions' names, which carry their
    versions and builds (images/common/prefix_layout.py, base_identity, says the same)."""
    key = (places.base_conda_meta or "", places.base_site)
    if key in _BASE_IDENTITIES:
        return _BASE_IDENTITIES[key]
    records: list[str] = []
    with contextlib.suppress(OSError), os.scandir(key[0]) as scan:
        records = sorted(entry.name for entry in scan if entry.name.endswith(".json"))
    distributions: set[str] = set()
    for site in places.base_site:
        with contextlib.suppress(OSError), os.scandir(site) as scan:
            distributions |= {
                entry.name for entry in scan if entry.name.endswith((".dist-info", ".egg-info"))
            }
    text = "\n".join(records) + "\0" + "\n".join(sorted(distributions))
    found = hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()
    _BASE_IDENTITIES[key] = found
    return found


def lockfile(places: Places) -> Message:
    """The packages installed in an environment, as the platform's lockfile (CP-18).

    Conda packages are named by channel, subdir, file name and SHA-256; a channel on
    conda.anaconda.org by its name. Distributions pip or uv installed follow, by name and
    version, with the URL and hash of a direct-URL install; those a Conda package
    installed are left out, since the Conda entry stands for them. Every value matches
    the lockfile's patterns: one that does not is left out, and a record whose name,
    version or build cannot be held counts as skipped. The worker names the package
    cache's URLs by their channels and upstream URLs.

    Over a base environment it lists what the layer's interpreter finds: the layer's Conda
    packages, then the base's of every other name (the layer keeps a record of each base
    package, without its files, so the base's appear only where a runtime ``remove`` left
    them in the read-only base); the layer's pip distributions, then the base's not
    shadowed by one of the same name. Revision 0 is the base alone, so what runtime installs
    added is the difference, as for a whole environment.
    """
    conda, owned, skipped = _conda_packages(places.conda_meta)
    layered = places.base_conda_meta is not None
    if places.base_conda_meta is not None:
        # Distributions Conda linked into the layer that no record of the layer owns, left
        # by a transaction that failed or bypassed its turn: they are what imports, so they
        # are listed as they are, and a base record of the same distribution is not.
        orphans = {
            _project(name.rsplit("-", 1)[0])
            for directory in places.site
            for name in _conda_installed(directory)
            if name not in owned
        }
        # A malformed base record is malformed in the layer too, and counted there.
        below, below_owned, _ = _conda_records(places.base_conda_meta)
        names = {item["name"] for item in conda}
        for item, distributions in below:
            if item["name"] in names or {_project(d) for d in distributions} & orphans:
                continue
            conda.append(item)
        owned |= below_owned
    pip: list[Message] = []
    for directory in places.site:
        found, left = _distributions(directory, "prefix", owned, keep_conda=layered)
        pip += found
        skipped += left
    shadowing = {_project(item["name"]) for item in pip}
    for directory in places.base_site:
        found, left = _distributions(directory, "prefix", owned)
        pip += [item for item in found if _project(item["name"]) not in shadowing]
        skipped += left
    if places.user and places.user not in places.site:
        found, left = _distributions(places.user, "user", owned)
        pip += found
        skipped += left
    conda.sort(
        key=lambda item: (item["name"], item["version"], item["build"], item["subdir"] or "")
    )
    pip.sort(key=lambda item: (item["name"].lower(), item["version"], item["location"]))
    return {
        "format": LOCKFILE_FORMAT,
        "version": LOCKFILE_VERSION,
        "python": _matching(platform.python_version(), _VERSION),
        "platform": SUBDIRS.get(platform.machine().lower()),
        "conda": conda[:MAX_PACKAGES],
        "pip": pip[:MAX_PACKAGES],
        "skipped": skipped + max(0, len(conda) - MAX_PACKAGES) + max(0, len(pip) - MAX_PACKAGES),
    }


def _project(name: str) -> str:
    """A distribution's name as pip compares them (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _conda_installed(directory: str) -> list[str]:
    """The distribution directories in ``directory`` whose installer is Conda, by name."""
    found: list[str] = []
    with contextlib.suppress(OSError), os.scandir(directory) as scan:
        for entry in scan:
            if entry.name.endswith(".dist-info") and entry.is_dir(follow_symlinks=False):
                installer = _first_line(os.path.join(entry.path, "INSTALLER"))
                if installer is not None and installer.lower() == "conda":
                    found.append(entry.name.removesuffix(".dist-info"))
    return found


def _conda_packages(directory: str) -> tuple[list[Message], set[str], int]:
    """The lockfile's Conda entries, the pip metadata directories their packages own, and
    how many records were skipped."""
    records, owned, skipped = _conda_records(directory)
    return [package for package, _ in records], owned, skipped


def _conda_records(directory: str) -> tuple[list[tuple[Message, list[str]]], set[str], int]:
    """As ``_conda_packages``, with each entry the projects of the distributions it owns."""
    try:
        with os.scandir(directory) as scan:
            names = sorted(entry.name for entry in scan if entry.name.endswith(".json"))
    except OSError:
        return [], set(), 0
    packages: list[tuple[Message, list[str]]] = []
    owned: set[str] = set()
    skipped = 0
    for name in names[:MAX_PACKAGES]:
        data = read_regular(os.path.join(directory, name), MAX_META_BYTES)
        try:
            record: object = json.loads(data) if data is not None else None
        except (ValueError, RecursionError):
            record = None
        if not isinstance(record, dict):
            skipped += 1
            continue
        fields = cast(Message, record)
        package = conda_package(fields)
        mine: list[str] = []
        files = fields.get("files")
        for path in cast(list[object], files) if isinstance(files, list) else []:
            if isinstance(path, str) and (entry := _site_entry(path)) is not None:
                owned.add(entry)
                if entry.endswith(".dist-info"):
                    mine.append(entry.removesuffix(".dist-info").rsplit("-", 1)[0])
        if package is None:
            skipped += 1
        else:
            packages.append((package, mine))
    return packages, owned, skipped


def _site_entry(path: str) -> str | None:
    """The pip metadata directory a package file belongs to: ``x-1.0.dist-info`` for
    ``lib/python3.14/site-packages/x-1.0.dist-info/METADATA``."""
    segments = path.split("/")
    for index, segment in enumerate(segments[:-1]):
        if segment == "site-packages":
            entry = segments[index + 1]
            return entry if entry.endswith((".dist-info", ".egg-info")) else None
    return None


def conda_package(record: Mapping[str, object]) -> Message | None:
    """A ``conda-meta`` record as a lockfile entry; None if its name, version or build
    cannot be held."""
    name, version = _matching(record.get("name"), _NAME), _matching(record.get("version"), _VERSION)
    build = _matching(record.get("build"), _BUILD) or _matching(record.get("build_string"), _BUILD)
    if name is None or version is None or build is None:
        return None
    url = record.get("url")
    file = record.get("fn")
    channel: object = None
    subdir: object = None
    if isinstance(url, str) and url.count("/") >= 3:
        base, _, last = url.strip().rpartition("/")
        channel, _, subdir = base.rpartition("/")
        file = file or last
    if not channel or not subdir:
        channel, subdir = record.get("channel"), record.get("subdir")
        if isinstance(channel, str) and isinstance(subdir, str) and subdir:
            # conda writes the channel with its subdir: …/conda-forge/linux-64.
            trimmed = channel.strip().rstrip("/")
            if trimmed.endswith("/" + subdir):
                channel = trimmed[: -len(subdir) - 1]
    return {
        "name": name,
        "version": version,
        "build": build,
        "channel": canonical_channel(channel) if isinstance(channel, str) and channel else None,
        "subdir": _matching(subdir, _SUBDIR),
        "file": _matching(file, _FILE),
        "sha256": _hex(record.get("sha256"), 64),
        "md5": _hex(record.get("md5"), 32),
        "license": _matching(record.get("license"), _LICENSE),
    }


def canonical_channel(channel: str, cache: str | None = None) -> str | None:
    """A Conda channel as a lockfile names it; None if it cannot be named safely.

    A channel name stays as it is. ``https://conda.anaconda.org/<channel>`` is
    ``<channel>``, and so is ``<cache>/conda/<channel>`` when ``cache`` is the package
    cache's URL (docs/PACKAGE-CACHE.md, "URL layout"); a channel on any other host keeps
    its URL, without user information, an anaconda.org token, query or fragment, and
    with its host in ASCII (IDNA). A URL that does not parse, or has another scheme,
    gives None.
    """
    value = channel.strip().rstrip("/")
    if _CHANNEL_NAME.fullmatch(value):
        return value
    parsed = _parse(value, CHANNEL_SCHEMES)
    if parsed is None:
        return None
    scheme, netloc, path = parsed
    path = _TOKEN.sub("", path).rstrip("/")
    if scheme == "https" and netloc == UPSTREAM_CONDA and _CHANNEL_NAME.fullmatch(path[1:]):
        return path[1:]
    if cache is not None and (base := _cache_base(cache)) is not None:
        prefix = f"{base}/conda/"
        whole = f"{scheme}://{netloc}{path}"
        if whole.startswith(prefix) and _CHANNEL_NAME.fullmatch(whole[len(prefix) :]):
            return whole[len(prefix) :]
    return _url_text(urllib.parse.urlunsplit((scheme, netloc, path, "", "")))


def canonical_url(url: str, cache: str | None = None) -> tuple[str, str | None] | None:
    """A direct-URL install's source as a lockfile keeps it, with the SHA-256 its URL
    names; None if it cannot be kept safely.

    The URL loses its user information, query and fragment, and its host is in ASCII
    (IDNA). When ``cache`` is the package cache's URL, the cache's PyPI files
    (``<cache>/pypi/files/<project>/<sha256>/<path>``) become their files.pythonhosted.org
    URL, with that SHA-256.
    """
    parsed = _parse(url.strip(), SOURCE_SCHEMES)
    if parsed is None:
        return None
    scheme, netloc, path = parsed
    if cache is not None and (base := _cache_base(cache)) is not None:
        prefix = f"{base}/pypi/files/"
        whole = f"{scheme}://{netloc}{path}"
        if whole.startswith(prefix):
            project, _, rest = whole[len(prefix) :].partition("/")
            sha256, _, file = rest.partition("/")
            if project and _SHA256.fullmatch(sha256) and file:
                upstream = _url_text(UPSTREAM_FILES + file)
                return (upstream, sha256) if upstream is not None else None
    text = _url_text(urllib.parse.urlunsplit((scheme, netloc, path, "", "")))
    return None if text is None else (text, None)


def _parse(value: str, schemes: frozenset[str]) -> tuple[str, str, str] | None:
    """A URL's scheme, ``host[:port]`` without a default port, and path; None if it does
    not parse, has another scheme, or names a host that has no ASCII form."""
    if _UNSAFE.search(value):
        return None  # spaces, line breaks and other controls
    try:
        parts = urllib.parse.urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in schemes:
        return None
    host = parts.hostname or ""
    if scheme == "file" or scheme.endswith("+file"):
        if host not in ("", "localhost"):
            return None
        return scheme, "", parts.path
    if not host:
        return None
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return None
    return scheme, _netloc(canonical_host(host), port, scheme), parts.path


def canonical_host(host: str) -> str:
    """A host as URLs compare it: lower case, without a trailing dot, an IPv6 address
    without brackets, and an IPv4 address in its one spelling (``0x7f.1``,
    ``2130706433`` and ``::ffff:127.0.0.1`` are ``127.0.0.1``)."""
    host = host.lower().rstrip(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if _LEGACY_IPV4.fullmatch(host):
            with contextlib.suppress(OSError):
                return socket.inet_ntoa(socket.inet_aton(host))
        return host
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(address)


def url_host(value: str) -> str | None:
    """The host a URL names, as canonical_host spells it; None for no URL, or no host."""
    try:
        host = urllib.parse.urlsplit(value).hostname
    except ValueError:
        return None
    return canonical_host(host) if host else None


def _cache_base(cache: str) -> str | None:
    """The package cache's URL as canonical_channel compares URLs: no default port, no
    trailing slash."""
    parsed = _parse(cache.strip(), frozenset({"http", "https"}))
    if parsed is None:
        return None
    scheme, netloc, path = parsed
    return f"{scheme}://{netloc}{path.rstrip('/')}"


def _netloc(host: str, port: int | None, scheme: str = "") -> str:
    named = f"[{host}]" if ":" in host else host
    if port is None or (scheme, port) in (("http", 80), ("https", 443)):
        return named
    return f"{named}:{port}"


def _url_text(value: str) -> str | None:
    return value if len(value) <= 2048 and _URL_TEXT.fullmatch(value) else None


def _distributions(
    directory: str, location: str, owned: set[str], *, keep_conda: bool = False
) -> tuple[list[Message], int]:
    """The lockfile's pip entries for one site-packages directory, and how many were
    skipped. ``keep_conda`` lists a distribution Conda installed that no record owns, as a
    layer's orphans are (``lockfile``)."""
    try:
        with os.scandir(directory) as scan:
            names = sorted(
                entry.name for entry in scan if entry.name.endswith((".dist-info", ".egg-info"))
            )
    except OSError:
        return [], 0
    found: list[Message] = []
    skipped = 0
    for name in names[:MAX_PACKAGES]:
        if name in owned:
            continue
        path = os.path.join(directory, name)
        directory_entry = os.path.isdir(path) and not os.path.islink(path)
        installer = _first_line(os.path.join(path, "INSTALLER")) if directory_entry else None
        if installer is not None and installer.lower() == "conda" and not keep_conda:
            continue
        described = _metadata(path, name, directory_entry)
        if described is None:
            skipped += 1
            continue
        project, version, license_text = described
        url, sha256 = _direct_url(path) if directory_entry else (None, None)
        found.append(
            {
                "name": project,
                "version": version,
                "installer": _matching(installer, _INSTALLER),
                "location": location,
                "url": url,
                "sha256": sha256,
                "license": license_text,
            }
        )
    return found, skipped


def _metadata(path: str, name: str, directory: bool) -> tuple[str, str, str | None] | None:
    """A distribution's name and version, from its metadata or else its directory's name."""
    source = path
    if directory:
        source = os.path.join(path, "METADATA" if name.endswith(".dist-info") else "PKG-INFO")
    project = version = None
    data = read_regular(source, 64 * 1024)
    for line in data.decode("utf-8", "replace").splitlines() if data is not None else []:
        if not line.strip():
            break
        key, _, value = line.partition(":")
        if key.lower() == "name" and project is None:
            project = _matching(value, _NAME)
        elif key.lower() == "version" and version is None:
            version = _matching(value, _VERSION)
    if project is None or version is None:
        stem = name.rsplit(".", 1)[0]
        guessed, _, rest = stem.partition("-")
        project = project or _matching(guessed, _NAME)
        version = version or _matching(rest.split("-py", 1)[0], _VERSION)
    return (project, version, _declared_license(data)) if project and version else None


def _declared_license(data: bytes | None) -> str | None:
    """One bounded installed declaration, never license files or executable metadata.

    License-Expression takes precedence even when it cannot be retained. Multiple
    declarations stay unknown rather than inventing a choice or an AND/OR expression.
    Header folding is unfolded; multiline license bodies are not truncated to a claim.
    """
    if data is None or len(data) > 64 * 1024:
        return None
    try:
        metadata = HeaderParser().parsestr(data.decode("utf-8"), headersonly=True)
    except (UnicodeError, ValueError):
        return None
    if metadata.defects:
        return None
    for key in ("License-Expression", "License"):
        values = metadata.get_all(key)
        if values is not None:
            return _license_header(values[0]) if len(values) == 1 else None
    classifiers = [
        value for value in metadata.get_all("Classifier", []) if value.startswith("License ::")
    ]
    return _license_header(classifiers[0]) if len(classifiers) == 1 else None


def _license_header(value: str) -> str | None:
    unfolded = re.sub(r"\r?\n[ \t]+", " ", value).strip(" \t")
    if unfolded.upper() == "UNKNOWN":
        return None
    return unfolded if _LICENSE.fullmatch(unfolded) else None


def _direct_url(path: str) -> tuple[str | None, str | None]:
    """The URL and SHA-256 of a direct-URL install (PEP 610), canonical."""
    data = read_regular(os.path.join(path, "direct_url.json"), 1024 * 1024)
    try:
        decoded: object = json.loads(data) if data is not None else None
    except (ValueError, RecursionError):
        decoded = None
    fields = cast(Message, decoded) if isinstance(decoded, dict) else {}
    raw = fields.get("url")
    kept = canonical_url(raw) if isinstance(raw, str) else None
    archive = fields.get("archive_info")
    info = cast(Message, archive) if isinstance(archive, dict) else {}
    hashes = info.get("hashes")
    sha256 = _hex(cast(Message, hashes).get("sha256"), 64) if isinstance(hashes, dict) else None
    legacy = info.get("hash")
    if sha256 is None and isinstance(legacy, str) and legacy.startswith("sha256="):
        sha256 = _hex(legacy[len("sha256=") :], 64)
    return (kept[0] if kept is not None else None), sha256


def _matching(value: object, pattern: re.Pattern[str]) -> str | None:
    """``value``, stripped, if the whole of it matches ``pattern``."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if pattern.fullmatch(value) else None


def _hex(value: object, length: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value if len(value) == length and all(c in "0123456789abcdef" for c in value) else None


def _first_line(path: str) -> str | None:
    data = read_regular(path, 256)
    if data is None:
        return None
    return data.decode("utf-8", "replace").strip().split("\n", 1)[0] or None


def read_regular(path: str | Path, limit: int) -> bytes | None:
    """Up to ``limit`` bytes of a regular file; None for anything else, or more.

    The file is opened without following a symlink and without waiting, so research
    code cannot stall a read with a FIFO in its place, as the executor's own reads do.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        descriptor = os.open(path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        chunks: list[bytes] = []
        size = 0
        while chunk := os.read(descriptor, min(1 << 20, limit + 1 - size)):
            chunks.append(chunk)
            size += len(chunk)
            if size > limit:
                return None
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(descriptor)


# Processes.


def process_start(pid: int) -> int | None:
    """A process's start time in clock ticks; with its pid, it names the process."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            data = handle.read()
        return int(data[data.rfind(b")") + 2 :].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def _parent(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            data = handle.read()
        return int(data[data.rfind(b")") + 2 :].split()[1])
    except (OSError, IndexError, ValueError):
        return None


def is_ancestor(pid: int, start: int | None) -> bool:
    """Whether the process ``pid``, started at ``start``, is an ancestor of this one."""
    current = os.getppid()
    for _ in range(MAX_ANCESTORS):
        if current <= 1:
            return False
        if current == pid:
            return start is None or process_start(current) == start
        parent = _parent(current)
        if parent is None:
            return False
        current = parent
    return False


def _marker() -> str:
    return f"{os.getpid()}:{process_start(os.getpid()) or 0}"


def holder_pid(marker: str) -> int | None:
    """The pid in a HOLDER mark (``pid:start``); None if it is not one."""
    pid, _, start = marker.partition(":")
    return int(pid) if pid.isdigit() and start.isdigit() else None


def inside_turn() -> bool:
    """Whether this process descends from a package command that holds the lock.

    Such a command's own steps (pip's build isolation running ``python -m pip``, a
    post-link script running pip) run within its turn; waiting for the lock would wait
    for themselves.
    """
    pid, _, start = os.environ.get(HOLDER, "").partition(":")
    if not pid.isdigit() or not start.isdigit():
        return False
    return is_ancestor(int(pid), int(start) or None)


# The state an executor shares with its package commands.


class State:
    """The directory an executor and the package commands it starts share.

    ``lock`` is the environment's lock: a command that may change the environment holds
    it exclusively, and the executor checks it shared. ``journal/`` holds a record of
    each such command, ``holder.json`` names the command holding the lock, and
    ``config.json`` says where the environment records its packages. ``prefix/`` is laid
    out like the environment's prefix, with the wrappers in its ``bin``.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.lock = directory / "lock"
        self.journal = directory / "journal"
        self.holder = directory / "holder.json"
        self.config = directory / "config.json"
        self.mirror = directory / "prefix"
        self.bin = self.mirror / "bin"
        self.hook = directory / "python"

    # The lock.

    def _open_lock(self) -> int:
        flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC
        try:
            return os.open(self.lock, flags, 0o600)
        except FileNotFoundError:  # research code removed the directory: make it again
            self.directory.mkdir(parents=True, exist_ok=True)
            return os.open(self.lock, flags, 0o600)

    def try_lock(self, *, exclusive: bool) -> int | None:
        """The lock, held on the returned descriptor; None while someone holds it exclusively
        (or, for ``exclusive``, at all)."""
        descriptor = self._open_lock()
        try:
            fcntl.flock(descriptor, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            return None
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor

    def lock_within(self, seconds: float, poll: float = 0.05) -> int | None:
        """The lock, held exclusively on the returned descriptor; None if it stays held
        for ``seconds``."""
        deadline = time.monotonic() + seconds
        while (descriptor := self.try_lock(exclusive=True)) is None:
            if time.monotonic() >= deadline:
                return None
            time.sleep(poll)
        return descriptor

    def wait_lock(self) -> int:
        """The lock, held exclusively on the returned descriptor, once it is free."""
        descriptor = self._open_lock()
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor

    def holding(self) -> Message | None:
        """What holds the lock, as its holder wrote it; None if it says nothing."""
        data = read_regular(self.holder, 65536)
        try:
            decoded: object = json.loads(data) if data is not None else None
        except (ValueError, RecursionError):
            return None
        return cast(Message, decoded) if isinstance(decoded, dict) else None

    # The journal.

    def record(self, entry: Message) -> None:
        """Add a package command's record, named so that records sort in the order they ended."""
        name = f"{time.time_ns():020d}-{os.getpid()}.json"
        _replace(self.journal / name, json.dumps(entry, separators=(",", ":")).encode())

    def read_records(self, limit: int = MAX_RECORDS) -> tuple[list[tuple[str, Message]], bool]:
        """Up to ``limit`` records, in the order their commands ended, with their file names,
        and whether that is all of them. They stay in the journal until removed."""
        try:
            with os.scandir(self.journal) as scan:
                names = sorted(entry.name for entry in scan if entry.name.endswith(".json"))
        except OSError:
            return [], True
        records: list[tuple[str, Message]] = []
        for name in names[:limit]:
            data = read_regular(self.journal / name, MAX_RECORD_BYTES)
            try:
                decoded: object = json.loads(data) if data is not None else None
            except (ValueError, RecursionError):
                decoded = None
            # One that is not a record is still taken, so that it cannot stop the rest.
            records.append((name, cast(Message, decoded) if isinstance(decoded, dict) else {}))
        return records, len(names) <= limit

    def remove_records(self, names: Iterable[str]) -> None:
        for name in names:
            with contextlib.suppress(OSError):
                (self.journal / name).unlink()

    def pending(self) -> bool:
        """Unresolved package evidence, without consuming or interpreting any record."""
        try:
            descriptor = self.try_lock(exclusive=False)
            if descriptor is None:
                return True
            try:
                if self.holder.exists() or self.holder.is_symlink():
                    return True
                try:
                    with os.scandir(self.journal) as scan:
                        return next(scan, None) is not None
                except FileNotFoundError:
                    return False
            finally:
                os.close(descriptor)
        except OSError:
            return True

    def clear_journal(self) -> None:
        with contextlib.suppress(OSError), os.scandir(self.journal) as scan:
            for entry in list(scan):
                with contextlib.suppress(OSError):
                    os.unlink(entry.path)

    # Configuration.

    def read_config(self) -> Config:
        data = read_regular(self.config, 1 << 20)
        if data is None:
            raise ValueError(f"no readable {self.config}")
        decoded: object = json.loads(data)
        fields = cast(Message, decoded) if isinstance(decoded, dict) else {}
        python, script, prefix = fields.get("python"), fields.get("script"), fields.get("prefix")
        if not (isinstance(python, str) and isinstance(script, str) and isinstance(prefix, str)):
            raise ValueError(f"malformed {self.config}")
        return Config(python, script, prefix, Places.from_json(fields.get("places")))


@dataclass(frozen=True, slots=True)
class Config:
    """What the executor tells its package commands: its interpreter, this file, the prefix
    and where the prefix records its packages."""

    python: str
    script: str
    prefix: str
    places: Places


def _replace(
    target: Path,
    data: bytes,
    mode: int = 0o644,
    *,
    prefix: str = ".tmp-",
    time_ns: int | None = None,
) -> None:
    """Write a file whole: readers see the old content or the new, never part of it, nor
    the new without its modification time ``time_ns``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=prefix)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        os.chmod(temporary, mode)
        if time_ns is not None:
            os.utime(temporary, ns=(time_ns, time_ns))
        os.replace(temporary, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


# The executor's side: wrappers, the hook, observing changes.


def prepare(state: State, config: Config) -> None:
    """Create the state directory and write the configuration and the hook, unless they are
    there already."""
    for directory in (state.directory, state.journal, state.bin, state.hook):
        directory.mkdir(parents=True, exist_ok=True)
    fields = {
        "python": config.python,
        "script": config.script,
        "prefix": config.prefix,
        "places": config.places.to_json(),
    }
    _update(state.config, json.dumps(fields, indent=1).encode())
    changing = {module: sorted(CHANGING[module]) for module in sorted(MODULES)}
    source = (
        HOOK.replace("@CHANGING@", repr(changing))
        .replace("@PREFIX@", repr(config.prefix))
        .replace("@SCRIPT@", repr(config.script))
        .replace("@STATE@", repr(str(state.directory)))
    )
    _update(state.hook / "sitecustomize.py", source.encode())


def refresh(state: State, config: Config, path: str) -> list[str]:
    """Give each package manager on ``path`` a wrapper, and remove those whose manager is
    gone, so that ``command -v`` tells the truth; return the wrapped names. The rest of
    the state directory is put back too, should research code have removed it."""
    prepare(state, config)
    _mirror(state, Path(config.prefix), config.places.base_prefix)
    wrapped: list[str] = []
    for name in tool_names():
        target = state.bin / name
        real = find(name, path, state.bin)
        kind = family(name)
        if real is None or kind is None:
            with contextlib.suppress(FileNotFoundError):
                target.unlink()
            continue
        template = UV_WRAPPER if kind == "uv" else WRAPPER
        source = (
            template.replace("@CHANGING@", "|".join(sorted(CHANGING[kind])))
            .replace("@PYTHON@", shlex.quote(config.python))
            .replace("@SCRIPT@", shlex.quote(config.script))
            .replace("@STATE@", shlex.quote(str(state.directory)))
            .replace("@TOOL@", shlex.quote(name))
            .replace("@REAL@", shlex.quote(real))
        )
        _update(target, source.encode(), 0o755)
        wrapped.append(name)
    return wrapped


def _mirror(state: State, prefix: Path, base: str | None = None) -> None:
    """Lay the prefix out around the wrappers, so that what scripts look for beside a
    package manager, or beside its Python, is there: ``$(dirname "$(command -v
    conda)")/../etc/profile.d/conda.sh``, ``$(dirname "$(command -v pip)")/python`` and
    ``$(dirname "$(command -v python)")/jupyter``. Every entry of the prefix but ``bin`` is
    a link, and so is every program in its ``bin`` but the package managers, which have
    wrappers, and the Pythons, which have stand-ins that run the prefix's own. A link
    whose target is gone goes too. Under a workspace layer, ``base``'s entries and programs
    that the layer lacks are linked from the base."""
    places = [prefix] if base is None else [prefix, Path(base)]
    entries: dict[str, Path] = {}
    programs: dict[str, Path] = {}
    skipped = {*tool_names(), *PYTHONS}
    for place in reversed(places):  # the layer's last, so that they win
        with contextlib.suppress(OSError), os.scandir(place) as scan:
            entries |= {entry.name: place / entry.name for entry in scan if entry.name != "bin"}
        with contextlib.suppress(OSError), os.scandir(place / "bin") as scan:
            programs |= {
                entry.name: place / "bin" / entry.name
                for entry in scan
                if entry.name not in skipped
            }
    for directory in (state.mirror, state.bin):
        with contextlib.suppress(OSError), os.scandir(directory) as scan:
            for entry in list(scan):
                if entry.is_symlink() and not os.path.exists(entry.path):
                    with contextlib.suppress(OSError):
                        os.unlink(entry.path)
    for name, target in entries.items():
        _link(state.mirror / name, target)
    for name, target in programs.items():
        _link(state.bin / name, target)
    for name in PYTHONS:
        real = prefix / "bin" / name
        if real.is_file() and os.access(real, os.X_OK):
            source = STAND_IN.replace("@NAME@", name).replace("@REAL@", shlex.quote(str(real)))
            _update(state.bin / name, source.encode(), 0o755)
        else:
            with contextlib.suppress(FileNotFoundError):
                (state.bin / name).unlink()


# The layer over a base (images/common/prefix_layout.py writes it; a test keeps the two in step).

SLIM: Final = ("files", "paths_data")
BASE_RECORD: Final = "sandbox_science"
"""The key that marks a base package's record in the layer (prefix_layout.BASE_RECORD)."""
LAYER_MARKER: Final = ".sandbox-science-layer"
"""Names the base the layer is over: ``version``, ``base``, ``revision`` and ``identity``, as
the image writes them, and which a move brings to the base it moved the layer onto. A move
adds ``moving`` until it ends, and ``moved``: ``before``, the layer's halves of the fingerprint
as moves found them; ``own``, its half once the move ended; ``notes``."""
COPY_TIME: Final = 978_307_200 * 10**9
"""The time (2001-01-01 UTC, in nanoseconds) of every copy of a base record written here: the
fingerprint knows a copy by it over any base. The base's own time would do so only until the
next image, whose records have other times even when its packages are the same."""
MOVE_FILES: Final = ".sandbox-science-move-"
"""How a file's name begins until it is renamed into place in the layer. A start that was
killed leaves one at most, which the next move removes. Whatever research code has put where
the move writes is cleared there, the directories its paths lead through included (``_clear``,
``_write_through``, ``_as_directory``, and ``_lock_again`` for the lock outside the layer).
The workspace owns that tree, so what it leaves cannot all be cleared: permissions taken off a
directory the move writes into, and shapes nobody has thought of yet, remain. Such a move ends
naming the path it could not use, and a layer that stays over its old base is held with that
reason rather than run on the old base's records (``rebase_layer``,
prefix_continuity.accept)."""
MAX_LAYER_NOTES: Final = 16
MAX_LAYER_NOTES_BYTES: Final = 2560
"""Of the marker, which the layout check reads up to 4096 bytes (workspace_prefix.py)."""
MAX_LAYER_HALVES: Final = 8


def _listed(value: object) -> list[str]:
    """A record's list of strings; empty for anything else, which research code may leave."""
    return [str(item) for item in cast(list[object], value)] if isinstance(value, list) else []


def _script(path: Path) -> bool:
    """A text file with a shebang, which the layer holds a copy of."""
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as stream:
        return stream.read(2) == b"#!"


def _layer_entry(base: Path, relative: str) -> bool:
    """Whether the layer has its own entry for the base's file ``relative``: each program in
    ``bin``, and each shared library at the top of ``lib``."""
    folder, _, name = relative.partition("/")
    if not name or "/" in name:
        return False
    if folder == "bin":
        return True
    path = base / relative
    return folder == "lib" and ".so" in name and (path.is_symlink() or not path.is_dir())


def slim_record(base: Path, record: Mapping[str, object]) -> dict[str, object]:
    """A base package's record in the layer: its files are the layer's entries for it."""
    own = [relative for relative in _listed(record.get("files")) if _layer_entry(base, relative)]
    kept = {key: value for key, value in record.items() if key not in SLIM}
    return kept | {"files": own, BASE_RECORD: "base"}


def repair_layer(layer: Path, base: Path) -> list[str]:
    """Give the layer back the record, and the entries, of each base package it has no
    record of; return their names.

    A Conda transaction that replaces a base package removes the layer's record and
    entries first; when it fails afterwards, micromamba cannot put the old package back,
    whose files it never had. The base still holds that package, so the record says so
    again, and the package fingerprint leaves it out as before. Package commands run this
    after a failed command only. A package whose distribution Conda left in the layer
    without a record is left to the lockfile, which lists that distribution as it is.
    """
    meta = layer / "conda-meta"
    present: set[str] = set()
    with os.scandir(meta) as scan:
        for entry in scan:
            if entry.name.endswith(".json"):
                present.add(entry.name.removesuffix(".json").rsplit("-", 2)[0])
    orphans = _conda_projects(layer)
    restored: list[str] = []
    with os.scandir(base / "conda-meta") as scan:
        missing = sorted(
            entry.name
            for entry in scan
            if entry.name.endswith(".json")
            and entry.name.removesuffix(".json").rsplit("-", 2)[0] not in present
        )
    for name in missing:
        record = _record_file(base / "conda-meta" / name)
        if record is None or _projects(record) & orphans:
            continue
        slim = slim_record(base, record)
        for relative in _listed(slim["files"]):
            if not os.path.lexists(layer / relative):
                _make_entry(base, layer, relative)
        _write_copy(layer, name, slim)
        restored.append(str(record.get("name", name)))
    return restored


def _conda_projects(layer: Path, owned: Collection[str] = ()) -> set[str]:
    """The projects of the distributions Conda installed in the layer, but for those named in
    ``owned``."""
    return {
        _project(name.rsplit("-", 1)[0])
        for site in layer.glob("lib/python3*/site-packages")
        for name in _conda_installed(str(site))
        if f"{name}.dist-info" not in owned
    }


def _projects(record: Mapping[str, object]) -> set[str]:
    """The projects of the distributions a Conda package holds, by its record's files."""
    entries = (_site_entry(path) for path in _listed(record.get("files")))
    return {
        _project(entry.removesuffix(".dist-info").rsplit("-", 1)[0])
        for entry in entries
        if entry is not None and entry.endswith(".dist-info")
    }


def _has_entry(base: Path, layer: Path, relative: str) -> bool:
    """Whether the layer's ``relative`` is its entry for the base's: the link, or a copy of
    the script. Of a copy's mode only its execute bit counts: a seed may change the rest."""
    source, target = base / relative, layer / relative
    if not _script(source):
        return target.is_symlink() and os.readlink(target) == str(source)
    return (
        _script(target)
        and target.stat().st_size == source.stat().st_size
        and target.read_bytes() == source.read_bytes()
        and os.access(target, os.X_OK) == os.access(source, os.X_OK)
    )


def _clear(target: Path) -> None:
    """Remove a directory at ``target``, with whatever it holds, so that a write through that
    path replaces what is there.

    Everything else stays: a regular file, a link, a socket, a FIFO or a device is replaced
    whole by ``os.replace``, or removed by ``os.unlink``, in one step. A directory is not, and
    research code writes the layer, so one it leaves in the way of a name the move writes
    would otherwise stop every later move for good; one it made unwritable is given its
    permissions back and removed (``_clear_again``), and one it made unreadable gets them back
    for the next start. What cannot be cleared raises here, naming the path (``_clear_named``
    names it on the releases whose ``rmtree`` does not), instead of
    reaching the write as an error about something else: a start reports it and the environment
    is held for it (``rebase_layer``).
    """
    if target.is_symlink() or not target.is_dir():
        return
    shutil.rmtree(target, onexc=_clear_named)


def _clear_named(step: Callable[..., object], path: str, error: BaseException) -> None:
    """``_clear_again`` with the failing path named in whatever it raises.

    ``shutil.rmtree`` takes a directory's entries through its descriptor, so the error of an
    entry it cannot remove names that entry alone -- ``'held'``, not the path it is at -- and a
    start would report a name that says nothing of where it is. CPython names the path itself
    from 3.13 (``shutil._rmtree_safe_fd``) and 3.12 does so only where the tree's own root
    failed, so this names it on every release the platform is tested on. The path ``rmtree``
    passes here is the full one on all of them.
    """
    try:
        _clear_again(step, path, error)
    except OSError as raised:
        if not os.path.isabs(str(raised.filename or "")):
            raised.filename = path
        raise


def _clear_again(step: Callable[..., object], path: str, error: BaseException) -> None:
    """``shutil.rmtree``'s second try at ``path``: a directory research code took the
    permissions from keeps its entries, and the move is about to write there anyway, so give
    the permissions back and take the step that failed again. Anything that is not about
    permissions is raised as it is, with no step taken again.

    Removing an entry needs the permissions of the directory holding it, so the parent is given
    them back too. Where the tree's own root is what failed, that parent is outside the tree --
    the layer's ``bin``, ``lib`` or ``conda-meta``, which the move writes into anyway, or, for a
    directory at the lock path, the workspace's own root, which is the one place above the layer
    this reaches. Either is a directory the workspace's own user could chmod itself."""
    if not isinstance(error, PermissionError):
        raise error
    for name in (path, os.path.dirname(path)):
        with contextlib.suppress(OSError):
            if stat.S_ISDIR(os.lstat(name).st_mode):
                os.chmod(name, stat.S_IMODE(os.lstat(name).st_mode) | stat.S_IRWXU)
    try:
        step(path)
    except TypeError:
        # Walking into a directory takes flags that a path alone cannot supply, so that step
        # cannot be taken again here: a directory research code left unreadable ends the
        # clearing instead. It ends with the permission error, which names the path and which
        # the start reports (executor.rebase takes OSError and ValueError, never a TypeError),
        # and the permissions given back above let the start after it remove the tree.
        raise error from None


def _as_directory(target: Path, root: Path) -> None:
    """Make ``target`` a directory, in place of a file, a link that leads nowhere or another
    node research code left there: the layer's ``site-packages``, which its Python needs and
    which a move must find. A link to a directory stays, as ``mkdir`` takes one.

    Every directory the path leads through below ``root`` is made the same way, since a file or
    a dangling link at ``lib`` or ``lib/python3.N`` stops the move exactly as one at the leaf
    does. ``root`` itself and everything above it is left alone: the layer is the platform's to
    lay out, the workspace around it is not. What still cannot be made a directory raises from
    ``mkdir``, naming the path."""
    if target.is_dir():
        return
    for place in (*reversed(target.parents), target):
        if place.is_dir() or root not in place.parents:
            continue
        with contextlib.suppress(OSError):
            os.unlink(place)
    target.mkdir(parents=True, exist_ok=True)


@contextlib.contextmanager
def _writing(target: Path) -> Generator[None]:
    """Name ``target``, the file the move was writing, where a write fails on the temporary of
    the move's own name it writes it as: that name says nothing of why, and where the directory
    holding it is what research code shut, it names a path that does not exist at all. A start
    reports this and an operator acts on it (``rebase_layer``).

    Only then. The failing name is the temporary where ``exc.filename`` is it (a write or a
    rename of it) or ``exc.filename2`` is (a link made to it). Every other failure is raised as
    it is, since it already names what it was about: the file or the directory in the way, which
    the temporary's path under it would misname."""
    try:
        yield
    except OSError as exc:
        names = [name for name in (exc.filename, exc.filename2) if isinstance(name, str)]
        if not any(MOVE_FILES in os.path.basename(name) for name in names):
            raise
        raise type(exc)(exc.errno, exc.strerror, str(target)) from exc


def _write_through(
    target: Path, data: bytes, mode: int = 0o644, *, time_ns: int | None = None
) -> None:
    """Write one of the move's files whole, in place of whatever stands at ``target``."""
    _clear(target)
    with _writing(target):
        _replace(target, data, mode, prefix=MOVE_FILES, time_ns=time_ns)


def _make_entry(base: Path, layer: Path, relative: str) -> None:
    """The layer's entry for the base's ``relative``, whole or not at all, in place of what
    is there: a copy of a script, else a link. The entry's own directories come first, since
    a file or a dangling link at ``bin`` or ``lib`` would stop the write as surely as one at
    the entry itself.

    A link is the greater part of what a move writes -- 184 of the 212 entries a minimal
    layer holds in ``bin`` and ``lib``, 1,128 of crypto-base's 1,295 -- so both branches name
    the entry, not the temporary."""
    source, target = base / relative, layer / relative
    _as_directory(target.parent, layer)
    with _writing(target):
        if _script(source):
            mode = stat.S_IMODE(source.stat().st_mode)
            _write_through(target, source.read_bytes(), mode)
            return
        temporary = target.with_name(MOVE_FILES + target.name)
        _clear(temporary)
        _clear(target)
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()
        temporary.symlink_to(source)
        os.replace(temporary, target)


def _write_copy(layer: Path, name: str, slim: Mapping[str, object]) -> None:
    """The layer's copy ``slim`` of the base record ``name``, with ``COPY_TIME``."""
    data = (json.dumps(slim) + "\n").encode()
    target = layer / "conda-meta" / name
    if read_regular(target, len(data)) != data or target.stat().st_mtime_ns != COPY_TIME:
        _write_through(target, data, time_ns=COPY_TIME)


def _record_file(path: Path) -> Message | None:
    data = read_regular(path, MAX_META_BYTES)
    try:
        record: object = json.loads(data) if data is not None else None
    except (ValueError, RecursionError):
        return None
    return cast(Message, record) if isinstance(record, dict) else None


LAYER_LOCK_WAIT: Final = 60.0
"""Seconds a starter waits for another to finish moving the layer onto a new base."""

NOT_THE_LOCK: Final = frozenset({errno.EISDIR, errno.ELOOP, errno.ENXIO})
"""Why opening the layer's lock path fails when research code has put a directory, a link or
a socket there instead of the lock (``layer_lock``)."""


class LayerLockError(OSError):
    """Another process kept the layer's lock for the whole wait."""


def _lock_again(path: Path, error: OSError) -> bool:
    """Make the layer's lock path openable again after ``error``, and say whether it could be.
    A directory, a link or a socket research code left there is cleared away; permissions it
    took from the file are given back instead, which keeps the inode another starter may hold.
    Anything else is for the caller to raise, a workspace directory the lock cannot be created
    in included: the directory above the lock is the workspace's, not the layer, so the move
    ends naming that path and the environment is held for it (``rebase_layer``)."""
    if error.errno in NOT_THE_LOCK:
        if path.is_dir() and not path.is_symlink():
            _clear(path)
        else:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
        return True
    if error.errno == errno.EACCES:
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
            return True
    return False


@contextlib.contextmanager
def layer_lock(
    layer: Path, *, wait: float = LAYER_LOCK_WAIT, poll: float = 0.05
) -> Generator[None]:
    """Hold the exclusive lock on moving ``layer`` to a new base, waiting up to ``wait`` seconds.

    The lock is a file beside the layer's directory (``<name>.lock``), on the workspace's
    own file system, where ``flock`` holds between processes, so two executors started on
    the same workspace, such as after a restart, take turns. The images reach the layer
    through a link in a directory nobody can write (``/opt/sandbox-science``), so the lock
    is the one place that follows it. Research code can delete the file; the holder checks
    after locking that the file is still the one it holds, and locks the new one if not.
    Raises ``LayerLockError`` when the wait ends.

    Research code can also put something else at that path, which cannot be opened as the
    lock: a directory, a link (never followed, ``O_NOFOLLOW``) or a socket. That is cleared
    and the lock made afresh, since a workspace must not be able to stop every later move,
    and the lock is this one's only path outside the layer, where no sweep reaches. What
    that trusts is only that nothing in the workspace keeps anything of its own at the
    platform's lock path: the file's content is never read, and two starters are not kept
    apart by the lock alone -- research code can already part them by deleting it, which is
    why the move writes every file whole and the next start finishes it. What cannot be
    cleared is raised as it is, naming the path.
    """
    directory = Path(os.path.realpath(layer))
    path = directory.with_name(f"{directory.name}.lock")
    deadline = time.monotonic() + wait
    flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW
    cleared = False
    while True:
        try:
            descriptor = os.open(path, flags, 0o600)
        except OSError as exc:
            # What is not the lock is cleared once however short the wait, then while it lasts.
            if (cleared and time.monotonic() >= deadline) or not _lock_again(path, exc):
                raise
            cleared = True
            time.sleep(poll)
            continue
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LayerLockError(
                        f"another process has been moving {layer} onto a new base for more than"
                        f" {wait:g} s; try again when it has finished (lock {path})"
                    ) from None
                time.sleep(poll)
                continue
            try:
                held = os.stat(path).st_ino == os.fstat(descriptor).st_ino
            except FileNotFoundError:
                held = False
            if not held:
                continue
            yield
            return
        finally:
            os.close(descriptor)  # closing it releases the lock


def over_another_base(layer: Path, identity: str) -> bool:
    """Whether the layer's marker names a base other than ``identity``, or says that a move
    began and did not end, which can leave the layer over neither."""
    marker = _record_file(layer / LAYER_MARKER)
    return marker is not None and (
        marker.get("identity") != identity or marker.get("moving") is True
    )


def rebase_layer(
    places: Places, identity: str, revision: str, *, wait: float = LAYER_LOCK_WAIT
) -> bool:
    """Move the layer onto the image's base, whose identity is ``identity``; return whether
    it moved, which it does not when it is over this base already.

    Starters take turns (``layer_lock``): one that waited finds the layer moved. A lock held
    for longer than ``wait`` seconds raises ``LayerLockError``.

    A retained workspace under a rebuilt image keeps its layer, whose copies of the base's
    records, links and copied scripts are the old base's. They become the new base's, for
    every base package the layer has not replaced itself: a package installed in the layer,
    by Conda, pip or uv, keeps its record and files, and what the new base has in ``bin``
    and ``lib`` for a package Conda replaced stays out. Entries of packages the new base
    dropped go, links into the base that no longer resolve too; the pins become the new
    base's and Python's; the marker names the new base, and holds what ``layer_move``
    reports. A file in ``bin`` or ``lib`` that no record of the layer's own claims is the
    layer's: research code's own program, and the layer's copy of a script that only a base
    distribution's ``RECORD`` names (g6k's, in crypto-base). It stays as it is, and the move
    notes that this image's file of that name is not what runs.

    A start can be killed at any moment of this, and the next one finishes it. Nothing the
    new base still has is ever missing, the interpreter's link above all, which starts the
    next executor; each file is replaced whole; the old records go after the entries only
    they name, and the new ones come before theirs; and the marker says that a move began
    until it ends, so that the next start works through the layer again even when the image
    went back to the old base meanwhile. The layer's paths are used as given, never
    resolved: the fingerprint counts them.

    Research code writes the layer, and what it leaves where the move must write is cleared
    there: a record's path, the pins, the marker, an entry in ``bin`` or ``lib``, the layer's
    ``site-packages``, the directories each of those paths leads through, and the lock beside
    the layer, which is outside it (``_clear``, ``_as_directory``, ``_lock_again``). That is as
    far as clearing goes. The workspace owns the layer, so it can always leave something no
    clearing reaches -- the permissions taken off a directory the move writes into, among the
    shapes known today -- and a move is never claimed to be beyond that. What it cannot use
    raises as itself, naming the path: the start reports that the layer stays over its old base
    (executor.rebase) and the worker holds the environment with that reason, instead of
    reporting as settled on this image's base a layer whose move is unfinished
    (prefix_continuity.accept). Which records such a layer holds depends on how far the move
    got: a failure at its last step, the notes, leaves this image's, and one before any record
    is written leaves an older image's. The way out of the hold keeps the workspace: clear what
    the reason names, and a later start moves the layer and ends the hold. Putting the image the
    layer is on back does not end it where the move had begun. ``_begin_move`` writes ``moving``
    as the move's first step, and a marker that says so is over another base whatever image it
    runs under (``over_another_base``), so the start under the old image moves the layer again
    and ends on the same path. A failure at any step before that marker leaves no marker at all:
    the environment's package lock and the layer's own lock, taken before any of this; the
    base's records, read before the layer's; the directories the move's paths lead through, made
    again at the top of ``_move_layer``; the sweep of what a killed start left at the move's own
    names; and the write of the marker itself, which is inside the layer like every other write
    and is where a shut layer root ends the move. There is nothing to retry then: the old image
    leaves the layer over the base it names with no move due, and the hold ends at that start.
    """
    layer = Path(places.conda_meta).parent
    if places.base_prefix is None or not over_another_base(layer, identity):
        return False
    with layer_lock(layer, wait=wait):
        if not over_another_base(layer, identity):
            return False
        _move_layer(places, layer, Path(places.base_prefix), identity, revision)
        return True


def _move_layer(places: Places, layer: Path, base: Path, identity: str, revision: str) -> None:
    """``rebase_layer``'s work, under the layer's lock."""
    records = {path.name: _record_file(path) for path in (base / "conda-meta").glob("*.json")}
    below = {name: record for name, record in sorted(records.items()) if record is not None}
    if not below:
        raise OSError(errno.ENOENT, "no package records", str(base / "conda-meta"))
    meta = layer / "conda-meta"
    for folder in (meta, layer / "bin", layer / "lib"):
        # The directories every path the move writes leads through: the records and the pins
        # lead through conda-meta, the entries through bin and lib, and a regular file, a link
        # to nowhere or a FIFO at any of them stops every write below it rather than the one.
        # An entry's own directories are made again where it is written (``_make_entry``);
        # these are made here, since nothing else reaches conda-meta.
        _as_directory(folder, layer)
    for folder in (layer, meta, layer / "bin", layer / "lib"):
        # NotADirectoryError beside it: research code can put a file where one of these
        # belongs, and the write path makes it a directory again (``_as_directory``).
        with contextlib.suppress(FileNotFoundError, NotADirectoryError), os.scandir(folder) as scan:
            for entry in list(scan):
                # What a killed start left, and what research code made of such a name. This
                # is housekeeping: a leftover the move writes through is cleared again where
                # it is written (``_write_through``, ``_make_entry``), so one it does not
                # need never stops it.
                if entry.name.startswith(MOVE_FILES):
                    with contextlib.suppress(OSError):
                        if entry.is_dir(follow_symlinks=False):
                            _clear(Path(entry.path))
                        else:
                            os.unlink(entry.path)
    own: dict[str, Message] = {}
    copies: dict[str, Message] = {}
    for path in sorted(meta.glob("*.json")):
        record = _record_file(path)
        if record is None:
            continue
        if record.get(BASE_RECORD) == "base":
            copies[path.name] = record
        else:
            own[str(record.get("name"))] = record
    marker = _begin_move(places, layer, copies)

    slims = {name: slim_record(base, record) for name, record in below.items()}
    installed = [relative for record in own.values() for relative in _listed(record.get("files"))]
    owned = {entry for relative in installed if (entry := _site_entry(relative)) is not None}
    # Base packages the layer has its own of: replaced by Conda, or left without a record by
    # a transaction that failed (repair_layer).
    orphans = _conda_projects(layer, owned)
    replaced = {
        name
        for name, record in below.items()
        if str(record.get("name")) in own or _projects(record) & orphans
    }
    entries: set[str] = set()
    for folder in ("bin", "lib"):
        with os.scandir(base / folder) as scan:
            relatives = [f"{folder}/{entry.name}" for entry in scan]
        entries |= {relative for relative in relatives if _layer_entry(base, relative)}
    out: set[str] = set()
    kept: set[str] = set()
    for name, slim in slims.items():
        (out if name in replaced else kept).update(_listed(slim["files"]))
    entries -= out - kept

    # What stays the layer's: its packages' files, and everything no record of the layer's own
    # claims, which is what research code put there by hand, as long as it is not a link into
    # the base. The base's own RECORD files say what the base holds, never what the layer's
    # entry of that name is: a copy the layer has for a base distribution's script is claimed
    # by nothing in the layer, so it stays, and the move says that it stays over the base's.
    # An entry a copy does claim follows that package whatever stands there, a directory
    # included -- a directory at such a path kept the entry out of every later move before this
    # -- unless a record of the layer's own claims it too, which only an install in the layer
    # writes and which the notes then carry (``claimed``, below).
    pip = _pip_files(layer)
    theirs = {*installed, *pip}
    known: dict[str, str] = {}
    for name, record in copies.items():
        for relative in _listed(record.get("files")):
            known.setdefault(relative, name)
    # A package this image has as the layer's copy of its record names it, build and all: the
    # base's file for it is the one that copy was written from, so an entry that differs from
    # it now was changed in the layer, and the move says that the change is gone. Of a package
    # the image changed nothing can be said, since the base's old file went with it.
    unchanged = {name for name in copies if name in below}
    missing: list[str] = []
    shadowing: list[str] = []
    changed: list[str] = []
    claimed: list[str] = []
    for relative in sorted(entries - theirs):
        target = layer / relative
        if _has_entry(base, layer, relative):
            continue
        linked = target.is_symlink() and os.readlink(target).startswith(f"{base}/")
        here = os.path.lexists(target) and not linked
        if here and relative not in known:
            theirs.add(relative)
            shadowing.append(relative)
        else:
            if here and known.get(relative) in unchanged:
                changed.append(relative)
            missing.append(relative)
    # A ``RECORD`` in the layer's own site-packages claims an entry too, whether or not a copy
    # of a base record claims it as well: what pip or uv installed there is the layer's and
    # stays, so this image's file of that name is not what runs either. A genuine install is
    # what this is for, and the layer is research code's to write, so the entry stays whoever
    # wrote the RECORD -- but it is never silent about it, and a RECORD naming an entry no base
    # record claims (g6k's scripts, in crypto-base) buys no silence either: the loop above
    # passes over it because the RECORD put it in ``theirs``, so it is noted here. An entry a
    # Conda record of the layer's own already accounts for is left out, since the package it
    # installed is noted by name (``_move_notes``) and one fact earns one note. A link into the
    # base is left out as the loop above leaves it out: nothing of the layer's own is there, and
    # one that no longer resolves is unlinked by the sweep below, so a note that it stays would
    # outlive the entry itself.
    for relative in sorted((pip & entries) - set(installed)):
        target = layer / relative
        linked = target.is_symlink() and os.readlink(target).startswith(f"{base}/")
        if not _has_entry(base, layer, relative) and os.path.lexists(target) and not linked:
            claimed.append(relative)

    for relative in sorted(known.keys() - entries - theirs):
        target = layer / relative
        if _layer_entry(layer, relative) and (target.is_symlink() or target.is_file()):
            target.unlink()
    for folder in ("bin", "lib"):
        with (
            contextlib.suppress(FileNotFoundError, NotADirectoryError),
            os.scandir(layer / folder) as scan,
        ):
            for entry in list(scan):
                if (
                    entry.is_symlink()
                    and os.readlink(entry.path).startswith(f"{base}/")
                    and not os.path.exists(entry.path)
                ):
                    os.unlink(entry.path)
    old: dict[str, set[str]] = {}
    for name, record in copies.items():
        old.setdefault(str(record.get("name")), set()).add(name)
    for name, slim in slims.items():
        if name in replaced:
            continue
        files = [relative for relative in _listed(slim["files"]) if relative not in theirs]
        _write_copy(layer, name, {**slim, "files": files})
        for stale in old.pop(str(slim.get("name")), set()) - {name}:
            (meta / stale).unlink()
    for stale in sorted(name for names in old.values() for name in names):
        (meta / stale).unlink()
    for relative in missing:
        _make_entry(base, layer, relative)

    empty: Message = {}
    python = next((record for record in below.values() if record.get("name") == "python"), empty)
    pinned = read_regular(base / "conda-meta" / "pinned", MAX_META_BYTES) or b""
    pins = pinned.decode("utf-8", "replace").splitlines()
    if python:
        pins.append(f"python=={python.get('version')}={python.get('build')}")
    _write_through(meta / "pinned", "".join(f"{pin}\n" for pin in pins).encode())
    config = read_regular(layer / "pyvenv.cfg", MAX_META_BYTES)
    if config is not None and python:
        version = f"version = {python.get('version')}".encode()
        config = re.sub(rb"(?m)^version *=.*$", lambda _: version, config)
        _write_through(layer / "pyvenv.cfg", config)
    for site in places.site:
        _as_directory(Path(site), layer)
    moved = cast(Message, marker["moved"])
    marker |= {
        "revision": revision,
        "identity": identity,
        "moved": {
            **moved,
            # The half as the layer reads now that the move has written every record: what
            # _begin_move computed left out the copies by name, and a record no reader can
            # parse is in neither that set nor this one (``layer_move`` compares them).
            "own": _layer_half(places),
            "notes": _move_notes(
                places, own, owned, list(below.values()), shadowing, changed, claimed
            ),
        },
    }
    del marker["moving"]
    _write_marker(layer, marker)


def _begin_move(places: Places, layer: Path, copies: Collection[str]) -> Message:
    """Say in the marker that a move began, and how the layer reads before it, then give the
    copies ``COPY_TIME``: the layer's half of the fingerprint is its own packages' from here
    on, however the move goes. The halves of moves before this one stay as long as those
    packages are the same, for a worker that never heard of them.

    The ``own`` written here is provisional: the end of the move writes the half the layer
    reads then, which is the one every later start compares against."""
    marker = _record_file(layer / LAYER_MARKER) or {}
    moved = marker.get("moved")
    last = cast(Message, moved) if isinstance(moved, dict) else {}
    own = _layer_half(places, copies)
    before = _listed(last.get("before")) if last.get("own") == own else []
    before = list(dict.fromkeys([*before, _layer_half(places)]))[-MAX_LAYER_HALVES:]
    marker |= {"moving": True, "moved": {"before": before, "own": own}}
    _write_marker(layer, marker)
    for name in copies:
        os.utime(layer / "conda-meta" / name, ns=(COPY_TIME, COPY_TIME), follow_symlinks=False)
    return marker


def _write_marker(layer: Path, marker: Message) -> None:
    _write_through(layer / LAYER_MARKER, (json.dumps(marker) + "\n").encode())


def _pip_files(prefix: Path) -> set[str]:
    """The files of the distributions in ``prefix``, by their ``RECORD``: in the layer, what
    pip and uv installed there, which keeps its files through a move."""
    found: set[str] = set()
    for record in prefix.glob("lib/python3*/site-packages/*.dist-info/RECORD"):
        site = record.parent.parent.relative_to(prefix)
        data = read_regular(record, MAX_META_BYTES) or b""
        with contextlib.suppress(csv.Error):
            for row in csv.reader(data.decode("utf-8", "replace").splitlines()):
                if row:
                    found.add(os.path.normpath(os.path.join(site, row[0])))
    return found


def _move_notes(
    places: Places,
    own: Mapping[str, Message],
    owned: set[str],
    below: Sequence[Message],
    shadowing: Sequence[str] = (),
    changed: Sequence[str] = (),
    claimed: Sequence[str] = (),
) -> list[str]:
    """What the user of a moved layer should know: packages installed in it that stay over
    the new base's version of the same package, that the new base leaves without a
    dependency, or that its Python does not see; the layer's own files that stay in place of
    the new base's (``shadowing``), those a distribution installed in the layer claims
    included (``claimed``); and the entries of a package this image has unchanged that
    were not the base's file and are again (``changed``), where a change made in the layer is
    the only thing they could have been.

    As many as the marker holds: at most ``MAX_LAYER_NOTES`` of them and
    ``MAX_LAYER_NOTES_BYTES`` encoded, the line that counts those left out included, so the
    marker a start reads is never over either cap. A cap too small for even that line leaves no
    notes at all, which the real byte cap, a hundred times that line, is far from."""
    versions = {str(record.get("name")): str(record.get("version")) for record in below}
    notes: list[str] = []
    for site in sorted(Path(places.conda_meta).parent.glob("lib/python3*/site-packages")):
        seen = str(site) in places.site
        found = [path for path in site.iterdir() if path.name.endswith((".dist-info", ".egg-info"))]
        if found and not seen:
            notes.append(
                f"the packages installed in the layer for {site.parent.name} ({len(found)}) are not"
                " seen by the new base's Python: install them again"
            )
    for name, record in sorted(own.items()):
        installed = f"{name} {record.get('version')}, installed in the layer,"
        if versions.get(name, str(record.get("version"))) != str(record.get("version")):
            notes.append(f"{installed} stays over the new base's {versions[name]}")
        for depend in _listed(record.get("depends")):
            needed = (depend.split() or [""])[0]
            if needed and not needed.startswith("__") and needed not in {*own, *versions}:
                notes.append(
                    f"{installed} needs {depend}, which neither the layer nor the new base has"
                )
    bases = {
        _project(item["name"]): item["version"]
        for directory in places.base_site
        for item in _distributions(directory, "prefix", set(), keep_conda=True)[0]
    }
    for directory in places.site:
        for item in _distributions(directory, "prefix", owned, keep_conda=True)[0]:
            version = bases.get(_project(item["name"]), item["version"])
            if version != item["version"]:
                notes.append(
                    f"{item['name']} {item['version']}, installed in the layer, stays over the"
                    f" new base's {version}"
                )
    for relative in shadowing:
        notes.append(
            f"{relative}, which no record of the layer's claims, stays: this image's own file"
            " of that name is not what runs"
        )
    for relative in changed:
        notes.append(
            f"{relative} was not this image's copy of it and is again: a change made to it in"
            " the layer is gone"
        )
    for relative in claimed:
        notes.append(
            f"{relative}, which a distribution installed in the layer claims, stays: this"
            " image's own file of that name is not what runs"
        )
    kept = list(notes)
    while kept and (
        len(kept) > MAX_LAYER_NOTES
        or len(json.dumps(_overflowed(notes, kept))) > MAX_LAYER_NOTES_BYTES
    ):
        kept.pop()
    found = _overflowed(notes, kept)
    # The line counting the rest is measured too, so that a cap below its own length drops it
    # as well rather than leaving the marker over the cap.
    return found if len(json.dumps(found)) <= MAX_LAYER_NOTES_BYTES else []


def _overflowed(notes: Sequence[str], kept: list[str]) -> list[str]:
    """``kept``, the notes the marker holds, with the last of them saying how many are left
    out: those dropped, and the one the line takes the place of, unless it takes none."""
    if len(kept) == len(notes):
        return kept
    dropped = len(notes) - len(kept) + (1 if kept else 0)
    return [*kept[:-1], f"and {dropped} more such notes"]


def layer_move(places: Places) -> Message | None:
    """What the worker has to know of the layer's moves onto new bases, from its marker:
    ``base``, the base the layer has moved onto, which the worker checks against the one it is
    told the layer runs over (prefix_continuity.base_changed); ``before``, the layer's halves
    of the fingerprint as those moves found them; and ``notes`` for the revision the last move
    makes. None for a layer that never moved, and for one whose own packages changed since,
    which the worker has seen. While a move has not finished, the base named is still the one
    the layer came from, so the worker does not read the report as a move onto the base the
    layer runs over now.

    Every start reports it, not only the one that moved the layer. The worker may never hear
    from that one: it was killed, or it was the first in a new sandbox, which the worker
    shuts down unheard, to recycle the sandbox (connections.py)."""
    marker = _record_file(Path(places.conda_meta).parent / LAYER_MARKER) or {}
    moved = marker.get("moved")
    fields = cast(Message, moved) if isinstance(moved, dict) else {}
    identity = marker.get("identity")
    if not fields or fields.get("own") != _layer_half(places) or not isinstance(identity, str):
        return None
    return {
        "base": identity,
        "before": _listed(fields.get("before")),
        "notes": _listed(fields.get("notes")),
    }


def _link(link: Path, target: Path) -> None:
    """Make ``link`` a symlink to ``target``, unless it is one already."""
    with contextlib.suppress(OSError):
        if os.readlink(link) == str(target):
            return
    temporary = link.with_name(f".tmp-{os.getpid()}-{link.name}")
    with contextlib.suppress(OSError):
        temporary.unlink()
    try:
        os.symlink(target, temporary)
        os.replace(temporary, link)
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink()


def _update(target: Path, data: bytes, mode: int = 0o644) -> None:
    """Write a file unless it already has this content: a shell reading a wrapper as it
    runs keeps the file it opened."""
    if read_regular(target, len(data)) == data:
        with contextlib.suppress(OSError):
            if (target.stat().st_mode & 0o777) == mode:
                return
    _replace(target, data, mode)


def variables(state: State, env: Mapping[str, str], wrapped: Iterable[str]) -> dict[str, str]:
    """``env``'s variables that change for commands and kernels: the wrappers first on
    ``PATH``, the hook first on ``PYTHONPATH``, and ``CONDA_EXE`` and ``MAMBA_EXE`` naming
    the wrappers, which IPython's ``%conda`` and ``%mamba`` run, unless they are set."""
    names = set(wrapped)
    bin_dir, hook = str(state.bin), str(state.hook)
    rest = [entry for entry in env.get("PATH", "").split(os.pathsep) if entry and entry != bin_dir]
    python = [e for e in env.get("PYTHONPATH", "").split(os.pathsep) if e and e != hook]
    changed = {
        "PATH": os.pathsep.join([bin_dir, *rest]),
        "PYTHONPATH": os.pathsep.join([hook, *python]),
    }
    if "CONDA_EXE" not in env and "conda" in names:
        changed["CONDA_EXE"] = str(state.bin / "conda")
    if "MAMBA_EXE" not in env:
        for name in ("micromamba", "mamba"):
            if name in names:
                changed["MAMBA_EXE"] = str(state.bin / name)
                break
    return changed


def find(name: str, path: str, skip: Path) -> str | None:
    """The command ``name`` on ``path``, past the wrappers' directory ``skip``."""
    skipped = os.path.realpath(skip)
    for entry in path.split(os.pathsep):
        if not entry or os.path.realpath(entry) == skipped:
            continue
        candidate = os.path.join(entry, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _marked(marker: str) -> list[tuple[int, int | None]]:
    """The processes that carry ``marker`` as their HOLDER, with their start times: what
    a package command started, unless it cleared its environment. This one aside."""
    needle = f"\0{HOLDER}={marker}\0".encode()
    me = os.getpid()
    found: list[tuple[int, int | None]] = []
    with contextlib.suppress(OSError), os.scandir("/proc") as scan:
        for entry in scan:
            if not entry.name.isdigit() or int(entry.name) == me:
                continue
            try:
                with open(f"/proc/{entry.name}/environ", "rb") as handle:
                    data = handle.read(1 << 20)
            except OSError:
                continue
            if needle in b"\0" + data:
                found.append((int(entry.name), process_start(int(entry.name))))
    return found


def end_marked(marker: str, grace: float = 0.0) -> int:
    """End the processes that carry ``marker``: after ``grace`` seconds for them to end on
    their own, with SIGKILL, in rounds that catch those forked meanwhile. Returns how many
    were killed."""
    deadline = time.monotonic() + grace
    found = _marked(marker)
    while found and time.monotonic() < deadline:
        time.sleep(0.05)
        found = _marked(marker)
    killed: dict[int, int] = {}
    observed: set[tuple[int, int]] = set()
    for _ in range(KILL_ROUNDS):
        observed.update((pid, start) for pid, start in found if start is not None)
        if not found:
            break
        for pid, start in found:
            if start is not None and process_start(pid) == start:  # still the one found
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGKILL)
                    killed[pid] = start
        found = _marked(marker)
    observed.update((pid, start) for pid, start in found if start is not None)
    # SIGKILL returns before the target has exited. Its environment can already
    # disappear while /proc/stat still reports a running task, so rescanning marks
    # alone is not an exit barrier. Retain the signalled process identities until
    # they are gone or zombies, without following a reused PID.
    deadline = time.monotonic() + KILL_WAIT
    while any(_same_running(pid, start) for pid, start in observed):
        if time.monotonic() >= deadline:
            raise CleanupPendingError("a package process has not exited; retry cleanup")
        time.sleep(0.01)
    return len(killed)


class CleanupPendingError(RuntimeError):
    """Observed package processes still run; preserve the holder for another cleanup."""


def _same_running(pid: int, start: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            data = handle.read()
        fields = data[data.rfind(b")") + 2 :].split()
        return int(fields[19]) == start and fields[0] not in (b"Z", b"X")
    except (FileNotFoundError, ProcessLookupError):
        return False
    except (OSError, IndexError, ValueError):
        return True  # inability to inspect an observed process does not confirm exit


def end_strays(state: State) -> int:
    """End processes a previous package turn left running, including after wrapper death.

    Call this holding the lock. An active turn holds it exclusively, so even a live
    holder here has relinquished its turn (possibly while reporting failed cleanup).
    Its retained marker must be cleaned before another turn can replace it.
    """
    holder = state.holding()
    if holder is None:
        return 0
    pid, start = holder.get("pid"), holder.get("start")
    if (
        not isinstance(pid, int)
        or isinstance(pid, bool)
        or not isinstance(start, int)
        or isinstance(start, bool)
    ):
        return 0
    ended = end_marked(f"{pid}:{start}")
    with contextlib.suppress(OSError):
        state.holder.unlink()
    return ended


def baseline(state: State, places: Places) -> str:
    """The fingerprint as an executor starts: records left from before it are dropped,
    since the worker may have seen their changes another way."""
    state.clear_journal()
    return fingerprint(places)


@dataclass(slots=True)
class Observation:
    """What changed since the executor last looked."""

    records: list[tuple[str, Message]] = field(default_factory=list[tuple[str, Message]])
    """The journal's records with their file names, in the order their commands ended."""
    fingerprint: str | None = None
    """The packages' fingerprint now; None while a package command holds the lock, or
    records remain to read."""
    lockfile: Message | None = None
    """The lockfile for ``fingerprint``, when asked for and no record accounts for it."""
    busy: Message | None = None
    """What held the lock, when a package command did."""
    complete: bool = True
    """Whether every record was read; the rest wait for another look."""


def observe(
    state: State,
    places: Places,
    known: str,
    held: int | None = None,
    *,
    lockfile_wanted: bool = False,
) -> Observation:
    """Read the journal and the packages, unless a package command is changing them.

    ``held`` is a descriptor on which the caller holds the lock shared, and which this
    closes; otherwise this tries to take it. Under the lock, what a killed package command
    left running is ended first (end_strays), and no record can appear between
    reading the journal and reading the packages, so a change no record accounts for is
    one no package command made. The packages are read only once every record has been,
    so that a change is never reported before the records that come before it. The
    records stay in the journal: the caller removes each once the worker has it.
    """
    descriptor = held if held is not None else state.try_lock(exclusive=False)
    try:
        if descriptor is not None and (ended := end_strays(state)):
            sys.stderr.write(f"executor: ended {ended} processes a killed package command left\n")
        records, complete = state.read_records()
        if descriptor is None:
            return Observation(records, busy=state.holding() or {}, complete=complete)
        if not complete:
            return Observation(records, complete=False)
        now = fingerprint(places)
        usable = [record for _, record in records if _usable(record)]
        last = str(usable[-1]["after"]) if usable else known
        made = lockfile(places) if lockfile_wanted and now != last else None
        return Observation(records, now, made)
    finally:
        if descriptor is not None:
            os.close(descriptor)


def usable(record: Message) -> bool:
    """Whether a journal record names the fingerprints before and after its command."""
    return _usable(record)


def _usable(record: Message) -> bool:
    before, after = record.get("before"), record.get("after")
    return (
        isinstance(before, str)
        and isinstance(after, str)
        and _FINGERPRINT.fullmatch(before) is not None
        and _FINGERPRINT.fullmatch(after) is not None
    )


def current(state: State, places: Places, wait: float) -> tuple[str, Message] | None:
    """The fingerprint and lockfile now, waiting up to ``wait`` seconds for a package
    command to finish; None if one still runs."""
    deadline = time.monotonic() + wait
    while (descriptor := state.try_lock(exclusive=False)) is None:
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.1)
    try:
        return fingerprint(places), lockfile(places)
    finally:
        os.close(descriptor)


def describe(holder: Message | None) -> str:
    """The command holding the lock, in words."""
    if not holder:
        return "a package command"
    command = holder.get("command")
    words = [str(item) for item in cast(list[object], command)] if isinstance(command, list) else []
    text = " ".join(words)[:200] or "a package command"
    pid, since = holder.get("pid"), holder.get("since")
    if isinstance(pid, int) and isinstance(since, int | float) and not isinstance(since, bool):
        return f"{text} (pid {pid}, for {max(0.0, time.time() - since):.0f} s)"
    return text


# The package command's side: its turn.


class Turn:
    """A package command's turn: the lock, the packages before, and the record after."""

    def __init__(self, state: State, config: Config, command: Sequence[str], via: str) -> None:
        self.state = state
        self.config = config
        self.command = bounded_command(command)
        self.via = via
        self.invoked = time.time()
        self.descriptor: int | None = None
        self.started = self.invoked
        self.before = ""

    def begin(self) -> bool:
        """Take the lock, waiting for it; False if the holder is an ancestor, whose turn
        this command is part of."""
        descriptor = self.state.try_lock(exclusive=True)
        if descriptor is None:
            holder = self.state.holding() or {}
            pid, start = holder.get("pid"), holder.get("start")
            known = start if isinstance(start, int) else None
            if isinstance(pid, int) and is_ancestor(pid, known):
                # A step of the holder's own command whose environment lost the mark.
                os.environ[HOLDER] = f"{pid}:{known or 0}"
                return False
            sys.stderr.write(
                "sandbox-science: waiting for a package command to finish in this "
                f"environment: {describe(holder)}\n"
            )
            sys.stderr.flush()
            descriptor = self.state.wait_lock()
        self.descriptor = descriptor
        try:
            ended = end_strays(self.state)
        except CleanupPendingError:
            os.close(descriptor)
            self.descriptor = None
            raise
        if ended:
            sys.stderr.write(
                f"sandbox-science: ended {ended} processes that a killed package command "
                "left running in this environment\n"
            )
        self.started = time.time()
        holder = {
            "pid": os.getpid(),
            "start": process_start(os.getpid()),
            "command": self.command,
            "owner": os.environ.get(OWNER, ""),
            "since": self.started,
        }
        with contextlib.suppress(OSError):
            _replace(self.state.holder, json.dumps(holder).encode())
        self.before = fingerprint(self.config.places)
        return True

    def end(self, code: int | None) -> None:
        """End what the command left running, record it, then give the lock up. A record
        that cannot be written is lost, never the command's exit status: the executor then
        sees an unmanaged change. The programs the command installed get their links beside
        the wrappers."""
        cleaned = False
        try:
            if ended := end_marked(_marker(), LEFTOVER_GRACE):
                sys.stderr.write(
                    f"sandbox-science: ended {ended} processes the package command left running\n"
                )
            cleaned = True
            base = self.config.places.base_prefix
            if base is not None and code != 0:
                # A failed transaction: micromamba could not put back what it took.
                with contextlib.suppress(OSError):
                    if restored := repair_layer(Path(self.config.prefix), Path(base)):
                        sys.stderr.write(
                            "sandbox-science: the base keeps these packages, whose layer"
                            f" records were gone: {', '.join(restored[:20])}\n"
                        )
            with contextlib.suppress(OSError):
                _mirror(self.state, Path(self.config.prefix), base)
            after = fingerprint(self.config.places)
            entry: Message = {
                "version": RECORD_VERSION,
                "command": self.command,
                "via": self.via,
                "owner": os.environ.get(OWNER, "")[:256],
                "pid": os.getpid(),
                "invoked": self.invoked,
                "started": self.started,
                "ended": time.time(),
                "exit_code": code if code is not None and code >= 0 else None,
                "signal": -code if code is not None and code < 0 else None,
                "before": self.before,
                "after": after,
                "lockfile": lockfile(self.config.places) if after != self.before else None,
            }
            self.state.record(entry)
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"sandbox-science: the package command was not recorded: {exc}\n")
        finally:
            if cleaned:
                with contextlib.suppress(OSError):
                    self.state.holder.unlink()
            if self.descriptor is not None:
                os.close(self.descriptor)
                self.descriptor = None


def _death_signal() -> Any:
    """``prctl``, to have a command killed when its wrapper dies; None without libc."""
    try:
        import ctypes

        return ctypes.CDLL(None, use_errno=True).prctl
    except (ImportError, OSError, AttributeError):
        return None


def run(path: str, argv: Sequence[str], env: Mapping[str, str]) -> int:
    """Run a command to its end, passing on the signals this process gets; return its exit
    code, negative for the signal that ended it.

    The command gets this process's standard streams and other inheritable descriptors,
    signal mask and signal dispositions, apart from those Python itself ignores. It is
    killed if this process dies first (``PR_SET_PDEATHSIG``), as it would have been
    without a wrapper, so a wrapper killed with SIGKILL leaves no command running outside
    its turn. The lock's descriptor is not passed on: a process the command left running
    in the background would hold the environment's lock for as long as it ran.

    Off a terminal, the command gets a process group of its own, so that a signal sent to
    this process's group (a kernel interrupt is ``killpg``) reaches it once, from here;
    this process then passes on every signal it gets. On a terminal, the command stays in
    the foreground group, to read from the terminal, and a signal the kernel sent to the
    group (``SI_KERNEL``), as a terminal's are, reached it already. The child is forked, as
    multiprocessing forks, rather than spawned through ``clone3``, which a sandbox's
    seccomp filter may refuse.
    """
    import subprocess

    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    waited = {*FORWARDED, signal.SIGCHLD}
    original = signal.pthread_sigmask(signal.SIG_BLOCK, waited)
    prctl = _death_signal()
    parent = os.getpid()
    terminal = os.isatty(0)

    def prepare_child() -> None:  # in the child, just before it runs the command
        signal.pthread_sigmask(signal.SIG_SETMASK, original)
        if not terminal:
            with contextlib.suppress(OSError):
                os.setpgid(0, 0)
        if prctl is not None:
            prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
        if os.getppid() != parent:  # the wrapper died before the death signal was set
            os.kill(os.getpid(), signal.SIGKILL)

    try:
        # restore_signals (the default) resets the dispositions Python ignores.
        child = subprocess.Popen(  # noqa: S603 - the command as it was invoked
            list(argv), executable=path, env=dict(env), close_fds=False, preexec_fn=prepare_child
        )
    except BaseException:
        signal.pthread_sigmask(signal.SIG_SETMASK, original)
        raise
    pid = child.pid
    own_group = False
    with contextlib.suppress(OSError):
        own_group = os.getpgid(pid) == pid
    while True:
        info = signal.sigtimedwait(waited, 1.0)
        if info is not None and info.si_signo != signal.SIGCHLD:
            if own_group or info.si_code != SI_KERNEL:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, info.si_signo)
            continue
        try:
            done, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return 255
        if done == pid:
            return os.waitstatus_to_exitcode(status)


def exit_as(code: int) -> NoReturn:
    """End this process as its command ended: with its exit code, or by its signal."""
    with contextlib.suppress(Exception):
        sys.stderr.flush()
    if code >= 0:
        os._exit(code)
    number = -code
    with contextlib.suppress(Exception):
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # the command dumped core already
    if number not in (signal.SIGKILL, signal.SIGSTOP):  # these keep their default action
        with contextlib.suppress(Exception):
            signal.signal(number, signal.SIG_DFL)
    with contextlib.suppress(Exception):
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {number})
        os.kill(os.getpid(), number)
    os._exit(128 + number)


def take_turn(state: State, config: Config, path: str, argv: Sequence[str], via: str) -> int | None:
    """Run a command that may change the environment in its turn, and record it.

    Returns its exit code (negative: the signal that ended it), or None without running
    it when the command holding the lock started this one, which then runs within that
    turn.
    """
    turn = Turn(state, config, [os.path.basename(argv[0]), *argv[1:]], via)
    try:
        try:
            if not turn.begin():
                return None
        except KeyboardInterrupt:
            exit_as(130)
        code: int | None = None
        try:
            code = run(path, argv, {**os.environ, HOLDER: _marker()})
        finally:
            turn.end(code)
        return code
    except CleanupPendingError as exc:
        # Python ignores ordinary sitecustomize exceptions and would run the
        # requested installer anyway. Exit from both wrapper and module paths.
        try:
            sys.stderr.write(f"sandbox-science: package cleanup is incomplete: {exc}\n")
        finally:
            exit_as(1)


HELD_HINT = (
    "sandbox-science: a delegated run's processes cannot change the installed packages; "
    "install them with the provision tool instead\n"
)
"""What a delegated run's package command adds when it is refused (DA-20)."""


def held_refusal(error: OSError) -> bool:
    """Whether ``error`` refused a package command of a delegated run's processes, whose
    write area ``RUN_WORK`` names (DA-20): the environment is read-only to them."""
    return bool(os.environ.get("RUN_WORK")) and error.errno in (
        errno.EACCES,
        errno.EPERM,
        errno.EROFS,
    )


def wrap(directory: str, tool: str, path: str, args: Sequence[str]) -> NoReturn:
    """A wrapper's work for a command that may change the environment: run ``tool``, which
    is ``path``, in its turn. The shell wrapper runs any other command itself."""
    state = State(Path(directory))
    if not os.path.isfile(path):
        sys.stderr.write(f"{tool}: command not found ({path} is gone)\n")
        exit_as(127)
    argv = [tool, *args]
    if not changes_environment(tool, args) or inside_turn():
        os.execv(path, argv)  # noqa: S606 - the command as it was invoked
    try:
        config = state.read_config()
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"sandbox-science: running {tool} without its turn: {exc}\n")
        os.execv(path, argv)  # noqa: S606
    try:
        code = take_turn(state, config, path, argv, "wrapper")
    except OSError as exc:
        sys.stderr.write(f"{tool}: cannot run {path}: {exc}\n")
        if held_refusal(exc):
            sys.stderr.write(HELD_HINT)
        exit_as(126)
    if code is None:
        os.execv(path, argv)  # noqa: S606
    exit_as(code)


def hook(directory: str, module: str, argv: Sequence[str], args: Sequence[str]) -> None:
    """The ``sitecustomize`` hook's work, as Python starts with ``-m <module>``.

    If the module may change the environment, this process becomes the command's
    wrapper: it takes the turn, runs the same command line as a child, records it and
    exits as the child did. The module never runs in this process, since some replace
    themselves with another program (``python -m uv`` does), which would end the turn.
    Within another command's turn, it returns, and the module runs here.
    """
    if module not in MODULES or not changes_environment(module, args) or inside_turn():
        return
    state = State(Path(directory))
    try:
        config = state.read_config()
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"sandbox-science: running {module} without its turn: {exc}\n")
        return
    try:
        code = take_turn(state, config, sys.executable, [sys.executable, *argv[1:]], "module")
    except OSError as exc:
        if not held_refusal(exc):
            raise
        sys.stderr.write(f"{module}: cannot run: {exc}\n{HELD_HINT}")
        exit_as(126)
    if code is not None:
        exit_as(code)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) >= 4 and arguments[0] == "wrap":
        wrap(arguments[1], arguments[2], arguments[3], arguments[4:])
    if arguments == ["lockfile"]:
        print(json.dumps(lockfile(Places.here()), indent=1))
        return 0
    sys.stderr.write("usage: provisioning.py wrap <state> <tool> <path> [args…] | lockfile\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
