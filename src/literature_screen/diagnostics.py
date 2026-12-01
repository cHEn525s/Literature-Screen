"""Read-only desktop diagnostics and project ledger summaries."""
import json
import sqlite3
from contextlib import closing
from functools import lru_cache
from pathlib import Path

from deepseek_screening.money import cost_cny
from deepseek_screening.pdf_extractor import recovery_config
from deepseek_screening.project_registry import project_path


@lru_cache(maxsize=1)
def pdf_engine():
    try:
        import pypdf
        import pypdfium2
        # Importing pypdfium2 also loads its platform-specific PDFium DLL.
        config = recovery_config()
        return {"ok": True, "detail": f'pypdf {config["version"]} · pypdfium2 {config["quality_recovery"]["version"]}'}
    except (ImportError, OSError, RuntimeError):
        return {"ok": False, "detail": "请检查 pypdf、pypdfium2 及其本机依赖。"}


def environment(settings):
    path = settings["scansci_path"]
    state = "unconfigured"
    if path:
        state = "configured" if Path(path).exists() else "missing"
    return {"pdf": pdf_engine(), "scansci": state}


def project_overview(root):
    projects, recent, warnings = [], [], []
    known_micro, known_count, unknown_count = 0, 0, 0
    entries = sorted((root / "projects").glob("*__prj_*/project.json")) if root else []
    for meta in entries:
        try:
            project = json.loads(meta.read_text("utf-8"))
            folder = project_path(root, project["project_id"])
            if folder != meta.parent:
                raise ValueError
            name = project["name"]
            projects.append({"project_id": project["project_id"], "name": name})
            ledger = folder / "ledger.sqlite3"
            if not ledger.is_file():
                continue
            with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                rows = db.execute("SELECT run_id, created, cost, cost_currency, currency FROM requests ORDER BY created DESC")
                runs = {}
                for row in rows:
                    run = runs.setdefault(row["run_id"], {"name": name, "task": row["run_id"], "created": row["created"],
                                                          "count": 0, "known_micro": 0, "unknown": 0})
                    run["count"] += 1
                    cost = cost_cny(row)
                    if cost is None:
                        run["unknown"] += 1
                        unknown_count += 1
                    else:
                        run["known_micro"] += cost
                        known_micro += cost
                        known_count += 1
                recent.extend(runs.values())
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            warnings.append("部分项目或消费记录无法读取。")
    recent.sort(key=lambda run: run["created"], reverse=True)
    return projects, {"recent": recent[:10], "known_micro": known_micro, "known_count": known_count,
                      "unknown": unknown_count, "warning": next(iter(warnings), "")}
