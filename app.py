import os
from pathlib import Path
from string import Template

import streamlit as st

from measurement.model import CASES, FINISHED, SETUP, TOKEN_KEYS, local_time, snapshot_delta
from measurement.report import COLUMNS, export, scopes, summary
from measurement.store import Store

ROOT = Path(__file__).resolve().parent
st.set_page_config(page_title="Codex 사용량 실험", layout="wide")
store = Store(os.environ.get("USAGE_DB_PATH", ROOT / "data/usage.db"))


def duration(value):
    if value is None:
        return "—"
    minutes, seconds = divmod(value, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}시간 {minutes}분" if hours else f"{minutes}분 {seconds}초"


def display(value):
    if value is None:
        return "미확인"
    return f"{value:,}" if isinstance(value, int) else str(value)


def report(rows, name):
    s = summary(rows)
    cols = st.columns(4)
    denominator = " / 5" if name == "대표 실행" else f" / {len(rows)}"
    cols[0].metric("개발 완료", f"{s['complete']}{denominator}")
    for col, key, label in [(cols[1], "tokens", "실제 토큰"), (cols[2], "credits", "확정 소모 크레딧")]:
        value, n = s[key]
        col.metric(f"{label} · {n}건", display(value))
    cols[3].metric("개발 소요시간", duration(s["elapsed"]))
    st.caption(f"미입력 {s['missing']} · 집계 대기 {s['pending']} · 비교 불가 {s['excluded']} "
               f"· 다른 사용량 포함 가능 {s['contaminated']} 　|　 시작 입력 대기 {duration(s['manual_wait'])} "
               f"· 종료 후 집계·입력 대기 {duration(s['report_wait'])}")
    if any(r.get("billing_unit") == "USD" for r in rows):
        st.write(f"확정 사용 USD　{display(s['usd'][0])} ({s['usd'][1]}건)")
    if not rows:
        st.caption("등록한 실행이 없습니다.")
        return
    show_usd = any(r.get("billing_unit") == "USD" for r in rows)
    fields = [k for k in COLUMNS if show_usd or k not in ("usd_start", "usd_end", "usd_consumed", "billing_unit")]
    def cell(r, k):
        if r.get("billing_unit") == "USD" and k.startswith("credits_"):
            return "해당 없음"
        if k == "elapsed_seconds" and r.get(k) is not None:
            return str(r[k])
        if r.get(k) is None:
            return "미확인" if k in ("credits_consumed", "credits_per_10k", "usd_consumed") else "—"
        return display(r[k])
    table = [{COLUMNS[k]: cell(r, k) for k in fields} for r in rows]
    st.dataframe(table, hide_index=True, width="stretch")
    if name == "대표 실행":
        left, right = st.columns(2)
        points = []
        costs = []
        for r in rows:
            for k, kind in (("target_tokens", "목표"), ("total_tokens", "실제")):
                if r.get(k) is not None:
                    points.append({"케이스": r["case_id"], "토큰": r[k], "구분": kind})
            if r.get("credits_consumed") is not None and r["measurement_status"] == "확정":
                costs.append({"케이스": r["case_id"], "크레딧": float(r["credits_consumed"])})
        left.markdown("**목표와 실제 토큰**")
        left.bar_chart(points, x="케이스", y="토큰", color="구분", stack=False, height=215)
        right.markdown("**확정 소모 크레딧**")
        if costs:
            right.bar_chart(costs, x="케이스", y="크레딧", color="#16665D", height=215)
        else:
            right.info("시작·종료 크레딧을 확인하고 측정을 확정하면 그래프가 표시됩니다.")
        st.caption("1만 토큰당 크레딧 = 관측 소모 크레딧 ÷ 실제 총 토큰 × 10,000. "
                   "모델·속도·캐시 입력 비율·출력 비율에 따라 값이 달라집니다.")


def mutate(fn, *args, **kwargs):
    try:
        result = fn(*args, **kwargs)
    except ValueError as e:
        st.error(str(e))
        return False
    st.session_state["notice"] = "저장했습니다."
    if isinstance(result, str):
        st.session_state["new_attempt"] = result
    st.rerun()


