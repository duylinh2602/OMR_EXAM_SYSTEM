# tests/test_stage2_ux_export.py
# -*- coding: utf-8 -*-
import io
import tempfile
import unittest
from pathlib import Path
import cv2
import numpy as np
import openpyxl
from fastapi import UploadFile

import app as omr_app
from exam_manager import ExamManager
from full_grading_pipeline import FullGradingPipeline
from visual_stamper import VisualStamper


class TestVisualStamperStage2(unittest.TestCase):
    def test_expected_p3_slots_moet_2025_and_fallback(self):
        # -2.5 -> col 0 '-', col 1 '2', col 2 ',', col 3 '5'
        has_m, c_pos, slots = VisualStamper._expected_p3_slots(-2.5)
        self.assertTrue(has_m)
        self.assertEqual(c_pos, 2)
        self.assertEqual(slots, [(1, "2"), (3, "5")])

        # 1.25 -> col 0 '1', col 1 ',', col 2 '2', col 3 '5'
        has_m, c_pos, slots = VisualStamper._expected_p3_slots(1.25)
        self.assertFalse(has_m)
        self.assertEqual(c_pos, 1)
        self.assertEqual(slots, [(0, "1"), (2, "2"), (3, "5")])

        # -5 -> col 0 '-', col 1 '5'
        has_m, c_pos, slots = VisualStamper._expected_p3_slots(-5.0)
        self.assertTrue(has_m)
        self.assertIsNone(c_pos)
        self.assertEqual(slots, [(1, "5")])

        # 12.5 -> col 0 '1', col 1 '2', col 2 ',', col 3 '5'
        has_m, c_pos, slots = VisualStamper._expected_p3_slots(12.5)
        self.assertFalse(has_m)
        self.assertEqual(c_pos, 2)
        self.assertEqual(slots, [(0, "1"), (1, "2"), (3, "5")])

        # 214 -> col 0 '2', col 1 '1', col 2 '4'
        has_m, c_pos, slots = VisualStamper._expected_p3_slots(214.0)
        self.assertFalse(has_m)
        self.assertIsNone(c_pos)
        self.assertEqual(slots, [(0, "2"), (1, "1"), (2, "4")])

        # Fallback >4 chars: -12.5 -> 5 chars -> has_m=True, c_pos=2, digits at 0,1,2
        has_m, c_pos, slots = VisualStamper._expected_p3_slots(-12.5)
        self.assertTrue(has_m)
        self.assertEqual(c_pos, 2)
        self.assertEqual(slots, [(0, "1"), (1, "2"), (2, "5")])

    def test_stamp_graded_sheet_stage2_elements(self):
        pipeline = FullGradingPipeline(exam_data=None)
        sheet = np.full((2526, 1769, 3), 250, dtype=np.uint8)
        sub = {
            "sbd": "01234567",
            "exam_code": "0504",
            "raw_exam_code": "0504",
            "status": "NEEDS_REVIEW",
            "scores": {"total": 2.25, "p1": 0.25, "p2": 1.0, "p3": 1.0},
            "anomalies": [
                {"type": "P1_UNCERTAIN", "msg": "Phần I Câu 1 tô mờ/nghi ngờ (đọc: A)"},
                {"type": "P2_UNCERTAIN", "msg": "Phần II Câu 1a tô mờ/nghi ngờ (đọc: Đ)"}
            ],
            "details": {
                "part1": {1: "A", 2: "C"},
                "part2": {1: {"a": "Đ", "b": "S", "c": "Đ", "d": "S"}},
                "part3": {
                    1: {"raw_string": "-2,5", "normalized_value": -2.5, "is_valid": True, "has_minus": True, "comma_hits": [2]},
                    2: {"raw_string": "1,25", "normalized_value": 1.25, "is_valid": True, "has_minus": False, "comma_hits": [1]},
                    3: {"raw_string": "-5__", "normalized_value": -5.0, "is_valid": True, "has_minus": True, "comma_hits": []}
                }
            }
        }
        key_dict = {
            "part1": {1: "A", 2: "B"},
            "part2": {1: {"a": "Đ", "b": "S", "c": "Đ", "d": "S"}},
            "part3": {1: -2.5, 2: 1.25, 3: 5.0}
        }
        stamped = VisualStamper.stamp_graded_sheet(
            sheet, sub, pipeline.p1_coords, pipeline.p2_coords, pipeline.p3_coords,
            key_dict, sbd_columns=pipeline.sbd_columns, made_columns=pipeline.made_columns,
            config={"pts_p3": 0.5, "pts_p2_rule": {0: 0.0, 1: 0.1, 2: 0.25, 3: 0.5, 4: 1.0}},
            student_name="Nguyễn Văn Đạt"
        )
        self.assertEqual(stamped.shape, (2526, 1769, 3))
        # Verify new top-left score card (105..440, 14..168) and bottom legend bar were drawn,
        # while the proctor signature region (65..410, 185..440) remains untouched!
        self.assertLess(float(np.mean(stamped[14:168, 105:440])), 248.0)
        self.assertAlmostEqual(float(np.mean(stamped[185:440, 65:410])), 250.0, places=3)
        self.assertLess(float(np.mean(stamped[2472:2514, 120:1650])), 249.0)

        # Verify no per-question score pills are stamped above Part II or Part III headers
        p2_q1 = next(q for q in pipeline.p2_coords if int(q["question"]) == 1)
        p2_cx = int(round((p2_q1["rows"]["a"]["true"][0] + p2_q1["rows"]["a"]["false"][0]) / 2.0))
        p2_cy = int(round(p2_q1["rows"]["a"]["true"][1] - 64))
        self.assertAlmostEqual(float(np.mean(stamped[p2_cy - 10:p2_cy + 10, p2_cx - 20:p2_cx + 20])), 250.0, places=3)

        p3_q1 = next(q for q in pipeline.p3_coords if int(q["question"]) == 1)
        p3_cx = int(round(np.mean([p3_q1["digits"]["0"][c][0] for c in range(4)])))
        p3_cy = int(round(p3_q1["sign"][1] - 42))
        self.assertAlmostEqual(float(np.mean(stamped[p3_cy - 10:p3_cy + 10, p3_cx - 25:p3_cx + 25])), 250.0, places=3)


