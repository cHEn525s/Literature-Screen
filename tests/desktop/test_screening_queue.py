import pytest

from deepseek_screening.common import write
from literature_screen.desktop_server import DesktopAPI
from literature_screen.litdesk_importer import BASE_STATE
from literature_screen.workspace import DesktopWorkspace


@pytest.fixture
def queue(tmp_path):
    desk = DesktopWorkspace(tmp_path / "profile/pointer.json")
    desk.onboard({"workspace_dir": str(tmp_path / "space")})
    api = DesktopAPI(desk)
    registry = api.project_api.registry()
    ws = registry.workspace(registry.create("裁决队列测试", "multi-rct-v1")["project_id"])
    index = ws.index()
    for i in range(13):
        index["records"].append({**BASE_STATE, "source_id": "r" + str(i), "number": str(i + 1),
                                 "title": "Study " + str(i), "doi": "10.1234/m3." + str(i)})
    write(ws.index_path, index, immutable=False)
    def fetch(query=""):
        return api.dispatch("GET", f"projects/{ws.project_id}/records?{query}", {})
    return ws, fetch


def test_paging_casefold_search_and_last_page(queue):
    _, fetch = queue
    first = fetch("filter=all&limit=10")
    end = fetch("filter=all&offset=10&limit=10")
    assert first["total"] == first["count"] == 13 and len(first["rows"]) == 10
    assert [r["source_id"] for r in end["rows"]] == ["r10", "r11", "r12"]
    assert fetch("q=STUDY+12")["rows"][0]["source_id"] == "r12"
    assert fetch("offset=1000")["rows"] == []
    with pytest.raises(ValueError):
        fetch("filter=unknown")


def test_projection_invalidates_on_index_and_rules_and_keeps_decisions(queue):
    from literature_screen import rule_word_parser as rules
    ws, fetch = queue
    assert fetch()["count"] == 13
    index = ws.index()
    index["records"][0].update(ai_status="exclude", ai_rules_sha256=ws.info()["rules_sha256"],
                               ai_pdf_sha256="pdf-a", pdf_sha256="pdf-a")
    index["records"][1].update(decision_status="include", body_status="anomaly")
    write(ws.index_path, index, immutable=False)
    assert fetch("filter=ai_exclude")["count"] == 1 and fetch()["count"] == 12
    assert fetch("filter=include")["rows"][0]["source_id"] == "r1"
    current = rules.active(ws)
    plan = rules.preview(ws, current, rules.template("lung-rct-v1"), {"type":"template", "template":"lung-rct-v1"})
    rules.apply_preview(ws, plan["preview_id"], True)
    assert not fetch("filter=ai_exclude")["rows"]
    assert fetch("filter=anomaly")["count"] == 2
    assert fetch("filter=include")["rows"][0]["source_id"] == "r1"
