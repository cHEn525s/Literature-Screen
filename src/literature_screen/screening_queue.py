"""Read-only, versioned projection for paging the desktop adjudication queue."""
import threading

FILTERS = {"all", "unreviewed", "ai_exclude", "anomaly", "include", "exclude", "pending"}
FIELDS = ("source_id", "number", "title", "doi", "pmid", "cancer", "body_status", "decision_status",
          "ai_status", "supp_status", "pdf_sha256", "anomaly_reason", "ai_needs_review", "ai_eligible")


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
