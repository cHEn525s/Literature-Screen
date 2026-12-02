"""Read every attachment chunk, reserve its cost, and publish one source-bound file decision."""
import json
from contextlib import closing
from decimal import Decimal

from deepseek_screening import supplementary_content as content, supplementary_extract as extract
from deepseek_screening.common import digest, now, write
from deepseek_screening.state_store import StateStore
from . import llm_provider
from .projects import file_digest
from .screening_ai import OUTPUT_LIMIT, charge, limits, response_charge
from .supplement_store import FINAL_CLASSES, classify_file, dossier, eligible, expand_previous_uploads


def plan(ws, rows, body, cfg):
    for row in rows:
        try:
            expand_previous_uploads(ws, row["source_id"])
        except (ValueError, OSError):
            # Keep the original in the plan: its individual read failure is counted by the runner.
            pass
    pending_only = body.get("pending_only") is True
    todo = [(r["source_id"], f) for r in rows for f in dossier(ws, r["source_id"])["files"]
            if f["classification"] not in FINAL_CLASSES and (not pending_only or f["classification"] == "pending")]
    scope = body.get("max_files", body.get("scope", "50"))
    limit, budget = limits({"scope": scope, "budget_cny": body.get("budget_cny")}, len(todo))
    rules = ws.review.rules()
    snapshot = {"project_id": ws.project_id, "max_files": limit, "budget_micro_cny": budget,
                "rules_sha256": rules["sha256"], "attachment_policy": rules["pack"]["attachment_policy"],
                "model": cfg["model"], "provider": cfg["provider"], "effort": cfg["effort"],
                "endpoint_sha256": digest(cfg["base_url"]), "rates": [cfg["input_rate"], cfg["output_rate"]],
                "files": [{"source_id": sid, "sha256": f["sha256"]} for sid, f in todo[:limit]]}
    with closing(StateStore(ws.project / "ledger.sqlite3")) as store:
        # Each request reserves at least one micro-yuan. Count distinct files in the immutable plan.
        rid = store.create_run(digest(snapshot), budget, budget, limit, per_record=budget)
    write(ws.project / "supplementary/runs" / rid / "snapshot.json", snapshot)
    return rid, snapshot, todo[:limit]


class BudgetStop(Exception):
    pass


def review_file(center, store, sid, item, snapshot, connection, pending):
    ws = center.ws
    cfg, key = connection
    rates = tuple(Decimal(str(v)) for v in snapshot["rates"])
    path = ws.project / item["path"]
    if file_digest(path) != item["sha256"]:
        raise ValueError("附件指纹已改变")
    with center.extraction_lock:
        material = content.extract_content(path, ws.project / "supplementary/cache/text")
    pieces = extract.chunks(material)
    if not pieces:
        raise ValueError("附件无可判读文字")
    results = []
    for index, piece in enumerate(pieces):
        with ws.lock:
            if not eligible(ws, sid, pending):
                return False
        part = {"item_id": item["sha256"], **piece}
        messages = content.messages({"descriptive_rules": [{"verbatim": snapshot["attachment_policy"]}]}, [part])
        hold = max(1, charge(len(json.dumps(messages, ensure_ascii=False).encode()) + 512, OUTPUT_LIMIT, rates))
        version = digest([sid, item["sha256"], snapshot["rules_sha256"], cfg["model"], index])
        try:
            with center.requests.reserve(store, center.job["id"], sid, version, hold,
                                         center.stop_classification) as request:
                if request is None:
                    return False
                cost = usage = result = None
                try:
                    response = llm_provider.completion(cfg["provider"], cfg["base_url"], key, cfg["model"], cfg["effort"],
                        messages, OUTPUT_LIMIT, structured=True, transport=center.transport)
                    cost, usage = response_charge(response, rates)
                    choice = response["choices"][0]
                    result = content.validate({"finish_reason": choice.get("finish_reason"), "content": choice["message"]["content"]}, [part])[item["sha256"]]
                finally:
                    store.settle(request, "usage_unknown" if cost is None else "success" if result else "invalid_response", cost, usage)
                    if cost is not None and cost > hold:
                        center.halt_classification("cost_overrun")
                        raise BudgetStop("cost_overrun")
        except ValueError as exc:
            if str(exc) == "budget limit":
                raise BudgetStop("budget_limit") from None
            raise
        results.append(result)
    kinds = {r["classification"] for r in results}
    if "mixed" in kinds or ("results" in kinds and "non_result" in kinds):
        kind = "mixed"
    elif "results" in kinds:
        kind = "results"
    elif kinds == {"non_result"} and material["complete_text"]:
        kind = "non_result"
    else:
        kind = "unclear"
    with ws.lock:
        if not eligible(ws, sid, pending):
            return False
        classify_file(ws, sid, item["sha256"], {"classification": kind, "classification_origin": "automatic",
            "classified_at": now(), "model": cfg["model"], "run_id": center.job["id"],
            "rules_sha256": snapshot["rules_sha256"], "chunks": results,
            "classification_evidence": "\n".join(r["classification_evidence"] for r in results)[:2000]})
    return True

