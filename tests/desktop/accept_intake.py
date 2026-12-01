"""Read-only real-pack acceptance. Run with a dedicated desktop workspace and a Literature-Desk folder."""
import argparse
import hashlib
import json
import logging
import tempfile
import time
from collections import Counter
from pathlib import Path

from deepseek_screening.common import digest, write
from literature_screen import litdesk_importer as intake
from literature_screen.projects import ProjectRegistry, file_digest
from literature_screen.workspace import DesktopWorkspace


def inventory(root):
    return {p.relative_to(root).as_posix(): [p.stat().st_size, p.stat().st_mtime_ns, file_digest(p)]
            for p in sorted(root.rglob("*")) if p.is_file()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("workspace", type=Path)
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="LS-intake-pointer-") as temp:
        desktop = DesktopWorkspace(Path(temp) / "pointer.json")
        desktop.onboard({"workspace_dir": str(args.workspace.resolve())})
        registry = ProjectRegistry(desktop.root)
        info = registry.create("第三批 · 里程碑2验收", "multi-rct-v1")
        ws = registry.workspace(info["project_id"])
        print("Project:", ws.project, flush=True)
        before = inventory(args.source)
        report = {"project_id": ws.project_id, "source": str(args.source.resolve()),
                  "source_files": len(before), "source_bytes": sum(v[0] for v in before.values()),
                  "source_inventory_before": digest(before)}
        def progress(done, total):
            if done % 100 == 0 or done == total:
                print(f"Checked {done}/{total}", flush=True)
        start = time.monotonic()
        first = intake.import_pack(ws, args.source, progress=progress)
        report.update(first=first, first_seconds=round(time.monotonic() - start, 2))
        rows = ws.records()
        assert len(rows) == len({r["source_id"] for r in rows}) == first["added"] == 2483
        obtained = [r for r in rows if r["handoff_status"] == "obtained"]
        for r in obtained:
            assert r["pdf_sha256"] == r["expected_sha256"] and r["pdf_sha256"]
            check = json.loads((ws.project / "screening/checks" / (r["check_id"] + ".json")).read_bytes())
            assert check["source_id"] == r["source_id"] and check["file_sha256"] == r["pdf_sha256"]
        wrong = [r for r in rows if r["reason_code"] == "wrong_attachment"]
        assert wrong and all(r["body_status"] == "anomaly" for r in wrong)
        assert len(obtained) == 1761
        report.update(checked_pdfs=len(obtained), wrong_attachment=len(wrong),
                      body_by_handoff=dict(Counter(r["handoff_status"] + "/" + r["body_status"] for r in rows)),
                      reasons=dict(Counter(reason for r in rows for reason in r["anomaly_reason"].split(", ") if reason)),
                      archived_inputs=ws.index()["imports"][first["import_id"]]["files"])
        first_index = file_digest(ws.index_path)
        project_before = inventory(ws.project)
        start = time.monotonic()
        second = intake.import_pack(ws, args.source, progress=progress)
        report.update(second=second, second_seconds=round(time.monotonic() - start, 2),
                      source_inventory_after=digest(inventory(args.source)), index_sha256=first_index,
                      project_inventory_before=digest(project_before), project_inventory_after=digest(inventory(ws.project)),
                      pdf_objects=len(list((ws.project / "library/objects").glob("*.pdf"))))
        assert second["reused"] == 2483 and second["added"] == second["updated"] == 0
        assert first_index == file_digest(ws.index_path)
        assert report["source_inventory_before"] == report["source_inventory_after"]
        assert report["project_inventory_before"] == report["project_inventory_after"]
        path = ws.directory("outputs/里程碑2验收") / "第三批入库实测.json"
        write(path, report, immutable=False)
        print(json.dumps(report, ensure_ascii=False), flush=True)
        print("Receipt:", path, flush=True)


if __name__ == "__main__":
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    main()
