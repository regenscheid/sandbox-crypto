# SPDX-License-Identifier: MIT
"""Create only the fixed empty state directories required by trusted service Pods, and make
again an empty one of them that kubelet made for a later container's mount."""

from __future__ import annotations

import argparse
import errno
import os
import stat
import sys
from pathlib import Path

LAYOUTS = {
    "app": ("control",),
    "pool": ("worker", "worker-config", "middleware"),
    "runtime-manager": ("runtime", "runtime/provider"),
}
"""Each Pod's fixed state directories, each after its parent; the runtime manager's is its
own PVC (KRB-9). The containers mount them one by one, so each exists, owned by the service,
before they start; the worker's OpenShell CLI tree (``worker-config``) is the operator's to
fill."""
MOUNTED = frozenset({"runtime/provider"})
"""The directories a later init container mounts by ``subPath``: the runtime manager's
``request refresh-provider`` marker directory, which its registering init container mounts
with connector sandboxes. Kubelet makes a missing ``subPath`` as root when that container
starts, which the manager refuses as not its own; so one found empty and not the service's
own was made that way, before this helper made it, and is removed and made again. One with
anything in it is retained exactly."""
FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def initialize(root: Path, component: str, *, package_cache: bool = False) -> None:
    """Initialize a mounted volume without following links or modifying existing state."""
    if component not in LAYOUTS or (package_cache and component != "pool"):
        raise ValueError("unsupported service state layout")
    directories = LAYOUTS[component]
    if package_cache:
        directories += ("package-cache",)
    descriptor = os.open(root, FLAGS)
    try:
        for path in directories:
            *parents, name = path.split("/")
            parent = _opened(descriptor, parents)
            try:
                _make(parent, name, mounted=path in MOUNTED)
            finally:
                os.close(parent)
    finally:
        os.close(descriptor)


def _opened(descriptor: int, parts: list[str]) -> int:
    """The directory ``parts`` below ``descriptor``, each part opened without following a
    link, as a new descriptor."""
    current = os.dup(descriptor)
    for part in parts:
        try:
            below = os.open(part, FLAGS, dir_fd=current)
        finally:
            os.close(current)
        current = below
    return current


def _make(parent: int, name: str, *, mounted: bool) -> None:
    try:
        os.mkdir(name, mode=0o700, dir_fd=parent)
    except FileExistsError:
        if not mounted:
            # Existing regular directories are retained exactly. Symlinks, files
            # and other collisions must not redirect initialization or be reset.
            os.close(os.open(name, FLAGS, dir_fd=parent))
            return
        found = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISDIR(found.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), name) from None
        if found.st_uid == os.getuid() or not _empty(parent, name):
            return  # the service's own, or holding something: retained exactly
        os.rmdir(name, dir_fd=parent)
        os.mkdir(name, mode=0o700, dir_fd=parent)
    os.fsync(parent)
    os.close(os.open(name, FLAGS, dir_fd=parent))


def _empty(parent: int, name: str) -> bool:
    """Whether the directory ``name`` holds nothing; one this service cannot list is left
    to the manager, which says what it finds."""
    try:
        child = os.open(name, FLAGS, dir_fd=parent)
    except PermissionError:
        return False
    try:
        return not os.listdir(child)
    except PermissionError:
        return False
    finally:
        os.close(child)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--component", choices=tuple(LAYOUTS), required=True)
    parser.add_argument("--package-cache", action="store_true")
    args = parser.parse_args()
    try:
        initialize(args.root, args.component, package_cache=args.package_cache)
    except (OSError, ValueError):
        print(
            "service state initialization failed; check mounted volume and fixed directories",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
