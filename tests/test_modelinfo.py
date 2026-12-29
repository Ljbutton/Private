"""What the model is, without loading it.

`/api/state` and the recompute gate both used to read the version off the
loaded predictor, which meant unpickling the model -- scikit-learn and scipy
with it -- inside the first request a new window makes. These check that the
light answer is the same answer.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from nflpicker.util import MARGIN_SD

SHIPPED = Path(__file__).resolve().parent.parent / "data" / "models"


@pytest.fixture()
def model_dir(temp_env):
    d = temp_env / "models"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _install_shipped(model_dir: Path) -> None:
    for name in ("models.joblib", "training_report.json"):
        shutil.copy2(SHIPPED / name, model_dir / name)


def _predictor_says() -> dict:
    from nflpicker.ml.predict import Predictor

    p = Predictor()
    return {"version": p.version, "trained": p.trained, "residual_sd": p.residual_sd}


def _light(info: dict) -> dict:
    return {k: info[k] for k in ("version", "trained", "residual_sd")}


def test_no_bundle_is_power_only_and_that_is_not_a_guess(model_dir, monkeypatch):
    from nflpicker.config import Config
    from nflpicker.ml import modelinfo

    monkeypatch.setattr(Config, "bundled_model_dir", property(lambda self: None))
    info = modelinfo.model_info()
    assert info == {"version": "power-only", "trained": False,
                    "residual_sd": MARGIN_SD, "exact": True}
    assert _light(info) == _predictor_says()


def test_the_report_describes_a_bundle_nobody_has_opened(model_dir):
    from nflpicker.ml import modelinfo

    _install_shipped(model_dir)
    info = modelinfo.model_info()
    assert info["exact"] is False, "nothing has loaded it yet"
    # ...and what the report says is what loading it finds.
    assert _light(info) == _predictor_says()


def test_a_real_load_leaves_a_note_and_the_note_is_believed(model_dir):
    from nflpicker.ml import modelinfo

    _install_shipped(model_dir)
    said = _predictor_says()                      # loads, and so remembers
    info = modelinfo.model_info()
    assert info["exact"] is True
    assert _light(info) == said


def test_a_bundle_that_will_not_load_is_reported_as_what_it_is(model_dir):
    """The case the report cannot see: a pickle this build cannot open."""
    from nflpicker.ml import modelinfo

    _install_shipped(model_dir)
    (model_dir / "models.joblib").write_bytes(b"not a pickle at all")

    before = modelinfo.model_info()
    assert before["trained"] is True and before["exact"] is False

    said = _predictor_says()                      # tries, fails, falls back
    assert said["version"] == "power-only"
    after = modelinfo.model_info()
    assert after["exact"] is True
    assert _light(after) == said


def test_a_new_fit_is_not_described_by_the_old_note(model_dir):
    from nflpicker.ml import modelinfo

    _install_shipped(model_dir)
    _predictor_says()
    assert modelinfo.model_info()["exact"] is True

    report = json.loads((model_dir / "training_report.json").read_text())
    report["trained_at"] = "2031-01-02T03:04:05+00:00"
    (model_dir / "training_report.json").write_text(json.dumps(report))
    bundle = model_dir / "models.joblib"
    bundle.write_bytes(bundle.read_bytes() + b"\n")     # a different file now

    info = modelinfo.model_info()
    assert info["exact"] is False
    assert info["version"].endswith("@2031-01-02")


def test_a_bundle_named_by_directory_does_not_overwrite_the_apps_note(model_dir, tmp_path):
    from nflpicker.ml import modelinfo
    from nflpicker.ml.predict import load_bundle

    _install_shipped(model_dir)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "models.joblib").write_bytes(b"junk")
    assert load_bundle(elsewhere) is None
    assert modelinfo.model_info()["trained"] is True, "the app's own model is untouched"


def test_the_gate_does_not_load_the_model_to_ask_its_version(pipeline, model_dir):
    _install_shipped(model_dir)
    pipeline.recompute_fingerprint()
    assert pipeline._predictor is None


def test_describing_the_model_imports_no_scientific_library(model_dir):
    import os
    import subprocess

    _install_shipped(model_dir)
    code = (
        "import sys\n"
        "from nflpicker.ml import modelinfo\n"
        "info = modelinfo.model_info()\n"
        "assert info['trained'], info\n"
        "print(sorted(m for m in ('numpy','pandas','scipy','sklearn','joblib')"
        " if m in sys.modules))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, timeout=60, env=dict(os.environ))
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"
