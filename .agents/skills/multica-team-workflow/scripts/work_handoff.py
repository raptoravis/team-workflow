"""Acceptance preparation and a shared, candidate-bound rework checklist."""
import base64
import hashlib
import json
import re
import zlib

from native_contract import QA_OPTIMIZATION_LABEL, issue_labels, issue_meta, parse_json_str

ACCEPTANCE = "mtw_acceptance"
CHECKLIST = "mtw_rework_checklist"
PUBLISH_OUTCOMES = {"dev": "review", "testcase": "review", "scan": "verify"}
VERIFY_FAILURES = {"mtw:verify:stage-1": "reject", "mtw:verify:stage-2": "regression"}
LIMIT = 16000
PACKED = "mtw-rework-zlib-v1"
ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z")


def encode(value):
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(text.encode("utf-8")) > LIMIT:
        raise ValueError("Handoff exceeds 16000 bytes; keep evidence in referenced logs")
    return text


def unpack_checklist(raw):
    """Read legacy JSON or a bounded, lossless representation of that same JSON."""
    value = parse_json_str(raw)
    if not isinstance(value, dict) or value.get("format") != PACKED:
        return value
    if (set(value) != {"format", "data", "bytes", "sha256"} or type(value["bytes"]) is not int
            or not 0 < value["bytes"] <= LIMIT or not isinstance(value["data"], str)
            or len(value["data"]) > LIMIT or not isinstance(value["sha256"], str)):
        raise ValueError("Invalid packed rework checklist")
    try:
        decoder = zlib.decompressobj()
        decoded = decoder.decompress(base64.b64decode(value["data"], validate=True), LIMIT + 1)
        if (len(decoded) != value["bytes"] or not decoder.eof or decoder.unconsumed_tail
                or decoder.unused_data or hashlib.sha256(decoded).hexdigest() != value["sha256"]):
            raise ValueError("Invalid packed rework checklist")
        return json.loads(decoded.decode("utf-8"))
    except (ValueError, zlib.error) as error:
        raise ValueError("Invalid packed rework checklist") from error


def pack_checklist(raw):
    """Keep every evidence byte; do not replace a ledger with a summary or local pointer."""
    data = raw.encode("utf-8")
    if len(data) > LIMIT:
        raise ValueError("Rework checklist exceeds 16000 bytes")
    value = parse_json_str(raw)
    if len(data) < 2048 or (isinstance(value, dict) and value.get("format") == PACKED):
        return raw
    packed = json.dumps(dict(format=PACKED, bytes=len(data), sha256=hashlib.sha256(data).hexdigest(),
                             data=base64.b64encode(zlib.compress(data)).decode("ascii")), separators=(",", ":"))
    return packed if len(packed.encode("utf-8")) + 128 < len(data) else raw


def text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 1200:
        raise ValueError("Handoff requires nonempty text of at most 1200 characters")
    return value.strip()


def rows(value, *, empty=False):
    if not isinstance(value, list) or len(value) > 32 or (not value and not empty):
        raise ValueError("Handoff requires a bounded list")
    return value


def schema(value, fields):
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1 or set(value) != fields:
        raise ValueError("Invalid handoff schema")


def acceptance(value):
    schema(value, {"version", "scope", "criteria", "resources", "post_merge"})
    criteria = []
    for row in rows(value["criteria"]):
        if not isinstance(row, dict) or set(row) != {"check", "positive", "negative"}:
            raise ValueError("Acceptance criteria require check, positive and negative cases")
        criteria.append({key: text(row[key]) for key in ("check", "positive", "negative")})
    resources = []
    for row in rows(value["resources"], empty=True):
        if (not isinstance(row, dict) or set(row) != {"name", "status", "owner", "evidence"}
                or row["status"] not in ("ready", "missing")):
            raise ValueError("Acceptance resources require readiness, owner and evidence or recovery condition")
        resources.append(dict(name=text(row["name"]), status=row["status"], owner=text(row["owner"]), evidence=text(row["evidence"])))
    post = []
    for row in rows(value["post_merge"], empty=True):
        if not isinstance(row, dict) or set(row) != {"check", "owner"}:
            raise ValueError("Post-merge acceptance requires a check and owner")
        post.append(dict(check=text(row["check"]), owner=text(row["owner"])))
    result = dict(version=1, scope=text(value["scope"]), criteria=criteria, resources=resources, post_merge=post)
    encode(result)
    return result


