"""Project screening with source-bound evidence and client-side limits."""
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR

from deepseek_screening import final_assessment, pdf_extractor, qualification, triage
from deepseek_screening.common import digest, now, read, write
from deepseek_screening.response_validation import strict_json
from deepseek_screening.state_store import StateStore
from . import llm_provider
from .screening_queue import category

OUTPUT_LIMIT = 4096
DEEPSEEK_FLASH_OUTPUT_LIMIT = 65_536
FAILURE_MESSAGES = {
    "response_truncated": "模型输出达到上限，响应被截断。可重试本篇或转人工全文审核。",
    "json_parse_failed": "模型响应无法解析为 JSON 对象。可重试本篇。",
    "validation_failed": "模型响应未通过规则或引文校验，请查看失败详情并核对正文。",
    "request_failed": "网络或接口请求失败，请查看失败详情后重试。",
    "text_extraction_failed": "正文文字提取失败，请重新检测正文或转人工全文审核。",
}


def limits(body, total):
    try:
        amount = Decimal(str(body["budget_cny"]))
        if not amount.is_finite() or not 0 < amount <= Decimal("1000000000"):
            raise ValueError
        budget = int((amount * 1000000).to_integral_value(rounding=ROUND_FLOOR))
        scope = str(body.get("scope", "100"))
        default = max(1, total) if scope in ("all", "range", "selected", "retry_ai") else int(scope)
        count = body.get("max_records", default)
        if type(count) is not int or count < 1 or default < 1 or budget < 1:
            raise ValueError
        return min(count, default), budget
    except (InvalidOperation, ValueError, TypeError, KeyError, OverflowError):
        raise ValueError("请设置正数篇数及人民币上限，预算最小为 0.000001 元。") from None


def in_range(expr):
    intervals = []
    for part in re.split("[,，]", str(expr)):
        match = re.fullmatch(r"\s*(\d+)(?:\s*[-–至]\s*(\d+))?\s*", part)
        if not match:
            raise ValueError("编号区间可填写 1-50,72,80-95。")
        start, end = int(match[1]), int(match[2] or match[1])
        if not 1 <= start <= end:
            raise ValueError("编号区间起止无效。")
        intervals.append((start, end))
    return lambda n: str(n).isdigit() and any(a <= int(n) <= b for a,b in intervals)


def version(row, rules_sha, cfg):
    return digest(["desktop-body-screen-1", row["source_id"], row["pdf_sha256"], rules_sha,
                   cfg["provider"], cfg["base_url"], cfg["model"], cfg["effort"]])


def prepare(ws, row, rules, extraction_lock):
    with extraction_lock:
        path = ws.reader.source(row["pdf_sha256"])
        cache = pdf_extractor.extract(path, row["pdf_sha256"], ws.project / "screening/cache/text")
    if cache["blocked"]:
        return None
    index = triage.snippets(cache)
    index["compact_checks"] = True
    index["final_assessment"] = {"attachments_read": [], "unread": [], "attachment_status":"not_checked"}
    pack = {"rules": [{**r, "verbatim":r["target_clause"], "allowed_statuses":["met","not_met","unclear"],
                       "external_or_cross_record":r["rule_id"] in ("X04","X05","X08")} for r in rules["pack"]["rules"]]}
    messages = final_assessment.extend_messages(triage.prompt(pack, index), index, compact=True)
    return pack, index, messages


