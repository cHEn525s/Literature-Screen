"""Read-only, versioned projection for paging the desktop adjudication queue."""
import threading

from .external_review import UNREADABLE_TEXT

PREPARATION = ("missing_body", "confirm_body", "external", "needs_ai", "retry_ai", "manual_body")
RECOMMENDATIONS = {"include": "suggest_include", "exclude": "suggest_exclude", "pending": "suggest_pending"}
FILTERS = {"all", "unreviewed", "ai_exclude", "anomaly", "include", "exclude", "pending",
           "prepare", "review", "decided", "ready_to_decide", "manual_pending", "decided_stale",
           *PREPARATION, *RECOMMENDATIONS.values()}
FIELDS = ("source_id", "number", "title", "doi", "pmid", "cancer", "body_status", "decision_status",
          "ai_status", "supp_status", "pdf_sha256", "anomaly_reason", "ai_needs_review", "ai_eligible", "ai_source")


def category(record):
    """Choose the first outstanding action, from document readiness to final decision."""
    decision = record.get("decision_status")
    if decision in ("include", "exclude"):
        return decision
    issues = set(record.get("body_remaining", ()))
    if (not record.get("pdf_sha256") or record.get("body_status") in ("missing", "unobtainable")
            or "pdf_not_found" in issues):
        return "missing_body"
    if record.get("external_review_eligible"):
        return "external"
    model_status = record.get("ai_status")
    stale = record.get("ai_needs_review")
    has_recommendation = model_status in RECOMMENDATIONS and not stale
    if has_recommendation and record.get("ai_source") == "external_multimodal":
        issues.difference_update(UNREADABLE_TEXT)
    if issues:
        return "confirm_body"
    if decision == "pending":
        return "manual_pending"
    if record.get("body_manual"):
        return "manual_body"
    if has_recommendation:
        return "ready_to_decide"
    if record.get("report_type") == "protocol":
        return "manual_body"
    return "retry_ai" if stale or model_status == "failed" else "needs_ai"


class ScreeningQueue:
    def __init__(self, workspace):
        self.ws = workspace
        self.lock = threading.Lock()
        self.version = None

    def refresh(self):
        # Intake commits atomically replace the index. Rule changes can invalidate AI without touching it.
        stat = self.ws.index_path.stat()
        rules_sha = self.ws.info()["rules_sha256"]
        version = (stat.st_ino, stat.st_size, stat.st_mtime_ns, rules_sha, self.ws.review.version, self.ws.supp_version)
        if version == self.version:
            return
        groups = {name: [] for name in FILTERS}
        search = {}
        for record in self.ws.records():
            row = {key: record.get(key) for key in FIELDS}
            lane = category(record)
            row["category"] = lane
            sid = row["source_id"]
            search[sid] = "\n".join(str(row[key] or "") for key in
                                    ("number", "source_id", "title", "doi", "pmid", "cancer")).casefold()
            decision = row["decision_status"] or "unreviewed"
            groups["all"].append(row)
            groups[decision].append(row)
            if decision == "unreviewed" and row["ai_status"] == "exclude" and not row["ai_needs_review"]:
                groups["ai_exclude"].append(row)
            if row["body_status"] == "anomaly" or row["ai_status"] in ("pending","failed") or row["ai_needs_review"]:
                groups["anomaly"].append(row)
            if lane in PREPARATION:
                groups["prepare"].append(row)
                groups[lane].append(row)
            elif lane in ("ready_to_decide", "manual_pending"):
                groups["review"].append(row)
                groups[lane].append(row)
                if lane == "ready_to_decide":
                    groups[RECOMMENDATIONS[row["ai_status"]]].append(row)
            else:
                groups["decided"].append(row)
                if row["ai_needs_review"]:
                    groups["decided_stale"].append(row)
        self.groups, self.search, self.version = groups, search, version

    def page(self, query):
        bucket = query.get("filter", "unreviewed")
        if bucket not in FILTERS:
            raise ValueError("请选择有效的裁决队列。")
        offset = max(0, int(query.get("offset", 0)))
        limit = min(200, max(1, int(query.get("limit", 80))))
        term = query.get("q", "").strip().casefold()
        with self.lock:
            self.refresh()
            rows = self.groups[bucket]
            if term:
                rows = [row for row in rows if term in self.search[row["source_id"]]]
            position = next((i for i,r in enumerate(rows) if r["source_id"] == query["anchor"]), -1) if query.get("anchor") else None
            return {"project_id": self.ws.project_id, "total": len(self.groups["all"]), "count": len(rows), "position":position,
                    "counts": {k: len(v) for k, v in self.groups.items()}, "offset": offset, "limit": limit,
                    "rows": rows[offset:offset+limit]}
