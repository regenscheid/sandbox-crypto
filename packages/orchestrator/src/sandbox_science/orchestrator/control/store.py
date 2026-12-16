# SPDX-License-Identifier: MIT
"""The control store's connection and transactions.

``<state-dir>/control.sqlite3`` holds the projects with their sessions and runs, and the
documents, comments, reviews, plans, artifacts, jobs and math checks. Each of those has a
repository that keeps its own SQL and runs it in a
transaction it gets from the one ``ControlStore`` it was given: ``write()`` for a change
and ``read()`` for a consistent view. More than one process writes the file (each harness
run, and the workspace server), so a change is one ``BEGIN IMMEDIATE`` transaction, which
takes SQLite's write lock before it reads anything. The database uses write-ahead
logging, so readers never wait for a writer, and ``synchronous=FULL``, so a change
reported done survives a crash.

A repository that records an event in a change calls ``notify``, which runs the
subscribers of that kind of event in the same transaction: another package acts on a
saved document this way, without the documents importing it (``subscribe``).
"""

from __future__ import annotations

import logging
import signal
import sqlite3
import threading
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Final

from . import guard, migrations
from .errors import BUSY, INTERNAL, NOT_FOUND, UNAVAILABLE, ControlError

_log = logging.getLogger(__name__)

FILE_NAME: Final = "control.sqlite3"
DEFAULT_TIMEOUT: Final = 10.0
"""Seconds a change waits for another process's write to finish."""
STARTUP_PATIENCE: Final = 1500.0
"""Seconds a service at its start waits for a store another process holds, as while that
one migrates it at an upgrade, which can take minutes on a large store: 25 minutes, inside
the 30 the Kubernetes bundle gives control to start (its ``startupProbe``). On a host the
launcher's ``start_timeout`` (300 s by default) bounds each service's start instead."""
_WAITING_REPORT: Final = 60.0
"""Seconds between the log lines of a start that waits for the store."""


class _Migrations:
    """Whether one of this process's opens is migrating the store, under its write lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._count = 0

    def __bool__(self) -> bool:
        return self._count > 0

    @contextmanager
    def under_way(self) -> Generator[None]:
        with self._lock:
            self._count += 1
        try:
            yield
        finally:
            with self._lock:
                self._count -= 1


_MIGRATING = _Migrations()
_stop_held = threading.Event()
"""A stop request that came while the store was being migrated, for the start's end."""


def _stopped(signum: int, frame: FrameType | None) -> None:
    if _MIGRATING:
        # Stopped, the migration would be thrown away and made again at the next start, for
        # as long as it takes: it finishes first, within the Pod's grace period.
        _stop_held.set()
        return
    raise SystemExit(128 + signum)


