"""What the trained model is, without loading it.

The model is a pickle of fitted scikit-learn estimators, and reading anything
out of it means unpickling it, which means importing scikit-learn and scipy:
seven tenths of a second and about a hundred megabytes. Three things asked for
exactly that on every launch, and none of them wanted the model:

* the sidebar, to print its version;
* the recompute gate, to notice a retrain;
* ``/api/state``, which the page waits on before it draws anything.

So the first request a new window makes paid for the whole scientific stack in
order to show a version string. Everything those three need is in two small
files instead: the training report written beside the bundle by the same
``train()`` call, and a note left here by whoever last *did* load it.

The note is the part the report cannot supply. A bundle only unpickles under
a compatible scikit-learn, and when it does not the app falls back to power
ratings and says ``power-only``. The report cannot know that; only an attempt
to load can. So :func:`remember` records what an actual load found, keyed by
the file and the build that tried it, and :func:`model_info` prefers that to
the report whenever the key still matches.

Nothing in here imports numpy, pandas or scikit-learn, and it must stay that
way: this is the module the serving process is allowed to import.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from ..config import get_config
from ..util import MARGIN_SD

log = logging.getLogger("nflpicker.modelinfo")

BUNDLE_NAME = "models.joblib"
REPORT_NAME = "training_report.json"
NOTE_NAME = "model_info.json"

POWER_ONLY = "power-only"


def bundle_path(model_dir: Path | None = None) -> Path | None:
    """The bundle the app would load: the user's own, else the shipped one.

    The one definition of that search order. ``load_bundle`` and
    ``load_report`` both read it, or the app would describe one model while
    predicting with another.
    """
    candidates = [Path(model_dir)] if model_dir else get_config().model_dirs
    return next((d / BUNDLE_NAME for d in candidates
                 if (d / BUNDLE_NAME).exists()), None)


def load_report(model_dir: Path | None = None) -> dict | None:
    candidates = [Path(model_dir)] if model_dir else get_config().model_dirs
    path = next((d / REPORT_NAME for d in candidates
                 if (d / REPORT_NAME).exists()), None)
    if path is None:
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def describe(bundle: dict | None) -> dict:
    """Version, trained and spread for a bundle that has actually been loaded.

    The same three derivations ``Predictor`` makes, kept in one place so the
    note cannot drift from what the predictor would have said.
    """
    b = bundle or {}
    trained = bool(bundle and b.get("margin_blind") is not None)
    version = (f"{b.get('model_version', '?')}@{str(b.get('trained_at', '?'))[:10]}"
               if trained else POWER_ONLY)
    return {
        "version": version,
        "trained": trained,
        "residual_sd": float(b.get("residual_sd") or MARGIN_SD),
    }


def _build() -> str:
    # The build is part of the key because "does this pickle load" is a fact
    # about the scikit-learn in this copy of the app, not about the file.
    try:
        from .. import buildinfo

        return str(buildinfo.build_info().get("commit") or "")
    except Exception:                                         # noqa: BLE001
        return ""


def _key(path: Path) -> list | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return [str(path), st.st_mtime_ns, st.st_size, _build()]


def _note_path() -> Path:
    return Path(get_config().data_dir) / NOTE_NAME


def remember(bundle: dict | None, path: Path | None) -> None:
    """Record what loading ``path`` actually produced. Never raises."""
    if path is None:
        return
    key = _key(path)
    if key is None:
        return
    try:
        note = _note_path()
        note.parent.mkdir(parents=True, exist_ok=True)
        staged = note.with_suffix(".partial")
        staged.write_text(json.dumps({"key": key, "info": describe(bundle)}))
        os.replace(staged, note)
    except OSError as exc:
        log.debug("could not record model info: %s", exc)


def _remembered(key: list) -> dict | None:
    try:
        note = json.loads(_note_path().read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(note, dict) or note.get("key") != key:
        return None
    info = note.get("info")
    if not isinstance(info, dict) or "version" not in info:
        return None
    return info


def model_info() -> dict:
    """``version``, ``trained`` and ``residual_sd`` for the model in use.

    ``exact`` says where the answer came from: true when it is what a real
    load of this file under this build found, false when it is the training
    report's account of a bundle nobody has opened yet. The two agree unless
    the pickle fails to load, and the first modelling pass settles it either
    way, because loading the bundle is the first thing that pass does.
    """
    path = bundle_path()
    if path is None:
        # No file is not a guess: load_bundle returns None and the predictor
        # is power-only by construction.
        return {**describe(None), "exact": True}
    key = _key(path)
    if key is not None:
        info = _remembered(key)
        if info is not None:
            return {
                "version": str(info.get("version")),
                "trained": bool(info.get("trained")),
                "residual_sd": float(info.get("residual_sd") or MARGIN_SD),
                "exact": True,
            }
    report = load_report(path.parent)
    if report is None:
        # A bundle with no report beside it was not written by train(), which
        # writes both. Nothing light can describe it, so it is opened -- once,
        # because the load leaves a note.
        from .predict import load_bundle

        return {**describe(load_bundle()), "exact": True}
    # What the report says the bundle holds. train() copies these three fields
    # into both files from the same variables, so this is the bundle's own
    # answer for any bundle that loads.
    return {
        "version": f"{report.get('model_version', '?')}@"
                   f"{str(report.get('trained_at', '?'))[:10]}",
        "trained": True,
        "residual_sd": float(report.get("residual_sd") or MARGIN_SD),
        "exact": False,
    }
