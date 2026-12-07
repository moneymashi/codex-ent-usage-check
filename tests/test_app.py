import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest
from measurement.store import Store

ROOT = Path(__file__).resolve().parents[1]


class DashboardTest(unittest.TestCase):
    def test_first_run_workflow(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, USAGE_DB_PATH=f"{temp}/usage.db"):
            app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=15).run()
            def item(elements, label):
                return next(x for x in elements if x.label == label)
            def click(label):
                item(app.button, label).click().run()
                self.assertFalse(list(app.exception))
            def fill(elements, label, value):
                item(elements, label).set_value(value)
            self.assertFalse(list(app.exception))
            self.assertEqual(app.dataframe[0].value["개발 상태"].tolist(), ["미실행"]*5)
            store = Store(f"{temp}/usage.db")
            self.assertEqual(store.all(), [])
            click("새 실행 기록 만들기")
            click("측정 시작")
            self.assertTrue(any("시작 금액" in e.value for e in app.error))
            fill(app.text_input, "시작 크레딧", "0.00")
            fill(app.text_input, "집계 범위", "테스트 전용")
            fill(app.text_input, "모델", "테스트 모델")
            fill(app.text_input, "추론 수준", "테스트 수준")
            click("측정 시작")
            r = store.all()[0]
            self.assertEqual(r["development_status"], "진행")
            self.assertIn(r["run_id"], app.code[0].value)
            self.assertIn("테스트 모델", app.code[0].value)
            item(app.selectbox, "개발 종료 결과").select("실패")
            fill(app.text_area, "검증·테스트 결과", "네트워크 실패")
            click("개발 종료")
            self.assertEqual(store.all()[0]["measurement_status"], "집계 대기")
            fill(app.text_input, "전체 입력 (캐시 포함)", "150")
            fill(app.text_input, "캐시 입력", "100")
            fill(app.text_input, "출력", "50")
            fill(app.text_area, "토큰 근거와 측정 구간", "테스트 보고서의 개발 구간")
            click("관측 토큰 저장")
            fill(app.text_input, "종료 크레딧", "0.00")
            click("측정 검토 완료")
            self.assertEqual(store.all()[0]["measurement_status"], "확정")
            self.assertEqual(app.dataframe[0].value.iloc[0]["실제 총 토큰"], "200")
            click("새 실행 기록 만들기")
            self.assertEqual(len(store.all()), 2)
            click("이 시도를 대표 실행으로 선택")
            self.assertEqual(store.all()[1]["is_representative"], 1)