@contextmanager
def stop_ends_the_start() -> Generator[None]:
    """While a service starts, a stop request (SIGTERM) ends it, with status 143: while it
    waits for the store, once the try under way gives up (a try waits the store's
    ``timeout``, inside SQLite); while it migrates the store, once the migration is
    committed, at the end of the block.

    A container's first process ignores a signal it has no handler for, and a service
    installs its own only once it serves: a Pod deleted while its service waited for the
    store would wait out its grace period and then be killed. A migration still running at
    the end of the grace period is killed, as before. The handler there before is put back
    after; in a thread other than the main one, nothing changes.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    _stop_held.clear()
    before = signal.signal(signal.SIGTERM, _stopped)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, before)
    if _stop_held.is_set():
        _stop_held.clear()
        raise SystemExit(128 + signal.SIGTERM)


def _never_ends(error: ControlError) -> bool:
    """Whether a ``busy`` refusal is one that no wait ends: SQLite's ``SQLITE_LOCKED``, a
    conflict inside one connection, as a faulty migration step makes, which ``_busy`` names
    busy with the rest."""
    cause = error.__cause__
    code = getattr(cause, "sqlite_errorcode", None)
    return isinstance(code, int) and code & 0xFF == sqlite3.SQLITE_LOCKED


@dataclass(frozen=True, slots=True)
class Tx:
    """A transaction in progress: repositories run their SQL on ``sql``."""

    sql: sqlite3.Connection


@dataclass(frozen=True, slots=True)
class ControlEvent:
    """An event a change recorded (a row of ``control_events``), as its subscribers see
    it. ``document`` names the document a document event is about; review and finding
    events arrive with no document."""

    seq: int
    kind: str
    project: str
    document: str | None
    payload: Mapping[str, object]


type Subscriber = Callable[[Tx, ControlEvent], None]
"""Runs in the change that recorded the event; raising fails that change."""


def _busy(error: sqlite3.OperationalError) -> bool:
    return any(word in str(error).lower() for word in ("locked", "busy"))


class ControlStore:
    """One process's connection to the control store at ``path``.

    A writer creates the database when it first opens it, or brings it to the current
    schema version, in that first transaction (migrations.py); before it opens the file
    to write, it checks the file through a read-only connection and refuses one it
    cannot use, without changing it. A read-only store opens the database only to read,
    refuses one in another version, and is ``missing`` until a writer has made it. One
    lock serializes this object's transactions across threads.
    """

    def __init__(
        self,
        path: Path,
        *,
        readonly: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
        durable: bool = True,
    ) -> None:
        self.path = path
        self.readonly = readonly
        self.durable = durable
        """Whether each change is on disk when it is reported done (``synchronous=FULL``).
        A store that is a disposable cache, deleted when its user ends, as a confined
        runtime's paged scratch history, waits for no disk at each change
        (``synchronous=NORMAL``): it stays whole after a crash of its process."""
        self.timeout = timeout
        self._lock = threading.RLock()
        self._db: sqlite3.Connection | None = None
        self._after: list[Callable[[], None]] | None = None
        self._subscribers: dict[str, list[Subscriber]] = {}

    @property
    def missing(self) -> bool:
        """Whether this read-only store has no database yet. ``read()`` on it raises
        ``not_found``: a lookup fails with that kind, and repositories that list records
        check ``missing`` first and return an empty listing."""
        with self._lock:
            if not self.readonly or self._db is not None:
                return False
            try:
                self._connection()
            except ControlError as error:
                # A file the first writer has not filled yet is missing too; any other
                # refusal is for read() to report.
                return error.kind == NOT_FOUND
            return False

    @property
    def in_transaction(self) -> bool:
        """Whether the calling thread has a transaction open on this store. The lock
        makes another thread's transaction finish first."""
        with self._lock:
            return self._db is not None and self._db.in_transaction

    def initialize(self, *, patience: float = 0.0) -> None:
        """Open the database, creating it for a writer, before anything else uses it.

        A writer's open brings the store to this version's schema under SQLite's write
        lock. While another process holds that lock longer than ``timeout``, as while it
        migrates the store, the open is tried again until ``patience`` seconds have
        passed, with a log line every minute; then, and for any other refusal at once (a
        conflict no wait ends among them), the error is raised. A service's start passes
        ``STARTUP_PATIENCE``."""
        started = time.monotonic()
        reported: float | None = None
        while True:
            try:
                with self._lock:
                    self._connection()
                return
            except ControlError as error:
                now = time.monotonic()
                if error.kind != BUSY or _never_ends(error) or now - started >= patience:
                    raise
                if reported is None or now - reported >= _WAITING_REPORT:
                    reported = now
                    _log.warning(
                        "the control store %s is held by another process, as while it"
                        " migrates the store: waited %d of up to %d seconds",
                        self.path,
                        now - started,
                        patience,
                    )
            # Each try waits the store's timeout first; this only spaces refusals that come
            # at once.
            time.sleep(min(1.0, max(0.0, patience - (time.monotonic() - started))))

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    @contextmanager
    def write(self) -> Generator[Tx]:
        """One change: SQLite's write lock is taken before anything is read."""
        if self.readonly:
            raise ControlError(INTERNAL, "this control store is read-only")
        with self._lock:
            try:
                db = self._connection()
                self._unnested(db)
                db.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                if not _busy(error):
                    raise
                raise self._held() from error
            after: list[Callable[[], None]] = []
            self._after = after
            try:
                guard.check(db)
                yield Tx(db)
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            finally:
                self._after = None
        # The change stands: a failing action is logged, and the others still run.
        for action in after:
            try:
                action()
            except Exception:
                _log.exception("an action after a committed change failed")

    def truncate_log(self, *, wait: float = 0.25) -> bool:
        """Copy the write-ahead log into the database and truncate it to nothing, outside
        any change, so that a page a change overwrote (such as a cleared envelope's, with
        ``secure_delete``) is left in neither file. A reader holding the log past ``wait``
        seconds keeps it from finishing: False."""
        if self.readonly:
            return False
        with self._lock:
            db = self._connection()
            self._unnested(db)
            db.execute(f"PRAGMA busy_timeout={max(0, int(wait * 1000))}")
            try:
                (busy, _, _) = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            except sqlite3.OperationalError as error:
                if not _busy(error):
                    raise
                busy = 1
            finally:
                db.execute(f"PRAGMA busy_timeout={int(self.timeout * 1000)}")
            return busy == 0

    def after_commit(self, action: Callable[[], None]) -> None:
        """Run ``action`` once the calling thread's open change commits, and never if it
        rolls back: for state outside the database, such as a cache, that must not hold
        what was never committed. ``action`` runs in that thread, after the lock on this
        store's transactions is released. Since the change stands, an action that
        fails is logged and does not stop the others or reach the caller of ``write``."""
        with self._lock:
            if self._after is None or self._db is None or not self._db.in_transaction:
                raise ControlError(INTERNAL, "after_commit needs an open change")
            self._after.append(action)

    def subscribe(self, kind: str, subscriber: Subscriber) -> None:
        """Run ``subscriber`` in every change on this store that records an event of
        ``kind``. The process's composition roots subscribe once, before the first change;
        a subscriber already there is not added again."""
        with self._lock:
            subscribers = self._subscribers.setdefault(kind, [])
            if subscriber not in subscribers:
                subscribers.append(subscriber)

    def notify(self, tx: Tx, event: ControlEvent) -> None:
        """Run the subscribers of ``event``'s kind in ``tx``, the open change that recorded
        it. A subscriber that raises fails the change."""
        with self._lock:
            if self._after is None or tx.sql is not self._db:  # not this store's open change
                raise ControlError(INTERNAL, "an event is published in the change it records")
            subscribers = tuple(self._subscribers.get(event.kind, ()))
        for subscriber in subscribers:
            subscriber(tx, event)

    @contextmanager
    def read(self) -> Generator[Tx]:
        """A consistent view for reads that take several queries.

        A ``missing`` store raises ``not_found``: callers that read it as empty check
        ``missing`` first.
        """
        with self._lock:
            db = self._connection()
            self._unnested(db)
            db.execute("BEGIN")
            try:
                yield Tx(db)
            finally:
                if db.in_transaction:
                    db.execute("COMMIT")

    @contextmanager
    def isolated_read(self) -> Generator[Tx]:
        """One readonly snapshot whose connection also ends with the read.

        Incremental Blob reads use this lifetime: CPython keeps a weakref for every
        closed Blob until its connection closes, even after its transaction ends.
        Never yield a Blob or cursor beyond this scope.
        """
        with self._lock:
            # Preserve lazy writer initialization/migration and nested-read refusal.
            self._unnested(self._connection())
            reader = ControlStore(self.path, readonly=True, timeout=self.timeout)
            try:
                with reader.read() as tx:
                    yield tx
            finally:
                reader.close()

    @staticmethod
    def _unnested(db: sqlite3.Connection) -> None:
        # The lock is held, so an open transaction is this thread's own.
        if db.in_transaction:
            raise ControlError(
                INTERNAL, "a control store transaction is already open in this thread"
            )

    def _connection(self) -> sqlite3.Connection:
        if self._db is not None:
            return self._db
        require_search()
        if self.readonly:
            if not self.path.is_file():
                raise ControlError(NOT_FOUND, "nothing has been stored yet")
            db = self._readonly()
            try:
                migrations.check(self.path, db, readonly=True)
            except ControlError as error:
                db.close()
                # A WAL store without its -wal and -shm, as a writer's clean close leaves it
                # on Linux, opens read-only where SQLite may make them; where it may not
                # (macOS, a read-only directory), say what is missing rather than calling
                # the file something else.
                if error.kind == UNAVAILABLE and self._without_wal_files():
                    name = self.path.name
                    raise ControlError(
                        UNAVAILABLE,
                        f"{name} is in WAL mode but {name}-wal and {name}-shm are missing, "
                        "as when the store is copied without them: open it once with the "
                        "harness or the workspace, which recreate them, or copy them with it",
                    ) from None
                raise
            except BaseException:
                db.close()
                raise
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.is_file():
                # Refuse a file this code cannot use before anything could change it:
                # opening it to write could switch its journal or replay a crashed WAL.
                probe = self._readonly()
                try:
                    migrations.check(self.path, probe, readonly=False)
                except ControlError as error:
                    # A WAL store copied without its -wal and -shm opens read-only only
                    # as immutable where SQLite may not make them (macOS); with no -wal
                    # there is nothing it could miss. Only then: on Linux the files are
                    # also missing for a moment after another process's clean close,
                    # and an immutable read of a store being written reads it torn.
                    if error.kind != UNAVAILABLE or not self._without_wal_files():
                        raise
                    probe.close()
                    probe = self._readonly(immutable=True)
                    migrations.check(self.path, probe, readonly=False)
                finally:
                    probe.close()
            db = sqlite3.connect(
                self.path, timeout=self.timeout, isolation_level=None, check_same_thread=False
            )
            try:
                self._open(db)
            except sqlite3.OperationalError as error:
                db.close()
                if not _busy(error):
                    raise
                raise self._held() from error
            except BaseException:
                db.close()
                raise
        self._db = db
        return db

    def _without_wal_files(self) -> bool:
        """Whether the file is in WAL mode with neither its -wal nor its -shm file beside
        it, which SQLite cannot open read-only: it would have to create the -shm."""
        try:
            with self.path.open("rb") as stream:
                header = stream.read(20)
        except OSError:
            return False
        # Bytes 18 and 19 of the header are the file format's write and read versions;
        # 2 means WAL.
        return header[18:20] == b"\x02\x02" and not any(
            self.path.with_name(self.path.name + suffix).exists() for suffix in ("-wal", "-shm")
        )

    def _readonly(self, *, immutable: bool = False) -> sqlite3.Connection:
        return sqlite3.connect(
            self.path.resolve().as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro"),
            uri=True,
            timeout=self.timeout,
            isolation_level=None,
            check_same_thread=False,
        )

    def _held(self) -> ControlError:
        return ControlError(
            BUSY,
            f"another change held the control store for over {self.timeout:g} "
            "seconds: try again (with the same operation ID, a retry is safe)",
        )

    def _open(self, db: sqlite3.Connection) -> None:
        # Switching a new file to WAL fails at once, without the busy timeout, while
        # another process is creating it: wait for that as for any other lock.
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                (mode,) = db.execute("PRAGMA journal_mode=WAL").fetchone()
                break
            except sqlite3.OperationalError as error:
                if not _busy(error) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        if str(mode).lower() != "wal":
            raise ControlError(INTERNAL, f"{self.path} cannot use write-ahead logging")
        db.execute("PRAGMA synchronous=FULL" if self.durable else "PRAGMA synchronous=NORMAL")
        # Migrations run with foreign keys off, as a table rebuild needs (they cannot be
        # switched inside a transaction); migrate() checks them all before committing.
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("BEGIN IMMEDIATE")
        try:
            # A stop request at a service's start waits for the migration's commit.
            with _MIGRATING.under_way():
                migrations.migrate(db, self.path)
                db.execute("COMMIT")
        finally:
            if db.in_transaction:
                db.execute("ROLLBACK")
            db.execute("PRAGMA foreign_keys=ON")


def require_search() -> None:
    """Refuse to open a control store with a SQLite that lacks what the session archive's
    search needs (docs/specs/context-management.md, CM-7): FTS5, and its ``trigram``
    tokenizer, which came with SQLite 3.34. The refusal says which is missing."""
    probe = sqlite3.connect(":memory:")
    try:
        probe.execute("CREATE VIRTUAL TABLE words USING fts5(body)")
        probe.execute("CREATE VIRTUAL TABLE trigrams USING fts5(body, tokenize='trigram')")
    except sqlite3.OperationalError as error:
        missing = "FTS5" if "module" in str(error) else "FTS5's trigram tokenizer (3.34 or later)"
        raise ControlError(
            UNAVAILABLE,
            f"the control store needs SQLite with {missing} for the session archive's "
            f"search; this Python's SQLite {sqlite3.sqlite_version} lacks it ({error})",
        ) from None
    finally:
        probe.close()


def store_path(state_dir: Path) -> Path:
    """The control store's database in a harness state directory."""
    return state_dir / FILE_NAME
