"""The stage registry.

Its purpose is that adding a source cannot leave it half-wired, so these check
the wiring itself rather than any one source.
"""

import pytest

from nflpicker import db
from nflpicker.config import get_config
from nflpicker.pipeline import Pipeline
from nflpicker.scheduler import Scheduler
from nflpicker.stages import STAGES, STAGES_BY_NAME, describe, stage_names
from nflpicker.util import now_iso


def test_every_stage_has_a_handler_on_the_pipeline(temp_env):
    """A registered stage with no method would report 'no handler' at runtime
    instead of failing loudly here."""
    pipeline = Pipeline()
    for stage in STAGES:
        assert hasattr(pipeline, stage.method_name()), stage.name


def test_recompute_runs_last(temp_env):
    """It consumes what every other stage produces, so order is load-bearing."""
    assert stage_names()[-1] == "recompute"


def test_recompute_is_not_polled_on_its_own(temp_env):
    assert STAGES_BY_NAME["recompute"].scheduled is False
    assert "recompute" not in Scheduler(Pipeline()).jobs


def test_the_scheduler_builds_its_jobs_from_the_registry(temp_env):
    jobs = set(Scheduler(Pipeline()).jobs)
    expected = set(stage_names(get_config(), scheduled_only=True))
    assert jobs == expected


def test_a_disabled_stage_is_neither_run_nor_polled(temp_env, monkeypatch):
    from nflpicker import config

    monkeypatch.setenv("PREDICTION_MARKETS_ENABLED", "0")
    config.reset_config()
    cfg = config.get_config()
    assert "prediction_markets" not in stage_names(cfg)
    assert "prediction_markets" not in Scheduler(Pipeline()).jobs


def test_intervals_are_positive_and_tunable(temp_env):
    cfg = get_config()
    for stage in STAGES:
        assert stage.interval(cfg) > 0, stage.name


def test_names_are_unique_and_descriptions_present():
    names = [s.name for s in STAGES]
    assert len(names) == len(set(names))
    assert all(s.description for s in STAGES)


def test_describe_matches_the_registry():
    assert [d["name"] for d in describe()] == [s.name for s in STAGES]


def test_refresh_honours_an_explicit_stage_list(pipeline):
    result = pipeline.refresh(["schedule"])
    assert set(result.stages) == {"schedule"}


def test_one_failing_stage_does_not_stop_the_others(pipeline, monkeypatch):
    """Stage isolation is the whole reason a dead feed cannot cost you odds."""
    def boom(self, result):
        raise RuntimeError("feed down")

    monkeypatch.setattr(Pipeline, "refresh_news", boom)
    result = pipeline.refresh(["schedule", "news", "odds"])
    assert result.stages["news"]["ok"] is False
    assert "feed down" in result.stages["news"]["detail"]
    assert result.stages["schedule"]["ok"] is True
    assert result.stages["odds"]["ok"] is True


def test_an_unknown_stage_name_is_ignored_rather_than_crashing(pipeline):
    result = pipeline.refresh(["not_a_stage"])
    assert result.stages == {}


@pytest.mark.usefixtures("temp_env")
def test_stages_that_feed_the_model_are_marked():
    feeding = {s.name for s in STAGES if s.feeds_model}
    assert {"schedule", "odds", "weather", "news", "stats"} <= feeding
    # A comparison-only source must not claim to feed the model.
    assert "prediction_markets" not in feeding


def test_a_plain_refresh_skips_what_is_not_due(pipeline, temp_env):
    """Asking for everything means "catch up on what is due", not "re-fetch the
    world". Before this, each press of the refresh button and each launch of
    the app spent three Odds API credits on a line that had not moved, and
    re-downloaded the nflverse play-by-play release.
    """
    from nflpicker import db

    db.execute(
        "INSERT INTO fetch_log(source, ok, ts, duration_ms, detail) "
        "VALUES('odds', 1, ?, 10, 'seeded')", (now_iso(),))

    called: list[str] = []
    original = pipeline.refresh_odds

    def spy(result, *, force=False):
        called.append("odds")
        return original(result, force=force)

    pipeline.refresh_odds = spy
    result = pipeline.refresh(["odds", "recompute"])
    assert called == ["odds"], "naming a stage forces it"

    called.clear()
    result = pipeline.refresh()
    assert called == [], "a plain refresh leaves a stage inside its interval alone"
    assert result.stages["odds"]["ok"] is True, "skipped is not failed"
    assert result.stages["odds"]["skipped"] is True
    assert "already current" in result.stages["odds"]["detail"]


def test_a_stale_stage_still_runs_on_a_plain_refresh(pipeline, temp_env):
    """The interval is a floor, not a mute button."""
    from datetime import timedelta

    from nflpicker import db
    from nflpicker.util import now

    long_ago = (now() - timedelta(days=3)).isoformat()
    db.execute(
        "INSERT INTO fetch_log(source, ok, ts, duration_ms, detail) "
        "VALUES('odds', 1, ?, 10, 'seeded')", (long_ago,))

    called: list[str] = []
    original = pipeline.refresh_odds
    pipeline.refresh_odds = lambda result, *, force=False: (
        called.append("odds"), original(result, force=force))[1]

    pipeline.refresh()
    assert called == ["odds"]


