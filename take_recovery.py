"""Crash recovery for captured MIDI. Only the worker opens or writes journal files."""
from datetime import datetime
from pathlib import Path
import queue
import sqlite3
import struct
import threading
import time
from uuid import uuid4

from mididoc import Document


_EVENT = struct.Struct("<dBBB")
_INTERVAL = 1.0


class TakeRecovery:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.results = queue.SimpleQueue()
        self._jobs = queue.Queue()
        self._connections = {}
        self._pending = {}
        self._last_error = None
        self._thread = threading.Thread(target=self._run, name="MIDI recovery", daemon=True)
        self._thread.start()
        self._jobs.put(("scan",))

    @staticmethod
    def new_key():
        return datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-" + uuid4().hex

    def append(self, key, events, end=None, *, final=False):
        self._jobs.put(("append", key, events, end, final))

    def snapshot(self, key, document):
        self._jobs.put(("snapshot", key, document))

    def restore(self, key):
        self._jobs.put(("restore", key))

    def release(self, key, *, discard=False):
        if key:
            self._jobs.put(("release", key, discard))

    def close(self):
        self._jobs.put(("close",))
        self._thread.join()

    def _path(self, key):
        return self.directory / (key + ".take")

    def _connect(self, key, *, create=False):
        if key in self._connections:
            return self._connections[key]
        path = self._path(key)
        if create:
            self.directory.mkdir(parents=True, exist_ok=True)
        elif not path.is_file():
            raise FileNotFoundError(path)
        # An exclusive SQLite connection retains the OS lock between commits.
        # A second Studio window cannot recover a take that's still being played.
        db = (sqlite3.connect(path, timeout=0) if create else
              sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=0))
        try:
            db.execute("PRAGMA locking_mode=EXCLUSIVE")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN EXCLUSIVE")
            if create:
                db.execute("CREATE TABLE IF NOT EXISTS state (end REAL, midi BLOB)")
                db.execute("CREATE TABLE IF NOT EXISTS batches (events BLOB)")
                db.execute("INSERT INTO state SELECT 0, NULL WHERE NOT EXISTS (SELECT 1 FROM state)")
            db.commit()
        except Exception:
            db.close()
            raise
        self._connections[key] = db
        return db

    def _scan(self):
        keys = []
        for path in self.directory.glob("*.take"):
            key = path.stem
            try:
                db = self._connect(key)
                row = db.execute("SELECT midi IS NOT NULL OR EXISTS(SELECT 1 FROM batches) FROM state").fetchone()
                if row and row[0]:
                    keys.append(key)
            except (OSError, sqlite3.Error) as exc:
                # Another window can release/delete its draft during discovery.
                # An unreadable draft must not hide healthy neighbouring takes.
                if path.is_file() and getattr(exc, "sqlite_errorcode", None) not in (
                        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    self._warn(f"{path.name} · {exc}")
            finally:
                self._release(key, False)
        self.results.put(("available", sorted(keys, reverse=True)))

    def _restore(self, key):
        db = self._connect(key)
        end, midi = db.execute("SELECT end, midi FROM state").fetchone()
        if midi is not None:
            doc = Document.from_bytes(midi)
        else:
            events = (event for data, in db.execute("SELECT events FROM batches ORDER BY rowid")
                      for event in _EVENT.iter_unpack(data))
            doc = Document.from_events(events, end=end)
        self.results.put(("restored", (key, doc)))

    def _flush(self, key):
        if key not in self._pending:
            return
        batches, end = self._pending[key]
        db = self._connect(key, create=True)
        # A torn commit after power loss rolls back to the last complete batch.
        with db:
            db.executemany("INSERT INTO batches VALUES (?)", ((data,) for data in batches))
            db.execute("UPDATE state SET end=max(end, ?)", (end,))
        del self._pending[key]

    def _release(self, key, discard):
        db = self._connections.pop(key, None)
        if discard:
            self._pending.pop(key, None)
        if db is None:
            return
        try:
            if discard:
                with db:
                    db.execute("DELETE FROM state")
                    db.execute("DELETE FROM batches")
        finally:
            db.close()
        if discard:
            self._path(key).unlink(missing_ok=True)

    def _warn(self, exc):
        message = str(exc)
        if message != self._last_error:
            self.results.put(("warning", message))
            self._last_error = message

    def _run(self):
        deadline = 0.
        while True:
            try:
                job = self._jobs.get(timeout=max(0, deadline - time.monotonic()) if self._pending else None)
            except queue.Empty:
                job = ()
            try:
                if job:
                    op, *args = job
                    if op == "close":
                        break
                    if op == "scan":
                        self._scan()
                    elif op == "append":
                        key, events, end, final = args
                        batches, old_end = self._pending.get(key, ([], 0.))
                        if events:
                            batches.append(b"".join(_EVENT.pack(*event) for event in events))
                        self._pending[key] = (batches, max(old_end, end or 0.))
                        if final:
                            self._flush(key)
                    elif op == "snapshot":
                        key, document = args
                        midi = document.midi_bytes()
                        db = self._connect(key, create=True)
                        with db:
                            db.execute("UPDATE state SET midi=?, end=?", (midi, document.duration))
                            db.execute("DELETE FROM batches")
                        self._pending.pop(key, None)
                    elif op == "restore":
                        self._restore(*args)
                    elif op == "release":
                        self._release(*args)
            except Exception as exc:
                if job and job[0] == "restore":
                    self._release(job[1], False)
                    self.results.put(("restore_failed", job[1]))
                self._warn(exc)
            if self._pending and time.monotonic() >= deadline:
                for key in list(self._pending):
                    try:
                        self._flush(key)
                    except Exception as exc:
                        self._warn(exc)
                deadline = time.monotonic() + _INTERVAL
        for key in list(self._pending):
            try:
                self._flush(key)
            except Exception as exc:
                self._warn(exc)
        for db in self._connections.values():
            db.close()
        self._connections.clear()
