"""화면·CSV·JSON이 공유하는 실행 선택과 집계 기준."""
import csv
import io
import json
from decimal import Decimal, localcontext

from .model import CASES, PROJECT, SETUP, describe, now, seconds

COLUMNS = {
    "case_id": "케이스", "target_tokens": "목표 토큰", "total_tokens": "실제 총 토큰",
    "uncached_input_tokens": "일반 입력", "cached_input_tokens": "캐시 입력", "output_tokens": "출력",
    "credits_start": "시작 크레딧", "credits_end": "종료 크레딧", "credits_consumed": "소모 크레딧",
    "credits_per_10k": "1만 토큰당 크레딧", "elapsed_seconds": "개발 시간(초)",
    "test_result": "검증 결과", "development_status": "개발 상태", "measurement_status": "측정 상태",
    "target_band": "목표 ±20%", "comparison_notes": "비교 주의", "attempt": "시도",
    "billing_unit": "단위", "usd_start": "시작 USD", "usd_end": "종료 USD", "usd_consumed": "사용 USD",
    "model": "모델", "reasoning_level": "추론 수준", "speed_mode": "속도",
}


def representatives(runs):
    selected = {r["case_id"]: r for r in runs if r["is_representative"]}
    rows = []
    for case, (target, task) in CASES.items():
        empty = describe(dict(case_id=case, target_tokens=target, task_description=task,
                              project_name=PROJECT, development_status="미실행"))
        rows.append(selected.get(case, empty))
    return rows


def amount_sum(rows, key):
    amounts = [Decimal(r[key]) for r in rows if r.get(key) is not None and r["measurement_status"] == "확정"]
    with localcontext() as ctx:
        ctx.prec = 300
        return (format(sum(amounts), "f") if amounts else None, len(amounts))


def summary(rows, as_of=None):
    as_of = as_of or now()
    tokens = [r["total_tokens"] for r in rows if r["total_tokens"] is not None]
    elapsed = [r["elapsed_seconds"] for r in rows if r["elapsed_seconds"] is not None]
    return dict(
        complete=sum(r["development_status"] == "완료" for r in rows),
        tokens=(sum(tokens) if tokens else None, len(tokens)),
        credits=amount_sum(rows, "credits_consumed"), usd=amount_sum(rows, "usd_consumed"),
        elapsed=sum(elapsed) if elapsed else None,
        manual_wait=sum(seconds(r.get("created_at"), r.get("development_started_at") or as_of) or 0 for r in rows),
        report_wait=sum(seconds(r.get("development_finished_at"), r.get("reviewed_at") or as_of) or 0 for r in rows),
        missing=sum(r["measurement_status"] == "미입력" for r in rows),
        pending=sum(r["measurement_status"] == "집계 대기" for r in rows),
        contaminated=sum(bool(r.get("usage_contaminated")) for r in rows),
        excluded=sum(r["measurement_status"] == "비교 불가" for r in rows),
    )


def scopes(runs):
    return {"대표 실행": representatives(runs), "전체 실험 시도": [r for r in runs if r["case_id"] != SETUP],
            "SETUP": [r for r in runs if r["case_id"] == SETUP]}


def export(rows, fmt, fields):
    records = [{k: row.get(k) for k in fields} for row in rows]
    if fmt == "json":
        return json.dumps(records, indent=2, ensure_ascii=False).encode()
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=fields)
    writer.writeheader()
    writer.writerows(records)
    return buf.getvalue().encode("utf-8-sig")
