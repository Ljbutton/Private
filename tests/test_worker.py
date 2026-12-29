"""The modelling pass in a worker process.

The process that serves the page stays small by never doing the heavy work
itself: it asks the cheap question (has anything changed?) and hands the
expensive answer to a child that exits when things go quiet. These start real
child processes -- the mechanism is the thing under test.
"""

from __future__ import annotations

import sys
import time

import pytest


@pytest.fixture()
def worker(temp_env, monkeypatch):
    from nflpicker import worker as w

    # A short idle window, so the test of it does not take two and a half
    # minutes; long enough that a slow CI runner does not lose the worker
    # between two jobs that are meant to share it.
    monkeypatch.setenv(w.IDLE_ENV, "20")
    w.stop()
    yield w
    w.stop()


def _exists(pid: int) -> bool:
    """Whether a process is still running, on any of the three platforms the
    suite runs on and without a library the app does not otherwise need."""
    import os

    if sys.platform == "win32":
        import ctypes

        SYNCHRONIZE, STILL_WAITING = 0x00100000, 0x00000102
        handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            return ctypes.windll.kernel32.WaitForSingleObject(handle, 0) == STILL_WAITING
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Still in the table, but possibly only as a zombie waiting to be reaped.
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


def _wait_gone(pid: int, seconds: float = 15.0) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if not _exists(pid):
            return True
        time.sleep(0.2)
    return False


def _latest(db, table: str, key: str, columns: str) -> list[dict]:
    """The newest row per key: a pass appends history rather than replacing it."""
    return db.query(
        f"SELECT {columns} FROM {table} WHERE id IN "            # noqa: S608
        f"(SELECT MAX(id) FROM {table} GROUP BY {key}) ORDER BY {key}")


def _derived(db) -> dict:
    """Everything a pass writes, minus the timestamps it writes it with."""
    return {
        "predictions": _latest(
            db, "predictions", "game_id",
            "game_id, model_version, margin_home, total_points, fair_margin, "
            "fair_total, home_win_prob, market_spread, market_total, spread_edge, "
            "total_edge, components"),
        "ratings": _latest(
            db, "team_ratings", "team, season",
            "team, season, elo, off_epa, def_epa, power, pythagorean, "
            "off_rating, def_rating"),
        "projections": _latest(
            db, "season_projections", "team, season",
            "team, season, wins_actual, losses_actual, exp_wins, wins_p10, "
            "wins_p90, playoff_prob, division_prob, bye_prob, sb_prob"),
        "picks": _latest(db, "pick_history", "contest, season, week",
                         "contest, season, week, payload"),
        "graded": db.query(
            "SELECT game_id, season, week, actual_margin, actual_total, "
            "first_spread, close_spread FROM graded ORDER BY game_id"),
    }


def test_a_job_runs_in_another_process_and_the_process_is_reused(worker):
    import os

    before = worker.spawned
    first = worker.run("ping")
    second = worker.run("ping")
    assert first["pid"] != os.getpid(), "it really is another process"
    assert first["pid"] == second["pid"], "and the same one both times"
    assert worker.spawned - before == 1
    # The whole point of it: the heavy libraries live over there.
    assert {"numpy", "pandas", "sklearn"} <= set(first["loaded"])


def test_stopping_it_ends_the_process(worker):
    worker.run("ping")
    assert worker.running()
    proc = worker._proc
    worker.stop()
    assert not worker.running()
    assert proc.poll() is not None, "the child has exited, not merely been forgotten"


def test_it_leaves_on_its_own_when_it_has_been_quiet(worker, monkeypatch):
    monkeypatch.setenv(worker.IDLE_ENV, "1")
    worker.stop()
    before = worker.spawned
    pid = worker.run("ping")["pid"]
    deadline = time.time() + 15
    while time.time() < deadline and worker._proc.poll() is None:
        time.sleep(0.1)
    assert worker._proc.poll() == 0, "exited cleanly once idle"
    # ...and the next job simply starts another, with nobody the wiser.
    again = worker.run("ping")
    assert again["pid"] != pid
    assert worker.spawned - before == 2


def test_a_worker_that_cannot_start_means_the_work_is_done_here(worker, pipeline,
                                                                monkeypatch):
    """The fallback is the old behaviour, exactly: never a stale board because
    a helper process would not start."""
    from nflpicker import db

    pipeline.refresh()                               # a database worth a pass
    monkeypatch.setattr(worker, "command",
                        lambda port: [sys.executable, "-c", "import sys; sys.exit(3)"])
    pipeline.offload = True
    db.set_meta("recompute_mark", None)
    before = db.get_meta("last_recompute")
    time.sleep(1.1)                                  # the stamp has second resolution
    out = pipeline.recompute()
    assert out.get("predictions"), "the pass ran"
    assert db.get_meta("last_recompute") != before
    assert not worker.running()


