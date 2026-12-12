# tests/test_stage3_scale_security.py
# -*- coding: utf-8 -*-
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import app as omr_app
from db_store import SQLiteExamStore
from full_grading_pipeline import FullGradingPipeline


class TestSQLiteExamStore(unittest.TestCase):
    def test_wal_mode_migration_upsert_and_delete(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            json_path = tmp / "exams_db.json"
            db_path = tmp / "omr_system.db"

            sample_json = {
                "active_exam_id": "exam_1",
                "exams": {
                    "exam_1": {
                        "id": "exam_1",
                        "exam_info": {"subject": "Toán", "period": "GK1", "class_name": "12A", "school_year": "2026-2027", "is_configured": True},
                        "exam_data": {"exam_name": "Toán", "config": {"pts_p1": 0.25, "pts_p3": 0.5}, "answer_keys": {"0504": {"part1": {"1": "A"}}}},
                        "roster": {"0001": {"sbd": "0001", "name": "An", "class_name": "12A"}},
                        "submissions": {
                            "sub1": {"submission_id": "sub1", "sbd": "0001", "exam_code": "0504", "scores": {"total": 10.0}}
                        },
                        "created_at": "12/12/2026 15:00"
                    }
                }
            }
            json_path.write_text(json.dumps(sample_json, ensure_ascii=False), encoding="utf-8")

            store = SQLiteExamStore(db_path)
            # Verify WAL journal mode
            conn = sqlite3.connect(str(db_path))
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            conn.close()
            self.assertEqual(mode.lower(), "wal")

            migrated = store.migrate_from_json_if_empty(json_path)
            self.assertIsNotNone(migrated)
            self.assertEqual(migrated["active_exam_id"], "exam_1")
            self.assertEqual(migrated["exams"]["exam_1"]["submissions"]["sub1"]["scores"]["total"], 10.0)
            self.assertEqual(migrated["exams"]["exam_1"]["roster"]["0001"]["name"], "An")

            # Test upsert_submission O(1)
            store.upsert_submission("exam_1", "sub2", {"submission_id": "sub2", "sbd": "0002", "scores": {"total": 8.5}})
            loaded = store.load_all()
            self.assertIn("sub2", loaded["exams"]["exam_1"]["submissions"])
            self.assertEqual(loaded["exams"]["exam_1"]["submissions"]["sub2"]["scores"]["total"], 8.5)

            # Test delete_submission
            store.delete_submission("sub1", "exam_1")
            loaded2 = store.load_all()
            self.assertNotIn("sub1", loaded2["exams"]["exam_1"]["submissions"])
            self.assertIn("sub2", loaded2["exams"]["exam_1"]["submissions"])


async def _asgi_request(method: str, path: str, headers: dict = None, body: bytes = b""):
    query_str = b""
    if "?" in path:
        path, qs = path.split("?", 1)
        query_str = qs.encode("utf-8")
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query_str,
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8000),
    }
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    resp_status = 500
    resp_headers = {}
    resp_body = bytearray()

    async def send(message):
        nonlocal resp_status
        if message["type"] == "http.response.start":
            resp_status = message["status"]
            for hk, hv in message.get("headers", []):
                k = hk.decode("latin-1").lower()
                v = hv.decode("latin-1")
                resp_headers.setdefault(k, []).append(v)
        elif message["type"] == "http.response.body":
            resp_body.extend(message.get("body", b""))

    await omr_app.app(scope, receive, send)
    return resp_status, resp_headers, bytes(resp_body)


