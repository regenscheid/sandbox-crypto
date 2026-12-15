# SPDX-License-Identifier: MIT
"""The program a fetch sandbox runs (docs/specs/managed-connectors-and-skills.md, MC-36).

Git fetches one commit of a source into a temporary bare repository with the import's
limits (one commit, no blobs over 1 MiB, no submodules, no tags, only the transports
asked, files written capped at 64 MiB), and the commit, an annotated tag that names it,
the top tree, the trees on the pack's path and under its directory, the license files at
the top and the kept blobs go to standard output as one result: a JSON header line, then
each object as ``git cat-file --batch`` writes it. The pack's directory is chosen as an
import from git chooses it. It imports nothing of the platform's, since the manager hands
its text to the sandbox's Python, and what it writes is untrusted: control checks every
object against the commit before anything is kept (``orchestrator/skills/objects.py``).

Run as ``python -I -c TEXT ORIGIN REF PATH PROTOCOLS``, an empty REF for the default
branch and an empty PATH for ``skills/`` or the top.
"""

from __future__ import annotations

import json
import os
import re
import resource
import subprocess
import sys
import tempfile

WRITTEN = 64 * 1024 * 1024
LARGEST = 1024 * 1024
ENTRIES = 4 * 4096
LICENSE = re.compile(r"(?i)(?:licen[cs]e|copying)(?:[._-][^/]*)?")
SKILL = re.compile(r"skills/[^/]+/SKILL\.md")
BLOBS = (b"100644", b"100755")


def git(repo: str, protocols: str, *args: str, data: bytes | None = None) -> bytes:
    """Git on the temporary repository, without the caller's ``GIT_*`` settings; a
    failure ends the program with git's last line."""

    def capped() -> None:
        resource.setrlimit(resource.RLIMIT_FSIZE, (WRITTEN, WRITTEN))

    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env |= {"GIT_ALLOW_PROTOCOL": protocols, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"}
    done = subprocess.run(  # noqa: S603 - git in the throwaway sandbox, on its own repository
        ["git", f"--git-dir={repo}", *args],  # noqa: S607 - the sandbox image's git
        input=data,
        capture_output=True,
        env=env,
        timeout=300,
        check=False,
        preexec_fn=capped,
    )
    if done.returncode != 0:
        said = done.stderr.decode(errors="replace").strip().splitlines() or ["failed"]
        sys.exit(f"git {args[0]}: {said[-1][:300]}")
    return done.stdout


def listed(repo: str, protocols: str, commit: str, path: str | None) -> list[list[bytes]]:
    """``ls-tree -r -t`` under ``path``: each entry's mode, type, ID and path, the trees on
    the way to it included."""
    command = ["ls-tree", "-r", "-t", "-z", "--full-tree", commit, *(["--", path] if path else [])]
    entries: list[list[bytes]] = []
    for record in git(repo, protocols, *command).split(b"\0"):
        if record:
            meta, _, name = record.partition(b"\t")
            entries.append([*meta.split(), name])
        if len(entries) > ENTRIES:
            sys.exit("the pack's tree is too large to list")
    return entries


def fetch(origin: str, ref: str, path: str, protocols: str) -> bytes:
    if origin.startswith("-") or ref.startswith("-"):
        sys.exit("an origin or a ref is never an option")
    with tempfile.TemporaryDirectory(prefix="sandbox-fetch-") as scratch:
        repo = os.path.join(scratch, "pack.git")
        git(repo, protocols, "init", "-q", "--bare")
        git(repo, protocols, "remote", "add", "origin", origin)
        default, target = None, ref or "HEAD"
        if not ref:
            said = git(repo, protocols, "ls-remote", "--symref", "origin", "HEAD").decode()
            found = re.match(r"ref: refs/heads/(\S+)\tHEAD", said)
            default = found[1] if found else None
            target = f"refs/heads/{default}" if default else "HEAD"
        fetching = ["fetch", "-q", "--depth", "1", "--no-tags", "--no-recurse-submodules"]
        git(repo, protocols, *fetching, "--filter=blob:limit=1m", "origin", target)
        commit = git(repo, protocols, "rev-parse", "--verify", "FETCH_HEAD^{commit}").decode()
        head = git(repo, protocols, "rev-parse", "--verify", "FETCH_HEAD").decode().strip()
        commit = commit.strip()
        tag = git(repo, protocols, "cat-file", "-t", head).strip() == b"tag"
        if path:
            entries = listed(repo, protocols, commit, path.strip("/"))
        else:
            entries = listed(repo, protocols, commit, "skills")
            if not any(SKILL.fullmatch(entry[3].decode(errors="replace")) for entry in entries):
                entries = listed(repo, protocols, commit, None)
        # The top's own entries only, never the whole repository's: a large repository
        # with a small pack is fetched as from_git fetches it.
        top = git(repo, protocols, "ls-tree", "-z", "--full-tree", commit).split(b"\0")
        entries_at_top = [
            [*meta.split(), name] for meta, _, name in (r.partition(b"\t") for r in top if r)
        ]
        tops = [
            e
            for e in entries_at_top
            if e[1] == b"blob" and LICENSE.fullmatch(e[3].decode(errors="replace"))
        ]
        tree = git(repo, protocols, "rev-parse", f"{commit}^{{tree}}").strip()
        wanted = [commit.encode(), *([head.encode()] if tag else []), tree]
        wanted += [e[2] for e in [*entries, *tops] if e[1] == b"tree" or e[0] in BLOBS]
        unique = list(dict.fromkeys(wanted))
        sizes = git(repo, protocols, "cat-file", "--batch-check", data=b"\n".join(unique) + b"\n")
        # A blob the server left out is ``missing``; a blob over 1 MiB is left out too.
        found = [line.split() for line in sizes.splitlines()]
        kept = [f[0] for f in found if len(f) == 3 and (f[1] != b"blob" or int(f[2]) <= LARGEST)]
        objects = git(repo, protocols, "cat-file", "--batch", data=b"\n".join(kept) + b"\n")
        format_ = git(repo, protocols, "rev-parse", "--show-object-format").decode().strip()
    header = {
        "version": 1,
        "format": format_,
        "commit": commit,
        "default_branch": default,
        "tag": head if tag else None,
    }
    return json.dumps(header).encode() + b"\n" + objects


if __name__ == "__main__":
    sys.stdout.buffer.write(fetch(*sys.argv[1:5]))
