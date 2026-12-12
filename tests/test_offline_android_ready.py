# tests/test_offline_android_ready.py
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from fastapi import HTTPException

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import app as omr_app


class TestOfflineAndroidReady(unittest.IsolatedAsyncioTestCase):
    async def test_static_tailwind_and_path_traversal(self):
        resp = await omr_app.get_static_asset("tailwind.min.css")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/css", resp.media_type or "")
        css_path = Path(resp.path)
        self.assertTrue(css_path.exists())
        self.assertGreater(css_path.stat().st_size, 10_000)

        with self.assertRaises(HTTPException) as ctx:
            await omr_app.get_static_asset("../index.html")
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_pages_use_local_tailwind_without_cdn(self):
        for fn in (omr_app.serve_home, omr_app.serve_mobile_scanner):
            resp = await fn()
            self.assertEqual(resp.status_code, 200)
            html = resp.body.decode("utf-8")
            self.assertIn("/static/tailwind.min.css", html)
            self.assertNotIn("cdn.tailwindcss.com", html)
            if fn is omr_app.serve_mobile_scanner:
                self.assertIn("renderSubmissionsList();", html)

    async def test_graded_image_falls_back_to_jpg_when_webp_write_fails(self):
        import cv2
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            graded_dir = tmp_path / "graded"
            upload_dir = tmp_path / "uploads"
            graded_dir.mkdir()
            upload_dir.mkdir()

            sub_id = "sub_webp_fb"
            jpg_path = graded_dir / f"{sub_id}_graded.jpg"
            dummy = np.full((120, 90, 3), 230, dtype=np.uint8)
            cv2.imwrite(str(jpg_path), dummy)

            with mock.patch.object(omr_app, "GRADED_DIR", graded_dir), \
                 mock.patch.object(omr_app, "UPLOAD_DIR", upload_dir), \
                 mock.patch.object(cv2, "imwrite", side_effect=RuntimeError("webp unsupported")):
                resp = await omr_app.get_graded_image(sub_id)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.media_type, "image/jpeg")
                self.assertEqual(Path(resp.path), jpg_path)

    def test_pdf_export_pillow_fallback_when_fitz_missing(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is not installed in the test venv")

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            graded_dir = tmp_path / "graded"
            upload_dir = tmp_path / "uploads"
            graded_dir.mkdir()
            upload_dir.mkdir()
            db_file = tmp_path / "exams_db.json"

            img_path = graded_dir / "sub01_graded.jpg"
            Image.fromarray(np.full((120, 90, 3), 240, dtype=np.uint8)).save(img_path)

            fake_exam = {
                "exam_info": {"subject": "Sinh hoc", "class_name": "11A"},
                "submissions": {
                    "sub01": {
                        "file_name": "phieu_01.jpg",
                        "sbd": "000123",
                        "exam_code": "0101",
                        "scores": {"total": 8.5, "p1": 4.0, "p2": 3.0, "p3": 1.5},
                    }
                },
            }

            with mock.patch.object(omr_app, "fitz", None), \
                 mock.patch.object(omr_app, "GRADED_DIR", graded_dir), \
                 mock.patch.object(omr_app, "UPLOAD_DIR", upload_dir), \
                 mock.patch.object(omr_app, "DB_FILE", db_file):
                pdf_out, dl_name = omr_app._generate_pdf_sync(fake_exam)
                self.assertTrue(pdf_out.exists())
                self.assertTrue(dl_name.endswith(".pdf"))
                self.assertTrue(pdf_out.read_bytes().startswith(b"%PDF-"))


if __name__ == "__main__":
    unittest.main()