def prepared(item):
    raw = issue_meta(item).get(ACCEPTANCE)
    if raw is None:
        return None
    record = parse_json_str(raw)
    schema(record, {"version", "issue", "scope", "ticket", "run", "plan"})
    if record["issue"] != item["id"] or record["scope"] != issue_meta(item).get("mtw_native_scope"):
        raise ValueError("Acceptance belongs to another issue or scope")
    acceptance(record["plan"])
    return record


def preparation(item, ticket, run, plan):
    return encode(dict(version=1, issue=item["id"], scope=issue_meta(item).get("mtw_native_scope"),
                       ticket=ticket, run=run, plan=acceptance(plan)))


def require_ready(item):
    if "mtw:type:feature" not in issue_labels(item):
        return
    record = prepared(item)
    if record is None:
        raise ValueError("Feature requires acceptance preparation at Dev preflight (--acceptance-file)")
    if any(row["status"] == "missing" for row in record["plan"]["resources"]):
        raise ValueError("Acceptance resources are missing; update the preparation before requesting review")


def checklist(item):
    raw = issue_meta(item).get(CHECKLIST)
    if raw is None:
        return dict(version=1, issue=item["id"], scope=issue_meta(item).get("mtw_native_scope"), items=[])
    value = unpack_checklist(raw)
    schema(value, {"version", "issue", "scope", "items"})
    if value["issue"] != item["id"] or value["scope"] != issue_meta(item).get("mtw_native_scope"):
        raise ValueError("Rework checklist belongs to another issue or scope")
    seen = set()
    for row in rows(value["items"], empty=True):
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str) or not ID.fullmatch(row["id"])
                or row["id"] in seen or row.get("status") not in ("open", "resolved")):
            raise ValueError("Invalid stored rework checklist")
        seen.add(row["id"])
    return value


def require_resolved(item):
    if any(row["status"] == "open" for row in checklist(item)["items"]):
        raise ValueError("Unresolved findings remain in the shared checklist")


def validate_resolution(item, payload, ticket):
    """Reject incomplete evidence before recording a candidate or advancing intake."""
    if payload is None:
        if any(row["status"] == "open" for row in checklist(item)["items"]):
            raise ValueError("Open findings require --checklist-file with root cause and regression evidence")
    else:
        update(item, payload, ticket, "pending", resolving=True)


def update(item, payload, ticket, candidate, *, resolving=False):
    schema(payload, {"version", "items"})
    value = checklist(item)
    existing = {row["id"]: dict(row) for row in value["items"]}
    seen = set()
    for row in rows(payload["items"]):
        fields = {"id", "root_cause", "cases"} if resolving else {"id", "rule", "cases", "related", "unverified"}
        if (not isinstance(row, dict) or set(row) != fields or not isinstance(row["id"], str)
                or not ID.fullmatch(row["id"]) or row["id"] in seen):
            raise ValueError("Invalid or duplicate rework finding")
        key = row["id"]
        seen.add(key)
        old = existing.get(key)
        if resolving:
            retrying = old and old.get("resolution", {}).get("ticket") == ticket
            if not old or (old["status"] != "open" and not retrying):
                raise ValueError("Resolution must name an open finding")
            cases = {text(case["case"]): text(case["evidence"]) for case in rows(row["cases"])
                     if isinstance(case, dict) and set(case) == {"case", "evidence"}}
            if len(cases) != len(row["cases"]) or not {case["case"] for case in old["cases"]} <= cases.keys():
                raise ValueError("Resolution must cover every recorded case without duplicates")
            existing[key] = dict(old, status="resolved", root_cause=text(row["root_cause"]),
                                 resolution=dict(ticket=ticket, candidate=candidate, cases=cases))
        else:
            cases = []
            for case in rows(row["cases"]):
                if not isinstance(case, dict) or set(case) != {"case", "expected"}:
                    raise ValueError("Finding cases require input and expected behavior")
                cases.append(dict(case=text(case["case"]), expected=text(case["expected"])))
            if len({case["case"] for case in cases}) != len(cases):
                raise ValueError("Duplicate finding cases")
            # Preserve earlier probes when another stage finds a new variant of the same rule.
            merged = {case["case"]: case for case in (old or {}).get("cases", [])}
            merged.update({case["case"]: case for case in cases})
            rows(list(merged.values()))
            count = (old or {}).get("returns", 0) + int((old or {}).get("ticket") != ticket)
            existing[key] = dict(id=key, status="open", rule=text(row["rule"]), cases=list(merged.values()),
                                 related=[text(p) for p in rows(row["related"], empty=True)],
                                 unverified=[text(p) for p in rows(row["unverified"], empty=True)],
                                 returns=count, ticket=ticket, candidate=candidate)
            prior = (old or {}).get("resolution") or (old or {}).get("previous_resolution")
            if prior:
                existing[key]["previous_resolution"] = prior
    if resolving and any(row["status"] == "open" for row in existing.values()):
        raise ValueError("Unresolved findings remain in the shared checklist")
    rows(list(existing.values()), empty=True)
    value["items"] = list(existing.values())
    return pack_checklist(encode(value))