def bind_sentences(result, content, *, compact=False):
    """Narrow a verified snippet only when the claimed sentence has one exact source span."""
    if result.get("technical_status") != "source_bound_triage":
        return result
    supplied = {}
    obj = json.loads(content)
    for item in obj.get("evidence", []):
        if isinstance(item, dict) and "source_quote" in item:
            supplied[(item["rule_id"], item["snippet_id"])] = item["source_quote"]
    compact_quotes = {}
    if compact and isinstance(obj.get("rule_checks"), list):
        for check in obj["rule_checks"]:
            if not isinstance(check, dict) or not isinstance(check.get("rule_id"), str):
                continue
            ids = check.get("snippet_ids")
            quote = check.get("source_quote")
            if isinstance(ids, list) and ids and isinstance(ids[0], str) and isinstance(quote, str) and quote.strip():
                compact_quotes[(check["rule_id"], ids[0])] = quote
    unverified_exclusions = set()
    for evidence in result["evidence"]:
        key = evidence["rule_id"], evidence["snippet_id"]
        quote = supplied.get(key, compact_quotes.get(key))
        if quote is None:
            continue
        location = evidence["locations"][0]
        span = triage.locate_quote([{"pdf_page":location["pdf_page"], "text":evidence["quote_original"]}], quote)
        if span is None:
            if key in supplied:
                result.setdefault("final_validation_errors", []).append(key[0] + "：原句未能唯一定位至所引片段。")
            else:
                evidence["quote_location_note"] = "关键原句未能唯一定位，请核对下方原文片段。"
                if evidence["effect"] == "excludes":
                    unverified_exclusions.add(key[0])
            continue
        for loc in span["locations"]:
            loc["start"] += location["start"]
            loc["end"] += location["start"]
        evidence.update(span, quote_scope="sentence")
    if not unverified_exclusions:
        return result
    for check in result["rule_evaluations"]:
        if check["rule_id"] in unverified_exclusions:
            check.update(validated=False)
            check["validation_errors"].append("排除所引用的关键原句未能唯一定位")
    for evidence in result["evidence"]:
        if evidence["rule_id"] in unverified_exclusions:
            evidence["effect"] = "context"
    result = qualification.decide(result)
    if result["screening_recommendation"] == "pending":
        result["reason"] = "排除所引用的关键原句未能唯一定位，请对照正文片段核实。"
    return result


def charge(input_tokens, output_tokens, rates):
    return int((input_tokens * rates[0] + output_tokens * rates[1]).to_integral_value(rounding=ROUND_CEILING))


def response_charge(response, rates):
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return None, None
    counts = (usage.get("prompt_tokens"), usage.get("completion_tokens"))
    if any(type(n) is not int or n < 0 for n in counts) or counts[0] == 0:
        return None, None
    return charge(*counts, rates), dict(zip(("prompt_tokens","completion_tokens"), counts))


def check_completion(response, index, pack):
    """Return validation results and diagnostics without saving the raw response."""
    usage = response.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    diagnostics = {}
    for field in ("prompt_tokens", "completion_tokens"):
        count = usage.get(field)
        diagnostics[field] = count if type(count) is int and count >= 0 else None
    choices = response.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    finish = choice.get("finish_reason")
    diagnostics["finish_reason"] = finish if finish in (None, "stop", "length", "content_filter", "tool_calls", "function_call") else "other"
    if finish == "length":
        return triage.retain(FAILURE_MESSAGES["response_truncated"], technical="response_invalid"), {
            **diagnostics, "failure_kind": "response_truncated"}
    if finish != "stop":
        return {}, {**diagnostics, "failure_kind": "request_failed", "errors": ["接口未正常结束对话。"]}
    message = choice.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    try:
        result = triage.validate_triage({"finish_reason": finish, "content": content}, index, pack, body_complete=True)
    except RecursionError:
        return {}, {**diagnostics, "failure_kind": "json_parse_failed", "errors": ["JSON 结构嵌套过深。"]}
    if result["technical_status"] == "response_invalid":
        detail = "响应须为单个 JSON 对象，且不能包含重复字段或无效数值。"
        try:
            strict_json(content)
        except json.JSONDecodeError as exc:
            detail = f"JSON 格式错误（第 {exc.lineno} 行，第 {exc.colno} 列）。"
        except TypeError:
            detail = "接口未返回可解析的正文文本。"
        except ValueError:
            pass
        return result, {**diagnostics, "failure_kind": "json_parse_failed", "errors": [detail]}
    result = bind_sentences(result, content, compact=index.get("compact_checks", False))
    if result["technical_status"] != "source_bound_triage" or result.get("final_validation_errors"):
        diagnostics.update(failure_kind="validation_failed", errors=result.get("final_validation_errors") or [])
    return result, diagnostics


