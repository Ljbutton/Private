"""The modelling pass, in a process that exits when things go quiet.

The app is two programs that used to be one. Serving the page needs a web
framework and SQLite: about 75 MB. Thinking about football needs pandas,
scikit-learn and scipy: about 300 MB more, most of it the libraries themselves
rather than any data. Python does not give that back -- once they are
imported they stay imported -- so the first pass after launch set the app's
memory for the rest of the day, and the window that sits open on a desk all
Sunday showing a scoreboard carried the whole scientific stack to do it.

So the pass runs here instead: a child process that imports the heavy
libraries, does the work against the same database, and goes away. The
operating system gets every byte back, which is the only way it ever does.

**It stays up while it is busy.** A one-shot process would pay the imports --
about a second and a half, several on a slow disk -- on every pass, and on a
game day the pass is due every minute or so. So the worker waits for the next
job, and only exits after it has gone ``IDLE_SECONDS`` without one. Memory is
held through a burst of work and released when the burst is over.

**A worker that cannot start falls back to doing the work in-process**, which
is exactly what the app did before this file existed. Failing to start a
helper must never be the reason the numbers went stale. A failure of the
*work* is different: an exception raised by the pass is carried back and
raised here, because running it a second time in this process would only
raise it again.

**A worker that dies partway is not retried in-process either.** The likeliest
reason, on the machines this file exists for, is that the operating system
killed it for memory -- and repeating the same work inside the process that
owns the window would get the window killed instead. It is reported as a
failed pass, the page keeps the last good numbers, and the next attempt waits
a while (see ``_note_death``) rather than failing again every minute.

The two ends talk over a loopback socket with length-prefixed JSON. Not
stdin and stdout: a windowed build has neither (see ``ensure_stdio`` in
scripts/desktop_entry.py for what that cost last time). Not pickle: the
socket is on localhost, and anything that can connect to it should be able to
ask for a recompute and nothing more.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import os
import secrets
import select
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("nflpicker.worker")

# How long the worker waits for another job before giving its memory back.
# Longer than the page's minute tick, so a game day keeps one process warm
# instead of starting sixty an hour; short enough that an idle app is back to
# its small self a few minutes after the last result comes in.
IDLE_SECONDS = 150.0
# Starting means a cold interpreter and the frozen bundle's imports, possibly
# on a spinning disk with a virus scanner reading every file first.
START_TIMEOUT = 180.0
# A model refit walks twenty seasons forward; give it room.
TASK_TIMEOUT = 45 * 60.0
# After a worker dies partway: five minutes, doubling to an hour.
RETRY_FIRST = 5 * 60.0
RETRY_MAX = 60 * 60.0

TOKEN_ENV = "NFLPICKER_WORKER_TOKEN"
IDLE_ENV = "NFLPICKER_WORKER_IDLE"
FLAG = "--worker"

TASKS = ("ping", "recompute", "stats", "retrain")


class WorkerUnavailable(RuntimeError):
    """The helper could not be used. The caller does the work itself."""


class WorkerTaskError(RuntimeError):
    """The work itself raised. Doing it again here would raise it again."""


# ------------------------------------------------------------------ framing

def _send(sock: socket.socket, message: dict) -> None:
    data = json.dumps(message).encode("utf-8")
    sock.sendall(struct.pack(">I", len(data)) + data)


def _read_exact(sock: socket.socket, n: int) -> bytes | None:
    chunks = []
    while n:
        chunk = sock.recv(n)
        if not chunk:
            return None
        chunks.append(chunk)
        n -= len(chunk)
    return b"".join(chunks)


def _recv(sock: socket.socket) -> dict | None:
    """One message, or None when the other end has gone."""
    head = _read_exact(sock, 4)
    if head is None:
        return None
    (size,) = struct.unpack(">I", head)
    if size > 64 * 1024 * 1024:
        raise ValueError("oversized message")
    body = _read_exact(sock, size)
    if body is None:
        return None
    return json.loads(body.decode("utf-8"))


# --------------------------------------------------------------- parent side

_lock = threading.RLock()
_proc: subprocess.Popen | None = None
_conn: socket.socket | None = None
_counter = 0
# Bumped by stop(). A job remembers the value it started under, so one that is
# cut off because the app is closing knows not to be started again.
_generation = 0
_deaths = 0
_retry_at = 0.0
# How many children this process has started. The tests read it to tell a
# reused worker from a new one, and it is the honest answer to "is this
# actually saving anything".
spawned = 0


def command(port: int) -> list[str]:
    """How to start a worker from this copy of the app.

    A packaged build has no ``python -m``: the executable *is* the app, so it
    is run again with a flag its entry point looks for before it opens a
    window -- the same route ``--selftest`` takes, which CI already proves
    works on both platforms.
    """
    if getattr(sys, "frozen", False):
        return [sys.executable, FLAG, str(port)]
    return [sys.executable, "-m", "nflpicker.worker", str(port)]


def _log_file():
    """Where the child's stderr goes. A helper that dies silently is the worst
    kind, and a windowed build has no console for it to die into."""
    try:
        from .config import get_config

        logs = Path(get_config().data_dir) / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        return open(logs / "worker.log", "a", encoding="utf-8", buffering=1)
    except Exception:                                         # noqa: BLE001
        return subprocess.DEVNULL


def _alive() -> bool:
    return _proc is not None and _proc.poll() is None and _conn is not None


def _note_death() -> None:
    """A worker died doing a job. Leave it alone for a while.

    Without this, a machine too small for the pass would be driven into the
    ground by it: the page asks for a refresh every minute, the pass is still
    due because it never finished, and each attempt fills memory to the point
    of being killed again.
    """
    global _deaths, _retry_at
    _deaths += 1
    wait = min(RETRY_FIRST * 2 ** (_deaths - 1), RETRY_MAX)
    _retry_at = time.monotonic() + wait
    log.warning("worker died during a job (%d in a row); next attempt in %d min",
                _deaths, wait // 60)


def _discard() -> None:
    """Forget the current worker, making sure it is not left running."""
    global _proc, _conn
    if _conn is not None:
        with contextlib.suppress(OSError):
            _conn.close()
    if _proc is not None and _proc.poll() is None:
        with contextlib.suppress(Exception):
            _proc.kill()
        with contextlib.suppress(Exception):
            _proc.wait(timeout=10)
    _proc = None
    _conn = None


def _start() -> None:
    global _proc, _conn, spawned
    _discard()
    token = secrets.token_hex(16)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    out = _log_file()
    try:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        server.settimeout(START_TIMEOUT)
        port = server.getsockname()[1]

        env = dict(os.environ)
        # In the environment, not on the command line, where any other user
        # on the machine could read it out of the process list.
        env[TOKEN_ENV] = token
        flags = 0
        if sys.platform == "win32":
            # No console flashing up behind the window, and below the window's
            # own priority: on a two-core machine the pass must not be what
            # makes a click feel slow.
            flags = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
        try:
            proc = subprocess.Popen(                             # noqa: S603
                command(port), env=env, stdin=subprocess.DEVNULL,
                stdout=out, stderr=out, creationflags=flags)
        except OSError as exc:
            raise WorkerUnavailable(f"could not start: {exc}") from exc
        # Recorded before it has connected, so that stop() can reach a child
        # that is still on its way up. _alive() wants a connection as well.
        _proc = proc
        spawned += 1

        deadline = time.monotonic() + START_TIMEOUT
        conn = None
        while conn is None:
            # Short accepts, so a child that died on the way up is noticed
            # now rather than after the whole start-up allowance.
            server.settimeout(0.5)
            try:
                conn, _ = server.accept()
            except TimeoutError:
                if proc.poll() is not None:
                    raise WorkerUnavailable(
                        f"exited with {proc.returncode} before connecting") from None
                if time.monotonic() > deadline:
                    with contextlib.suppress(Exception):
                        proc.kill()
                    raise WorkerUnavailable("did not connect in time") from None
        conn.settimeout(30.0)
        try:
            hello = _recv(conn)
        except (OSError, ValueError) as exc:
            hello = None
            log.debug("bad hello: %s", exc)
        if not hello or not hmac.compare_digest(str(hello.get("hello") or ""), token):
            with contextlib.suppress(OSError):
                conn.close()
            with contextlib.suppress(Exception):
                proc.kill()
            raise WorkerUnavailable("did not identify itself")
        _proc, _conn = proc, conn
    finally:
        with contextlib.suppress(OSError):
            server.close()
        if out is not subprocess.DEVNULL:
            with contextlib.suppress(Exception):
                out.close()


def _environment() -> dict:
    """The settings a pass should run under: this process's, as of now.

    A worker that outlives a change made in Settings would go on computing
    with the old season, the old key, the old survivor horizon -- so every
    job carries the environment it should see, and the child adopts it.
    """
    return {k: v for k, v in os.environ.items() if k != TOKEN_ENV}


def run(task: str, **args) -> dict:
    """Run one task in the worker and return what it produced.

    Raises ``WorkerUnavailable`` when the helper could not be used at all --
    the caller then does the work in-process -- and ``WorkerTaskError`` when
    the work was done and failed.
    """
    global _counter, _deaths
    if task not in TASKS:
        raise ValueError(f"unknown worker task: {task}")
    generation = _generation

    def closing() -> bool:
        return generation != _generation

    with _lock:
        if closing():
            raise WorkerTaskError("the app is closing")
        if task != "ping" and time.monotonic() < _retry_at:
            minutes = max(1, round((_retry_at - time.monotonic()) / 60))
            raise WorkerTaskError(
                f"the modelling process was cut short last time; trying again in {minutes}m")
        for attempt in (1, 2):
            fresh = not _alive()
            if fresh:
                try:
                    _start()
                except WorkerUnavailable:
                    if closing():
                        raise WorkerTaskError("the app is closing") from None
                    raise
            _counter += 1
            job = _counter
            assert _conn is not None
            try:
                _conn.settimeout(30.0)
                _send(_conn, {"id": job, "task": task, "args": args,
                              "env": _environment()})
                ack = _recv(_conn)
            except (OSError, ValueError):
                ack = None
            if not ack or ack.get("ack") != job:
                # It had already gone -- idle long enough to exit just as this
                # job was on its way. Nothing was started, so starting another
                # and asking again is safe. Once.
                _discard()
                if closing():
                    raise WorkerTaskError("the app is closing")
                if fresh or attempt == 2:
                    raise WorkerUnavailable("did not accept the job")
                continue
            try:
                _conn.settimeout(TASK_TIMEOUT)
                reply = _recv(_conn)
            except TimeoutError:
                _discard()
                raise WorkerTaskError(
                    f"{task} did not finish within {int(TASK_TIMEOUT // 60)} minutes") from None
            except (OSError, ValueError) as exc:
                log.debug("connection lost during %s: %s", task, exc)
                reply = None
            if reply is None:
                proc = _proc
                if proc is not None:
                    # The socket closes a moment before the exit code exists.
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=5)
                code = proc.poll() if proc is not None else None
                _discard()
                if closing():
                    raise WorkerTaskError("the app is closing")
                _note_death()
                raise WorkerTaskError(
                    f"the modelling process stopped partway through (exit {code})")
            if task != "ping":
                _deaths = 0
            if not reply.get("ok"):
                raise WorkerTaskError(str(reply.get("error") or f"{task} failed"))
            return reply
    raise WorkerUnavailable("no worker")              # pragma: no cover


def exclusive() -> threading.RLock:
    """The lock ``run`` takes, for a caller that needs to check something and
    then act on it without another pass slipping in between."""
    return _lock


def stop() -> None:
    """Shut the worker down now. The app calls this on its way out.

    It must not wait for a job in flight. ``run`` holds the lock for as long
    as a job takes -- minutes, for a refit -- so taking the lock first meant
    that closing the window mid-pass did nothing until the pass was over. A
    worker that is busy is killed instead: everything it writes is a SQLite
    transaction or a rename, so there is no half-done state to leave behind.
    """
    global _generation
    _generation += 1
    if not _lock.acquire(blocking=False):
        busy = _proc
        if busy is not None:
            with contextlib.suppress(Exception):
                busy.kill()
        # The thread that was waiting on it wakes to a closed socket, sees
        # that the generation has moved on, and lets go of the lock.
        if not _lock.acquire(timeout=10):
            return
    try:
        if _alive():
            with contextlib.suppress(OSError, ValueError):
                assert _conn is not None
                _conn.settimeout(5.0)
                _send(_conn, {"task": "stop"})
            if _proc is not None:
                with contextlib.suppress(Exception):
                    _proc.wait(timeout=5)
        _discard()
    finally:
        _lock.release()


def running() -> bool:
    return _alive()


def selfcheck() -> tuple[bool, str]:
    """Start a worker, have it load everything a pass needs, and stop it.

    For the packaged build's selftest. The worker is the executable running
    itself with a flag, and whether that works -- and whether the bundle
    carries the libraries the *child* imports -- is exactly the kind of thing
    that is true in a checkout and false in an installer.
    """
    try:
        reply = run("ping")
    except Exception as exc:                                  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        stop()
    return True, f"worker ok (pid {reply.get('pid')}, loaded {reply.get('loaded')})"


# ---------------------------------------------------------------- child side

def _lower_priority() -> None:
    # Windows gets its priority class from the creation flags instead.
    if hasattr(os, "nice"):
        with contextlib.suppress(OSError):
            os.nice(5)


@contextlib.contextmanager
def _leave_with_parent(sock: socket.socket):
    """Exit if the app goes away while a job is running.

    Between jobs the worker is reading the socket and notices at once. During
    one it is not, and an app that was killed outright cannot say goodbye --
    so a refit would go on for minutes, holding everything it holds, for a
    window that is gone. The parent sends nothing while a job runs, so the
    socket becoming readable can only mean it has closed.
    """
    done = threading.Event()

    def watch() -> None:
        while not done.is_set():
            try:
                ready, _, _ = select.select([sock], [], [], 1.0)
                if ready and not done.is_set() and sock.recv(1, socket.MSG_PEEK) == b"":
                    os._exit(0)
            except (OSError, ValueError):
                if not done.is_set():
                    os._exit(0)

    thread = threading.Thread(target=watch, name="parent-watch", daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join(timeout=3)


def _adopt(env: dict | None) -> None:
    """Take on the parent's settings as they stand for this job."""
    if not isinstance(env, dict):
        return
    for name in [k for k in os.environ if k.startswith("NFLPICKER_")]:
        if name not in env and name != TOKEN_ENV:
            os.environ.pop(name, None)
    for name, value in env.items():
        if name != TOKEN_ENV:
            os.environ[name] = str(value)
    from . import config

    config.reset_config()


