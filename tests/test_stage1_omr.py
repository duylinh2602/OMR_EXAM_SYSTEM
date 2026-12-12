# tests/test_stage1_omr.py
# -*- coding: utf-8 -*-
import asyncio
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import cv2
import numpy as np
import pymupdf
from fastapi import BackgroundTasks, UploadFile

import app as omr_app
from align_sheet_v2 import (
    TPL_LEFT_5,
    TPL_RIGHT_5,
    align_sheet_from_array,
    rotate_cardinal,
    verify_and_refine_10_markers,
)
from full_grading_pipeline import FullGradingPipeline, Part3ShadowfixReader
from visual_stamper import VisualStamper


class TestPart3ShadowfixReader(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        coord_path = Path("output/part3_coordinates.json")
        with open(coord_path, "r", encoding="utf-8") as f:
            cls.p3_coords = json.load(f)["questions"]

    def _run_case(self, q_num, digit_cols=None, sign=False, commas=None):
        """
        Helper giả lập độ đậm mực ink_map cho 1 câu Phần III.
        digit_cols: dict {col_idx (0..3): list of digits (str or int)}
        commas: list of 1-based comma positions (1 hoặc 2)
        """
        digit_cols = digit_cols or {}
        commas = set(commas or [])
        q = next(item for item in self.p3_coords if int(item["question"]) == q_num)

        coord_scores = {}
        if sign:
            sx, sy = round(q["sign"][0]), round(q["sign"][1])
            coord_scores[(sx, sy)] = 35.0
        for idx, cpos in enumerate(q["comma_positions"], start=1):
            if idx in commas:
                cx, cy = round(cpos[0]), round(cpos[1])
                coord_scores[(cx, cy)] = 35.0

        for col_idx, hits in digit_cols.items():
            for d in hits:
                pos = q["digits"][str(d)][col_idx]
                coord_scores[(round(pos[0]), round(pos[1]))] = 35.0

        reader = Part3ShadowfixReader([q], scale=1769.0 / 1434.0)

        def fake_score(ink_map, x, y, tight=False):
            key = (round(x), round(y))
            return coord_scores.get(key, 1.0), key

        reader._refine_and_score = fake_score
        dummy = np.zeros((10, 10), dtype=np.float32)
        res, anoms = reader.read_filtered(dummy, dummy, [q_num])
        return res[q_num], anoms

    def test_moet_2025_negative_integer(self):
        # -5: Cột 1 tô '-', Cột 2 tô '5'
        item, anoms = self._run_case(1, digit_cols={1: ["5"]}, sign=True)
        self.assertTrue(item["is_valid"], anoms)
        self.assertEqual(item["normalized_value"], -5.0)
        self.assertEqual(item["raw_string"], "-5__")
        self.assertEqual(anoms, [])

    def test_moet_2025_negative_decimal(self):
        # -2,5: Cột 1 '-', Cột 2 '2', Cột 3 ',', Cột 4 '5'
        item, anoms = self._run_case(1, digit_cols={1: ["2"], 3: ["5"]}, sign=True, commas=[2])
        self.assertTrue(item["is_valid"], anoms)
        self.assertEqual(item["normalized_value"], -2.5)
        self.assertEqual(item["raw_string"], "-2,5")
        self.assertEqual(anoms, [])

    def test_moet_2025_positive_decimal_pos1(self):
        # 1,25: Cột 1 '1', Cột 2 ',', Cột 3 '2', Cột 4 '5'
        item, anoms = self._run_case(2, digit_cols={0: ["1"], 2: ["2"], 3: ["5"]}, commas=[1])
        self.assertTrue(item["is_valid"], anoms)
        self.assertEqual(item["normalized_value"], 1.25)
        self.assertEqual(item["raw_string"], "1,25")
        self.assertEqual(anoms, [])

    def test_moet_2025_positive_decimal_pos2(self):
        # 12,5: Cột 1 '1', Cột 2 '2', Cột 3 ',', Cột 4 '5'
        item, anoms = self._run_case(2, digit_cols={0: ["1"], 1: ["2"], 3: ["5"]}, commas=[2])
        self.assertTrue(item["is_valid"], anoms)
        self.assertEqual(item["normalized_value"], 12.5)
        self.assertEqual(item["raw_string"], "12,5")
        self.assertEqual(anoms, [])

    def test_legacy_style_negative_and_decimal(self):
        # Kiểu truyền thống: -14 (cột 0 có cả '-' và '1', cột 1 có '4')
        item, anoms = self._run_case(3, digit_cols={0: ["1"], 1: ["4"]}, sign=True)
        self.assertTrue(item["is_valid"], anoms)
        self.assertEqual(item["normalized_value"], -14.0)

        # Kiểu truyền thống: 3,14 (cột 0 '3', cột 1 có ',' và '1', cột 2 '4')
        item2, anoms2 = self._run_case(3, digit_cols={0: ["3"], 1: ["1"], 2: ["4"]}, commas=[1])
        self.assertTrue(item2["is_valid"], anoms2)
        self.assertEqual(item2["normalized_value"], 3.14)

    def test_right_aligned_integer(self):
        # Tô căn phải: chỉ tô '6' ở cột 4 (index 3)
        item, anoms = self._run_case(4, digit_cols={3: ["6"]})
        self.assertTrue(item["is_valid"], anoms)
        self.assertEqual(item["normalized_value"], 6.0)
        self.assertEqual(item["raw_string"], "___6")
        self.assertEqual(anoms, [])

    def test_invalid_gap_double_sign_only_and_blank(self):
        # Bỏ cách quãng thật: cột 0 '1', cột 2 '2'
        gap_item, gap_anoms = self._run_case(5, digit_cols={0: ["1"], 2: ["2"]})
        self.assertFalse(gap_item["is_valid"])
        self.assertEqual(len(gap_anoms), 1)
        self.assertIn("cách quãng", gap_anoms[0]["msg"])

        # Tô đúp 2 số trên 1 cột
        dbl_item, dbl_anoms = self._run_case(5, digit_cols={0: ["1", "2"]})
        self.assertFalse(dbl_item["is_valid"])
        self.assertIn("tô đúp", dbl_anoms[0]["msg"])

        # Tô đúp 2 dấu phẩy
        dbl_c, _ = self._run_case(5, digit_cols={0: ["1"], 3: ["2"]}, commas=[1, 2])
        self.assertFalse(dbl_c["is_valid"])

        # Chỉ tô dấu âm không tô số
        sign_only, _ = self._run_case(5, sign=True)
        self.assertFalse(sign_only["is_valid"])

        # Dấu phẩy đặt sai vị trí (-,5)
        bad_comma, _ = self._run_case(5, digit_cols={2: ["5"]}, sign=True, commas=[1])
        self.assertFalse(bad_comma["is_valid"])

        # Bỏ trống hoàn toàn
        blank_item, blank_anoms = self._run_case(6)
        self.assertFalse(blank_item["is_valid"])
        self.assertIsNone(blank_item["normalized_value"])
        self.assertEqual(blank_anoms, [])


class TestLowConfidenceAndVisualStamper(unittest.TestCase):
    def test_uncertain_flags_and_crop_b64(self):
        exam_data = {
            "exam_name": "Test",
            "config": {"pts_p1": 0.25, "pts_p2_rule": {0: 0.0, 1: 0.1, 2: 0.25, 3: 0.5, 4: 1.0}, "pts_p3": 0.5},
            "answer_keys": {
                "0504": {
                    "part1": {1: "A", 2: "B"},
                    "part2": {1: {"a": "Đ", "b": "S"}},
                    "part3": {1: -2.5}
                }
            }
        }
        pipeline = FullGradingPipeline(exam_data=exam_data)
        pipeline.template_ink_map = None

        # Blank canonical white sheet (1769 x 2526)
        sheet = np.full((2526, 1769, 3), 245, dtype=np.uint8)

        # Draw dark marks on Header SBD & MADE=0504 so code matches
        for col_idx, col in enumerate(pipeline.sbd_columns):
            cx, cy = map(int, map(round, col["digits"]["0"]))
            cv2.circle(sheet, (cx, cy), 10, (20, 20, 20), -1)
        for col_idx, ch in enumerate("0504"):
            cx, cy = map(int, map(round, pipeline.made_columns[col_idx]["digits"][ch]))
            cv2.circle(sheet, (cx, cy), 10, (20, 20, 20), -1)

        # P1 Q1: faint mark on A (ink ~13, low confidence)
        q1 = next(q for q in pipeline.p1_coords if int(q["question"]) == 1)
        ax, ay = map(int, map(round, q1["choices"]["A"]))
        cv2.circle(sheet, (ax, ay), 8, (232, 232, 232), -1)

        # P2 Q1a: faint mark on True (ink ~11, low confidence)
        p2q1 = next(q for q in pipeline.p2_coords if int(q["question"]) == 1)
        tx, ty = map(int, map(round, p2q1["rows"]["a"]["true"]))
        cv2.circle(sheet, (tx, ty), 8, (234, 234, 234), -1)

        res = pipeline.process_sheet(sheet, "synthetic.jpg")
        anom_types = [a["type"] for a in res["anomalies"]]
        self.assertIn("P1_UNCERTAIN", anom_types)
        self.assertIn("P2_UNCERTAIN", anom_types)
        self.assertEqual(res["status"], "NEEDS_REVIEW")
        for a in res["anomalies"]:
            if a["type"].endswith("_UNCERTAIN"):
                self.assertTrue(a.get("crop_b64", "").startswith("data:image/jpeg;base64,"))

    def test_visual_stamper_dynamic_pts_p3_and_pdf_export(self):
        pipeline = FullGradingPipeline(exam_data=None)
        sheet = np.full((2526, 1769, 3), 245, dtype=np.uint8)
        sub = {
            "sbd": "00000001",
            "exam_code": "0504",
            "raw_exam_code": "0504",
            "scores": {"total": 0.5, "p1": 0.0, "p2": 0.0, "p3": 0.5},
            "anomalies": [],
            "details": {
                "part1": {},
                "part2": {},
                "part3": {
                    1: {"raw_string": "214_", "normalized_value": 214.0, "is_valid": True, "has_minus": False, "comma_hits": []},
                    2: {"raw_string": "-1,2", "normalized_value": -1.2, "is_valid": True, "has_minus": True, "comma_hits": [1]}
                }
            }
        }
        key_dict = {"part1": {}, "part2": {}, "part3": {1: 214.0, 2: 5.0}}
        stamped = VisualStamper.stamp_graded_sheet(
            sheet, sub, pipeline.p1_coords, pipeline.p2_coords, pipeline.p3_coords,
            key_dict, sbd_columns=pipeline.sbd_columns, made_columns=pipeline.made_columns,
            config={"pts_p3": 0.5}
        )
        self.assertEqual(stamped.shape, (2526, 1769, 3))
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = Path(tmpdir) / "test_out.pdf"
            VisualStamper.export_all_to_pdf([stamped], pdf_path)
            self.assertTrue(pdf_path.exists())
            self.assertGreater(pdf_path.stat().st_size, 1000)

    def test_sample_sheets_pipeline_smoke(self):
        exam_data = {
            "exam_name": "Sample Test",
            "config": {"pts_p1": 0.25, "pts_p2_rule": {0: 0.0, 1: 0.1, 2: 0.25, 3: 0.5, 4: 1.0}, "pts_p3": 0.25},
            "answer_keys": {
                "0504": {
                    "part1": {i: "A" for i in range(1, 17)},
                    "part2": {1: {"a": "Đ", "b": "S", "c": "Đ", "d": "S"}, 2: {"a": "Đ", "b": "Đ", "c": "S", "d": "S"}},
                    "part3": {1: 214.0, 2: 214.0, 3: 1322.0}
                }
            }
        }
        pipeline = FullGradingPipeline(exam_data=exam_data)
        sample_01 = Path("samples/bai_kiem_tra_01.jpg")
        if sample_01.exists():
            raw_bgr = cv2.imread(str(sample_01))
            aligned = align_sheet_from_array(raw_bgr)
            res = pipeline.process_sheet(aligned, "bai_kiem_tra_01.jpg")
            self.assertIn("scores", res)
            self.assertEqual(res["graded_image_bgr"].shape, (2526, 1769, 3))

        for aligned_name in ["aligned_v3_bai_kiem_tra_02.jpg", "aligned_v3_bai_kiem_tra_03.jpg"]:
            p = Path("output") / aligned_name
            if p.exists():
                aligned = cv2.imread(str(p))
                res = pipeline.process_sheet(aligned, aligned_name)
                self.assertIn("scores", res)
                self.assertEqual(res["graded_image_bgr"].shape, (2526, 1769, 3))

    def test_align_rotation_invariance_early_exit(self):
        sample_01 = Path("samples/bai_kiem_tra_01.jpg")
        if not sample_01.exists():
            self.skipTest("samples/bai_kiem_tra_01.jpg not found")
        raw_bgr = cv2.imread(str(sample_01))
        for angle in [0, 90, 180, 270]:
            rotated = rotate_cardinal(raw_bgr, angle)
            aligned = align_sheet_from_array(rotated)
            self.assertEqual(aligned.shape, (2526, 1769, 3))

    def test_verify_markers_faint_upper_markers_no_header_drift(self):
        # Giả lập phiếu sáng nền 220, các mốc nửa trên in nhạt (core ~ 180, contrast ~ 40)
        sheet = np.full((2526, 1769, 3), 220, dtype=np.uint8)
        shift_x, shift_y = 3, 2
        for side_pts in (TPL_LEFT_5, TPL_RIGHT_5):
            for idx, (mx, my) in enumerate(side_pts):
                val = 180 if idx <= 2 else 90
                cx, cy = int(round(mx + shift_x)), int(round(my + shift_y))
                cv2.rectangle(sheet, (cx - 16, cy - 16), (cx + 16, cy + 16), (val, val, val), -1)

        ok, refined = verify_and_refine_10_markers(sheet)
        self.assertTrue(ok)
        self.assertEqual(refined.shape, (2526, 1769, 3))
        # Sau tinh chỉnh, mốc R0 và L0 phải nằm gần đúng tọa độ chuẩn (sai số <= 10px)
        gray = cv2.cvtColor(refined, cv2.COLOR_BGR2GRAY)
        for mx, my in (TPL_LEFT_5[0], TPL_RIGHT_5[0]):
            cx, cy = int(round(mx)), int(round(my))
            patch = gray[cy - 10 : cy + 11, cx - 10 : cx + 11]
            self.assertLessEqual(float(np.min(patch)), 190.0)

    def test_verify_markers_missing_top_right_no_extrapolation_drift(self):
        # Mất hoàn toàn mốc trên phải (R0, R1, R2 trắng tinh), còn lại L0..L4 & R3, R4 có dịch nhẹ 3px
        # Đảm bảo verify_and_refine_10_markers KHÔNG ngoại suy gây kéo lệch góc trên phải
        sheet = np.full((2526, 1769, 3), 225, dtype=np.uint8)
        for idx, (mx, my) in enumerate(TPL_LEFT_5):
            cx, cy = int(round(mx + (2 if idx == 0 else 0))), int(round(my - (4 if idx >= 3 else 0)))
            cv2.rectangle(sheet, (cx - 16, cy - 16), (cx + 16, cy + 16), (60, 60, 60), -1)
        for idx, (mx, my) in enumerate(TPL_RIGHT_5):
            if idx <= 2:
                continue  # R0, R1, R2 bị lóa mất hẳn
            cx, cy = int(round(mx)), int(round(my + 5))
            cv2.rectangle(sheet, (cx - 16, cy - 16), (cx + 16, cy + 16), (60, 60, 60), -1)

        # Đánh dấu 1 chấm kiểm chứng tại vùng Header (R0 / Mã đề)
        probe_x, probe_y = 1600, 300
        cv2.circle(sheet, (probe_x, probe_y), 10, (30, 30, 30), -1)

        ok, refined = verify_and_refine_10_markers(sheet)
        self.assertTrue(ok)
        # Không được phép kéo lệch chấm probe tại (1600, 300)
        gray = cv2.cvtColor(refined, cv2.COLOR_BGR2GRAY)
        self.assertLess(float(gray[probe_y, probe_x]), 80.0)

    def test_p1_uniform_shadow_not_false_filled(self):
        exam_data = {
            "exam_name": "Shadow Guard",
            "config": {"pts_p1": 0.25, "pts_p2_rule": {0: 0.0, 1: 0.1, 2: 0.25, 3: 0.5, 4: 1.0}, "pts_p3": 0.25},
            "answer_keys": {"0504": {"part1": {1: "A"}, "part2": {}, "part3": {}}}
        }
        pipeline = FullGradingPipeline(exam_data=exam_data)
        pipeline.template_ink_map = None

        sheet = np.full((2526, 1769, 3), 245, dtype=np.uint8)
        for col_idx, ch in enumerate("0504"):
            cx, cy = map(int, map(round, pipeline.made_columns[col_idx]["digits"][ch]))
            cv2.circle(sheet, (cx, cy), 10, (20, 20, 20), -1)

        # Tất cả 4 ô A, B, C, D của Câu 1 bị tối đều ~13 đơn vị (bóng đổ / in lem nhẹ đều)
        q1 = next(q for q in pipeline.p1_coords if int(q["question"]) == 1)
        for opt in ("A", "B", "C", "D"):
            ox, oy = map(int, map(round, q1["choices"][opt]))
            cv2.circle(sheet, (ox, oy), 9, (232, 232, 232), -1)

        res = pipeline.process_sheet(sheet, "uniform_shadow.jpg")
        self.assertEqual(res["details"]["part1"][1], "")

    def test_grade_handles_string_keys_d_variants_and_p3_string(self):
        exam_data = {
            "exam_name": "Type Resilience",
            "config": {"pts_p1": 0.25, "pts_p2_rule": {0: 0.0, 1: 0.25, 2: 0.5, 3: 0.75, 4: 1.0}, "pts_p3": 0.5},
            "answer_keys": {
                "0503": {
                    "part1": {"1": "A", "2": "c"},
                    "part2": {"1": {"A": "D", "b": "Ð", "c": "s", "d": "Đ"}},
                    "part3": {"1": "-2,5"}
                }
            }
        }
        pipeline = FullGradingPipeline(exam_data=exam_data)
        sc = pipeline._grade(
            "0503",
            {"1": "a", "2": "C"},
            {"1": {"a": "Đ", "b": "Đ", "c": "S", "d": "D"}},
            {"1": "-2,5"}
        )
        self.assertEqual(sc["status"], "GRADED")
        self.assertEqual(sc["p1"], 0.5)
        self.assertEqual(sc["p2"], 1.0)
        self.assertEqual(sc["p3"], 0.5)
        self.assertEqual(sc["total"], 2.0)


class TestBackendStage1Fixes(unittest.IsolatedAsyncioTestCase):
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
            "active_exam_id": "test_exam",
            "exams": {
                "test_exam": {
                    "id": "test_exam",
                    "exam_info": {
                        "subject": "Toán",
                        "period": "Giữa kỳ I",
                        "class_name": "12A",
                        "school_year": "2026-2027",
                        "is_configured": True
                    },
                    "exam_data": {
                        "exam_name": "Toán 12",
                        "config": {
                            "pts_p1": 0.25,
                            "pts_p2_rule": {0: 0.0, 1: 0.1, 2: 0.25, 3: 0.5, 4: 1.0},
                            "pts_p3": 0.5
                        },
                        "answer_keys": {
                            "0504": {
                                "part1": {1: "A"},
                                "part2": {1: {"a": "Đ", "b": "S", "c": "Đ", "d": "S"}},
                                "part3": {1: -2.5}
                            }
                        }
                    },
                    "submissions": {},
                    "created_at": "12/12/2026 15:00"
                }
            }
        }
        omr_app.pipeline = FullGradingPipeline(exam_data=omr_app.DB_DATA["exams"]["test_exam"]["exam_data"])

    def tearDown(self):
        omr_app.DB_DATA = self.orig_db
        omr_app.pipeline = self.orig_pipeline
        omr_app.UPLOAD_DIR = self.orig_upload_dir
        omr_app.GRADED_DIR = self.orig_graded_dir
        omr_app.DB_FILE = self.orig_db_file
        omr_app.DB_FILE_BAK = self.orig_db_bak
        self.tmpdir.cleanup()

    async def test_manual_edit_preserved_after_smart_paste_and_config_synced(self):
        exam = omr_app.get_current_exam()
        sub_id = "sub12345"
        aligned_dummy = np.full((2526, 1769, 3), 245, dtype=np.uint8)
        cv2.imwrite(str(omr_app.UPLOAD_DIR / f"{sub_id}_aligned.jpg"), aligned_dummy)

        exam["submissions"][sub_id] = {
            "submission_id": sub_id,
            "file_name": "test.jpg",
            "sbd": "????????",
            "exam_code": "0504",
            "raw_exam_code": "0504",
            "status": "NEEDS_REVIEW",
            "anomalies": [
                {"type": "MISSING_SBD", "msg": "Số báo danh chưa rõ ràng (????????)"},
                {"type": "P1_UNCERTAIN", "msg": "Phần I Câu 1 tô mờ/nghi ngờ (đọc: B)"}
            ],
            "scores": {"status": "GRADED", "p1": 0.0, "p2": 0.0, "p3": 0.0, "total": 0.0},
            "details": {
                "part1": {1: "B"},
                "part2": {1: {"a": "Đ", "b": "S", "c": "Đ", "d": "S"}},
                "part3": {1: {"raw_string": "-2,5", "normalized_value": -2.5, "is_valid": True}}
            }
        }

        # Đổi pipeline.config lệch đi để kiểm tra update_submission có đồng bộ lại config từ exam_data không
        omr_app.pipeline.config = {"pts_p1": 0.25, "pts_p2_rule": {0: 0.0, 1: 0.1, 2: 0.25, 3: 0.5, 4: 1.0}, "pts_p3": 0.25}

        upd_res = await omr_app.update_submission(omr_app.UpdateSubmissionRequest(
            submission_id=sub_id,
            sbd="01234567",
            exam_code="0504",
            part1={"1": "A"},
            part2={"1": {"a": "Đ", "b": "S", "c": "Đ", "d": "S"}},
            part3={"1": -2.5}
        ))
        updated = upd_res["updated_submission"]
        self.assertEqual(updated["sbd"], "01234567")
        self.assertEqual(updated["scores"]["p3"], 0.5)  # Phải lấy đúng pts_p3 = 0.5 từ exam_data
        self.assertEqual(updated["scores"]["total"], 1.75)  # 0.25 + 1.0 + 0.5
        self.assertEqual(updated["status"], "GRADED")
        self.assertEqual(updated["anomalies"], [])

        # Dán thêm mã đề 0505: KHÔNG ĐƯỢC LÀM MẤT SBD và P1 Câu 1 đã sửa tay!
        paste_res = await omr_app.smart_paste_answer_key(omr_app.SmartPasteRequest(
            text="Mã đề: 0505\nPHẦN I:\n1.C\nPHẦN II:\nCâu 1: a) Đ, b) Đ, c) S, d) S\nPHẦN III:\nCâu 1: 10"
        ))
        self.assertEqual(paste_res["status"], "SUCCESS")
        sub_after = exam["submissions"][sub_id]
        self.assertEqual(sub_after["sbd"], "01234567")
        self.assertEqual(sub_after["details"]["part1"][1], "A")
        self.assertEqual(sub_after["scores"]["total"], 1.75)

    async def test_pdf_reports_failed_pages_and_non_blocking(self):
        sample_01 = Path("samples/bai_kiem_tra_01.jpg")
        if not sample_01.exists():
            self.skipTest("samples/bai_kiem_tra_01.jpg not found")

        doc = pymupdf.open()
        # Trang 1: ảnh hợp lệ
        p1 = doc.new_page(width=1442, height=2025)
        p1.insert_image(pymupdf.Rect(0, 0, 1442, 2025), filename=str(sample_01))
        # Trang 2: trang trắng (fail QualityGate)
        doc.new_page(width=800, height=1100)
        pdf_bytes = doc.tobytes()
        doc.close()

        up = UploadFile(file=io.BytesIO(pdf_bytes), filename="batch_test.pdf")
        bg = BackgroundTasks()
        res = await omr_app.grade_single_file(background_tasks=bg, file=up)
        self.assertEqual(res["status"], "SUCCESS")
        self.assertEqual(len(res["new_submissions"]), 1)
        self.assertEqual(len(res["failed_pages"]), 1)
        self.assertEqual(res["failed_pages"][0]["page"], 2)

    async def test_routes_home_scanner_health_200(self):
        r_home = await omr_app.serve_home()
        r_scan = await omr_app.serve_mobile_scanner()
        r_health = await omr_app.health_check()
        self.assertEqual(r_home.status_code, 200)
        self.assertEqual(r_scan.status_code, 200)
        self.assertEqual(r_health.status_code, 200)
        scan_html = r_scan.body.decode("utf-8")
        self.assertIn("sharedAudioCtx", scan_html)
        self.assertIn("stopCamera", scan_html)
        self.assertIn("startOpticalLoop", scan_html)
        self.assertNotIn("setInterval(runOpticalMarkerDetection", scan_html)

    async def test_regrade_backfills_missing_questions_and_warns_incomplete_code(self):
        exam = omr_app.get_current_exam()
        sub_id = "sub_backfill"
        sheet = np.full((2526, 1769, 3), 245, dtype=np.uint8)
        # Tô đáp án thật trên ảnh: Câu 1=A, Câu 2=B, Câu 3=C
        for qn, opt in ((1, "A"), (2, "B"), (3, "C")):
            q_item = next(q for q in omr_app.pipeline.p1_coords if int(q["question"]) == qn)
            ox, oy = map(int, map(round, q_item["choices"][opt]))
            cv2.circle(sheet, (ox, oy), 10, (20, 20, 20), -1)
        cv2.imwrite(str(omr_app.UPLOAD_DIR / f"{sub_id}_aligned.jpg"), sheet)

        # Ban đầu bài thi mới lưu Câu 1 (đã được giáo viên sửa tay thành D) vì barem cũ chỉ có 1 câu
        exam["submissions"][sub_id] = {
            "submission_id": sub_id,
            "file_name": "backfill.jpg",
            "sbd": "00000001",
            "exam_code": "0504",
            "raw_exam_code": "0504",
            "status": "GRADED",
            "anomalies": [],
            "scores": {"status": "GRADED", "p1": 0.0, "p2": 0.0, "p3": 0.0, "total": 0.0},
            "details": {
                "part1": {1: "D"},
                "part2": {1: {"a": "Đ", "b": "S", "c": "Đ", "d": "S"}},
                "part3": {1: {"raw_string": "-2,5", "normalized_value": -2.5, "is_valid": True}}
            }
        }

        # Nạp mở rộng barem 0504 lên 3 câu Phần I (1.A 2.B 3.C) -> Câu 2,3 phải tự quét bù từ ảnh, Câu 1 giữ nguyên sửa tay "D"
        paste_full = await omr_app.smart_paste_answer_key(omr_app.SmartPasteRequest(
            text="Mã đề: 0504\nPHẦN I:\n1.A 2.B 3.C"
        ))
        self.assertEqual(paste_full["status"], "SUCCESS")
        sub_after = exam["submissions"][sub_id]
        self.assertEqual(sub_after["details"]["part1"][1], "D")
        self.assertEqual(sub_after["details"]["part1"][2], "B")
        self.assertEqual(sub_after["details"]["part1"][3], "C")
        # 2 câu Phần I đúng (0.5) + 1 câu Phần II đúng (1.0) + 1 câu Phần III đúng (0.5) = 2.0
        self.assertEqual(sub_after["scores"]["p1"], 0.5)
        self.assertEqual(sub_after["scores"]["total"], 2.0)

        # Dán tiếp mã đề 0503 bị thiếu câu Phần I (chỉ có 1/3 câu) -> trả cảnh báo warnings
        paste_short = await omr_app.smart_paste_answer_key(omr_app.SmartPasteRequest(
            text="Mã đề: 0503\nPHẦN I:\n1.A"
        ))
        self.assertTrue(any("0503" in w and "1/3" in w for w in paste_short.get("warnings", [])))


if __name__ == "__main__":
    unittest.main()
