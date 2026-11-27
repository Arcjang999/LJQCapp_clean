"""Multi-level retest review using the recorded protocol and original parameters."""
from pathlib import Path
import json
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import get_connection
from services.lot_lifecycle_service import create_target_profile
from services.out_of_control_service import get_event, list_retest_candidates, open_event, preview_retests, save_handling
from tests.instant_v12_integration_smoke_test import IsolatedDatabase
from tests.zscore_v12_fixtures import seed_zscore_configuration
from zscore_logic import (build_zscore_plot_dataframe, create_zscore_run, get_zscore_runs, get_zscore_level_results,
                          get_zscore_level_targets, rebuild_zscore_batch_state, review_retest_rules)


class RetestHistory(unittest.TestCase):
    def setUp(self):
        self.enterContext(IsolatedDatabase())
        self.batch = seed_zscore_configuration()["batch_id"]
        create_target_profile(method="zscore", batch_id=self.batch,
                              levels=[{"level_id": f"Level {i}", "mean": 100*i, "sd": 2} for i in (1, 2)],
                              source="manual", evidence="已确认参数", confirmed_by="测试", effective_at="2026-09-02")
        self.minute = 0

    def record(self, z1, z2=0):
        self.minute += 1
        return create_zscore_run(self.batch, f"2026-09-03 08:{self.minute:02d}:00", "测试",
                                 [{"level_id": f"Level {i}", "raw_value": 100*i + 2*z}
                                  for i, z in enumerate((z1, z2), 1)], "2_level_classic")

    def test_preview_publish_and_reverse(self):
        origin = self.record(3.5)
        candidate = self.record(2.25)
        intermediate = self.record(1.5)
        downstream = self.record(1.5)
        genuine = self.record(2.5, -2.5)
        self.assertEqual("reject", candidate["run_status"])
        self.assertIn("4_1s", [hit["rule_id"] for hit in downstream["rule_hits_run"]])
        targets = {run["id"]: (origin["id"],) for run in (candidate, intermediate, downstream, genuine)}
        with get_connection() as c:
            old = list(c.execute("SELECT id,evaluation_json FROM qc_result_evaluations ORDER BY id"))
            measurements = list(c.execute("SELECT id,raw_value,zscore FROM zscore_level_results ORDER BY id"))
        preview = review_retest_rules(self.batch, targets, affected_result_ids=targets.keys())
        self.assertEqual("warning", preview[candidate["id"]]["run_status"])
        self.assertEqual(100, preview[candidate["id"]]["level_results"][0]["target_mean"])
        self.assertEqual("accept", preview[downstream["id"]]["run_status"])
        self.assertIn("R_4s", [hit["rule_id"] for hit in preview[genuine["id"]]["rule_hits_run"]])
        with get_connection() as c:
            self.assertEqual(old, list(c.execute("SELECT id,evaluation_json FROM qc_result_evaluations ORDER BY id")))
        review_retest_rules(self.batch, targets, affected_result_ids=targets.keys(), persist=True)
        review_retest_rules(self.batch, targets, affected_result_ids=targets.keys(), persist=True)
        with get_connection() as c:
            versions = list(c.execute("SELECT id,evaluation_json FROM qc_result_evaluations ORDER BY id"))
            self.assertEqual(old, versions[:len(old)])
            self.assertEqual(2, len(versions)-len(old))
            self.assertEqual(measurements, list(c.execute("SELECT id,raw_value,zscore FROM zscore_level_results ORDER BY id")))
        review_retest_rules(self.batch, {}, affected_result_ids=targets.keys(), persist=True)
        restored = {run["id"]: run["run_status"] for run in get_zscore_runs(self.batch)}
        self.assertEqual("reject", restored[candidate["id"]])
        self.assertEqual("reject", restored[origin["id"]])

    def test_preexisting_link_is_readonly_and_new_runs_follow_it(self):
        origin = self.record(3.5)
        candidate = self.record(1.5)
        third = self.record(1.5)
        fourth = self.record(1.5)
        self.assertEqual("reject", fourth["run_status"])
        event = open_event("zscore_run", origin["id"], "zscore-open", "测试")
        frozen = next(item["snapshot"] for item in list_retest_candidates(event["event_id"])
                      if item["source_id"] == candidate["id"])
        with get_connection() as c:
            # Existing handling versions linked evidence without changing the stored run.
            c.execute("""INSERT INTO qc_ooc_retests(event_id,revision_no,source_type,source_id,
                         difference_reason,snapshot_json,differences_json) VALUES(?,1,'zscore_run',?,'',?,'[]')""",
                      (event["event_id"], candidate["id"], json.dumps(frozen)))
            before = list(c.execute("SELECT id,evaluation_json FROM qc_result_evaluations ORDER BY id"))
        current = {run["id"]: run for run in get_zscore_runs(self.batch)}
        self.assertEqual("accept", current[fourth["id"]]["run_status"])
        self.assertEqual("reject", current[origin["id"]]["run_status"])
        self.assertEqual("accept", get_zscore_level_results(run_id=fourth["id"])[0]["run_status"])
        chart = build_zscore_plot_dataframe(list(current.values()))
        self.assertEqual({"accept"}, set(chart.loc[chart.run_id == fourth["id"], "run_status"]))
        self.assertEqual(103, get_zscore_level_targets(self.batch, "2_level_classic")["Level 1"]["realtime_mean"])
        with get_connection() as c:
            self.assertEqual(before, list(c.execute("SELECT id,evaluation_json FROM qc_result_evaluations ORDER BY id")))
            self.assertEqual("reject", c.execute("SELECT run_status FROM zscore_runs WHERE id=?", (fourth["id"],)).fetchone()[0])
        fifth = self.record(1.5)
        self.assertEqual("reject", fifth["run_status"])
        self.assertIn("4_1s", [hit["rule_id"] for hit in fifth["rule_hits_run"]])
        rebuilt = {run["id"]: run for run in rebuild_zscore_batch_state(self.batch)["runs"]}
        self.assertEqual("accept", rebuilt[fourth["id"]]["run_status"])
        self.assertEqual("reject", rebuilt[origin["id"]]["run_status"])
        self.assertEqual("accept", rebuilt[third["id"]]["run_status"])

    def test_handling_revision_commits_and_reverses_together(self):
        origin = self.record(3.5)
        candidate = self.record(2.25)
        self.record(1.5)
        downstream = self.record(1.5)
        event = open_event("zscore_run", origin["id"], "open-z", "测试")
        event_id = event["event_id"]
        before = event["current_revision_no"]
        ref = {"source_type": "zscore_run", "source_id": candidate["id"], "difference_reason": "已核对"}
        content = {**event["content"], "retest_refs": [ref]}
        self.assertEqual("warning", preview_retests(event_id, [candidate["id"]])[candidate["id"]]["classification"])
        with get_connection() as c:
            original_rows = list(c.iterdump())
        with patch("services.out_of_control_service._save_request", side_effect=RuntimeError("模拟提交失败")):
            with self.assertRaisesRegex(RuntimeError, "模拟提交失败"):
                save_handling(event_id, before, "save-z", "save_draft", content, "测试")
        with get_connection() as c:
            self.assertEqual(original_rows, list(c.iterdump()))
        saved = save_handling(event_id, before, "save-z", "save_draft", content, "测试")
        self.assertEqual("warning", saved["retest_refs"][0]["snapshot"]["classification"])
        self.assertEqual(before+1, saved["current_revision_no"])
        self.assertEqual("accept", get_zscore_runs(self.batch)[-1]["run_status"])
        save_handling(event_id, saved["current_revision_no"], "unlink-z", "save_draft",
                      {**saved["content"], "retest_refs": []}, "测试", change_reason="取消关联")
        restored = {run["id"]: run["run_status"] for run in get_zscore_runs(self.batch)}
        self.assertEqual("reject", restored[candidate["id"]])
        self.assertEqual("reject", restored[downstream["id"]])
        self.assertEqual("warning", get_event(event_id, before+1)["retest_refs"][0]["snapshot"]["classification"])


if __name__ == "__main__":
    unittest.main()