def _perform(task: str, args: dict) -> dict:
    if task == "ping":
        # Everything a real pass imports, so a bundle that left one out fails
        # here, in the selftest, and not on a customer's first Sunday.
        import joblib  # noqa: F401
        import numpy  # noqa: F401
        import pandas  # noqa: F401
        import scipy.special  # noqa: F401
        import sklearn.ensemble  # noqa: F401
        import sklearn.isotonic  # noqa: F401

        from . import db
        from .ml import features, predict, train  # noqa: F401
        from .sim import season  # noqa: F401

        db.query_one("SELECT 1 AS one")
        loaded = [m for m in ("numpy", "pandas", "scipy", "sklearn", "joblib")
                  if m in sys.modules]
        return {"pid": os.getpid(), "loaded": loaded}

    from .pipeline import Pipeline, RefreshResult

    # A new pipeline for each job: whatever the last one cached -- the model
    # above all -- may have been replaced on disk since.
    pipeline = Pipeline()
    result = RefreshResult()
    if task == "recompute":
        # Forced, because the gate has already been asked: the process that
        # sent this job checked the fingerprint before it bothered to.
        value = pipeline.recompute(result, force=True)
        return {"records": result.stages, "value": value}
    if task == "stats":
        pipeline.refresh_stats(result)
        return {"records": result.stages, "value": None}
    if task == "retrain":
        detail = pipeline._retrain(int(args["completed"]), int(args["new_games"]))
        return {"records": {}, "value": detail}
    raise ValueError(f"unknown worker task: {task}")


