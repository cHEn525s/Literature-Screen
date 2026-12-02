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


def test_action_categories_partition_records_and_keep_search_separate(queue):
    ws, fetch = queue
    index = ws.index()
    rows = index["records"]
    rules = ws.info()["rules_sha256"]
    for row in rows:
        row.update(body_status="ready", pdf_sha256="current", ai_pdf_sha256="current", ai_rules_sha256=rules)
    rows[0].update(decision_status="pending", pdf_sha256="", body_status="missing")
    rows[1].update(decision_status="pending", ai_status="exclude")
    rows[2].update(decision_status="include", ai_status="pending", ai_pdf_sha256="old",
                   body_status="anomaly", anomaly_reason="garbled_text")
    rows[3].update(decision_status="exclude", pdf_sha256="", body_status="missing")
    rows[4].update(body_status="anomaly", anomaly_reason="low_text_or_scanned_page")
    rows[5].update(body_status="anomaly", anomaly_reason="low_text_or_scanned_page",
                   ai_status="include", ai_source="external_multimodal")
    rows[6].update(ai_status="include", ai_pdf_sha256="old")
    rows[7].update(ai_status="failed")
    rows[9].update(body_review_history=[{"action":"manual", "pdf_sha256":"current", "issues":[]}])
    rows[10].update(body_status="anomaly", anomaly_reason="supplement_or_appendix")
    rows[11].update(ai_status="exclude")
    rows[12].update(ai_status="pending")
    write(ws.index_path, index, immutable=False)

    expected = {
        "missing_body": ["r0"], "manual_pending": ["r1"], "include": ["r2"], "exclude": ["r3"],
        "external": ["r4","r10"], "ready_to_decide": ["r5","r11","r12"], "retry_ai": ["r6","r7"],
        "needs_ai": ["r8"], "manual_body": ["r9"], "confirm_body": [],
    }
    response = fetch("filter=all")
    counts = response["counts"]
    assert sum(counts[key] for key in ("prepare", "review", "decided")) == response["total"] == 13
    assert sum(counts[key] for key in expected) == response["total"]
    for lane, sids in expected.items():
        subset = fetch("filter="+lane)
        assert [r["source_id"] for r in subset["rows"]] == sids
        assert all(r["category"] == lane for r in subset["rows"])
    assert [r["source_id"] for r in fetch("filter=decided_stale")["rows"]] == ["r2"]
    assert [r["source_id"] for r in fetch("filter=suggest_exclude")["rows"]] == ["r11"]
    hit = fetch("filter=review&q=study+11&anchor=r11&limit=1")
    assert hit["count"] == 1 and hit["position"] == 0 and hit["counts"]["review"] == 4

    decision = ws.review.decision("r5", {"state":"include"})
    assert fetch("filter=review&anchor=r11")["position"] == 1
    assert fetch("filter=decided")["count"] == 3
    ws.review.decision("r5", {"event_id":decision["event_id"]}, undo=True)
    assert fetch("filter=suggest_include")["count"] == 1