class ScreeningRunner:
    def __init__(self, ws, transport, requests):
        self.ws, self.transport = ws, transport
        self.requests = requests
        self.path = ws.project / "screening/ai-run.json"
        self.ledger = ws.project / "ledger.sqlite3"
        self.job = read(self.path) if self.path.exists() else {}
        self.stop = threading.Event()
        self.extraction_lock = threading.Lock()
        if self.job.get("state") in ("running","pausing"):
            with closing(StateStore(self.ledger)) as store:
                unfinished = store.db.execute("SELECT source_id FROM requests WHERE run_id=? AND status='running'",
                                              (self.job["id"],)).fetchall()
                store.recover(self.job["id"])
                active = [self.job.get("active_source"), *self.job.get("active_sources", []), *(r[0] for r in unfinished)]
                self.job["failed_ids"] = list(dict.fromkeys([*self.job["failed_ids"], *filter(None,active)]))
                self.finish(store, "interrupted")

    def save(self, **changes):
        with self.ws.lock:
            self.job.update(changes)
            write(self.path, self.job, immutable=False)

    def status(self):
        with self.ws.lock:
            failed = list(self.job.get("failed_ids", []))
            return {**self.job, "failed_ids": failed,
                    "retryable_failed_ids": [] if self.job.get("retry_dismissed_at") else failed}

    def dismiss_retries(self, expected_id):
        with self.ws.lock:
            if not expected_id or self.job.get("id") != expected_id or self.job.get("state") != "stopped":
                raise ValueError("AI 初筛任务已变化，请刷新后再试。")
            if self.status()["retryable_failed_ids"]:
                self.save(retry_dismissed_at=now())
            return self.status()

    def pause(self):
        with self.ws.lock:
            if self.ws.ai_running:
                self.stop.set()
                self.save(state="pausing")
                self.requests.wake()
            return self.status()

    def start(self, body, connection, retry=False):
        cfg, key = connection
        rates = tuple(Decimal(str(cfg[k])) for k in ("input_rate", "output_rate"))
        with self.ws.lock:
            if not (self.ws.project / "project.json").is_file():
                raise ValueError("该项目已关闭，请重新选择项目。")
            if self.ws.supp_running and not self.ws.supp_classifying:
                raise ValueError("补充材料任务正在运行，完成或暂停后可开始初筛。")
            if self.ws.ai_running:
                raise ValueError("已有一轮 AI 初筛正在运行。")
            if self.ws.busy:
                raise ValueError("项目正在导入或保存资料，请稍后开始初筛。")
            rows = self.ws.records()
            n, budget = limits(body, len(rows))
            queue_retry = body.get("scope") == "retry_ai"
            if queue_retry and (retry or "source_ids" in body):
                raise ValueError("「AI 需重跑」按当前队列选篇，请直接设置篇数上限。")
            selected = self.status()["retryable_failed_ids"] if retry else body.get("source_ids")
            if selected is not None and (not isinstance(selected, list) or
                    not all(isinstance(s, str) for s in selected) or
                    not set(selected) <= {r["source_id"] for r in rows}):
                raise ValueError("请选择本项目内的来源记录。")
            if retry and not selected:
                raise ValueError("本批没有需要重试的失败文献。")
            selected = set(selected) if selected is not None else None
            if body.get("scope") == "selected" and not selected:
                raise ValueError("请指定重算文献。")
            ranges = in_range(body.get("range_expr", "")) if body.get("scope") == "range" else None
            rules = self.ws.review.rules()
            with closing(StateStore(self.ledger)) as store:
                # A timed-out request stays reserved. Ordinary batches never silently retry that source.
                unknown = {r[0] for r in store.db.execute(
                    "SELECT DISTINCT source_id FROM requests WHERE status IN ('usage_unknown','interrupted_unknown')")}
                candidates = []
                explicit_single = selected is not None and not retry
                for row in rows:
                    sid = row["source_id"]
                    allowed = row.get("single_ai_eligible", row["ai_eligible"]) if explicit_single else row["ai_eligible"]
                    if not allowed or (ranges and not ranges(row["number"])):
                        continue
                    if queue_retry:
                        if category(row) != "retry_ai":
                            continue
                    elif selected is not None:
                        if sid not in selected:
                            continue
                    elif row["decision_status"] != "unreviewed" or sid in unknown or self.ws.review.reuse_ai(
                            row, version(row, rules["sha256"], cfg), rules["sha256"]):
                        continue
                    candidates.append(row)
                if queue_retry and not candidates:
                    raise ValueError("当前没有可重跑的文献。")
                snapshot = {"project_id":self.ws.project_id, "rules_sha256":rules["sha256"], "rules":rules["pack"],
                            "provider":cfg["provider"], "endpoint_sha256":digest(cfg["base_url"]), "model":cfg["model"],
                            "effort":cfg["effort"], "input_rate":str(rates[0]), "output_rate":str(rates[1]),
                            "budget_micro_cny":budget, "limit":n, "response_profile":"compact_rule_checks",
                            "request_concurrency": cfg["request_concurrency"], "records":[
                                {"source_id":r["source_id"], "pdf_sha256":r["pdf_sha256"]} for r in candidates[:n]]}
                rid = store.create_run(digest(snapshot), budget, n, n, per_record=1)
                write(self.ws.project / "screening/runs" / rid / "snapshot.json",snapshot,immutable=False)
            self.stop.clear()
            self.stop_reason = ""
            self.job = {"id":rid, "state":"running", "model":cfg["model"], "created_at":now(),
                        "input_rate":str(rates[0]), "output_rate":str(rates[1]), "target":min(n,len(candidates)),
                        "limit":n, "budget_micro_cny":budget, "concurrency":cfg["request_concurrency"],
                        "processed":0, "sent":0, "success":0, "skipped":0, "active_sources":[],
                        "confirmed_micro_cny":0, "unknown_micro_cny":0, "failed_ids":[], "active_source":"",
                        "retry_pending":[r["source_id"] for r in candidates] if retry else []}
            self.save()
            self.ws.ai_running = True
            try:
                threading.Thread(target=self.work, args=(candidates[:n], rules, cfg, key, rates),
                                 daemon=True, name="desktop-screen-ai").start()
            except Exception:
                self.ws.ai_running = False
                self.save(state="stopped", reason="error")
                raise
            return self.status()

    def finish(self, store, reason):
        usage = store.usage(self.job["id"])
        with store.tx():
            store.db.execute("UPDATE runs SET status=? WHERE id=? AND status='active'", (reason,self.job["id"]))
        failed = list(dict.fromkeys([*self.job["failed_ids"], *self.job.get("retry_pending", [])]))
        self.save(state="stopped", reason=reason, failed_ids=failed, active_source="", active_sources=[], sent=usage["requests"],
                  confirmed_micro_cny=usage["confirmed_micro_cny"], unknown_micro_cny=usage["reserved_or_unknown_micro_cny"])

    def halt(self, reason):
        with self.ws.lock:
            if not self.stop_reason or reason == "cost_overrun":
                self.stop_reason = reason
            self.stop.set()
        self.requests.wake()

    def work(self, rows, rules, cfg, key, rates):
        output_limit = DEEPSEEK_FLASH_OUTPUT_LIMIT if (cfg["provider"], cfg["model"]) == ("deepseek", "deepseek-flash") else OUTPUT_LIMIT
        queue = iter(rows)

        def worker():
            try:
                with closing(StateStore(self.ledger)) as store:
                    while not self.stop.is_set():
                        with self.ws.lock:
                            row = next(queue, None)
                        if row is None:
                            break
                        self.screen_row(store, row, rules, cfg, key, rates, output_limit)
            except Exception:
                self.halt("error")

        reason = "error"
        try:
            workers = min(len(rows), cfg["request_concurrency"])
            if workers:
                with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="screen-record") as pool:
                    list(pool.map(lambda _: worker(), range(workers)))
            if self.stop_reason:
                reason = self.stop_reason
            elif self.stop.is_set() and self.job["processed"] < len(rows):
                reason = "paused"
            else:
                reason = "record_limit" if len(rows) >= self.job["limit"] else "completed"
        finally:
            with self.ws.lock:
                try:
                    with closing(StateStore(self.ledger)) as store:
                        if self.job["active_sources"]:
                            store.recover(self.job["id"])
                            self.job["failed_ids"] = list(dict.fromkeys(
                                [*self.job["failed_ids"], *self.job["active_sources"]]))
                        self.finish(store, reason)
                finally:
                    self.ws.ai_running = False

    def screen_row(self, store, row, rules, cfg, key, rates, output_limit):
        if self.stop.is_set():
            return
        sid = row["source_id"]
        run_id = self.job["id"]
        metadata = {"model": cfg["model"], "rules_sha256": rules["sha256"], "pdf_sha256": row["pdf_sha256"],
                    "version": version(row, rules["sha256"], cfg), "run_id": run_id}
        try:
            prepared = prepare(self.ws, row, rules, self.extraction_lock)
        except Exception:
            with self.ws.lock:
                self.record_failure(sid, metadata, {"failure_kind": "text_extraction_failed"})
            return
        if not prepared:
            with self.ws.lock:
                self.ws.review.publish_ai(sid, {**metadata, "ai_status": "pending", "failure_kind": "text_incomplete"},
                    triage.retain("正文文字不完整，留待人工核实。"))
                self.save(processed=self.job["processed"]+1, skipped=self.job["skipped"]+1,
                          retry_pending=[s for s in self.job["retry_pending"] if s != sid])
            return
        pack, index, messages = prepared
        # UTF-8 bytes upper-bound ordinary tokenizer input, including message framing.
        prompt_bound = len(json.dumps(messages, ensure_ascii=False).encode("utf-8")) + 512
        hold = max(1, charge(prompt_bound, output_limit, rates))
        try:
            with self.requests.reserve(store, run_id, sid, metadata["version"], hold, self.stop) as qid:
                if qid is None:
                    return
                cost = usage = None
                valid = False
                try:
                    with self.ws.lock:
                        active = [*self.job["active_sources"], sid]
                        self.save(active_sources=active, active_source=active[0], sent=self.job["sent"]+1)
                    try:
                        response = llm_provider.completion(cfg["provider"], cfg["base_url"], key, cfg["model"], cfg["effort"],
                            messages, output_limit, structured=True, transport=self.transport)
                    except llm_provider.ProviderError as exc:
                        result = {}
                        diagnostics = {"failure_kind": exc.kind, "http_status": exc.http_status,
                                       "exception_type": exc.exception_type, "errors": [str(exc)]}
                    else:
                        cost, usage = response_charge(response, rates)
                        result, diagnostics = check_completion(response, index, pack)
                    valid = "failure_kind" not in diagnostics
                finally:
                    status = "usage_unknown" if cost is None else "success" if valid else "invalid_response"
                    store.settle(qid, status, cost, usage)
                    if cost is not None and cost > hold:
                        self.halt("cost_overrun")
        except ValueError as exc:
            if str(exc) != "budget limit":
                raise
            self.halt("budget_limit")
            return
        with self.ws.lock:
            if valid:
                state = {"include_candidate":"include", "exclude":"exclude"}.get(result["screening_recommendation"], "pending")
                self.ws.review.publish_ai(sid, {**metadata, "ai_status": state}, {**result, "diagnostics": diagnostics})
                self.save(processed=self.job["processed"]+1, success=self.job["success"]+1)
            else:
                self.record_failure(sid, metadata, diagnostics, result)
            active = [s for s in self.job["active_sources"] if s != sid]
            self.save(active_sources=active, active_source=next(iter(active), ""),
                      retry_pending=[s for s in self.job["retry_pending"] if s != sid],
                      confirmed_micro_cny=self.job["confirmed_micro_cny"]+(cost or 0),
                      unknown_micro_cny=self.job["unknown_micro_cny"]+(hold if cost is None else 0))

    def record_failure(self, sid, metadata, diagnostics, result=None):
        diagnostic = {"finish_reason": None, "prompt_tokens": None, "completion_tokens": None, **diagnostics}
        result = {**triage.retain(FAILURE_MESSAGES[diagnostic["failure_kind"]]), **(result or {}),
                  "decision":"retain", "reason":FAILURE_MESSAGES[diagnostic["failure_kind"]],
                  "screening_recommendation":"pending", "diagnostics": diagnostic}
        self.ws.review.publish_ai(sid, {**metadata, "ai_status":"failed", "failure_kind":diagnostic["failure_kind"]}, result)
        self.save(processed=self.job["processed"]+1, failed_ids=[*self.job["failed_ids"], sid])