def main(argv: list[str] | None = None) -> int:
    """The worker's whole life: connect, do jobs until it is quiet, leave."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print("usage: python -m nflpicker.worker <port>", file=sys.stderr)
        return 2
    port = int(argv[0])
    token = os.environ.pop(TOKEN_ENV, "")
    try:
        idle = float(os.environ.get(IDLE_ENV) or IDLE_SECONDS)
    except ValueError:
        idle = IDLE_SECONDS
    _lower_priority()

    with socket.create_connection(("127.0.0.1", port), timeout=30.0) as sock:
        _send(sock, {"hello": token, "pid": os.getpid()})
        while True:
            sock.settimeout(idle)
            try:
                message = _recv(sock)
            except TimeoutError:
                return 0            # quiet for long enough: give the memory back
            except (OSError, ValueError):
                return 0
            if message is None or message.get("task") == "stop":
                return 0            # the app has gone, or said so
            sock.settimeout(None)
            _send(sock, {"ack": message.get("id")})
            try:
                with _leave_with_parent(sock):
                    _adopt(message.get("env"))
                    reply = {"ok": True, **_perform(str(message.get("task")),
                                                     message.get("args") or {})}
            except Exception as exc:                          # noqa: BLE001
                log.exception("worker task failed")
                reply = {"ok": False, "error": str(exc), "type": type(exc).__name__}
            try:
                _send(sock, {"id": message.get("id"), **reply})
            except (OSError, TypeError, ValueError) as exc:
                # The result could not be sent -- most likely something in it
                # that JSON has no word for. Say so rather than hang the caller.
                with contextlib.suppress(OSError):
                    _send(sock, {"id": message.get("id"), "ok": False,
                                 "error": f"could not return the result: {exc}"})


if __name__ == "__main__":
    sys.exit(main())
