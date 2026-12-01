import json
from pathlib import Path

import pytest

from deepseek_screening.state_store import StateStore
from literature_screen.desktop_server import DesktopAPI
from literature_screen.workspace import DesktopWorkspace


@pytest.fixture
def desk(tmp_path):
    return DesktopWorkspace(tmp_path / "profile" / "pointer.json")


def test_three_steps_commit_once_and_restart(desk, tmp_path, monkeypatch):
    path = tmp_path / "独立工作区"
    assert not DesktopAPI(desk).bootstrap()["initialized"] and not desk.pointer_path.exists()
    state = desk.onboard({"workspace_dir": str(path), "api_key": "fixture-only"})
    assert state["initialized"] and state["settings"]["has_api_key"]
    assert {p.name for p in path.iterdir()} == {"settings.json", "secrets.json", "projects", "rules_library"}
    bounds = {"x": -40, "y": 80, "width": 1130, "height": 720}
    desk.save_bounds(bounds)
    pointer = json.loads(desk.pointer_path.read_bytes())
    assert pointer == {"workspace_dir": str(path), "window_bounds": bounds}
    fresh = DesktopWorkspace(desk.pointer_path)
    assert fresh.bounds == bounds
    assert fresh.connection({})[1] == "fixture-only"
    original_open = Path.open

    def no_secret_reads(file, *args, **kwargs):
        assert file.name != "secrets.json", "diagnostics read a credential file"
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr(Path, "open", no_secret_reads)
    public = DesktopAPI(fresh).bootstrap()
    assert public["projects"] == [] and public["ledger"]["recent"] == []
    for data in (pointer, public, json.loads((path / "settings.json").read_bytes())):
        assert "fixture-only" not in json.dumps(data)


def test_keys_bound_to_the_complete_endpoint_and_workspace(desk, tmp_path):
    root = tmp_path / "workspace"
    desk.onboard({"workspace_dir": str(root), "api_key": "official-fixture"})
    custom = {"provider": "custom", "base_url": "https://fixture.invalid/v1", "model": "manual/model"}
    settings, key = desk.connection(custom)
    assert not key and settings["effort"] == "default"
    desk.save({**custom, "api_key": "custom-fixture", "budget_cny": 0})
    assert desk.connection({})[1] == "custom-fixture"
    assert desk.connection({"base_url": "https://fixture.invalid/other"})[1] == ""
    assert desk.connection({"workspace_dir": str(tmp_path / "other")})[1] == ""
    desk.onboard({"workspace_dir": str(tmp_path / "other")})
    desk.onboard({"workspace_dir": str(root)})
    assert desk.snapshot()["settings"]["budget_cny"] == 0
    assert desk.connection({})[1] == "custom-fixture"
    desk.save({"api_key": ""})
    assert not desk.connection({})[1] and not desk.snapshot()["settings"]["has_api_key"]
    assert desk.connection({"provider": "deepseek"})[1] == "official-fixture"


def test_missing_or_broken_pointer_reopens_wizard(desk, tmp_path):
    path = tmp_path / "missing"
    desk.onboard({"workspace_dir": str(path)})
    path.rename(tmp_path / "moved")
    assert not DesktopWorkspace(desk.pointer_path).snapshot()["initialized"]
    desk.pointer_path.write_text("{broken", encoding="utf-8")
    assert not DesktopWorkspace(desk.pointer_path).snapshot()["initialized"]


def test_refuses_unrelated_or_historical_directories(desk, tmp_path):
    parent = tmp_path / "研究资料"
    parent.mkdir()
    (parent / "00_工作区导航.md").touch()
    historical = parent / "01_文献批次" / "第一轮"
    historical.mkdir(parents=True)
    for target in (parent, historical / "新建", Path("relative")):
        with pytest.raises(ValueError):
            desk.onboard({"workspace_dir": str(target)})
    assert not desk.pointer_path.exists() and not list(historical.iterdir())


def test_failed_setup_can_be_retried_and_existing_workspace_switch_preserves_config(desk, tmp_path):
    path = str(tmp_path / "a")
    with pytest.raises(ValueError):
        desk.onboard({"workspace_dir": path, "api_key": "invalid key"})
    assert desk.onboard({"workspace_dir": path, "api_key": "first-fixture"})["settings_applied"]
    desk.onboard({"workspace_dir": str(tmp_path / "b")})
    assert not desk.onboard({"workspace_dir": path, "api_key": "other-fixture"})["settings_applied"]
    assert desk.connection({})[1] == "first-fixture"
    with pytest.raises(ValueError):
        desk.save({"workspace_dir": str(tmp_path / "b"), "downloads_watch": False})
    assert desk.snapshot()["settings"]["downloads_watch"] is True


def test_real_diagnostics_and_readonly_ledger(desk, tmp_path):
    root = tmp_path / "space"
    desk.onboard({"workspace_dir": str(root), "scansci_path": str(tmp_path / "absent")})
    folder = root / "projects" / "Demo__prj_fixture"
    folder.mkdir()
    (folder / "project.json").write_text(json.dumps({"project_id": "prj_fixture", "name": "Demo"}))
    ledger = folder / "ledger.sqlite3"
    db = StateStore(ledger)
    try:
        for id_, cost, state in (("1", 240000, "completed"), ("2", None, "usage_unknown")):
            db.db.execute("INSERT INTO requests(id,run_id,source_id,version,status,reserved,cost,created,currency) "
                          "VALUES(?, 'run-1', ?, 'v1', ?, 1000000, ?, '2026-01-01', 'CNY')", (id_, id_, state, cost))
    finally:
        db.close()
    before = ledger.read_bytes()
    data = DesktopAPI(desk).bootstrap()
    assert data["diagnostics"]["scansci"] == "missing"
    assert data["ledger"]["known_micro"] == 240000 and data["ledger"]["unknown"] == 1
    assert data["ledger"]["recent"][0]["count"] == 2
    assert ledger.read_bytes() == before
