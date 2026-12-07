"""실험 정의, 관측값 검증과 집계에 사용하는 순수 함수."""
import json
import re
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
CASES = {
    "C01": (10000, "저장소 1개의 메타데이터와 README 수집"),
    "C02": (20000, "저장소 3개 수집 및 CSV 비교"),
    "C03": (30000, "저장소 5개 수집, 언어 필터와 별 수 정렬"),
    "C04": (40000, "캐시·재시도·오류 처리와 HTML 비교 보고서"),
    "C05": (50000, "SQLite 저장, 검색·정렬 HTML과 ZIP 내보내기"),
}
SETUP = "SETUP"
FINISHED = ("완료", "부분완료", "실패")
TOKEN_KEYS = ("input_tokens_total", "cached_input_tokens", "output_tokens", "reasoning_tokens_optional")
MONEY_KEYS = ("credits_start", "credits_end", "usd_start", "usd_end")
COUNT_KEYS = (*TOKEN_KEYS, "observed_total_only", "api_calls", "downloaded_files", "downloaded_bytes")
TIME_KEYS = ("credit_start_observed_at", "credit_end_observed_at", "billing_last_updated_at",
             "token_measured_at", "development_started_at", "development_finished_at")
TEXT_KEYS = ("model", "reasoning_level", "speed_mode", "code_revision", "codex_session_id",
             "codex_version", "workspace_alias", "user_alias", "billing_scope", "billing_period",
             "billing_source", "contamination_reason", "exclusion_reason", "artifact_paths", "test_result", "notes",
             "token_source", "token_evidence", "billing_unit", "credit_mode")
PROJECT = "codex-ent-usage-check"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def timestamp(raw):
    try:
        dt = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        raise ValueError("관측 시각을 YYYY-MM-DD HH:MM:SS 형식으로 입력하세요.") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def local_time(value):
    if not value:
        return ""
    return datetime.fromisoformat(value).astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")


def money(raw):
    if raw is None or str(raw).strip() == "":
        return None
    value = str(raw).strip()
    if len(value) > 128 or not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", value):
        raise ValueError("금액은 소수점 표기의 숫자로 입력하세요 (최대 128자).")
    return format(Decimal(value), "f")


def count(raw):
    if raw is None or str(raw).strip() == "":
        return None
    value = str(raw).strip()
    if not re.fullmatch(r"[0-9]{1,19}", value) or int(value) > 2**63 - 1:
        raise ValueError("토큰·호출·파일 수는 0 이상의 정수로 입력하세요.")
    return int(value)


def delta(start, end, mode):
    if start is None or end is None:
        return None
    with localcontext() as ctx:
        ctx.prec = 300
        a, b = Decimal(start), Decimal(end)
        return format(a - b if mode == "remaining" else b - a, "f")


def token_totals(row):
    inp, cached, out = (row.get(k) for k in TOKEN_KEYS[:3])
    normal = None
    if inp is not None and cached is not None:
        normal = inp - cached
        if normal < 0:
            raise ValueError("캐시 입력이 전체 입력보다 큽니다.")
    total = row.get("observed_total_only")
    if inp is not None and out is not None:
        if total is not None and total != inp + out:
            raise ValueError("관측 총합과 전체 입력 + 출력이 다릅니다.")
        total = inp + out
        if total > 2**63 - 1:
            raise ValueError("토큰 합계가 저장 가능한 정수 범위를 초과했습니다.")
    if total is not None and any(n > total for n in (inp, cached, out) if n is not None):
        raise ValueError("토큰 세부값이 관측 총합보다 큽니다.")
    return normal, total


def snapshot_delta(start_json, end_json, session_id):
    """동일 스레드의 두 누적 알림을 입력받아 차이만 반환한다."""
    mapping = dict(zip(TOKEN_KEYS, ("inputTokens", "cachedInputTokens", "outputTokens", "reasoningOutputTokens")))
    def read(raw):
        if len(raw) > 32768:
            raise ValueError("측정 경계의 토큰 알림 한 건씩만 입력하세요.")
        try:
            event = json.loads(raw)
            if event["method"] != "thread/tokenUsage/updated":
                raise ValueError
            data = event["params"]
            if not session_id or data["threadId"] != session_id:
                raise ValueError
            source = data["tokenUsage"]["total"]
            values = {key: count(source[field]) for key, field in mapping.items()}
            if any(value is None for value in values.values()):
                raise ValueError
            token_totals(values)
            return values
        except (KeyError, TypeError, ValueError):
            raise ValueError("저장한 세션 ID와 일치하는 Codex 누적 토큰 알림 JSON을 확인하세요.") from None
    first, last = read(start_json), read(end_json)
    result = {k: last[k] - first[k] for k in mapping}
    if min(result.values()) < 0:
        raise ValueError("경계 사이에 누적값이 감소했습니다. 순서와 초기화 여부를 확인하세요.")
    token_totals(result)
    return result


def describe(row):
    r = dict(row)
    r["uncached_input_tokens"], r["total_tokens"] = token_totals(r)
    for unit in ("credits", "usd"):
        r[f"{unit}_consumed"] = delta(r.get(f"{unit}_start"), r.get(f"{unit}_end"), r.get("credit_mode"))
    amount = r["usd_consumed"] if r.get("billing_unit") == "USD" else r["credits_consumed"]
    warnings = []
    if amount is not None and Decimal(amount) < 0:
        warnings.append("비교 불가: 충전·초기화·범위 변경 확인")
    if r.get("usage_contaminated"):
        warnings.append("다른 사용량 포함 가능")
    if r.get("exclusion_reason"):
        warnings.append("비교 제외 · " + r["exclusion_reason"])
    if warnings:
        status = "비교 불가"
    elif r.get("reviewed_at"):
        status = "확정"
    elif r.get("development_finished_at"):
        status = "집계 대기"
    else:
        status = "미입력"
    r["measurement_status"] = status
    unit = "usd" if r.get("billing_unit") == "USD" else "credits"
    if r.get("credit_mode") == "remaining" and any(
        Decimal(r[k]) < 0 for k in (f"{unit}_start", f"{unit}_end") if r.get(k) is not None
    ):
        warnings.append("음수 잔액 관측")
    r["comparison_notes"] = " · ".join(warnings)
    r["credits_per_10k"] = None
    total, target = r["total_tokens"], r.get("target_tokens")
    if status == "확정" and total and r["credits_consumed"] is not None:
        with localcontext() as ctx:
            ctx.prec = 300
            ratio = Decimal(r["credits_consumed"]) * 10000 / total
            r["credits_per_10k"] = format(ratio.quantize(Decimal("0.000001")), "f")
    r["target_band"] = None
    if target and total is not None:
        r["target_band"] = "미달" if 5*total < 4*target else "초과" if 5*total > 6*target else "구간 내"
    r["elapsed_seconds"] = seconds(r.get("development_started_at"), r.get("development_finished_at"))
    return r


def seconds(first, last):
    if not first or not last:
        return None
    return max(0, int((datetime.fromisoformat(last) - datetime.fromisoformat(first)).total_seconds()))
