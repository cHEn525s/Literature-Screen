"""Benchmark the read-only adjudication queue through the real loopback HTTP handler."""
import argparse
import http.client
import json
import math
import statistics
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode

from deepseek_screening.common import write
from literature_screen.desktop_server import DesktopServer
from literature_screen.projects import file_digest
from literature_screen.workspace import DesktopWorkspace


def measure(values):
    return {"median_ms": round(statistics.median(values), 2),
            "p95_ms": round(sorted(values)[math.ceil(len(values) * .95) - 1], 2)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("workspace", type=Path)
    parser.add_argument("project_id")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="LS-queue-") as temp:
        desk = DesktopWorkspace(Path(temp) / "pointer.json")
        desk.onboard({"workspace_dir": str(args.workspace.resolve())})
        with DesktopServer(desk) as server:
            registry = server.api.project_api.registry()
            ws = registry.workspace(args.project_id)
            before = file_digest(ws.index_path)
            def get(query):
                client = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
                start = time.perf_counter()
                try:
                    route = f"/api/v1/projects/{ws.project_id}/records?" + urlencode(query)
                    client.request("GET", route, headers={"X-App-Token":server.token})
                    response = client.getresponse()
                    assert response.status == 200
                    page = json.loads(response.read())
                finally:
                    client.close()
                return page, (time.perf_counter() - start) * 1000
            initial, cold = get({"filter":"all", "limit":50})
            seen, times = [], []
            for offset in range(0, initial["total"], 50):
                data, ms = get({"filter":"all", "offset":offset, "limit":50})
                times.append(ms)
                seen.extend(r["source_id"] for r in data["rows"])
            assert len(set(seen)) == len(seen) == initial["total"]
            queries = ["11547741", "capecitabine", "10.1056/nejmoa010187"] * 5
            searches = []
            for term in queries:
                page, ms = get({"q":term, "filter":"all"})
                assert page["count"] > 0
                searches.append(ms)
            anomaly, _ = get({"filter":"anomaly", "limit":1})
            assert file_digest(ws.index_path) == before
            report = {"project_id": ws.project_id, "protocol":"loopback HTTP including JSON decode",
                      "records":len(seen), "pages":len(times), "page_size":50, "unique_source_ids":len(set(seen)),
                      "cold_ms":round(cold, 2), "page":measure(times), "search":measure(searches),
                      "search_requests":len(searches), "anomaly":anomaly["count"], "index_sha256":before}
            write(ws.directory("outputs/里程碑3队列验证") / "只读队列基线.json", report, immutable=False)
            print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