class TestMultiSessionAndPinSecurity(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        tmp_path = Path(self.tmpdir.name)
        self.orig_db = omr_app.DB_DATA
        self.orig_pipeline = omr_app.pipeline
        self.orig_upload_dir = omr_app.UPLOAD_DIR
        self.orig_graded_dir = omr_app.GRADED_DIR
        self.orig_db_file = omr_app.DB_FILE
        self.orig_db_bak = omr_app.DB_FILE_BAK
        self.orig_pin = os.environ.get("OMR_ACCESS_PIN")

        omr_app.UPLOAD_DIR = tmp_path / "uploads"
        omr_app.GRADED_DIR = tmp_path / "graded"
        omr_app.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        omr_app.GRADED_DIR.mkdir(parents=True, exist_ok=True)
        omr_app.DB_FILE = tmp_path / "exams_db.json"
        omr_app.DB_FILE_BAK = tmp_path / "exams_db.json.bak"

        omr_app.DB_DATA = {
            "active_exam_id": "exam_A",
            "exams": {
                "exam_A": {
                    "id": "exam_A",
                    "exam_info": {"subject": "Toán", "period": "GK1", "class_name": "12A", "school_year": "2026-2027", "is_configured": True},
                    "exam_data": {
                        "exam_name": "Toán",
                        "config": {"pts_p1": 0.25, "pts_p2_rule": {0: 0.0, 1: 0.1, 2: 0.25, 3: 0.5, 4: 1.0}, "pts_p3": 0.5},
                        "answer_keys": {"0504": {"part1": {1: "A"}, "part2": {}, "part3": {1: 10.0}}}
                    },
                    "submissions": {
                        "subA": {
                            "submission_id": "subA", "file_name": "a.jpg", "sbd": "0001", "exam_code": "0504",
                            "status": "GRADED", "anomalies": [], "scores": {"p1": 0.25, "p2": 0.0, "p3": 0.5, "total": 0.75},
                            "details": {"part1": {1: "A"}, "part2": {}, "part3": {1: {"raw_string": "10", "normalized_value": 10.0, "is_valid": True}}}
                        }
                    },
                    "created_at": "12/12/2026"
                },
                "exam_B": {
                    "id": "exam_B",
                    "exam_info": {"subject": "Sinh", "period": "GK1", "class_name": "12B", "school_year": "2026-2027", "is_configured": True},
                    "exam_data": {
                        "exam_name": "Sinh",
                        "config": {"pts_p1": 0.25, "pts_p2_rule": {0: 0.0, 1: 0.1, 2: 0.25, 3: 0.5, 4: 1.0}, "pts_p3": 0.25},
                        "answer_keys": {"0101": {"part1": {1: "B"}, "part2": {}, "part3": {1: 20.0}}}
                    },
                    "submissions": {
                        "subB": {
                            "submission_id": "subB", "file_name": "b.jpg", "sbd": "0002", "exam_code": "0101",
                            "status": "GRADED", "anomalies": [], "scores": {"p1": 0.0, "p2": 0.0, "p3": 0.0, "total": 0.0},
                            "details": {"part1": {1: "A"}, "part2": {}, "part3": {1: {"raw_string": "10", "normalized_value": 10.0, "is_valid": True}}}
                        }
                    },
                    "created_at": "12/12/2026"
                }
            }
        }
        omr_app.pipeline = FullGradingPipeline(exam_data=omr_app.DB_DATA["exams"]["exam_A"]["exam_data"])

    def tearDown(self):
        omr_app.DB_DATA = self.orig_db
        omr_app.pipeline = self.orig_pipeline
        omr_app.UPLOAD_DIR = self.orig_upload_dir
        omr_app.GRADED_DIR = self.orig_graded_dir
        omr_app.DB_FILE = self.orig_db_file
        omr_app.DB_FILE_BAK = self.orig_db_bak
        if self.orig_pin is None:
            os.environ.pop("OMR_ACCESS_PIN", None)
        else:
            os.environ["OMR_ACCESS_PIN"] = self.orig_pin
        self.tmpdir.cleanup()

    async def test_multi_session_exam_id_isolation(self):
        # Đọc session exam_B không làm thay đổi active_exam_id toàn cục (vẫn là exam_A)
        st, _, body = await _asgi_request("GET", "/api/session?exam_id=exam_B")
        self.assertEqual(st, 200)
        data_b = json.loads(body.decode("utf-8"))
        self.assertEqual(data_b["active_exam_id"], "exam_B")
        self.assertEqual(data_b["exam_info"]["subject"], "Sinh")
        self.assertEqual(omr_app.DB_DATA["active_exam_id"], "exam_A")

        # Sửa bài subB thuộc exam_B -> chấm bằng config của exam_B (pts_p3 = 0.25)
        upd_payload = json.dumps({
            "submission_id": "subB",
            "exam_id": "exam_B",
            "sbd": "0002",
            "exam_code": "0101",
            "part1": {"1": "B"},
            "part2": {},
            "part3": {"1": 20.0}
        }).encode("utf-8")
        st_u, _, body_u = await _asgi_request(
            "POST", "/api/update-submission",
            headers={"content-type": "application/json"},
            body=upd_payload
        )
        self.assertEqual(st_u, 200)
        upd_data = json.loads(body_u.decode("utf-8"))["updated_submission"]
        self.assertEqual(upd_data["scores"]["p1"], 0.25)
        self.assertEqual(upd_data["scores"]["p3"], 0.25)
        self.assertEqual(upd_data["scores"]["total"], 0.5)
        # Kiểm tra exam_A vẫn nguyên vẹn
        self.assertEqual(omr_app.DB_DATA["exams"]["exam_A"]["submissions"]["subA"]["scores"]["p3"], 0.5)

    async def test_pin_auth_middleware_and_cookie_verify(self):
        os.environ["OMR_ACCESS_PIN"] = "2468"

        # 1. /api/health và /api/auth/status công khai
        st_h, _, _ = await _asgi_request("GET", "/api/health")
        self.assertEqual(st_h, 200)
        st_a, _, body_a = await _asgi_request("GET", "/api/auth/status")
        self.assertEqual(st_a, 200)
        auth_info = json.loads(body_a.decode("utf-8"))
        self.assertTrue(auth_info["pin_required"])
        self.assertFalse(auth_info["authenticated"])

        # 2. /api/session không PIN -> bị chặn 401
        st_no, _, _ = await _asgi_request("GET", "/api/session")
        self.assertEqual(st_no, 401)

        # 3. /api/session với header X-OMR-PIN -> 200
        st_hdr, _, _ = await _asgi_request("GET", "/api/session", headers={"X-OMR-PIN": "2468"})
        self.assertEqual(st_hdr, 200)

        # 4. /api/auth/verify sai PIN -> 401; đúng PIN -> set cookie omr_auth -> dùng cookie pass 200
        st_bad, _, _ = await _asgi_request(
            "POST", "/api/auth/verify",
            headers={"content-type": "application/json"},
            body=json.dumps({"pin": "9999"}).encode("utf-8")
        )
        self.assertEqual(st_bad, 401)

        st_ok, hdr_ok, _ = await _asgi_request(
            "POST", "/api/auth/verify",
            headers={"content-type": "application/json"},
            body=json.dumps({"pin": "2468"}).encode("utf-8")
        )
        self.assertEqual(st_ok, 200)
        set_cookies = hdr_ok.get("set-cookie", [])
        self.assertTrue(any("omr_auth=" in c for c in set_cookies))
        cookie_pair = set_cookies[0].split(";", 1)[0]
        st_ck, _, _ = await _asgi_request("GET", "/api/session", headers={"cookie": cookie_pair})
        self.assertEqual(st_ck, 200)

    async def test_stage3_ui_offline_queue_and_pin_elements(self):
        r_home = await omr_app.serve_home()
        r_scan = await omr_app.serve_mobile_scanner()
        self.assertEqual(r_home.status_code, 200)
        self.assertEqual(r_scan.status_code, 200)

        home_html = r_home.body.decode("utf-8")
        for token in ["pinAuthModal", "activeDesktopExamId", "submitDesktopPin"]:
            self.assertIn(token, home_html)

        scan_html = r_scan.body.decode("utf-8")
        for token in ["OMROfflineDB", "syncOfflineQueue", "offlineQueueBadge", "pinAuthModal", "activeExamId"]:
            self.assertIn(token, scan_html)


if __name__ == "__main__":
    unittest.main()