def test_a_pass_that_raises_is_reported_not_run_twice(worker, pipeline, monkeypatch):
    from nflpicker import worker as w

    calls = []

    def boom(task, **args):
        calls.append(task)
        raise w.WorkerTaskError("the model fell over")

    monkeypatch.setattr(w, "run", boom)
    pipeline.offload = True
    with pytest.raises(RuntimeError, match="the model fell over"):
        pipeline._in_worker("recompute")
    assert calls == ["recompute"]


def test_the_pass_writes_the_same_numbers_from_either_side(temp_env, worker):
    """Same inputs, same outputs, whichever process does the arithmetic."""
    from nflpicker import db
    from nflpicker.pipeline import Pipeline, RefreshResult

    here = Pipeline()
    here.refresh()
    here.recompute(force=True)
    in_process = _derived(db)
    assert in_process["predictions"] and in_process["picks"]

    there = Pipeline(offload=True)
    result = RefreshResult()
    before = worker.spawned
    out = there.recompute(result, force=True)
    assert worker.spawned - before == 1, "it went to the worker"
    assert there._predictor is None, "and nothing heavy was loaded here"
    assert out.get("predictions"), "the child's summary came back"
    assert result.stages["recompute"]["ok"] is True

    db.close_all()                                   # read what the child wrote
    assert _derived(db) == in_process


def test_a_pass_that_is_not_due_does_not_start_a_worker(temp_env, worker):
    from nflpicker.pipeline import Pipeline, RefreshResult

    Pipeline().refresh()                             # leaves the mark current
    there = Pipeline(offload=True)
    before = worker.spawned
    result = RefreshResult()
    assert there.recompute(result) == {}
    assert result.stages["recompute"].get("skipped") is True
    assert worker.spawned == before


def test_a_setting_changed_after_the_worker_started_still_reaches_it(worker, monkeypatch):
    """A warm worker must not go on computing under yesterday's settings."""
    from nflpicker import worker as w

    w.run("ping")
    monkeypatch.setenv("NFLPICKER_SEASON", "2031")
    seen = {}
    real = w._environment

    def spy():
        env = real()
        seen.update(env)
        return env

    monkeypatch.setattr(w, "_environment", spy)
    w.run("ping")
    assert seen.get("NFLPICKER_SEASON") == "2031"
    assert w.TOKEN_ENV not in seen, "the handshake secret is not passed around"


def test_the_child_adopts_what_it_is_sent(temp_env, monkeypatch):
    from nflpicker import config
    from nflpicker import worker as w

    monkeypatch.setenv("NFLPICKER_SEASON", "2025")
    monkeypatch.setenv("NFLPICKER_GONE", "1")
    w._adopt({"NFLPICKER_SEASON": "2031", "NFLPICKER_DATA_DIR": str(temp_env),
              "NFLPICKER_DEMO": "1"})
    import os

    assert os.environ["NFLPICKER_SEASON"] == "2031"
    assert "NFLPICKER_GONE" not in os.environ, "a setting that was removed is removed"
    assert config.get_config().season_override == 2031


def test_the_app_under_test_never_starts_a_worker_by_accident(temp_env):
    """`create_app()` is what the tests build; only the served app offloads."""
    from fastapi.testclient import TestClient

    from nflpicker import worker as w
    from nflpicker.api import create_app

    before = w.spawned
    app = create_app(start_scheduler=False, bootstrap=False)
    assert app.state.pipeline.offload is False
    with TestClient(app) as client:
        assert client.post("/api/refresh").status_code == 200
    assert w.spawned == before


def test_the_served_app_offloads_unless_told_not_to(temp_env, monkeypatch):
    from nflpicker import config
    from nflpicker.api import create_served_app

    assert create_served_app().state.pipeline.offload is True
    monkeypatch.setenv("NFLPICKER_WORKER", "0")
    config.reset_config()
    assert create_served_app().state.pipeline.offload is False


def test_the_packaged_build_can_start_itself_as_a_worker(monkeypatch):
    from nflpicker import worker as w

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/Applications/TheEdge.app/Contents/MacOS/TheEdge")
    assert w.command(5123) == ["/Applications/TheEdge.app/Contents/MacOS/TheEdge",
                               "--worker", "5123"]


def test_the_entry_point_answers_the_worker_flag_before_opening_a_window():
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "scripts" / "desktop_entry.py").read_text()
    main = src[src.index("def main()"):]
    assert main.index('"--worker"') < main.index("from nflpicker.desktop import run")
    assert main.index('"--worker"') < main.index('"--selftest"')
    # ...and the selftest proves the round trip in the build that ships.
    assert "worker.selfcheck()" in src


def test_a_worker_does_not_outlive_the_app_that_started_it(temp_env):
    """The app can be killed outright -- no shutdown hook runs -- and a helper
    left holding a few hundred megabytes for a window that is gone would be
    the worst thing this design could do."""
    import os
    import subprocess

    code = (
        "import sys, time\n"
        "from nflpicker import worker\n"
        "print(worker.run('ping')['pid'], flush=True)\n"
        "time.sleep(120)\n"
    )
    env = dict(os.environ, NFLPICKER_WORKER_IDLE="600")     # it will not leave by itself
    parent = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                              text=True, env=env)
    try:
        child_pid = int(parent.stdout.readline().strip())
        assert _exists(child_pid)
        parent.kill()                                # no goodbye of any kind
        parent.wait(timeout=10)
        assert _wait_gone(child_pid), (
            "the worker was still running after its parent was killed")
    finally:
        if parent.poll() is None:
            parent.kill()