class TestRosterStatsAndExcelStage2(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        tmp_path = Path(self.tmpdir.name)
        self.orig_db = omr_app.DB_DATA
        self.orig_pipeline = omr_app.pipeline
        self.orig_upload_dir = omr_app.UPLOAD_DIR
        self.orig_graded_dir = omr_app.GRADED_DIR
        self.orig_db_file = omr_app.DB_FILE
        self.orig_db_bak = omr_app.DB_FILE_BAK

        omr_app.UPLOAD_DIR = tmp_path / "uploads"
        omr_app.GRADED_DIR = tmp_path / "graded"
        omr_app.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        omr_app.GRADED_DIR.mkdir(parents=True, exist_ok=True)
        omr_app.DB_FILE = tmp_path / "exams_db.json"
        omr_app.DB_FILE_BAK = tmp_path / "exams_db.json.bak"

        omr_app.DB_DATA = {
            "active_exam_id": "exam_s2",
            "exams": {
                "exam_s2": {
                    "id": "exam_s2",
                    "exam_info": {"subject": "Sinh học", "period": "CK1", "class_name": "12A1", "school_year": "2026-2027", "is_configured": True},
                    "exam_data": {
                        "exam_name": "Sinh 12",
                        "config": {"pts_p1": 0.25, "pts_p2_rule": {0: 0.0, 1: 0.1, 2: 0.25, 3: 0.5, 4: 1.0}, "pts_p3": 0.5},
                        "answer_keys": {
                            "0504": {
                                "part1": {1: "A", 2: "B"},
                                "part2": {1: {"a": "Đ", "b": "S", "c": "Đ", "d": "S"}},
                                "part3": {1: -2.5}
                            }
                        }
                    },
                    "submissions": {
                        "s1": {
                            "submission_id": "s1",
                            "file_name": "b1.jpg",
                            "sbd": "00012345",
                            "exam_code": "0504",
                            "status": "GRADED",
                            "anomalies": [],
                            "scores": {"p1": 0.5, "p2": 1.0, "p3": 0.5, "total": 8.0},
                            "details": {
                                "part1": {1: "A", 2: "B"},
                                "part2": {1: {"a": "Đ", "b": "S", "c": "Đ", "d": "S"}},
                                "part3": {1: {"raw_string": "-2,5", "normalized_value": -2.5, "is_valid": True}}
                            }
                        },
                        "s2": {
                            "submission_id": "s2",
                            "file_name": "b2.jpg",
                            "sbd": "12346",
                            "exam_code": "0504",
                            "status": "NEEDS_REVIEW",
                            "anomalies": [{"type": "P1_UNCERTAIN", "msg": "Phần I Câu 2 tô mờ"}],
                            "scores": {"p1": 0.25, "p2": 0.25, "p3": 0.0, "total": 4.0},
                            "details": {
                                "part1": {1: "A", 2: "C"},
                                "part2": {1: {"a": "Đ", "b": "Đ", "c": "Đ", "d": "Đ"}},
                                "part3": {1: {"raw_string": "9", "normalized_value": 9.0, "is_valid": True}}
                            }
                        }
                    }
                }
            }
        }
        omr_app.pipeline = FullGradingPipeline(exam_data=omr_app.DB_DATA["exams"]["exam_s2"]["exam_data"])

    def tearDown(self):
        omr_app.DB_DATA = self.orig_db
        omr_app.pipeline = self.orig_pipeline
        omr_app.UPLOAD_DIR = self.orig_upload_dir
        omr_app.GRADED_DIR = self.orig_graded_dir
        omr_app.DB_FILE = self.orig_db_file
        omr_app.DB_FILE_BAK = self.orig_db_bak
        self.tmpdir.cleanup()

    async def test_roster_roundtrip_lookup_stats_coords_and_excel(self):
        # 1. Generate roster template & upload via API
        tpl_bytes = ExamManager.generate_roster_template()
        up = UploadFile(file=io.BytesIO(tpl_bytes), filename="roster.xlsx")
        up_res = await omr_app.upload_roster(up)
        self.assertEqual(up_res["status"], "SUCCESS")
        self.assertEqual(up_res["count"], 2)

        # 2. Check lookup with leading zeros & without leading zeros
        exam = omr_app.get_current_exam()
        self.assertEqual(omr_app.lookup_student_info(exam, "00012345")["name"], "Nguyễn Văn An")
        self.assertEqual(omr_app.lookup_student_info(exam, "12346")["name"], "Trần Thị Bình")

        # 3. Check get_session includes student_name and roster_count
        sess_res = await omr_app.get_session()
        sess_json = sess_res.body.decode("utf-8")
        self.assertIn("Nguyễn Văn An", sess_json)
        self.assertIn('"roster_count":2', sess_json.replace(" ", ""))

        # 4. Check /api/template-coords
        coords_res = await omr_app.get_template_coords()
        self.assertEqual(coords_res.status_code, 200)
        self.assertIn('"width":1769', coords_res.body.decode("utf-8").replace(" ", ""))

        # 5. Check /api/exam-stats
        stats_res = await omr_app.get_exam_stats()
        import json
        stats = json.loads(stats_res.body.decode("utf-8"))
        self.assertEqual(stats["summary"]["total_submissions"], 2)
        self.assertEqual(stats["summary"]["avg_score"], 6.0)
        self.assertEqual(stats["summary"]["median_score"], 6.0)
        self.assertEqual(stats["summary"]["pass_rate"], 50.0)
        p1_q1 = next(q for q in stats["question_analysis"] if q["label"] == "P1 Câu 1")
        self.assertEqual(p1_q1["rate"], 100.0)
        p1_q2 = next(q for q in stats["question_analysis"] if q["label"] == "P1 Câu 2")
        self.assertEqual(p1_q2["rate"], 50.0)

        # 6. Check 2-sheet Excel export
        excel_path, _ = omr_app._generate_excel_sync(exam)
        wb = openpyxl.load_workbook(excel_path)
        self.assertEqual(wb.sheetnames, ["BangDiem", "ThongKe_PhanTich"])
        ws1 = wb["BangDiem"]
        self.assertEqual(ws1.cell(row=1, column=4).value, "Họ và Tên")
        self.assertEqual(ws1.cell(row=2, column=4).value, "Nguyễn Văn An")
        self.assertEqual(ws1.cell(row=3, column=4).value, "Trần Thị Bình")

    async def test_stage2_ui_routes_contain_new_components(self):
        r_home = await omr_app.serve_home()
        r_scan = await omr_app.serve_mobile_scanner()
        self.assertEqual(r_home.status_code, 200)
        self.assertEqual(r_scan.status_code, 200)

        home_html = r_home.body.decode("utf-8")
        for token in ["sheetInteractiveSvg", "statsModal", "rosterModal", "filterMode", "processBatchFiles", "btnRestampAll"]:
            self.assertIn(token, home_html)

        restamp_res = await omr_app.restamp_all_sheets(exam_id="exam_s2")
        self.assertEqual(restamp_res["status"], "SUCCESS")
        self.assertEqual(restamp_res["restamped_count"], 2)

        scan_html = r_scan.body.decode("utf-8")
        for token in ["btnAutoModeToggle", "mobileEditModal", "mobFltReview", "viewerImageWrap", "toggleAutoCapture"]:
            self.assertIn(token, scan_html)


if __name__ == "__main__":
    unittest.main()
