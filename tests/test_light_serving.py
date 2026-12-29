"""The process that serves the page stays small.

Serving the page needs a web framework and SQLite. The modelling pass needs
pandas, scikit-learn and scipy, which cost 1.4 seconds to import and about
200 MB to hold -- and they used to be imported before the first request, by
every launch, whether or not a pass was ever run.

These run in a fresh interpreter, because the test process itself has
already imported everything and `sys.modules` would prove nothing.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

HEAVY = ("numpy", "pandas", "scipy", "sklearn", "pyarrow", "joblib")

PROBE = r"""
import json, sys
HEAVY = __HEAVY__
loaded = lambda: sorted(m for m in HEAVY if m in sys.modules)

from nflpicker.api import create_app
report = {"after_import": loaded()}

from fastapi.testclient import TestClient
app = create_app(start_scheduler=False, bootstrap=False)
culprits = {}
with TestClient(app) as c:
    state = c.get("/api/state").json()
    season, week = state["season"], state["week"]
    report["model"] = state["model"]["version"]
    games = c.get(f"/api/games?week={week}&season={season}").json()
    games = games.get("games") or games
    paths = [
        f"/api/games?week={week}&season={season}",
        f"/api/picks?week={week}&season={season}",
        # Another week's board is built on request, survivor plan and all.
        f"/api/picks?week={max(1, week - 3)}&season={season}",
        f"/api/picks?week={week + 2}&season={season}",
        f"/api/my-picks?season={season}&week={week}",
        f"/api/teams?season={season}&week={week}",
        f"/api/power/history?season={season}&week={week}",
        f"/api/scoreboard?season={season}",
        f"/api/playoffs?season={season}",
        f"/api/survivor/tracker?season={season}",
        "/api/news?limit=80", "/api/settings", "/api/sharing", "/api/license",
        f"/api/live?season={season}&week={week}",
        f"/api/game/{games[0]['game_id']}",
        f"/api/team/{games[0]['home']}?season={season}",
        f"/api/alerts?game_id={games[0]['game_id']}",
    ]
    statuses = {}
    for path in paths:
        before = set(loaded())
        statuses[path.split("?")[0]] = c.get(path).status_code
        new = set(loaded()) - before
        if new:
            culprits[path] = sorted(new)
    # The refresh the page asks for once a minute, with nothing new to find.
    before = set(loaded())
    statuses["POST /api/refresh"] = c.post("/api/refresh").status_code
    new = set(loaded()) - before
    if new:
        culprits["POST /api/refresh"] = sorted(new)
# What a question to the assistant is answered from. It read the training
# report through ml.train, which imported scikit-learn to open a JSON file.
before = set(loaded())
from nflpicker import assistant
assistant.context(season, week)
new = set(loaded()) - before
if new:
    culprits["the assistant's context"] = sorted(new)
report["statuses"] = statuses
report["culprits"] = culprits
report["at_end"] = loaded()
print("PROBE " + json.dumps(report))
""".replace("__HEAVY__", repr(HEAVY))


def _probe(env: dict) -> dict:
    out = subprocess.run([sys.executable, "-c", PROBE], capture_output=True,
                         text=True, timeout=180, env=env)
    assert out.returncode == 0, out.stderr[-2000:]
    line = next(x for x in out.stdout.splitlines() if x.startswith("PROBE "))
    return json.loads(line[len("PROBE "):])


def test_importing_the_app_loads_no_scientific_library():
    code = ("import sys, nflpicker.api\n"
            f"print(sorted(m for m in {HEAVY!r} if m in sys.modules))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip() == "[]", (
        "something on the serving path imports a scientific library at module "
        "level again; that is 1.4 s and ~200 MB before the first page")


def test_every_page_is_served_without_one(pipeline, temp_env):
    """A season in the database, every read the page makes, a quiet refresh --
    and still nothing heavier than the web framework."""
    pipeline.refresh()                      # a real board to serve, built here
    from nflpicker import db

    db.close_all()
    report = _probe(dict(os.environ))

    assert report["after_import"] == []
    assert all(code == 200 for code in report["statuses"].values()), report["statuses"]
    assert report["culprits"] == {}, (
        f"these requests pulled a scientific library into the serving "
        f"process: {report['culprits']}")
    assert report["at_end"] == []