def context(item):
    result = {}
    record = prepared(item)
    if record:
        result["acceptance"] = record["plan"]
    ledger = checklist(item)
    if ledger["items"]:
        result["rework_checklist"] = ledger
        if any(row["status"] == "open" and row.get("returns", 0) >= 2 for row in ledger["items"]):
            result["rework_guidance"] = "同一规则再次退回：先检查根因、实现方法与范围，沿用原 ID，勿逐例加特判或仅追加重试。"
    # Treat free-form evidence like issue prose: redact before putting it in model context.
    from worker_context import preview
    def display(value):
        if isinstance(value, str):
            return preview(value, 1200)
        if isinstance(value, list):
            return [display(row) for row in value]
        if isinstance(value, dict):
            # Resolution maps use free-form reproduction steps as keys. Preserve both
            # cases even if redaction makes their display text identical.
            return {key: ([dict(case=display(case), evidence=display(evidence)) for case, evidence in row.items()]
                          if key == "cases" and isinstance(row, dict) else display(row))
                    for key, row in value.items()}
        return value
    return display(result)


def guidance(role, item=None):
    result = {}
    if role in ("dev", "review") and QA_OPTIMIZATION_LABEL in issue_labels(item):
        from differential import FORMAT, PROCEDURE
        result["differential_instructions"] = PROCEDURE
        if role == "dev":
            result["differential_format"] = FORMAT
    if role == "dev" and item and "mtw:type:feature" in issue_labels(item):
        result["acceptance_preparation"] = dict(
            command="preflight --acceptance-file JSON (feature, before creating a worktree)",
            schema=dict(version=1, scope="本单独立交付结果", criteria=[dict(check="验收路径", positive="正例", negative="反例")],
                        resources=[dict(name="账号/样例/环境", status="ready|missing", owner="维护人", evidence="核对证据或恢复条件")],
                        post_merge=[dict(check="合入后验收", owner="最终签收人")]),
            missing="可先做不受影响的部分，资源恢复后重跑 preflight 更新；缺失时不得提审。",
            scope_policy="沿用原单已确认的范围；post_merge 只记录已同意后置的项目，不得自行移动验收。",
        )
    if (role in PUBLISH_OUTCOMES and CHECKLIST in issue_meta(item)
            and any(row["status"] == "open" for row in checklist(item)["items"])):
        result["rework_resolution"] = dict(version=1, items=[dict(id="原问题ID", root_cause="共同根因与相邻入口覆盖", cases=[dict(case="原样例或新增同类变体", evidence="实测命令、结果和日志位置")])])
    if role in ("review", "verify"):
        result["rework_report"] = dict(version=1, items=[dict(id="stable-rule-id", rule="规则、影响和修复预期", cases=[dict(case="输入或复现步骤", expected="预期")], related=["相邻入口"], unverified=["未测范围（无则空）"])])
        result["rework_command"] = ("submit reject" if role == "review" else "report-failure reject/regression") + " --checklist-file JSON；沿用原 ID，一次列全已知阻塞与未测范围。"
    return result


def worker_evidence(role, item, *, known=None):
    """An optional display hint. Never substitute remembered data for current validation."""
    fields = {**context(item), **guidance(role, item)}
    if not fields:
        return {} if known is None else {"handoff_unchanged": False}
    raw = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    if len(raw) < 512 and known is None:
        return fields
    ref = hashlib.sha256(raw).hexdigest()[:24]
    if known == ref:
        return {"handoff_unchanged": True}
    return dict(fields, handoff_ref=ref)