def test_recompute_is_never_skipped(pipeline, temp_env):
    """It is local arithmetic over whatever the stages just stored, and seeing
    its output is the reason a refresh was asked for at all."""
    from nflpicker import db
    from nflpicker.stages import STAGES_BY_NAME

    db.execute(
        "INSERT INTO fetch_log(source, ok, ts, duration_ms, detail) "
        "VALUES('recompute', 1, ?, 10, 'seeded')", (now_iso(),))
    assert STAGES_BY_NAME["recompute"].always is True

    called: list[str] = []
    pipeline.refresh_recompute = lambda result, force=False: called.append("recompute")
    pipeline.refresh()
    assert called == ["recompute"], "a recent run does not excuse it"


def test_no_network_stage_is_marked_always(temp_env):
    """`always` exists for local work. A stage that costs a network call, or
    money, has an interval for a reason -- marking one always would restore
    exactly the bug the interval check was added to fix."""
    from nflpicker.stages import STAGES

    always = {s.name for s in STAGES if s.always}
    assert always == {"recompute"}, f"unexpected always-on stages: {always}"


def test_the_recompute_stops_when_nothing_has_arrived(pipeline, temp_env):
    """`always` means "not skipped for being recent". It does not mean
    "re-derive the same numbers from the same rows every minute".

    This was the bulk of what made a refresh something you could feel: the
    model over the whole database and twenty thousand replays of the season,
    once a minute, on minutes where no score had moved and no line had been
    fetched.
    """
    from nflpicker import db
    from nflpicker.pipeline import RefreshResult

    season = pipeline.season()
    db.execute(
        "INSERT INTO games(game_id, season, week, season_type, kickoff, home, away,"
        " home_score, away_score, status, updated_at) "
        "VALUES('skip-1', ?, 1, 'REG', '2026-09-10T00:00:00+00:00', 'KC', 'BUF',"
        " 21, 17, 'final', '2026-09-10T04:00:00+00:00')", (season,))
    db.set_meta("recompute_mark", list(pipeline.recompute_fingerprint()))
    # And recently enough that the ceiling is not what decides this. A
    # database that has never recomputed is always overdue, which is right,
    # and would make this test pass for the wrong reason.
    db.set_meta("last_recompute", now_iso())

    result = RefreshResult()
    pipeline.recompute(result, force=False)
    row = result.to_dict()["stages"]["recompute"]
    assert row["ok"] and row["skipped"]
    assert "nothing has changed" in row["detail"]


def test_naming_the_recompute_still_forces_it(pipeline, temp_env):
    """The same rule as every other stage on the list, and what the button
    in Settings relies on."""
    from nflpicker import db

    ran: list[bool] = []
    pipeline.refresh_recompute = lambda result, force=False: ran.append(force)
    pipeline.refresh()
    assert ran == [False], "the automatic pass leaves the decision to the mark"
    pipeline.refresh(["recompute"])
    assert ran == [False, True], "naming it forces it"
    assert db  # the module the stage writes its mark through


def test_a_changed_score_moves_the_fingerprint(pipeline, temp_env):
    """The skip has to be safe in exactly one direction: anything that
    changes what the pass would produce must change the mark."""
    from nflpicker import db

    season = pipeline.season()
    before = pipeline.recompute_fingerprint()
    db.execute(
        "INSERT INTO games(game_id, season, week, season_type, kickoff, home, away,"
        " home_score, away_score, status, updated_at) "
        "VALUES('fp-1', ?, 1, 'REG', '2026-09-10T00:00:00+00:00', 'KC', 'BUF',"
        " 21, 17, 'final', '2099-01-01T00:00:00+00:00')", (season,))
    assert pipeline.recompute_fingerprint() != before


def test_refetching_the_same_game_does_not_move_the_fingerprint(pipeline, temp_env):
    """The fix that makes the whole gate work.

    `upsert_games` used to stamp `updated_at` unconditionally, so every
    scoreboard fetch touched all two hundred and seventy-two rows and
    MAX(updated_at) moved whether or not a point had been scored. The gate
    reads that column, so on a quiet Tuesday the model was rebuilt every five
    minutes to produce the numbers already on screen.
    """
    game = {
        "game_id": "fp-2", "season": pipeline.season(), "week": 1,
        "season_type": "REG", "kickoff": "2026-09-10T00:00:00+00:00",
        "home": "KC", "away": "BUF", "home_score": 21, "away_score": 17,
        "status": "final",
    }
    pipeline.upsert_games([game])
    settled = pipeline.recompute_fingerprint()

    pipeline.upsert_games([game])            # the same game, fetched again
    assert pipeline.recompute_fingerprint() == settled, "nothing changed"

    pipeline.upsert_games([{**game, "home_score": 28}])
    assert pipeline.recompute_fingerprint() != settled, "a touchdown did"


