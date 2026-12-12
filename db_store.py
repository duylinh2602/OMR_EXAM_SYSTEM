# db_store.py
# -*- coding: utf-8 -*-
"""
TẦNG LƯU TRỮ SQLITE WAL CHO HỆ THỐNG OMR 2026
Thay thế việc ghi lại toàn bộ file exams_db.json mỗi lần chấm bằng SQLite WAL mode:
- Giao dịch ACID, chống hỏng dữ liệu khi mất điện hoặc đa luồng.
- Hỗ trợ upsert từng bài thi độc lập (O(1)) thay vì rewrite toàn bộ DB.
- Tự động migrate dữ liệu từ exams_db.json / exams_db.json.bak nếu DB mới khởi tạo.
"""
import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional


class SQLiteExamStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self):
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS meta (
                        key TEXT PRIMARY KEY,
                        value TEXT
                    );
                    CREATE TABLE IF NOT EXISTS exams (
                        id TEXT PRIMARY KEY,
                        exam_info_json TEXT NOT NULL,
                        exam_data_json TEXT,
                        roster_json TEXT,
                        created_at TEXT,
                        updated_at TEXT
                    );
                    CREATE TABLE IF NOT EXISTS submissions (
                        id TEXT PRIMARY KEY,
                        exam_id TEXT NOT NULL,
                        data_json TEXT NOT NULL,
                        updated_at TEXT,
                        FOREIGN KEY(exam_id) REFERENCES exams(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_submissions_exam_id ON submissions(exam_id);
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def load_all(self) -> Optional[Dict[str, Any]]:
        """Đọc toàn bộ trạng thái các đợt thi & bài làm thành cấu trúc dict chuẩn."""
        with self._lock:
            conn = self._connect()
            try:
                exam_rows = conn.execute(
                    "SELECT id, exam_info_json, exam_data_json, roster_json, created_at FROM exams"
                ).fetchall()
                if not exam_rows:
                    return None

                meta_rows = conn.execute("SELECT key, value FROM meta").fetchall()
                meta_map = {r["key"]: r["value"] for r in meta_rows}

                sub_rows = conn.execute(
                    "SELECT id, exam_id, data_json FROM submissions ORDER BY rowid ASC"
                ).fetchall()
                subs_by_exam: Dict[str, Dict[str, Any]] = {}
                for sr in sub_rows:
                    try:
                        sub_obj = json.loads(sr["data_json"])
                    except Exception:
                        continue
                    subs_by_exam.setdefault(sr["exam_id"], {})[sr["id"]] = sub_obj

                exams_dict: Dict[str, Any] = {}
                for er in exam_rows:
                    eid = er["id"]
                    exam_entry: Dict[str, Any] = {
                        "id": eid,
                        "exam_info": json.loads(er["exam_info_json"]) if er["exam_info_json"] else {},
                        "exam_data": json.loads(er["exam_data_json"]) if er["exam_data_json"] else None,
                        "submissions": subs_by_exam.get(eid, {}),
                        "created_at": er["created_at"] or "",
                    }
                    if er["roster_json"]:
                        exam_entry["roster"] = json.loads(er["roster_json"])
                    exams_dict[eid] = exam_entry

                active_id = meta_map.get("active_exam_id")
                if not active_id or active_id not in exams_dict:
                    active_id = next(iter(exams_dict.keys()))

                return {
                    "active_exam_id": active_id,
                    "exams": exams_dict,
                }
            finally:
                conn.close()

    def save_full_state(self, db_data: Dict[str, Any]):
        """Ghi đồng bộ toàn bộ db_data trong 1 transaction ACID."""
        now_iso = datetime.now().isoformat()
        active_id = str(db_data.get("active_exam_id", "") or "")
        exams = db_data.get("exams") or {}

        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES('active_exam_id', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (active_id,),
                    )

                    existing_eids = {
                        r["id"] for r in conn.execute("SELECT id FROM exams").fetchall()
                    }
                    target_eids = set(exams.keys())
                    for removed_eid in existing_eids - target_eids:
                        conn.execute("DELETE FROM exams WHERE id = ?", (removed_eid,))

                    all_target_sub_ids = set()
                    for eid, edata in exams.items():
                        info_json = json.dumps(edata.get("exam_info") or {}, ensure_ascii=False, separators=(",", ":"))
                        data_json = (
                            json.dumps(edata["exam_data"], ensure_ascii=False, separators=(",", ":"))
                            if edata.get("exam_data") is not None
                            else None
                        )
                        roster_json = (
                            json.dumps(edata["roster"], ensure_ascii=False, separators=(",", ":"))
                            if edata.get("roster") is not None
                            else None
                        )
                        created_at = str(edata.get("created_at") or "")
                        conn.execute(
                            """
                            INSERT INTO exams(id, exam_info_json, exam_data_json, roster_json, created_at, updated_at)
                            VALUES(?, ?, ?, ?, ?, ?)
                            ON CONFLICT(id) DO UPDATE SET
                                exam_info_json=excluded.exam_info_json,
                                exam_data_json=excluded.exam_data_json,
                                roster_json=excluded.roster_json,
                                created_at=excluded.created_at,
                                updated_at=excluded.updated_at
                            """,
                            (eid, info_json, data_json, roster_json, created_at, now_iso),
                        )

                        subs = edata.get("submissions") or {}
                        for sid, sdata in subs.items():
                            all_target_sub_ids.add(sid)
                            s_json = json.dumps(sdata, ensure_ascii=False, separators=(",", ":"))
                            s_upd = str(sdata.get("updated_at") or now_iso)
                            conn.execute(
                                """
                                INSERT INTO submissions(id, exam_id, data_json, updated_at)
                                VALUES(?, ?, ?, ?)
                                ON CONFLICT(id) DO UPDATE SET
                                    exam_id=excluded.exam_id,
                                    data_json=excluded.data_json,
                                    updated_at=excluded.updated_at
                                """,
                                (sid, eid, s_json, s_upd),
                            )

                    existing_sids = {
                        r["id"] for r in conn.execute("SELECT id FROM submissions").fetchall()
                    }
                    for removed_sid in existing_sids - all_target_sub_ids:
                        conn.execute("DELETE FROM submissions WHERE id = ?", (removed_sid,))
            finally:
                conn.close()

    def upsert_submission(self, exam_id: str, sub_id: str, sub_data: Dict[str, Any]) -> bool:
        """Cập nhật nhanh 1 bài thi cụ thể mà không ghi lại toàn bộ DB. Trả False nếu exam chưa tồn tại trong SQLite."""
        now_iso = str(sub_data.get("updated_at") or datetime.now().isoformat())
        s_json = json.dumps(sub_data, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            conn = self._connect()
            try:
                exists = conn.execute("SELECT 1 FROM exams WHERE id = ?", (exam_id,)).fetchone()
                if not exists:
                    return False
                with conn:
                    conn.execute(
                        """
                        INSERT INTO submissions(id, exam_id, data_json, updated_at)
                        VALUES(?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            exam_id=excluded.exam_id,
                            data_json=excluded.data_json,
                            updated_at=excluded.updated_at
                        """,
                        (sub_id, exam_id, s_json, now_iso),
                    )
                return True
            finally:
                conn.close()

    def delete_submission(self, sub_id: str, exam_id: Optional[str] = None):
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    if exam_id:
                        conn.execute("DELETE FROM submissions WHERE id = ? AND exam_id = ?", (sub_id, exam_id))
                    else:
                        conn.execute("DELETE FROM submissions WHERE id = ?", (sub_id,))
            finally:
                conn.close()

    def delete_exam(self, exam_id: str):
        with self._lock:
            conn = self._connect()
            try:
                with conn:
                    conn.execute("DELETE FROM exams WHERE id = ?", (exam_id,))
            finally:
                conn.close()

    def migrate_from_json_if_empty(self, json_path: Path, bak_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
        """Nếu SQLite rỗng, tự động nhập dữ liệu từ file JSON cũ (giữ nguyên JSON làm backup)."""
        existing = self.load_all()
        if existing is not None:
            return existing

        for p in (json_path, bak_path):
            if p is None or not p.exists() or p.stat().st_size == 0:
                continue
            try:
                with open(p, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if not isinstance(raw, dict):
                    continue
                if "exams" in raw and isinstance(raw["exams"], dict) and raw["exams"]:
                    self.save_full_state(raw)
                    return self.load_all()
                elif "exam_info" in raw:
                    old_id = "exam_legacy"
                    migrated = {
                        "active_exam_id": old_id,
                        "exams": {
                            old_id: {
                                "id": old_id,
                                "exam_info": raw.get("exam_info", {}),
                                "exam_data": raw.get("exam_data"),
                                "submissions": raw.get("submissions", {}),
                                "created_at": "04/11/2026",
                            }
                        },
                    }
                    self.save_full_state(migrated)
                    return self.load_all()
            except Exception as e:
                print(f"[!] Lỗi migrate từ {p}: {e}")
        return None