def new_run(case):
    with st.form("new_" + case):
        left, right = st.columns(2)
        unit = left.selectbox("청구 단위", ["credits", "USD"], format_func=lambda u: "크레딧" if u == "credits" else u)
        mode = right.selectbox("집계 방식", ["remaining", "cumulative"],
                               format_func=lambda x: "잔여 잔액" if x == "remaining" else "누적 사용량")
        if st.form_submit_button("새 실행 기록 만들기", type="primary"):
            mutate(store.create, case, unit, mode)


def input_field(r, changes, key, label, *, time=False, area=False, help=None):
    original = r.get(key)
    value = local_time(original) if time else "" if original is None else str(original)
    widget = st.text_area if area else st.text_input
    new = widget(label, value=value, key=f"{r['run_id']}_{r['revision']}_{key}", help=help)
    if new != value:
        changes[key] = new


def editor(r):
    rid, rev = r["run_id"], r["revision"]
    uid = f"{rid}_{rev}"
    setup = r["case_id"] == SETUP
    prefix, unit = ("usd", "USD") if r["billing_unit"] == "USD" else ("credits", "크레딧")
    mode = "잔여 잔액" if r["credit_mode"] == "remaining" else "누적 사용량"
    st.write(f"**{r['development_status']}** · 측정 {r['measurement_status']} · {unit} / {mode}")
    st.caption(f"run_id　{rid}　|　시각은 Asia/Seoul")
    if r["comparison_notes"]:
        st.warning(r["comparison_notes"])
    if not r["is_representative"] and not setup:
        if st.button("이 시도를 대표 실행으로 선택", key="pick_" + rid):
            mutate(store.select, rid)
    with st.expander("시작 관측값과 실행 설정", expanded=r["development_status"] == "미실행"):
        with st.form("start_" + uid):
            p = {}
            a, b = st.columns(2)
            with a:
                input_field(r, p, prefix + "_start", f"시작 {unit}")
                input_field(r, p, "billing_scope", "집계 범위", help="예: 워크스페이스 전체 또는 특정 사용자")
                input_field(r, p, "workspace_alias", "워크스페이스 별칭")
                input_field(r, p, "user_alias", "사용자 별칭")
                input_field(r, p, "billing_source", "사용량 화면 / 보고서 이름")
                input_field(r, p, "billing_period", "집계 기간")
            with b:
                input_field(r, p, "credit_start_observed_at", "시작 관측 시각", time=True, help="빈칸은 최초 금액 저장 시각을 사용합니다.")
                input_field(r, p, "model", "모델")
                input_field(r, p, "reasoning_level", "추론 수준")
                input_field(r, p, "speed_mode", "속도")
                input_field(r, p, "codex_version", "Codex 버전")
                input_field(r, p, "codex_session_id", "Codex 세션 ID")
            st.caption("새 대화에 지시문을 보낼 때 측정을 시작하세요. 이미 기록한 시각을 옮길 때는 실제 개발 시작 시각을 입력하세요.")
            event = st.text_input("실제 개발 시작 시각 (빈칸은 지금)", key="starttime_" + uid) if not r["development_started_at"] else None
            save = st.form_submit_button("시작 정보 저장")
            start = st.form_submit_button("측정 시작", type="primary", disabled=bool(r["development_started_at"]))
            if save or start:
                mutate(store.edit, rid, rev, p, action="start" if start else "save", event_time=event)
    if not setup:
        with st.expander("새 Codex 대화에 붙여 넣을 지시문", expanded=r["development_status"] == "진행"):
            if not r["model"] or not r["reasoning_level"]:
                st.info("시작 정보에 실제 모델과 추론 수준을 저장하면 지시문에 반영됩니다.")
            template = Template((ROOT / "prompts" / (r["case_id"] + ".md")).read_text(encoding="utf-8"))
            st.code(template.substitute(run_id=rid, model=r["model"] or "직접 입력",
                                        reasoning_level=r["reasoning_level"] or "직접 입력",
                                        speed_mode=r["speed_mode"] or "직접 입력"), language="markdown")
    with st.expander("개발 결과와 산출물", expanded=r["development_status"] == "진행"):
        with st.form("dev_" + uid):
            p = {}
            a, b, c = st.columns(3)
            for col, k, label in [(a, "api_calls", "실제 API 호출 수"), (b, "downloaded_files", "README 다운로드 수"),
                                  (c, "downloaded_bytes", "README 총 바이트")]:
                with col:
                    input_field(r, p, k, label)
            input_field(r, p, "code_revision", "프로젝트 커밋 / 코드 해시")
            input_field(r, p, "artifact_paths", "산출물 경로", area=True)
            input_field(r, p, "test_result", "검증·테스트 결과", area=True)
            event = st.text_input("실제 개발 종료 시각 (빈칸은 지금)", key="endtime_" + uid,
                                  help="최종 보고까지 포함합니다. 나중에 등록하는 경우 실제 완료 시각을 입력하세요.")
            outcome = st.selectbox("개발 종료 결과", FINISHED, index=None, key="result_" + uid)
            save = st.form_submit_button("개발 정보 저장")
            finish = st.form_submit_button("개발 종료", disabled=r["development_status"] != "진행")
            if save or finish:
                mutate(store.edit, rid, rev, p, action="finish" if finish else "save", outcome=outcome, event_time=event)
    with st.expander("토큰 관측값", expanded=r["measurement_status"] == "집계 대기"):
        with st.form("tokens_" + uid):
            p = {}
            a, b = st.columns(2)
            with a:
                for k, label in zip(TOKEN_KEYS, ("전체 입력 (캐시 포함)", "캐시 입력", "출력", "추론 토큰 (보조 지표)")):
                    input_field(r, p, k, label)
            with b:
                input_field(r, p, "observed_total_only", "원본에 표시된 총 토큰 (선택)",
                            help="원본 총합이 전체 입력 + 출력으로 정의된 경우에만 입력합니다.")
                input_field(r, p, "token_evidence", "토큰 근거와 측정 구간", area=True,
                            help="화면·보고서 이름, 구간의 시작·종료 또는 이벤트 중복 제거 방법을 기록하세요.")
                input_field(r, p, "token_measured_at", "토큰 관측 시각", time=True)
            if st.form_submit_button("관측 토큰 저장"):
                if p:
                    p["token_source"] = "observed_manual"
                mutate(store.edit, rid, rev, p)
        st.caption("Codex App Server 누적 토큰 알림 두 건을 보유한 경우 같은 세션의 경계 차이를 가져올 수 있습니다.")
        with st.form("snapshot_" + uid):
            a, b = st.columns(2)
            first = a.text_area("시작 경계 알림 JSON")
            last = b.text_area("종료 경계 알림 JSON")
            if st.form_submit_button("누적 알림 차이 가져오기"):
                try:
                    p = snapshot_delta(first, last, r["codex_session_id"])
                except ValueError as e:
                    st.error(str(e))
                else:
                    p.update(observed_total_only=None, token_source="observed_snapshot_delta",
                             token_evidence="thread/tokenUsage/updated · 동일 세션의 사용자가 선택한 개발 경계 누적값 차이")
                    mutate(store.edit, rid, rev, p)
    with st.expander("종료 관측값과 측정 확정", expanded=bool(r["development_finished_at"])):
        with st.form("end_" + uid):
            p = {}
            a, b = st.columns(2)
            with a:
                input_field(r, p, prefix + "_end", f"종료 {unit}")
                input_field(r, p, "credit_end_observed_at", "종료 관측 시각", time=True)
            with b:
                input_field(r, p, "billing_last_updated_at", "보고서 마지막 반영 시각", time=True)
                contaminated = st.checkbox("다른 사용량 포함 가능", value=bool(r["usage_contaminated"]))
                p["usage_contaminated"] = contaminated
            input_field(r, p, "contamination_reason", "동시 사용·충전·초기화·범위 변경 사유")
            input_field(r, p, "notes", "비고 / 측정 구간 불일치", area=True)
            input_field(r, p, "exclusion_reason", "측정 자료를 확보할 수 없는 경우의 비교 제외 사유",
                        help="일시적인 반영 지연은 이 칸을 비워 두고 종료 정보만 저장하세요. 사유를 입력하고 검토를 마치면 비교 불가로 종결합니다.")
            st.caption("같은 화면·단위·범위·기간에서 사용량 반영을 확인한 후 검토를 마치세요. 비교 불가 건은 검토 후에도 합계에서 제외합니다.")
            save = st.form_submit_button("종료 정보 저장")
            review = st.form_submit_button("측정 검토 완료", type="primary",
                                           disabled=not r["development_finished_at"] or bool(r["reviewed_at"]))
            if save or review:
                mutate(store.edit, rid, rev, p, action="review" if review else "save")
    with st.expander("저장된 실행 상세 및 금액 수정 이력"):
        detail = {k: local_time(v) if k.endswith("_at") else v for k,v in r.items()}
        st.json(detail)
        history = store.history(rid)
        if history:
            st.dataframe([{"경계": "시작" if h["boundary"] == "start" else "종료", "단위": h["unit"],
                           "금액": h["amount"], "관측 시각": local_time(h["observed_at"]),
                           "수정 시각": local_time(h["edited_at"])} for h in history], hide_index=True)


