import json
from types import SimpleNamespace

from eink_map_tiles import tutorial
from eink_map_tiles.desktop_app import DesktopApp


def test_first_run_and_replay_state_is_independent_of_sessions(tmp_path):
    path = tmp_path / "settings" / "preferences.json"
    assert tutorial.should_show_tutorial(path)
    assert tutorial.mark_tutorial_seen(path)
    assert not tutorial.should_show_tutorial(path)
    assert json.loads(path.read_text())["map_tutorial_seen"] == tutorial.TUTORIAL_VERSION


def test_tutorial_persistence_preserves_other_preferences_and_recovers_invalid_data(tmp_path):
    path = tmp_path / "preferences.json"
    path.write_text('{"another_preference": "keep me"}')
    assert tutorial.mark_tutorial_seen(path)
    assert json.loads(path.read_text())["another_preference"] == "keep me"
    for invalid in ("broken JSON", "[]", "null"):
        path.write_text(invalid)
        assert tutorial.should_show_tutorial(path)
        assert tutorial.mark_tutorial_seen(path)
        assert not tutorial.should_show_tutorial(path)


def test_read_only_preferences_do_not_break_tutorial(tmp_path):
    parent = tmp_path / "file"
    parent.write_text("not a directory")
    assert not tutorial.mark_tutorial_seen(parent / "preferences.json")


def test_walkthrough_adapts_to_hidden_controls_without_changing_mode():
    custom = next(step for step in tutorial.STEPS if step.target == "custom")
    assert "InkHUD2" in tutorial.step_body(custom, "inkhud2", "openfreemap-vector")
    assert "choose Mode" in tutorial.step_body(custom, "mono", "openfreemap-vector")
    elements = next(step for step in tutorial.STEPS if step.target == "elements")
    assert "raster maps" in tutorial.step_body(elements, "inkhud", "usgs-topo")


def test_existing_tutorial_is_reused_instead_of_opening_duplicate_windows():
    calls = []
    app = SimpleNamespace(_tutorial=SimpleNamespace(window=SimpleNamespace(lift=lambda: calls.append("lift"))))
    DesktopApp.show_tutorial(app)
    assert calls == ["lift"]


def test_first_run_guide_defers_during_export_or_modal_dialog(monkeypatch):
    monkeypatch.setattr("eink_map_tiles.desktop_app.should_show_tutorial", lambda: True)
    calls = []
    app = SimpleNamespace(grab_current=lambda: object(), state=lambda: "normal",
                          export_thread=None, after=lambda *args: calls.append(args),
                          _maybe_show_tutorial=lambda: None,
                          show_tutorial=lambda: calls.append("show"))
    DesktopApp._maybe_show_tutorial(app)
    assert len(calls) == 1 and calls[0][0] == 1000


def test_dismissal_cleans_highlights_and_timer_and_marks_seen_once(monkeypatch):
    calls = []
    monkeypatch.setattr(tutorial, "mark_tutorial_seen", lambda: calls.append("seen"))
    app = SimpleNamespace(after_cancel=lambda timer: calls.append(timer), _tutorial=object())
    guide = SimpleNamespace(closed=False, timer="timer", app=app,
                            edges=[SimpleNamespace(destroy=lambda: calls.append("edge"))],
                            window=SimpleNamespace(destroy=lambda: calls.append("window")))
    tutorial.Tutorial.close(guide)
    tutorial.Tutorial.close(guide)
    assert calls == ["timer", "edge", "window", "seen"]
    assert app._tutorial is None