# ------------------------------------------------- cut off in the middle
#
# A stand-in child that speaks the real protocol and then takes its time, so
# these do not depend on how long a pass happens to take on this machine.

SLOW_CHILD = """
import os, sys, time
from nflpicker import worker as w
def perform(task, args):
    if task == 'ping':
        return {'pid': os.getpid(), 'loaded': []}
    if os.environ.get('NFLPICKER_TEST_DIE'):
        os._exit(9)
    time.sleep(60)
    return {'records': {}, 'value': None}
w._perform = perform
sys.exit(w.main([sys.argv[1]]))
"""


@pytest.fixture()
def slow_worker(worker, monkeypatch):
    monkeypatch.setattr(worker, "command",
                        lambda port: [sys.executable, "-c", SLOW_CHILD, str(port)])
    monkeypatch.setattr(worker, "_deaths", 0)
    monkeypatch.setattr(worker, "_retry_at", 0.0)
    return worker


def test_closing_the_app_does_not_wait_for_a_pass_to_finish(slow_worker):
    """It did: stop() wanted the lock the running job was holding, so closing
    the window mid-pass hung until the pass was over."""
    import threading

    slow_worker.run("ping")
    ended = {}

    def job():
        try:
            slow_worker.run("recompute")
        except Exception as exc:                              # noqa: BLE001
            ended["as"] = exc

    before = slow_worker.spawned
    thread = threading.Thread(target=job)
    thread.start()
    time.sleep(1.0)
    proc = slow_worker._proc
    started = time.monotonic()
    slow_worker.stop()
    assert time.monotonic() - started < 5
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert proc.poll() is not None
    # Reported as a job that did not finish -- not as a missing helper, which
    # would have started the whole pass again inside an app that is closing.
    assert isinstance(ended["as"], slow_worker.WorkerTaskError)
    assert slow_worker.spawned == before
    assert slow_worker._deaths == 0, "being told to stop is not a crash"


def test_a_worker_killed_mid_job_is_not_redone_in_the_window(slow_worker, monkeypatch):
    """The likeliest killer is the operating system, for memory. Doing the
    same work in the process that owns the window would lose the window."""
    monkeypatch.setenv("NFLPICKER_TEST_DIE", "1")
    with pytest.raises(slow_worker.WorkerTaskError, match="stopped partway"):
        slow_worker.run("recompute")

    # ...and it is left alone for a while, not retried on every minute's tick.
    before = slow_worker.spawned
    with pytest.raises(slow_worker.WorkerTaskError, match="trying again in 5m"):
        slow_worker.run("recompute")
    assert slow_worker.spawned == before

    # Once the wait is over it does try, and a second death waits longer.
    monkeypatch.setattr(slow_worker, "_retry_at", 0.0)
    with pytest.raises(slow_worker.WorkerTaskError, match="stopped partway"):
        slow_worker.run("recompute")
    with pytest.raises(slow_worker.WorkerTaskError, match="trying again in 10m"):
        slow_worker.run("recompute")


def test_a_failed_pass_leaves_the_last_good_numbers_and_says_so(slow_worker, pipeline,
                                                               monkeypatch):
    from nflpicker import db

    pipeline.refresh()
    good = db.get_meta("last_recompute")
    monkeypatch.setenv("NFLPICKER_TEST_DIE", "1")
    pipeline.offload = True
    out = pipeline.refresh(["recompute"])
    assert out.stages["recompute"]["ok"] is False
    assert "stopped partway" in out.stages["recompute"]["detail"]
    assert db.get_meta("last_recompute") == good


def test_a_busy_worker_also_leaves_with_the_app(temp_env):
    """Between jobs it is listening and notices at once. Mid-job it is not,
    and a refit would have run on for minutes for a window that had gone."""
    import os
    import subprocess

    code = (
        "import sys, threading, time\n"
        "from nflpicker import worker\n"
        f"child = {SLOW_CHILD!r}\n"
        "worker.command = lambda port: [sys.executable, '-c', child, str(port)]\n"
        "pid = worker.run('ping')['pid']\n"
        "threading.Thread(target=worker.run, args=('recompute',), daemon=True).start()\n"
        "time.sleep(1)\n"
        "print(pid, flush=True)\n"
        "time.sleep(120)\n"
    )
    parent = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                              text=True, env=dict(os.environ))
    try:
        child_pid = int(parent.stdout.readline().strip())
        assert _exists(child_pid)
        parent.kill()
        parent.wait(timeout=10)
        assert _wait_gone(child_pid, 10), "a busy worker outlived the app"
    finally:
        if parent.poll() is None:
            parent.kill()