def main():
    for case in CASES:
        (ROOT / "cases" / ("case" + case[1:])).mkdir(parents=True, exist_ok=True)
    (ROOT / "runs").mkdir(exist_ok=True)
    st.title("Codex Enterprise 사용량 실험")
    runs = store.all()
    groups = scopes(runs)
    if message := st.session_state.pop("notice", None):
        st.toast(message)
    st.markdown("[실행 기록으로 이동](#run-entry)")
    st.header("케이스 비교")
    main_tab, all_tab, setup_tab = st.tabs(list(groups))
    for tab, (name, rows) in zip((main_tab, all_tab, setup_tab), groups.items()):
        with tab:
            report(rows, name)
    st.divider()
    st.header("실행 기록", anchor="run-entry")
    case = st.selectbox("케이스 선택", [*CASES, SETUP],
                        format_func=lambda k: "SETUP · 준비 세션" if k == SETUP else f"{k} · {CASES[k][1]}")
    case_runs = [r for r in reversed(runs) if r["case_id"] == case]
    if case_runs:
        with st.expander("별도 시도 추가"):
            new_run(case)
        labels = {r["run_id"]: f"{r['attempt']}차 · {r['development_status']}" +
                  (" · 대표" if r["is_representative"] else "") for r in case_runs}
        new_id = st.session_state.pop("new_attempt", None)
        if new_id in labels:
            st.session_state["attempt_pick"] = new_id
        elif st.session_state.get("attempt_pick") not in labels:
            st.session_state["attempt_pick"] = case_runs[0]["run_id"]
        selected = st.selectbox("시도 선택", list(labels), format_func=labels.get, key="attempt_pick")
        editor(next(r for r in case_runs if r["run_id"] == selected))
    else:
        new_run(case)
    with st.expander("CSV / JSON 내보내기"):
        choice = st.selectbox("내보낼 범위", list(groups))
        rows = groups[choice]
        fields = list(dict.fromkeys([*COLUMNS, *store.fields()]))
        st.caption("대표 실행은 미실행 케이스를 포함합니다. 금액은 소수 정밀도를 유지하며 시각은 UTC로 내보냅니다.")
        a, b = st.columns(2)
        for col, fmt in [(a, "csv"), (b, "json")]:
            col.download_button(fmt.upper() + " 다운로드", export(rows, fmt, fields),
                                f"codex-{choice}.{fmt}", "text/csv" if fmt == "csv" else "application/json")


if __name__ == "__main__":
    main()