def test_a_score_arriving_where_there_was_none_counts_as_a_change(pipeline, temp_env):
    """`IS NOT` rather than `<>`, because `<>` is NULL when either side is --
    which is falsey, so a score appearing for the first time would have been
    the change the comparison missed."""
    game = {
        "game_id": "fp-3", "season": pipeline.season(), "week": 1,
        "season_type": "REG", "kickoff": "2026-09-10T00:00:00+00:00",
        "home": "KC", "away": "BUF", "status": "scheduled",
    }
    pipeline.upsert_games([game])
    before = pipeline.recompute_fingerprint()
    pipeline.upsert_games([{**game, "home_score": 0, "away_score": 0,
                            "status": "in_progress"}])
    assert pipeline.recompute_fingerprint() != before


def test_the_pass_comes_round_on_the_calendar_even_when_nothing_arrives(
        pipeline, temp_env, monkeypatch):
    """The ceiling. Some of what a recompute does is keyed to the calendar
    rather than to its inputs -- the weekly ranking cut above all -- so a
    quiet stretch must not be able to hold it off for ever."""
    from nflpicker import db

    db.set_meta("last_recompute", "2020-01-01T00:00:00+00:00")
    assert pipeline.recompute_overdue()

    db.set_meta("last_recompute", now_iso())
    assert not pipeline.recompute_overdue()

    db.set_meta("last_recompute", None)
    assert pipeline.recompute_overdue(), "never run is always due"


# --------------------------------------------------- launches, and the demo
#
# Two ways the expensive pass used to run when nothing had changed.

def test_a_launch_fetches_but_leaves_the_pass_to_its_gate(pipeline, monkeypatch):
    """Opening the app is not, by itself, a reason to replay the season."""
    pipeline.refresh()                               # first run: everything
    seen = {}
    real = pipeline.refresh

    def spy(stages=None, **kwargs):
        seen["stages"], seen["kwargs"] = stages, kwargs
        return real(stages, **kwargs)

    monkeypatch.setattr(pipeline, "refresh", spy)
    pipeline.bootstrap()
    assert seen["stages"] == ["odds", "news", "recompute"]
    assert seen["kwargs"].get("force_recompute") is False


def test_a_launch_with_nothing_new_does_not_run_the_pass(pipeline, monkeypatch):
    pipeline.refresh()
    # Nothing arrives: the fetches find the database as they left it.
    monkeypatch.setattr(pipeline, "refresh_odds", lambda result, force=False: None)
    monkeypatch.setattr(pipeline, "refresh_news", lambda result: None)
    before = db.get_meta("last_recompute")
    out = pipeline.bootstrap()
    assert out.stages["recompute"].get("skipped") is True
    assert db.get_meta("last_recompute") == before


def test_a_launch_still_runs_the_pass_when_something_did_arrive(pipeline, monkeypatch):
    pipeline.refresh()
    monkeypatch.setattr(pipeline, "refresh_news", lambda result: None)

    def a_line_moved(result, force=False):
        db.execute("UPDATE games SET home_score = COALESCE(home_score, 0) + 7, "
                   "updated_at = '2031-01-01T00:00:00+00:00' WHERE game_id = "
                   "(SELECT game_id FROM games WHERE status = 'final' LIMIT 1)")

    monkeypatch.setattr(pipeline, "refresh_odds", a_line_moved)
    out = pipeline.bootstrap()
    assert out.stages["recompute"]["ok"] is True
    assert not out.stages["recompute"].get("skipped")


def test_an_updated_build_is_a_reason_to_recompute(pipeline, monkeypatch):
    """A launch no longer forces a pass, so new code has to be able to ask."""
    from nflpicker import pipeline as pipeline_module

    pipeline.refresh()
    settled = pipeline.recompute_fingerprint()
    monkeypatch.setattr(pipeline_module, "_build_mark", lambda: "9.9:abc1234")
    assert pipeline.recompute_fingerprint() != settled


def test_the_demo_does_not_regenerate_its_statistics_every_minute(pipeline):
    """It never recorded that the stage had run, so the stage was always due:
    new timestamps each tick, a moved fingerprint, and the whole pass re-run
    once a minute on a season that cannot change."""
    pipeline.refresh()
    assert pipeline.last_success("stats") is not None

    stamp = db.query_one("SELECT MAX(updated_at) AS u FROM team_game_stats")["u"]
    mark = pipeline.recompute_fingerprint()
    out = pipeline.refresh()                         # the page's quiet tick
    assert out.stages["stats"].get("skipped") is True
    assert db.query_one("SELECT MAX(updated_at) AS u FROM team_game_stats")["u"] == stamp
    assert pipeline.recompute_fingerprint() == mark
    assert out.stages["recompute"].get("skipped") is True
