"""SQLite 실험 기록과 상태 전이. 읽기와 쓰기 모두 짧은 연결을 사용한다."""
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from .model import (CASES, COUNT_KEYS, FINISHED, MONEY_KEYS, PROJECT, SETUP, TEXT_KEYS,
                    TIME_KEYS, TOKEN_KEYS, count, describe, money, now, timestamp)

# 일반 SQLite 도구에서도 같은 집계값을 조회할 수 있게 원본과 한 트랜잭션에 쓴다.
DERIVED = {
    "elapsed_seconds": "INTEGER", "uncached_input_tokens": "INTEGER", "total_tokens": "INTEGER",
    "credits_consumed": "TEXT", "usd_consumed": "TEXT", "measurement_status": "TEXT DEFAULT '미입력'",
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, case_id TEXT NOT NULL, attempt INTEGER NOT NULL,
    target_tokens INTEGER, task_description TEXT NOT NULL, project_name TEXT NOT NULL,
    development_status TEXT NOT NULL DEFAULT '미실행',
    usage_contaminated INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, reviewed_at TEXT,
    credit_start_updated_at TEXT, credit_end_updated_at TEXT,
    is_representative INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 0,
    %s, UNIQUE(case_id, attempt)
);
CREATE UNIQUE INDEX IF NOT EXISTS single_representative
ON runs(case_id) WHERE is_representative = 1;
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id),
    boundary TEXT NOT NULL, unit TEXT NOT NULL, amount TEXT, observed_at TEXT, edited_at TEXT NOT NULL
);
""" % ", ".join([*(f"{k} TEXT" for k in (*TEXT_KEYS, *TIME_KEYS, *MONEY_KEYS)),
                 *(f"{k} INTEGER" for k in COUNT_KEYS), *(f"{k} {t}" for k, t in DERIVED.items())])


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.executescript(SCHEMA)
            with db:
                db.execute("BEGIN IMMEDIATE")
                columns = {row["name"] for row in db.execute("PRAGMA table_info(runs)")}
                additions = {k: t for k, t in {"exclusion_reason": "TEXT", **DERIVED}.items() if k not in columns}
                for field, kind in additions.items():
                    db.execute(f"ALTER TABLE runs ADD COLUMN {field} {kind}")
                if additions:
                    for row in db.execute("SELECT * FROM runs").fetchall():
                        derived = describe(row)
                        db.execute("UPDATE runs SET " + ", ".join(f"{k}=?" for k in DERIVED) + " WHERE run_id=?",
                                   (*(derived[k] for k in DERIVED), row["run_id"]))

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @contextmanager
    def write(self):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def all(self):
        with closing(self.connect()) as db:
            return [describe(r) for r in db.execute("SELECT * FROM runs ORDER BY case_id, attempt")]

    def fields(self):
        with closing(self.connect()) as db:
            return [r["name"] for r in db.execute("PRAGMA table_info(runs)")]

    def history(self, run_id):
        with closing(self.connect()) as db:
            return [dict(r) for r in db.execute(
                "SELECT boundary, unit, amount, observed_at, edited_at FROM observations "
                "WHERE run_id=? ORDER BY id", (run_id,))]

    def create(self, case, unit="credits", mode="remaining"):
        if case not in (*CASES, SETUP) or unit not in ("credits", "USD") or mode not in ("remaining", "cumulative"):
            raise ValueError("케이스·단위·집계 방식을 확인하세요.")
        target, task = (None, "공통 측정 도구 준비") if case == SETUP else CASES[case]
        with self.write() as db:
            attempt = db.execute("SELECT COALESCE(MAX(attempt),0)+1 FROM runs WHERE case_id=?", (case,)).fetchone()[0]
            run_id, ts = f"{case}-{uuid4().hex}", now()
            db.execute("""INSERT INTO runs(run_id,case_id,attempt,target_tokens,task_description,
                project_name,billing_unit,credit_mode,speed_mode,created_at,updated_at,is_representative)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (run_id, case, attempt, target, task, PROJECT, unit, mode, "Standard", ts, ts, int(attempt == 1)))
        return run_id

    def select(self, run_id):
        with self.write() as db:
            case = db.execute("SELECT case_id FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if case is None:
                raise ValueError("실행 기록을 찾을 수 없습니다.")
            db.execute("UPDATE runs SET is_representative=0 WHERE case_id=?", (case[0],))
            db.execute("UPDATE runs SET is_representative=1 WHERE run_id=?", (run_id,))

    def edit(self, run_id, revision, values=None, *, action="save", outcome=None, event_time=None):
        """한 폼의 수정과 시작·종료·확정을 한 트랜잭션으로 저장한다."""
        ts = now()
        with self.write() as db:
            old = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if old is None or old["revision"] != revision:
                raise ValueError("다른 화면에서 기록이 변경되었습니다. 새로고침 후 다시 저장하세요.")
            old = dict(old)
            r = {**old, **clean(values or {})}
            changes = {k for k in r if r[k] != old[k]}
            if not changes and action == "save":
                return
            r["reviewed_at"] = None
            prefix = "usd" if r["billing_unit"] == "USD" else "credits"
            inactive = "credits" if prefix == "usd" else "usd"
            if any(r[f"{inactive}_{b}"] is not None for b in ("start", "end")):
                raise ValueError("실행의 청구 단위에 해당하는 금액만 입력하세요.")
            for boundary in ("start", "end"):
                field, obs = f"{prefix}_{boundary}", f"credit_{boundary}_observed_at"
                if not changes.intersection((field, obs)):
                    continue
                if r[field] is None:
                    r[obs] = None
                elif r[obs] is None:
                    r[obs] = ts
                r[f"credit_{boundary}_updated_at"] = ts
                db.execute("""INSERT INTO observations(run_id,boundary,unit,amount,observed_at,edited_at)
                              VALUES(?,?,?,?,?,?)""", (run_id, boundary, r["billing_unit"], r[field], r[obs], ts))
            if changes.intersection((*TOKEN_KEYS, "observed_total_only", "token_source", "token_evidence")):
                has_tokens = any(r[k] is not None for k in (*TOKEN_KEYS, "observed_total_only"))
                if has_tokens and not (r["token_source"] and r["token_evidence"]):
                    raise ValueError("토큰을 관측한 화면·보고서와 측정 구간을 근거로 입력하세요.")
                if not has_tokens:
                    r.update(token_source=None, token_evidence=None, token_measured_at=None)
                elif "token_measured_at" not in changes or not r["token_measured_at"]:
                    r["token_measured_at"] = ts
            if r["usage_contaminated"] and not r["contamination_reason"]:
                raise ValueError("다른 사용량이 포함될 수 있는 이유를 입력하세요.")
            if action == "start":
                if old["development_status"] != "미실행":
                    raise ValueError("이미 시작한 실행입니다.")
                sequential(db, r)
                r["development_started_at"] = timestamp(event_time) if event_time else ts
                r["development_status"] = "진행"
            elif action == "finish":
                if old["development_status"] != "진행" or outcome not in FINISHED:
                    raise ValueError("진행 중인 실행의 개발 결과를 선택하세요.")
                if outcome == "완료" and r["case_id"] != SETUP:
                    required = {"C01": 1, "C02": 3, "C03": 5, "C04": 5, "C05": 5}[r["case_id"]]
                    if (not r["api_calls"] or (r["downloaded_files"] or 0) < required or
                        not r["downloaded_bytes"] or not r["artifact_paths"] or not r["test_result"]):
                        raise ValueError("완료에 필요한 실제 API 호출·README 수·바이트·산출물·검증 결과를 기록하세요.")
                r["development_finished_at"] = timestamp(event_time) if event_time else ts
                r["development_status"] = outcome
            elif action == "review":
                if not r["development_finished_at"] or old["reviewed_at"]:
                    raise ValueError("개발 종료 후 반영된 관측값을 확인하세요.")
                derived = describe(r)
                if derived["measurement_status"] != "비교 불가" and (
                    derived["total_tokens"] is None or derived[f"{prefix}_consumed"] is None
                ):
                    raise ValueError("실제 총 토큰과 양쪽 금액이 확인되면 측정을 확정할 수 있습니다.")
                r["reviewed_at"] = ts
            elif action != "save":
                raise ValueError("알 수 없는 작업입니다.")
            validate_run(r, prefix, ts)
            derived = describe(r)
            r.update({k: derived[k] for k in DERIVED})
            updates = {k: r[k] for k in r if r[k] != old[k]}
            updates.update(updated_at=ts, revision=revision + 1)
            db.execute("UPDATE runs SET " + ", ".join(f"{k}=?" for k in updates) + " WHERE run_id=?",
                       (*updates.values(), run_id))


def clean(values):
    result = {}
    for key, raw in values.items():
        if key in MONEY_KEYS:
            value = money(raw)
        elif key in COUNT_KEYS:
            value = count(raw)
        elif key in TIME_KEYS[:4]:
            value = timestamp(raw) if raw else None
        elif key in TEXT_KEYS and key not in ("billing_unit", "credit_mode"):
            value = str(raw).strip() if raw is not None else None
            value = value or None
        elif key == "usage_contaminated":
            value = int(bool(raw))
        else:
            raise ValueError("수정할 수 없는 필드입니다.")
        result[key] = value
    return result


def validate_run(r, prefix, ts):
    start, finish = r["development_started_at"], r["development_finished_at"]
    if start and (r[f"{prefix}_start"] is None or not r["billing_scope"]):
        raise ValueError("측정 시작에 앞서 시작 금액과 집계 범위를 입력하세요. 0도 유효합니다.")
    if start and (start > ts or r["credit_start_observed_at"] > start):
        raise ValueError("시작 관측 시각과 개발 시작 시각의 순서를 확인하세요.")
    if finish and (finish < start or finish > ts):
        raise ValueError("개발 종료 시각은 시작 이후, 현재 시각 이전이어야 합니다.")
    end_obs = r["credit_end_observed_at"]
    if end_obs and (end_obs > ts or (finish and end_obs < finish) or
                    (r["credit_start_observed_at"] and end_obs < r["credit_start_observed_at"])):
        raise ValueError("종료 금액은 개발 종료 후 같은 범위에서 관측한 값으로 입력하세요.")


def sequential(db, r):
    if r["case_id"] == SETUP:
        return
    pending = db.execute("""SELECT case_id FROM runs WHERE case_id!='SETUP' AND
                            development_started_at IS NOT NULL AND reviewed_at IS NULL LIMIT 1""").fetchone()
    if pending:
        raise ValueError(f"{pending[0]}의 개발과 측정 검토를 마친 후 시작하세요.")
    closed = {row[0] for row in db.execute("SELECT DISTINCT case_id FROM runs WHERE reviewed_at IS NOT NULL")}
    for case in CASES:
        if case == r["case_id"]:
            return
        if case not in closed:
            raise ValueError(f"{case}의 측정 검토를 먼저 마치세요.")
