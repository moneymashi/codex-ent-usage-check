import csv
import io
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from measurement.model import CASES, delta, describe, money, snapshot_delta
from measurement.report import COLUMNS, export, scopes, summary
from measurement.store import Store


class MeasurementTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.db"
        self.store = Store(self.path)

    def row(self, rid):
        return next(r for r in self.store.all() if r["run_id"] == rid)

    def edit(self, rid, data=None, **kwargs):
        self.store.edit(rid, self.row(rid)["revision"], data, **kwargs)

    def start(self, case="C01", unit="credits", mode="remaining", start="100.000"):
        rid = self.store.create(case, unit, mode)
        field = "usd_start" if unit == "USD" else "credits_start"
        self.edit(rid, {field: start, "billing_scope": "테스트 전용"}, action="start")
        return rid

    def measured(self, case="C01", end="87.125", **kwargs):
        rid = self.start(case, **kwargs)
        self.edit(rid, action="finish", outcome="부분완료")
        field = "usd_end" if kwargs.get("unit") == "USD" else "credits_end"
        self.edit(rid, {"input_tokens_total": 8000, "cached_input_tokens": 3000, "output_tokens": 2000,
                        "reasoning_tokens_optional": 600, "token_source": "observed_manual",
                        "token_evidence": "테스트 구간", field: end}, action="review")
        return rid

    def test_initial_state_and_exports(self):
        groups = scopes(self.store.all())
        rows = groups["대표 실행"]
        self.assertEqual(list(CASES), [r["case_id"] for r in rows])
        self.assertEqual([10000,20000,30000,40000,50000], [r["target_tokens"] for r in rows])
        self.assertTrue(all(r["development_status"] == "미실행" and r["total_tokens"] is None for r in rows))
        self.assertEqual(summary(rows)["credits"], (None, 0))
        self.assertEqual(len(json.loads(export(rows, "json", COLUMNS))), 5)
        self.assertEqual(groups["전체 실험 시도"], [])

    def test_zero_start_and_unknown(self):
        rid = self.store.create("C01")
        with self.assertRaises(ValueError):
            self.edit(rid, {"billing_scope": "테스트 전용"}, action="start")
        self.assertEqual(self.row(rid)["development_status"], "미실행")
        self.edit(rid, {"credits_start": "0.000", "billing_scope": "테스트 전용"}, action="start")
        self.assertEqual(self.row(rid)["credits_start"], "0.000")
        self.assertIsNone(self.row(rid)["credits_consumed"])

    def test_money_precision_and_direction(self):
        self.assertIsNone(delta(None, "0", "remaining"))
        self.assertEqual(delta("1.0050", "0.1001", "remaining"), "0.9049")
        self.assertEqual(delta("0.1001", "1.0050", "cumulative"), "0.9049")
        self.assertEqual(delta("0", "10.010", "remaining"), "-10.010")
        self.assertEqual(delta("100000000000000000000000000000.00000001", "100000000000000000000000000000",
                               "remaining"), "0.00000001")
        for x in ("NaN", "1e30", "Infinity"):
            with self.assertRaises(ValueError):
                money(x)

    def test_restart_audit_and_normalization(self):
        rid = self.measured()
        self.store = Store(self.path)
        r = self.row(rid)
        self.assertEqual((r["credits_consumed"], r["total_tokens"], r["uncached_input_tokens"],
                          r["credits_per_10k"]), ("12.875", 10000, 5000, "12.875000"))
        self.assertEqual(r["target_band"], "구간 내")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT total_tokens, uncached_input_tokens, credits_consumed, "
                                        "measurement_status FROM runs").fetchone(), (10000, 5000, "12.875", "확정"))
        self.edit(rid, {"credits_end": "90.00"})
        self.assertEqual(self.row(rid)["measurement_status"], "집계 대기")
        history = self.store.history(rid)
        self.assertEqual([h["amount"] for h in history], ["100.000","87.125","90.00"])
        self.assertTrue(all(h["edited_at"].endswith("+00:00") for h in history))

    def test_contaminated_and_negative_delta(self):
        rid = self.measured(end="120.000")
        r = self.row(rid)
        self.assertEqual(r["credits_consumed"], "-20.000")
        self.assertIn("충전", r["comparison_notes"])
        self.assertIsNone(r["credits_per_10k"])
        self.assertEqual(summary([r])["credits"], (None, 0))
        self.edit(rid, {"credits_end": "50", "usage_contaminated": True, "contamination_reason": "동시 사용"})
        self.edit(rid, action="review")
        self.assertEqual(self.row(rid)["measurement_status"], "비교 불가")
        self.assertIn("음수 잔액", describe({"credits_start": "-2", "credit_mode": "remaining"})["comparison_notes"])

    def test_usd_and_zero_tokens(self):
        rid = self.measured(unit="USD", mode="cumulative", start="1.010", end="2.110")
        r = self.row(rid)
        self.assertEqual(summary([r])["usd"], ("1.100", 1))
        self.assertIsNone(r["credits_start"])
        self.assertIsNone(r["credits_consumed"])
        self.assertIsNone(r["credits_per_10k"])
        self.assertIsNone(describe({"input_tokens_total": 0, "output_tokens": 0,
                                    "credits_start": "0", "credits_end": "0", "reviewed_at": "ok"})["credits_per_10k"])

    def test_retries_selection_and_setup(self):
        first = self.measured()
        second = self.measured(end="95")
        self.measured(case="SETUP", end="50")
        self.assertEqual(self.row(second)["attempt"], 2)
        groups = scopes(self.store.all())
        self.assertEqual(summary(groups["대표 실행"])["credits"], ("12.875", 1))
        self.store.select(second)
        groups = scopes(self.store.all())
        self.assertEqual(summary(groups["대표 실행"])["credits"], ("5.000", 1))
        self.assertEqual(summary(groups["전체 실험 시도"])["credits"], ("17.875", 2))
        self.assertEqual(summary(groups["SETUP"])["credits"], ("50.000", 1))
        self.assertEqual(self.row(first)["is_representative"], 0)
        rows = groups["대표 실행"]
        j = json.loads(export(rows,"json",COLUMNS))
        c = list(csv.DictReader(io.StringIO(export(rows,"csv",COLUMNS).decode("utf-8-sig"))))
        for row, jr, cr in zip(rows, j, c):
            for k in COLUMNS:
                self.assertEqual(jr[k], row.get(k))
                self.assertEqual(cr[k], "" if row.get(k) is None else str(row[k]))

    def test_serialize_attempts_and_prevent_lost_updates(self):
        with ThreadPoolExecutor(3) as pool:
            ids = list(pool.map(lambda _: self.store.create("C01"), range(3)))
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual([r["attempt"] for r in self.store.all()], [1,2,3])
        self.edit(ids[0], {"credits_start":"1"})
        with self.assertRaises(ValueError):
            self.store.edit(ids[0], 0, {"credits_start":"9"})
        self.assertEqual(self.row(ids[0])["credits_start"], "1")

    def test_sequential_and_result_states(self):
        second = self.store.create("C02")
        fields = {"credits_start":"0", "billing_scope":"테스트 전용"}
        with self.assertRaises(ValueError):
            self.edit(second, fields, action="start")
        first = self.start()
        with self.assertRaises(ValueError):
            self.edit(first, action="finish", outcome="완료")
        self.edit(first, {"api_calls":1, "downloaded_files":0, "test_result":"네트워크 실패"},
                  action="finish", outcome="실패")
        self.assertEqual(self.row(first)["measurement_status"], "집계 대기")
        with self.assertRaises(ValueError):
            self.edit(first, action="review")
        with self.assertRaises(ValueError):
            self.edit(second, fields, action="start")
        self.edit(first, {"observed_total_only":"0", "token_source":"observed_manual",
                          "token_evidence":"구간 전체의 총합", "credits_end":"100.000"}, action="review")
        self.assertEqual(self.row(first)["development_status"], "실패")
        self.edit(second, fields, action="start")

    def test_complete_with_unavailable_evidence(self):
        first = self.start()
        self.edit(first, {"api_calls":2, "downloaded_files":1, "downloaded_bytes":420,
                          "artifact_paths":"임시 테스트 경로", "test_result":"임시 DB에서 완료 흐름 검증"},
                  action="finish", outcome="완료")
        self.assertEqual(self.row(first)["measurement_status"], "집계 대기")
        self.edit(first, {"exclusion_reason":"원본에서 실험 구간 식별 불가"}, action="review")
        r = self.row(first)
        self.assertEqual((r["development_status"],r["measurement_status"],r["total_tokens"]), ("완료","비교 불가",None))
        self.assertIsNone(summary([r])["credits"][0])
        self.assertEqual(self.row(self.start("C02"))["development_status"], "진행")

    def test_partial_token_evidence_and_mismatches(self):
        rid = self.start()
        with self.assertRaises(ValueError):
            self.edit(rid, {"input_tokens_total": 10})
        self.edit(rid, {"input_tokens_total":10, "token_source":"observed_manual","token_evidence":"부분 관측"})
        self.assertIsNone(self.row(rid)["total_tokens"])
        self.assertIsNone(self.row(rid)["uncached_input_tokens"])
        for p in ({"cached_input_tokens":11}, {"output_tokens":5,"observed_total_only":16}):
            with self.assertRaises(ValueError):
                self.edit(rid, p)

    def test_snapshot_boundaries(self):
        def event(n, thread="same"):
            return json.dumps({"method":"thread/tokenUsage/updated", "params":{"threadId":thread,
                "tokenUsage":{"total":{"inputTokens":3*n, "cachedInputTokens":n, "outputTokens":2*n,
                                      "reasoningOutputTokens":n}, "last":{"inputTokens":999}}}})
        diff = snapshot_delta(event(5), event(7), "same")
        self.assertEqual((describe(diff)["total_tokens"], diff["cached_input_tokens"],
                          diff["reasoning_tokens_optional"]), (10, 2, 2))
        self.assertEqual(describe(snapshot_delta(event(5),event(5),"same"))["total_tokens"], 0)
        for first, last in [(event(7),event(5)), (event(5),event(7,"other")), ("{}",event(7))]:
            with self.assertRaises(ValueError):
                snapshot_delta(first,last,"same")
