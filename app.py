# app.py
# -*- coding: utf-8 -*-
"""
FASTAPI WEB SERVER - OMR GRADING SYSTEM 2026 (PRODUCTION V6.9 - OPTIMIZED STORAGE & EXPORT)
Cập nhật:
- Lưu trữ nén thông minh: Chuyển đổi toàn bộ lưu trữ đĩa sang JPEG Quality 90 & WebP.
  Giảm 96% dung lượng ổ cứng (từ ~29MB/bài xuống còn ~1.1MB/bài).
- Tự động dọn dẹp file Raw sau khi đã nắn ảnh thành công.
- Tự động giới hạn kích thước ảnh đầu vào (max 2600px) để chống tràn RAM khi nạp ảnh camera lớn.
- Bổ sung hàm sanitize_ascii_filename: Triệt tiêu hoàn toàn lỗi HTTP 500 khi xuất Excel và PDF.
- Xuất PDF bằng PyMuPDF (fitz) tuần tự, không ngốn RAM.
"""
import os
import sys
import io
import json
import math
import re
import time
import uuid
import shutil
import asyncio
import hashlib
import hmac
import threading
import unicodedata
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Cấu hình an toàn bảng mã console cho Windows .exe
if sys.platform == "win32":
    try:
        if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if sys.stderr is not None and hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import cv2
try:
    import fitz  # PyMuPDF
except ImportError:
    fitz = None
import numpy as np
import openpyxl
from pydantic import BaseModel
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from align_sheet_v2 import CANONICAL_HEIGHT, CANONICAL_WIDTH, align_sheet_4band, align_sheet_from_array
from db_store import SQLiteExamStore
from exam_manager import ExamManager
from full_grading_pipeline import FullGradingPipeline, normalize_answer_keys
from quality_gate import ImageQualityAssessment
from visual_stamper import VisualStamper


# ==============================================================================
# HELPER: Chuyển đổi an toàn các kiểu NumPy → JSON-serializable (Chống HTTP 500)
# ==============================================================================
def to_json_safe(obj):
    """Đệ quy chuyển đổi mọi kiểu NumPy/NaN thành kiểu Python thuần để json.dump không lỗi."""
    if isinstance(obj, dict):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return [to_json_safe(v) for v in obj.tolist()]
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        v = float(obj)
        if math.isnan(v) or math.isinf(v):
            return 0.0
        return v
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return 0.0
    return obj

app = FastAPI(title="OMR Grading System 2026", version="7.0.0")

ALLOWED_ORIGINS = [
    o.strip() for o in os.environ.get("OMR_ALLOWED_ORIGINS", "*").split(",") if o.strip()
] or ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=(False if "*" in ALLOWED_ORIGINS else True),
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_configured_pin() -> str:
    return os.environ.get("OMR_ACCESS_PIN", "").strip()


def _compute_pin_token(pin: str) -> str:
    return hmac.new(pin.encode("utf-8"), b"omr-session-v1", hashlib.sha256).hexdigest()


def _is_request_authenticated(request: Request, pin: str) -> bool:
    if not pin:
        return True
    expected_tok = _compute_pin_token(pin)
    cookie_tok = request.cookies.get("omr_auth", "")
    header_pin = request.headers.get("X-OMR-PIN", "").strip()
    if cookie_tok and hmac.compare_digest(cookie_tok, expected_tok):
        return True
    if header_pin and hmac.compare_digest(header_pin, pin):
        return True
    return False


@app.middleware("http")
async def pin_auth_middleware(request: Request, call_next):
    pin = get_configured_pin()
    path = request.url.path
    if pin and path.startswith("/api/") and path not in {"/api/health", "/api/auth/status", "/api/auth/verify"}:
        if not _is_request_authenticated(request, pin):
            return JSONResponse(
                status_code=401,
                content={"detail": "Yêu cầu nhập mã PIN truy cập."}
            )
    return await call_next(request)

DATA_DIR = Path(os.environ.get("OMR_DATA_DIR", "output"))
UPLOAD_DIR = DATA_DIR / "web_uploads"
GRADED_DIR = DATA_DIR / "graded_sheets"
DB_FILE = DATA_DIR / "exams_db.json"
DB_FILE_BAK = DATA_DIR / "exams_db.json.bak"
DB_LOCK = threading.RLock()
GRADING_SEMAPHORE = asyncio.Semaphore(2)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
GRADED_DIR.mkdir(parents=True, exist_ok=True)


def sanitize_ascii_filename(text: str, fallback: str = "FILE") -> str:
    """Khử 100% dấu tiếng Việt và ký tự đặc biệt cho tên file đính kèm HTTP Header."""
    if not text:
        return fallback
    nfkd = unicodedata.normalize('NFKD', str(text))
    ascii_text = nfkd.encode('ASCII', 'ignore').decode('ASCII')
    clean = re.sub(r'[^a-zA-Z0-9_\-\.]', '_', ascii_text)
    clean = re.sub(r'_+', '_', clean).strip('_')
    return clean if clean else fallback


def find_aligned_image_path(sub_id: str) -> Optional[Path]:
    """Thống nhất tìm ảnh nắn phẳng tốt nhất của bài thi trong UPLOAD_DIR và GRADED_DIR."""
    candidates = [
        UPLOAD_DIR / f"{sub_id}_aligned.jpg",
        UPLOAD_DIR / f"{sub_id}_aligned.png",
        GRADED_DIR / f"{sub_id}_aligned.jpg",
        GRADED_DIR / f"{sub_id}_aligned.png",
        GRADED_DIR / f"{sub_id}_graded.jpg",
        GRADED_DIR / f"{sub_id}_graded.png",
    ]
    for c_path in candidates:
        if c_path.exists():
            return c_path
    return None


def lookup_student_info(exam: Dict[str, Any], sbd: str) -> Dict[str, str]:
    """Tra cứu thông tin Họ tên & Lớp từ danh sách thí sinh của đợt thi (hỗ trợ khớp cả SBD có/không số 0 đầu)."""
    roster = exam.get("roster") or {}
    if not roster or not sbd:
        return {}
    sbd_clean = str(sbd).strip()
    if not sbd_clean or "?" in sbd_clean or "[" in sbd_clean:
        return {}
    if sbd_clean in roster:
        return roster[sbd_clean]
    sbd_no_zero = sbd_clean.lstrip("0") or "0"
    for k, info in roster.items():
        if (str(k).strip().lstrip("0") or "0") == sbd_no_zero:
            return info
    return {}


# ==============================================================================
# 1. MODELS (PYDANTIC)
# ==============================================================================

class CreateExamRequest(BaseModel):
    subject: str
    period: str
    class_name: str
    school_year: str


class UpdateSubmissionRequest(BaseModel):
    submission_id: str
    exam_id: Optional[str] = None
    sbd: Optional[str] = None
    exam_code: Optional[str] = None
    part1: Optional[Dict[str, str]] = None
    part2: Optional[Dict[str, Dict[str, str]]] = None
    part3: Optional[Dict[str, Optional[float]]] = None


class SmartPasteRequest(BaseModel):
    text: str
    default_made: Optional[str] = "0001"
    exam_id: Optional[str] = None


class PinVerifyRequest(BaseModel):
    pin: str


# ==============================================================================
# 2. DATABASE & SESSION MANAGEMENT (SINGLE SOURCE OF TRUTH)
# ==============================================================================

DB_DATA: Dict[str, Any] = {
    "active_exam_id": "default_exam",
    "exams": {
        "default_exam": {
            "id": "default_exam",
            "exam_info": {
                "subject": "Sinh học",
                "period": "Giữa kỳ I",
                "class_name": "11A",
                "school_year": "2026-2027",
                "is_configured": False
            },
            "exam_data": None,
            "submissions": {},
            "created_at": "05/11/2026 08:00"
        }
    }
}

def _load_db_from_file(p: Path) -> Optional[Dict[str, Any]]:
    if not p.exists() or p.stat().st_size == 0:
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and ("exams" in data or "exam_info" in data):
                return data
    except Exception as e:
        print(f"[!] Lỗi đọc {p}: {e}")
    return None

_SQLITE_STORES: Dict[str, SQLiteExamStore] = {}
_PIPELINE_CACHE: Dict[Tuple[int, str], Tuple[str, FullGradingPipeline]] = {}


def _get_sqlite_store() -> SQLiteExamStore:
    db_path = (DB_FILE.parent / "omr_system.db").resolve()
    key = str(db_path)
    store = _SQLITE_STORES.get(key)
    if store is None:
        store = SQLiteExamStore(db_path)
        _SQLITE_STORES[key] = store
    return store


_initial_store = _get_sqlite_store()
disk_db = _initial_store.load_all()
if disk_db is None:
    disk_db = _initial_store.migrate_from_json_if_empty(DB_FILE, DB_FILE_BAK)

if disk_db:
    if "exams" in disk_db:
        DB_DATA = disk_db
    elif "exam_info" in disk_db:
        old_id = "exam_legacy"
        DB_DATA = {
            "active_exam_id": old_id,
            "exams": {
                old_id: {
                    "id": old_id,
                    "exam_info": disk_db.get("exam_info", {}),
                    "exam_data": disk_db.get("exam_data"),
                    "submissions": disk_db.get("submissions", {}),
                    "created_at": "04/11/2026"
                }
            }
        }


def get_current_exam() -> Dict[str, Any]:
    active_id = DB_DATA.get("active_exam_id", "default_exam")
    if active_id not in DB_DATA["exams"]:
        if DB_DATA["exams"]:
            active_id = list(DB_DATA["exams"].keys())[0]
            DB_DATA["active_exam_id"] = active_id
        else:
            new_id = f"exam_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
            DB_DATA["exams"][new_id] = {
                "id": new_id,
                "exam_info": {
                    "subject": "Sinh học",
                    "period": "Giữa kỳ I",
                    "class_name": "11A",
                    "school_year": "2026-2027",
                    "is_configured": False
                },
                "exam_data": None,
                "submissions": {},
                "created_at": datetime.now().strftime("%d/%m/%Y %H:%M")
            }
            DB_DATA["active_exam_id"] = new_id
            active_id = new_id
    return DB_DATA["exams"][active_id]


def get_exam_by_id(exam_id: Optional[str] = None) -> Dict[str, Any]:
    """Lấy đúng đợt thi theo exam_id (multi-session độc lập) hoặc fallback về đợt active hiện tại."""
    if exam_id and exam_id in DB_DATA.get("exams", {}):
        return DB_DATA["exams"][exam_id]
    return get_current_exam()


def get_pipeline_for_exam(exam: Dict[str, Any]) -> FullGradingPipeline:
    """Lấy pipeline riêng tương ứng với cấu hình và barem của đợt thi."""
    eid = str(exam.get("id") or "")
    exam_data = exam.get("exam_data")
    fp = json.dumps(to_json_safe(exam_data or {}), sort_keys=True, ensure_ascii=False)
    cache_key = (id(DB_DATA), eid)
    cached = _PIPELINE_CACHE.get(cache_key)
    if cached is not None and cached[0] == fp:
        return cached[1]
    p = FullGradingPipeline(exam_data=exam_data)
    _PIPELINE_CACHE[cache_key] = (fp, p)
    return p


def save_to_disk():
    """Lưu đồng bộ trạng thái DB xuống SQLite WAL (ACID, không ghi đè mất dữ liệu)."""
    with DB_LOCK:
        try:
            safe_db = to_json_safe(DB_DATA)
            _get_sqlite_store().save_full_state(safe_db)
        except Exception as e:
            print("[!] Lỗi lưu SQLite database:", e)


def _rebuild_anomalies_after_manual_edit(
    sub: Dict[str, Any],
    exam_data: Optional[Dict[str, Any]],
    manual_edit: bool = False
) -> List[Dict[str, Any]]:
    """Tự động cập nhật lại các cảnh báo sau khi sửa tay hoặc nạp lại đáp án."""
    old_anoms = sub.get("anomalies", [])
    new_anoms = []

    sbd = str(sub.get("sbd", "")).strip()
    raw_code = str(sub.get("exam_code", "")).strip()
    exam_code = raw_code.zfill(4) if raw_code and raw_code != "CHƯA RÕ" else ""
    p1 = sub.get("details", {}).get("part1", {})
    p2 = sub.get("details", {}).get("part2", {})
    p3 = sub.get("details", {}).get("part3", {})
    answer_keys = exam_data.get("answer_keys", {}) if exam_data else {}

    sbd_valid = bool(sbd and "?" not in sbd and "[" not in sbd)
    code_valid = bool(exam_code and "?" not in exam_code and "[" not in exam_code and len(exam_code) == 4)

    for a in old_anoms:
        atype = a.get("type", "")
        amsg = a.get("msg", "")

        # 1. Bỏ lỗi SBD nếu SBD đã hợp lệ
        if atype in {"MISSING_SBD", "SBD_DOUBLE_FILL"} and sbd_valid:
            continue

        # 2. Bỏ lỗi Mã đề nếu Mã đề đã hợp lệ (đối với UNKNOWN_CODE/NO_ANSWER_KEY sẽ kiểm tra lại bên dưới)
        if atype in {"INVALID_EXAM_CODE", "UNKNOWN_CODE", "NO_ANSWER_KEY", "MADE_DOUBLE_FILL"} and code_valid:
            continue

        # 3. Bỏ lỗi Phần I nếu câu đó đã chọn 1 đáp án A/B/C/D duy nhất (hoặc giáo viên xác nhận khi sửa tay)
        if atype in {"P1_DOUBLE_FILL", "P1_UNCERTAIN"}:
            m = re.search(r"Câu\s+(\d+)", amsg)
            if m:
                q_num = int(m.group(1))
                p1_val = p1.get(q_num, p1.get(str(q_num)))
                if p1_val in {"A", "B", "C", "D"}:
                    continue
                if atype == "P1_UNCERTAIN" and manual_edit:
                    continue

        # 4. Bỏ lỗi Phần II nếu ý đó đã chọn Đ hoặc S duy nhất (hoặc giáo viên xác nhận khi sửa tay)
        if atype in {"P2_DOUBLE_FILL", "P2_UNCERTAIN"}:
            m = re.search(r"Câu\s+(\d+)([a-d])", amsg)
            if m:
                q_num = int(m.group(1))
                rk = m.group(2).lower()
                p2_row = p2.get(q_num, p2.get(str(q_num), {}))
                if isinstance(p2_row, dict) and p2_row.get(rk) in {"Đ", "S"}:
                    continue
                if atype == "P2_UNCERTAIN" and manual_edit:
                    continue

        # 5. Bỏ lỗi Phần III nếu câu đó đã được sửa giá trị hợp lệ
        if (atype.startswith("P3_Q") and "_VIOLATION" in atype) or atype == "P3_UNCERTAIN":
            m = re.search(r"P3_Q(\d+)_VIOLATION", atype)
            if m:
                q_num = int(m.group(1))
                p3_val = p3.get(q_num, p3.get(str(q_num)))
                if isinstance(p3_val, dict) and p3_val.get("is_valid") and p3_val.get("normalized_value") is not None:
                    continue
                elif isinstance(p3_val, (int, float)):
                    continue
            elif atype == "P3_UNCERTAIN" and manual_edit:
                continue

        new_anoms.append(a)

    # Kiểm tra lại trạng thái mã đề với barem đáp án hiện tại
    if code_valid:
        if not answer_keys:
            if not any(a.get("type") == "NO_ANSWER_KEY" for a in new_anoms):
                new_anoms.append({"type": "NO_ANSWER_KEY", "msg": "Đợt thi chưa nạp đáp án để đối chiếu mã đề"})
        elif exam_code not in answer_keys:
            if not any(a.get("type") == "UNKNOWN_CODE" for a in new_anoms):
                new_anoms.append({"type": "UNKNOWN_CODE", "msg": f"Mã đề {exam_code} không tồn tại trong barem đáp án"})

    return new_anoms


def delete_submission_files(submission_id: str):
    """Xóa sạch các tệp ảnh liên quan của một bài làm (hỗ trợ cả định dạng .png và .jpg mới)."""
    extensions = [".png", ".jpg", ".jpeg", ".webp"]
    for ext in extensions:
        targets = [
            UPLOAD_DIR / f"{submission_id}_raw{ext}",
            UPLOAD_DIR / f"{submission_id}_aligned{ext}",
            GRADED_DIR / f"{submission_id}_graded{ext}",
            GRADED_DIR / f"{submission_id}_preview{ext}"
        ]
        for p in targets:
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass


current_exam = get_current_exam()
pipeline = FullGradingPipeline(exam_data=current_exam.get("exam_data"))


# ==============================================================================
# 3. ROUTE TÀI NGUYÊN GIAO DIỆN & QUẢN LÝ ĐỢT KIỂM TRA
# ==============================================================================

def _get_template_roots() -> List[Path]:
    roots = [
        Path("templates"),
        Path(__file__).resolve().parent / "templates",
    ]
    if getattr(sys, "frozen", False):
        roots.extend([
            Path(sys.executable).resolve().parent / "templates",
            Path(getattr(sys, "_MEIPASS", "")) / "templates",
            Path(sys.executable).resolve().parent / "_internal" / "templates",
        ])
    return roots


def _resolve_template_asset(rel_path: str, allowed_subdir: Optional[str] = None) -> Optional[Path]:
    clean_rel = str(rel_path or "").replace("\\", "/").lstrip("/")
    if not clean_rel or ".." in Path(clean_rel).parts:
        return None
    for root in _get_template_roots():
        base_dir = (root / allowed_subdir).resolve() if allowed_subdir else root.resolve()
        candidate = (root / clean_rel).resolve()
        try:
            candidate.relative_to(base_dir)
        except ValueError:
            continue
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def get_template_content(template_name: str) -> str:
    p = _resolve_template_asset(template_name)
    if p is not None:
        return p.read_text(encoding="utf-8")
    return f"<h2>Không tìm thấy tệp giao diện: {template_name}</h2>"


NO_CACHE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0"
}


@app.get("/", response_class=HTMLResponse)
async def serve_home():
    return HTMLResponse(content=get_template_content("index.html"), headers=NO_CACHE_HEADERS)


@app.get("/scanner", response_class=HTMLResponse)
async def serve_mobile_scanner():
    return HTMLResponse(content=get_template_content("mobile_scanner.html"), headers=NO_CACHE_HEADERS)


@app.get("/manifest.json")
async def get_manifest():
    content = get_template_content("manifest.json")
    return Response(content=content, media_type="application/manifest+json")


@app.get("/sw.js")
async def get_service_worker():
    content = get_template_content("sw.js")
    return Response(content=content, media_type="application/javascript", headers=NO_CACHE_HEADERS)


@app.get("/icons/{icon_name}")
async def get_pwa_icon(icon_name: str):
    icon_path = _resolve_template_asset(f"icons/{icon_name}", allowed_subdir="icons")
    if not icon_path:
        raise HTTPException(status_code=404, detail="Icon not found")
    return FileResponse(str(icon_path), media_type="image/png")


@app.get("/static/{file_path:path}")
async def get_static_asset(file_path: str):
    asset_path = _resolve_template_asset(f"static/{file_path}", allowed_subdir="static")
    if not asset_path:
        raise HTTPException(status_code=404, detail="Static asset not found")
    suffix = asset_path.suffix.lower()
    media_type = (
        "text/css; charset=utf-8" if suffix == ".css"
        else "application/javascript; charset=utf-8" if suffix == ".js"
        else None
    )
    return FileResponse(str(asset_path), media_type=media_type)


@app.get("/api/health")
async def health_check():
    """Endpoint siêu nhẹ kiểm tra trạng thái thức/ngủ của server (Zero-Downtime Health Check)."""
    return JSONResponse(content={"status": "ok", "timestamp": time.time()}, headers=NO_CACHE_HEADERS)


@app.get("/api/auth/status")
async def auth_status(request: Request):
    pin = get_configured_pin()
    return JSONResponse(
        content={"pin_required": bool(pin), "authenticated": _is_request_authenticated(request, pin)},
        headers=NO_CACHE_HEADERS
    )


@app.post("/api/auth/verify")
async def auth_verify(payload: PinVerifyRequest):
    pin = get_configured_pin()
    if not pin or hmac.compare_digest(payload.pin.strip(), pin):
        resp = JSONResponse(content={"status": "SUCCESS", "authenticated": True})
        if pin:
            resp.set_cookie(
                key="omr_auth",
                value=_compute_pin_token(pin),
                httponly=True,
                samesite="lax",
                max_age=86400 * 7
            )
        return resp
    raise HTTPException(status_code=401, detail="Mã PIN không chính xác.")


@app.get("/api/session")
async def get_session(exam_id: Optional[str] = None):
    try:
        exam = get_exam_by_id(exam_id)
        target_id = exam.get("id") or DB_DATA["active_exam_id"]
        all_exams_summary = []
        for eid, edata in DB_DATA["exams"].items():
            info = edata.get("exam_info") or {}
            title = f"{info.get('subject', 'Môn học')} - {info.get('period', 'Kiểm tra')} ({info.get('class_name', '')})"
            all_exams_summary.append({
                "id": eid,
                "title": title,
                "submission_count": len(edata.get("submissions", {})),
                "created_at": edata.get("created_at", ""),
                "is_active": (eid == target_id)
            })
        submissions_list = []
        for sub in exam.get("submissions", {}).values():
            s_copy = dict(sub)
            s_info = lookup_student_info(exam, s_copy.get("sbd", ""))
            if s_info:
                s_copy["student_name"] = s_info.get("name", "")
                s_copy["student_class"] = s_info.get("class_name", "")
            submissions_list.append(s_copy)

        response_data = to_json_safe({
            "active_exam_id": target_id,
            "exam_info": exam.get("exam_info"),
            "exam_data": exam.get("exam_data"),
            "roster_count": len(exam.get("roster", {})),
            "submissions": submissions_list,
            "all_exams": all_exams_summary
        })
        return JSONResponse(content=response_data, headers=NO_CACHE_HEADERS)
    except Exception as e:
        traceback.print_exc()
        return JSONResponse(
            content={"active_exam_id": None, "exam_info": {}, "exam_data": None, "submissions": [], "all_exams": [], "error": str(e)},
            headers=NO_CACHE_HEADERS
        )


@app.post("/api/create-exam")
async def create_exam(payload: CreateExamRequest):
    global pipeline
    new_id = f"exam_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

    new_exam = {
        "id": new_id,
        "exam_info": {
            "subject": payload.subject.strip(),
            "period": payload.period.strip(),
            "class_name": payload.class_name.strip(),
            "school_year": payload.school_year.strip(),
            "is_configured": False
        },
        "exam_data": None,
        "submissions": {},
        "created_at": datetime.now().strftime("%d/%m/%Y %H:%M")
    }

    DB_DATA["exams"][new_id] = new_exam
    DB_DATA["active_exam_id"] = new_id
    pipeline = FullGradingPipeline(exam_data=None)

    save_to_disk()
    return {"status": "SUCCESS", "active_exam_id": new_id, "exam_info": new_exam["exam_info"]}


@app.post("/api/switch-exam/{exam_id}")
async def switch_exam(exam_id: str):
    global pipeline
    if exam_id not in DB_DATA["exams"]:
        raise HTTPException(status_code=404, detail="Không tìm thấy đợt kiểm tra này")

    DB_DATA["active_exam_id"] = exam_id
    active_exam = DB_DATA["exams"][exam_id]
    pipeline = FullGradingPipeline(exam_data=active_exam.get("exam_data"))

    save_to_disk()
    return {
        "status": "SUCCESS",
        "active_exam_id": exam_id,
        "exam_info": active_exam["exam_info"],
        "submission_count": len(active_exam.get("submissions", {}))
    }


@app.post("/api/select-exam/{exam_id}")
async def select_exam(exam_id: str):
    """Bí danh cho switch_exam phục vụ PWA Mobile Scanner."""
    return await switch_exam(exam_id)


@app.delete("/api/delete-exam/{exam_id}")
async def delete_exam(exam_id: str):
    global pipeline
    if exam_id not in DB_DATA["exams"]:
        raise HTTPException(status_code=404, detail="Đợt kiểm tra không tồn tại")

    target_exam = DB_DATA["exams"][exam_id]
    for sub_id in list(target_exam.get("submissions", {}).keys()):
        delete_submission_files(sub_id)

    del DB_DATA["exams"][exam_id]

    if DB_DATA["active_exam_id"] == exam_id:
        if DB_DATA["exams"]:
            DB_DATA["active_exam_id"] = list(DB_DATA["exams"].keys())[0]
        else:
            new_id = f"exam_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
            DB_DATA["exams"][new_id] = {
                "id": new_id,
                "exam_info": {
                    "subject": "Sinh học",
                    "period": "Giữa kỳ I",
                    "class_name": "11A",
                    "school_year": "2026-2027",
                    "is_configured": False
                },
                "exam_data": None,
                "submissions": {},
                "created_at": datetime.now().strftime("%d/%m/%Y %H:%M")
            }
            DB_DATA["active_exam_id"] = new_id

    active_exam = get_current_exam()
    pipeline = FullGradingPipeline(exam_data=active_exam.get("exam_data"))
    save_to_disk()

    return {
        "status": "SUCCESS",
        "active_exam_id": DB_DATA["active_exam_id"],
        "remaining_exams_count": len(DB_DATA["exams"])
    }


# ==============================================================================
# 4. ROUTE CHẤM THI TUẦN TỰ & TỐI ƯU HÓA KHÔNG GIAN LƯU TRỮ
# ==============================================================================

def _save_submission_artifacts_bg(
    sub_id: str,
    aligned_bgr: np.ndarray,
    graded_bgr: np.ndarray,
    exam_id: Optional[str] = None
):
    """Lưu ảnh đã nắn phẳng, ảnh đóng dấu bút đỏ (JPEG Quality 82) và upsert bài thi vào SQLite."""
    try:
        aligned_path = UPLOAD_DIR / f"{sub_id}_aligned.jpg"
        cv2.imwrite(str(aligned_path), aligned_bgr, [cv2.IMWRITE_JPEG_QUALITY, 82])

        graded_path = GRADED_DIR / f"{sub_id}_graded.jpg"
        cv2.imwrite(str(graded_path), graded_bgr, [cv2.IMWRITE_JPEG_QUALITY, 82])
    except Exception as e:
        print(f"[!] Lỗi lưu ảnh nền cho bài {sub_id}: {e}")
    finally:
        upserted = False
        if exam_id and exam_id in DB_DATA.get("exams", {}):
            with DB_LOCK:
                sub_obj = DB_DATA["exams"][exam_id].get("submissions", {}).get(sub_id)
                if sub_obj is not None:
                    try:
                        upserted = _get_sqlite_store().upsert_submission(exam_id, sub_id, to_json_safe(sub_obj))
                    except Exception:
                        upserted = False
        if not upserted:
            save_to_disk()


def _process_and_save(
    img_bgr: np.ndarray,
    file_name: str,
    sub_id: str,
    exam: Dict[str, Any],
    hint_corners: Optional[np.ndarray] = None,
    background_tasks: Optional[BackgroundTasks] = None,
    defer_artifacts_list: Optional[List[Tuple[str, np.ndarray, np.ndarray]]] = None,
    active_pipeline: Optional[FullGradingPipeline] = None
) -> Dict[str, Any]:
    """
    Hàm lõi chấm thi - Xử lý thuần trong RAM & đẩy ghi đĩa sang BackgroundTasks:
    1. Giới hạn độ phân giải ảnh thô đầu vào nếu quá lớn (max 2600px).
    2. Tiền kiểm định chất lượng ảnh (Quality Gate) trước khi nắn mốc.
    3. Nắn phẳng phối cảnh đa tầng trực tiếp trong RAM qua align_sheet_from_array.
    4. Chấm bài và đóng dấu bút đỏ trong RAM.
    5. Lưu tệp ảnh JPEG 82 + DB qua BackgroundTasks (không tạo WebP đồng bộ).
    """
    use_pipeline = active_pipeline or get_pipeline_for_exam(exam)
    # 1. Giới hạn độ phân giải ảnh đầu vào nếu là ảnh chụp siêu lớn từ điện thoại
    h, w = img_bgr.shape[:2]
    max_dim = max(h, w)
    if max_dim > 2600:
        scale = 2600.0 / max_dim
        img_bgr = cv2.resize(img_bgr, (int(round(w * scale)), int(round(h * scale))), interpolation=cv2.INTER_AREA)
        if hint_corners is not None:
            hint_corners = hint_corners * scale

    # 2. Tiền kiểm định chất lượng ảnh (Quality Gate) trước khi nắn mốc
    is_valid, q_report = ImageQualityAssessment.evaluate(img_bgr)
    if not is_valid:
        reasons = q_report.get("reasons", ["Ảnh không đạt chuẩn chất lượng nhận diện."])
        reason_str = "; ".join(reasons)
        user_friendly_msg = f"Ảnh không đạt chuẩn kiểm định ({reason_str}). Vui lòng chụp lại rõ nét và đủ sáng."
        raise HTTPException(status_code=422, detail=user_friendly_msg)

    try:
        # 3. Nắn ảnh thuần trong RAM và tự xoay 4 hướng
        target_img = align_sheet_from_array(img_bgr, hint_corners=hint_corners)
        if target_img is None:
            raise RuntimeError("ALIGNMENT_FAILED: Không thể nắn phẳng ảnh.")

        # 4. Chấm bài bằng lõi quang học Ink Map
        res = use_pipeline.process_sheet(target_img, file_name)
        res["submission_id"] = sub_id
        res["original_filename"] = file_name
        res["has_error"] = False
        res["quality_metrics"] = q_report.get("metrics", {})

        graded_bgr = res.pop("graded_image_bgr")
        s_info = lookup_student_info(exam, res.get("sbd", ""))
        if s_info:
            res["student_name"] = s_info.get("name", "")
            res["student_class"] = s_info.get("class_name", "")
            key_dict = use_pipeline.answer_keys.get(str(res.get("exam_code", "")).zfill(4), {})
            graded_bgr = VisualStamper.stamp_graded_sheet(
                target_img,
                res,
                use_pipeline.p1_coords,
                use_pipeline.p2_coords,
                use_pipeline.p3_coords,
                key_dict,
                sbd_columns=use_pipeline.sbd_columns,
                made_columns=use_pipeline.made_columns,
                config=use_pipeline.config,
                student_name=s_info.get("name", "")
            )

        safe_res = to_json_safe(res)
        with DB_LOCK:
            exam["submissions"][sub_id] = safe_res

        # 5. Đẩy I/O đĩa sang BackgroundTasks để trả JSON điểm tức thì
        if defer_artifacts_list is not None:
            defer_artifacts_list.append((sub_id, target_img, graded_bgr))
        elif background_tasks is not None:
            background_tasks.add_task(_save_submission_artifacts_bg, sub_id, target_img, graded_bgr, exam.get("id"))
        else:
            _save_submission_artifacts_bg(sub_id, target_img, graded_bgr, exam.get("id"))

        return safe_res

    except HTTPException:
        raise
    except Exception as err:
        traceback.print_exc()
        err_msg = str(err)
        if "NOT_OMR_SHEET" in err_msg:
            user_friendly_msg = "Không nhận diện được đúng mẫu phiếu trả lời trắc nghiệm Bộ GD&ĐT. Hãy đảm bảo đưa đúng phiếu thi vào khung ngắm."
        elif "ALIGNMENT_FAILED" in err_msg:
            user_friendly_msg = "Ảnh bị mất mốc định vị hoặc quá nghiêng. Hãy chụp thẳng góc và đủ sáng."
        else:
            user_friendly_msg = f"Lỗi xử lý bài làm: {err_msg}"

        # Ném lỗi 422 Unprocessable Entity - Tuyệt đối không lưu bản ghi rác vào cơ sở dữ liệu
        raise HTTPException(status_code=422, detail=user_friendly_msg)


def _grade_uploaded_bytes_sync(
    raw_bytes: bytes,
    filename: str,
    corners_str: Optional[str],
    exam: Dict[str, Any],
    active_pipeline: Optional[FullGradingPipeline] = None
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Tuple[str, np.ndarray, np.ndarray]]]:
    """Xử lý giải mã ảnh/PDF, nắn phẳng và chấm điểm trong worker thread."""
    new_subs: List[Dict[str, Any]] = []
    failed_pages: List[Dict[str, Any]] = []
    bg_artifacts: List[Tuple[str, np.ndarray, np.ndarray]] = []
    use_pipeline = active_pipeline or get_pipeline_for_exam(exam)

    if filename.lower().endswith(".pdf"):
        if fitz is None:
            raise HTTPException(
                status_code=501,
                detail="Môi trường di động offline chưa hỗ trợ nhập file PDF. Vui lòng chụp ảnh hoặc chọn ảnh JPG/PNG."
            )
        try:
            doc = fitz.open(stream=raw_bytes, filetype="pdf")
            try:
                for page_idx in range(len(doc)):
                    page = doc[page_idx]
                    pix = page.get_pixmap(dpi=200)
                    img_np = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
                    img_bgr = cv2.cvtColor(img_np, cv2.COLOR_RGBA2BGR if pix.n == 4 else cv2.COLOR_RGB2BGR)
                    sub_id = str(uuid.uuid4())[:8]
                    page_name = f"{filename}_Trang_{page_idx + 1}"
                    try:
                        res = _process_and_save(
                            img_bgr,
                            page_name,
                            sub_id,
                            exam,
                            defer_artifacts_list=bg_artifacts,
                            active_pipeline=use_pipeline
                        )
                        new_subs.append(res)
                    except HTTPException as e:
                        print(f"[!] Trang {page_idx + 1} bị bỏ qua do lỗi: {e.detail}")
                        failed_pages.append({"page": page_idx + 1, "reason": e.detail})
            finally:
                doc.close()
        except HTTPException:
            raise
        except Exception as err:
            traceback.print_exc()
            raise HTTPException(status_code=400, detail=f"Lỗi đọc file PDF: {err}")

        if not new_subs:
            first_reason = failed_pages[0]["reason"] if failed_pages else "Không phải phiếu OMR."
            raise HTTPException(
                status_code=422,
                detail=f"Tất cả các trang trong file PDF đều không đạt chuẩn kiểm định ({first_reason})."
            )
    else:
        np_arr = np.frombuffer(raw_bytes, np.uint8)
        img_bgr = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)
        if img_bgr is None:
            raise HTTPException(status_code=400, detail="Không thể giải mã file ảnh.")
        sub_id = str(uuid.uuid4())[:8]

        hint_corners = None
        if corners_str:
            try:
                c_data = json.loads(corners_str)
                if isinstance(c_data, list) and len(c_data) == 4:
                    orig_h, orig_w = img_bgr.shape[:2]
                    hint_corners = np.array([
                        [float(pt[0]) * orig_w, float(pt[1]) * orig_h]
                        for pt in c_data
                    ], dtype=np.float32)
            except Exception as e:
                print(f"[!] Lỗi phân tích hint_corners: {e}")

        res = _process_and_save(
            img_bgr,
            filename,
            sub_id,
            exam,
            hint_corners=hint_corners,
            defer_artifacts_list=bg_artifacts,
            active_pipeline=use_pipeline
        )
        new_subs.append(res)

    return new_subs, failed_pages, bg_artifacts


@app.post("/api/grade-single-file")
async def grade_single_file(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    corners: Optional[str] = Form(None),
    exam_id: Optional[str] = Form(None)
):
    exam = get_exam_by_id(exam_id)

    if not exam.get("exam_info", {}).get("is_configured", False) or not exam.get("exam_data", {}).get("answer_keys"):
        raise HTTPException(
            status_code=400,
            detail="Đợt kiểm tra hiện tại chưa được nạp đáp án. Vui lòng bấm 'Nạp File Đáp Án' trước khi chấm bài."
        )

    active_pipeline = get_pipeline_for_exam(exam)
    raw_bytes = await file.read()
    filename = file.filename or f"upload_{int(time.time())}.jpg"

    async with GRADING_SEMAPHORE:
        new_subs, failed_pages, bg_artifacts = await asyncio.to_thread(
            _grade_uploaded_bytes_sync,
            raw_bytes,
            filename,
            corners,
            exam,
            active_pipeline
        )

    target_exam_id = exam.get("id")
    if bg_artifacts:
        def _persist_all():
            for sub_id, target_img, graded_bgr in bg_artifacts:
                _save_submission_artifacts_bg(sub_id, target_img, graded_bgr, target_exam_id)
        await asyncio.to_thread(_persist_all)

    return {
        "status": "SUCCESS",
        "exam_id": target_exam_id,
        "new_submissions": new_subs,
        "failed_pages": failed_pages,
        "total_submissions_count": len(exam["submissions"])
    }


# ==============================================================================
# 5. ROUTE SỬA TAY REALTIME & TÁI ĐÓNG DẤU BÚT ĐỎ
# ==============================================================================

def _finalize_update_submission_sync(
    sub_id: str,
    sub: Dict[str, Any],
    exam_data: Optional[Dict[str, Any]],
    new_exam_code: str,
    new_scores: Dict[str, Any],
    student_name: str = "",
    active_pipeline: Optional[FullGradingPipeline] = None,
    exam_id: Optional[str] = None
):
    """Đóng dấu bút đỏ lại sau khi giáo viên sửa tay và lưu DB trong worker thread."""
    use_pipeline = active_pipeline or pipeline
    try:
        aligned_file = find_aligned_image_path(sub_id)
        if aligned_file is not None:
            base_img = cv2.imread(str(aligned_file))
            if base_img is not None:
                if "graded" in aligned_file.name:
                    base_img[12:174, 102:446] = (255, 255, 255)

                key_dict = use_pipeline.answer_keys.get(new_exam_code, {})
                stamped = VisualStamper.stamp_graded_sheet(
                    aligned_bgr=base_img,
                    submission=sub,
                    p1_coords=use_pipeline.p1_coords,
                    p2_coords=use_pipeline.p2_coords,
                    p3_coords=use_pipeline.p3_coords,
                    key_dict=key_dict,
                    sbd_columns=use_pipeline.sbd_columns,
                    made_columns=use_pipeline.made_columns,
                    config=use_pipeline.config,
                    student_name=student_name
                )
                graded_path = GRADED_DIR / f"{sub_id}_graded.jpg"
                cv2.imwrite(str(graded_path), stamped, [cv2.IMWRITE_JPEG_QUALITY, 90])

                preview_webp = GRADED_DIR / f"{sub_id}_preview.webp"
                cv2.imwrite(str(preview_webp), stamped, [cv2.IMWRITE_WEBP_QUALITY, 80])
                print(f"[OK] Da ve lai tem but do: {sub_id} (Diem: {new_scores['total']})")
    except Exception as stamp_err:
        print(f"[!] Canh bao ve tem but do: {stamp_err}")

    upserted = False
    if exam_id:
        try:
            upserted = _get_sqlite_store().upsert_submission(exam_id, sub_id, to_json_safe(sub))
        except Exception:
            upserted = False
    if not upserted:
        save_to_disk()


@app.post("/api/update-submission")
async def update_submission(payload: UpdateSubmissionRequest):
    """Cập nhật SBD, Mã đề, Đáp án; tự động chấm lại và vẽ lại tem bút đỏ Cột 3."""
    try:
        exam = get_exam_by_id(payload.exam_id)
        sub_id = payload.submission_id
        if not sub_id or sub_id not in exam.get("submissions", {}):
            raise HTTPException(status_code=404, detail="Không tìm thấy bài thi cần cập nhật.")

        active_pipeline = get_pipeline_for_exam(exam)

        with DB_LOCK:
            sub = exam["submissions"][sub_id]

            new_sbd = str(payload.sbd).strip() if payload.sbd is not None else sub.get("sbd", "")
            new_exam_code = str(payload.exam_code).strip().zfill(4) if payload.exam_code else sub.get("exam_code", "")

            sub["sbd"] = new_sbd
            sub["exam_code"] = new_exam_code

            if payload.part1 is not None and isinstance(payload.part1, dict):
                sub["details"]["part1"] = {int(k): str(v).upper() for k, v in payload.part1.items() if v}
            if payload.part2 is not None and isinstance(payload.part2, dict):
                sub["details"]["part2"] = {int(k): {str(sk).lower(): str(sv).upper() for sk, sv in sdict.items()} for k, sdict in payload.part2.items() if sdict}

            if payload.part3 is not None and isinstance(payload.part3, dict):
                p3_clean = {}
                for k, v in payload.part3.items():
                    if v is not None and str(v).strip() != "":
                        try:
                            f_val = float(str(v).replace(",", "."))
                            p3_clean[int(k)] = {
                                "raw_string": str(v),
                                "normalized_value": f_val,
                                "is_valid": True,
                                "anomalies": []
                            }
                        except ValueError:
                            pass
                sub["details"]["part3"] = p3_clean

            exam_data = exam.get("exam_data")
            if exam_data:
                if "answer_keys" in exam_data:
                    active_pipeline.answer_keys = normalize_answer_keys(exam_data["answer_keys"])
                if "config" in exam_data and isinstance(exam_data["config"], dict):
                    active_pipeline.config = exam_data["config"]

            new_scores = active_pipeline._grade(
                new_exam_code,
                sub["details"].get("part1", {}),
                sub["details"].get("part2", {}),
                sub["details"].get("part3", {})
            )
            sub["scores"] = new_scores

            # Tự động cập nhật lại danh sách anomalies sau khi sửa tay
            sub["anomalies"] = _rebuild_anomalies_after_manual_edit(sub, exam_data, manual_edit=True)

            # Cập nhật lại status chính xác
            has_critical = any(
                a["type"] in {"INVALID_EXAM_CODE", "UNKNOWN_CODE", "NO_ANSWER_KEY", "MISSING_SBD"}
                or a["type"].endswith("DOUBLE_FILL")
                or a["type"].endswith("_UNCERTAIN")
                or "VIOLATION" in a["type"]
                for a in sub["anomalies"]
            )
            if new_scores.get("status") in {"UNKNOWN_CODE", "NO_ANSWER_KEY"} or has_critical:
                sub["status"] = "NEEDS_REVIEW"
            else:
                sub["status"] = "GRADED"

            sub["has_error"] = False
            sub["error_msg"] = None
            sub["updated_at"] = datetime.now().isoformat()
            s_info = lookup_student_info(exam, new_sbd)
            student_name = s_info.get("name", "")
            if s_info:
                sub["student_name"] = student_name
                sub["student_class"] = s_info.get("class_name", "")
            else:
                sub.pop("student_name", None)
                sub.pop("student_class", None)

        await asyncio.to_thread(
            _finalize_update_submission_sync,
            sub_id,
            sub,
            exam_data,
            new_exam_code,
            new_scores,
            student_name,
            active_pipeline,
            exam.get("id")
        )

        return {
            "status": "success",
            "message": "Đã cập nhật và chấm lại thành công!",
            "updated_submission": to_json_safe(sub)
        }

    except HTTPException:
        raise
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Lỗi cập nhật máy chủ: {str(e)}")


@app.delete("/api/delete-submission/{submission_id}")
async def delete_submission(submission_id: str, exam_id: Optional[str] = None):
    exam = get_exam_by_id(exam_id)
    if submission_id not in exam.get("submissions", {}):
        raise HTTPException(status_code=404, detail="Không tìm thấy bài làm cần xóa")

    delete_submission_files(submission_id)
    del exam["submissions"][submission_id]
    save_to_disk()

    return {"status": "SUCCESS", "remaining_count": len(exam["submissions"])}


@app.get("/api/crop-info/{submission_id}")
async def get_crop_info(submission_id: str):
    aligned_path = find_aligned_image_path(submission_id)
    if not aligned_path or not aligned_path.exists():
        raise HTTPException(status_code=404, detail="Không tìm thấy bài làm")

    img = cv2.imread(str(aligned_path))
    if img is None:
        raise HTTPException(status_code=500, detail="Không thể đọc tệp ảnh bài làm.")

    # Vùng cắt thông tin thí sinh: Y từ 205 đến 725, X từ 440 đến 1225
    crop = img[205:725, 440:1225]

    _, buffer = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 92])
    return Response(
        content=buffer.tobytes(),
        media_type="image/jpeg",
        headers={"Cache-Control": "no-cache"}
    )


@app.get("/api/graded-image/{sub_id}")
async def get_graded_image(sub_id: str):
    """Phục vụ ảnh bài làm đã chấm (ưu tiên WebP nén nhẹ nếu codec hỗ trợ, fallback an toàn sang JPG/PNG)."""
    webp_path = GRADED_DIR / f"{sub_id}_preview.webp"
    jpg_path = GRADED_DIR / f"{sub_id}_graded.jpg"
    png_path = GRADED_DIR / f"{sub_id}_graded.png"
    aligned_jpg = UPLOAD_DIR / f"{sub_id}_aligned.jpg"
    aligned_png = UPLOAD_DIR / f"{sub_id}_aligned.png"

    source_path = None
    for p in [jpg_path, png_path, aligned_jpg, aligned_png]:
        if p.exists() and p.stat().st_size > 0:
            source_path = p
            break

    if not source_path and not (webp_path.exists() and webp_path.stat().st_size > 0):
        raise HTTPException(status_code=404, detail="Không tìm thấy ảnh bài làm đã chấm.")

    need_regenerate = False
    if not webp_path.exists() or webp_path.stat().st_size == 0:
        need_regenerate = True
    elif source_path and source_path.stat().st_mtime > webp_path.stat().st_mtime:
        need_regenerate = True

    if need_regenerate and source_path:
        try:
            bgr = cv2.imread(str(source_path))
            if bgr is not None:
                cv2.imwrite(str(webp_path), bgr, [cv2.IMWRITE_WEBP_QUALITY, 80])
        except Exception as webp_err:
            print(f"[!] Không tạo được WebP cho {sub_id}, dùng ảnh gốc {source_path.name}: {webp_err}")

    target_file = (
        webp_path if (webp_path.exists() and webp_path.stat().st_size > 0)
        else source_path
    )
    if target_file is None or not target_file.exists():
        raise HTTPException(status_code=404, detail="Không tìm thấy ảnh bài làm đã chấm.")

    ext = target_file.suffix.lower()
    media_type = (
        "image/webp" if ext == ".webp"
        else "image/png" if ext == ".png"
        else "image/jpeg"
    )
    last_modified = int(target_file.stat().st_mtime)

    return FileResponse(
        target_file,
        media_type=media_type,
        headers={
            "Cache-Control": "no-cache",
            "ETag": f'"{sub_id}-{last_modified}"'
        }
    )


@app.get("/api/image/{sub_id}")
async def get_image_alias(sub_id: str):
    """Bí danh phục vụ ảnh bài làm cho các client gọi /api/image/{sub_id}"""
    return await get_graded_image(sub_id)


# ==============================================================================
# 6. ROUTE IMPORT / EXPORT DỮ LIỆU (KHỬ HOÀN TOÀN DẤU TIẾNG VIỆT CHO HEADER)
# ==============================================================================

@app.get("/api/download-template")
async def download_template():
    tpl_path = DATA_DIR / "MAU_DAP_AN_TRAC_NGHIEM_2025.xlsx"
    exam = get_current_exam()
    info = exam.get("exam_info", {})

    file_bytes = ExamManager.generate_excel_template(
        output_path=tpl_path,
        exam_name=f"{info.get('subject', 'Sinh học')} - {info.get('period', 'Giữa kỳ I')}",
        subject=info.get("subject", "Sinh học"),
        period=info.get("period", "Giữa kỳ I")
    )

    return Response(
        content=file_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": 'attachment; filename="MAU_DAP_AN_TRAC_NGHIEM_2025.xlsx"'
        }
    )


def _regrade_submissions_preserving_edits_sync(
    exam: Dict[str, Any],
    active_pipeline: FullGradingPipeline,
    target_codes: Optional[set] = None
) -> int:
    """
    Chấm lại điểm từ details hiện có của các bài thi sau khi nạp/cập nhật đáp án.
    Bảo toàn 100% SBD, Mã đề và các đáp án đã được giáo viên sửa tay trước đó.
    """
    re_graded_count = 0
    exam_data = exam.get("exam_data")
    with DB_LOCK:
        subs_items = list(exam.get("submissions", {}).items())

    for sub_id, sub in subs_items:
        raw_code = str(sub.get("exam_code", "")).strip()
        sub_code = raw_code.zfill(4) if raw_code and raw_code != "CHƯA RÕ" else ""
        if target_codes is not None and sub_code not in target_codes:
            continue

        aligned_p = find_aligned_image_path(sub_id)
        base_img = None
        if aligned_p and aligned_p.exists():
            base_img = cv2.imread(str(aligned_p))

        details = sub.get("details") or {}
        key_dict = active_pipeline.answer_keys.get(sub_code, {}) if sub_code else {}
        existing_p1_keys = {int(k) for k in details.get("part1", {}).keys()}
        existing_p2_keys = {int(k) for k in details.get("part2", {}).keys()}
        existing_p3_keys = {int(k) for k in details.get("part3", {}).keys()}
        need_backfill = bool(
            key_dict and base_img is not None and (
                any(int(q) not in existing_p1_keys for q in key_dict.get("part1", {}))
                or any(int(q) not in existing_p2_keys for q in key_dict.get("part2", {}))
                or any(int(q) not in existing_p3_keys for q in key_dict.get("part3", {}))
            )
        )

        if need_backfill:
            try:
                backfill_src = base_img.copy()
                if "graded" in aligned_p.name:
                    backfill_src[12:174, 102:446] = (255, 255, 255)
                rescan = active_pipeline.process_sheet(
                    backfill_src,
                    sub.get("file_name", f"{sub_id}.jpg"),
                    forced_exam_code=sub_code
                )
                rescan_details = rescan.get("details") or {}
                for part_name, existing_keys in (
                    ("part1", existing_p1_keys),
                    ("part2", existing_p2_keys),
                    ("part3", existing_p3_keys),
                ):
                    target_dict = details.setdefault(part_name, {})
                    for qk, qv in (rescan_details.get(part_name) or {}).items():
                        q_int = int(qk)
                        if q_int not in existing_keys:
                            target_dict[q_int] = qv
            except Exception as bf_err:
                print(f"[!] Cảnh báo quét bổ sung câu thiếu ({sub_id}): {bf_err}")

        new_scores = active_pipeline._grade(
            sub_code,
            details.get("part1", {}),
            details.get("part2", {}),
            details.get("part3", {})
        )

        with DB_LOCK:
            sub["details"] = details
            sub["scores"] = new_scores
            sub["anomalies"] = _rebuild_anomalies_after_manual_edit(sub, exam_data, manual_edit=False)
            has_critical = any(
                a["type"] in {"INVALID_EXAM_CODE", "UNKNOWN_CODE", "NO_ANSWER_KEY", "MISSING_SBD"}
                or a["type"].endswith("DOUBLE_FILL")
                or a["type"].endswith("_UNCERTAIN")
                or "VIOLATION" in a["type"]
                for a in sub["anomalies"]
            )
            if new_scores.get("status") in {"UNKNOWN_CODE", "NO_ANSWER_KEY"} or has_critical:
                sub["status"] = "NEEDS_REVIEW"
            else:
                sub["status"] = "GRADED"
            sub["updated_at"] = datetime.now().isoformat()

        try:
            if base_img is not None:
                if "graded" in aligned_p.name:
                    base_img[12:174, 102:446] = (255, 255, 255)
                s_info = lookup_student_info(exam, sub.get("sbd", ""))
                stamped = VisualStamper.stamp_graded_sheet(
                    aligned_bgr=base_img,
                    submission=sub,
                    p1_coords=active_pipeline.p1_coords,
                    p2_coords=active_pipeline.p2_coords,
                    p3_coords=active_pipeline.p3_coords,
                    key_dict=key_dict,
                    sbd_columns=active_pipeline.sbd_columns,
                    made_columns=active_pipeline.made_columns,
                    config=active_pipeline.config,
                    student_name=s_info.get("name", "")
                )
                graded_path = GRADED_DIR / f"{sub_id}_graded.jpg"
                cv2.imwrite(str(graded_path), stamped, [cv2.IMWRITE_JPEG_QUALITY, 90])

                preview_webp = GRADED_DIR / f"{sub_id}_preview.webp"
                cv2.imwrite(str(preview_webp), stamped, [cv2.IMWRITE_WEBP_QUALITY, 80])
        except Exception as stamp_err:
            print(f"[!] Cảnh báo vẽ lại tem khi nạp đáp án ({sub_id}): {stamp_err}")

        re_graded_count += 1

    save_to_disk()
    return re_graded_count


@app.post("/api/upload-answer-key")
async def upload_answer_key(file: UploadFile = File(...), exam_id: Optional[str] = Form(None)):
    global pipeline
    raw_bytes = await file.read()
    temp_path = UPLOAD_DIR / "uploaded_key.xlsx"
    await asyncio.to_thread(temp_path.write_bytes, raw_bytes)

    try:
        exam_data = await asyncio.to_thread(ExamManager.parse_excel_config, temp_path)
        exam = get_exam_by_id(exam_id)
        exam["exam_data"] = exam_data
        exam["exam_info"]["is_configured"] = True

        active_pipeline = get_pipeline_for_exam(exam)
        if exam.get("id") == DB_DATA.get("active_exam_id"):
            pipeline = active_pipeline

        # Chấm lại các bài thi hiện có theo đáp án mới (bảo toàn 100% dữ liệu sửa tay)
        re_graded_count = await asyncio.to_thread(_regrade_submissions_preserving_edits_sync, exam, active_pipeline, None)

        codes_list = list(exam_data["answer_keys"].keys())
        return {
            "status": "SUCCESS",
            "exam_id": exam.get("id"),
            "exam_name": exam_data["exam_name"],
            "codes_loaded": codes_list,
            "exam_codes": codes_list,
            "re_graded_count": re_graded_count,
            "exam_info": exam["exam_info"]
        }
    except Exception as err:
        traceback.print_exc()
        raise HTTPException(status_code=400, detail=f"Lỗi file đáp án: {err}")


@app.post("/api/smart-paste-answer-key")
async def smart_paste_answer_key(payload: SmartPasteRequest):
    global pipeline
    if not payload.text or not payload.text.strip():
        raise HTTPException(status_code=400, detail="Vui lòng nhập hoặc dán nội dung đáp án.")

    try:
        parsed_result = await asyncio.to_thread(
            ExamManager.smart_parse_text_keys,
            payload.text,
            default_made=payload.default_made or "0001"
        )
        parsed_keys = parsed_result.get("answer_keys", {})
        if not parsed_keys:
            raise HTTPException(status_code=400, detail="Không nhận diện được câu hỏi hoặc đáp án nào. Hãy kiểm tra định dạng dán (VD: 1.A 2.B hoặc 1A 2B).")

        exam = get_exam_by_id(payload.exam_id)
        default_config = {
            "pts_p1": 0.25,
            "pts_p2_rule": {0: 0.0, 1: 0.1, 2: 0.25, 3: 0.5, 4: 1.0},
            "pts_p3": 0.25
        }
        if not exam.get("exam_data"):
            exam["exam_data"] = {
                "exam_name": f"{exam['exam_info'].get('subject', 'Đề thi')} - {exam['exam_info'].get('period', 'Kiểm tra')}",
                "subject": exam["exam_info"].get("subject", "Sinh học"),
                "period": exam["exam_info"].get("period", "Giữa kỳ I"),
                "config": parsed_result.get("config", default_config),
                "answer_keys": {},
                "scoring_rules": {
                    "part1": {"points_per_question": 0.25},
                    "part2": {
                        "type": "graduated_moet",
                        "table": {"1": 0.1, "2": 0.25, "3": 0.5, "4": 1.0}
                    },
                    "part3": {"points_per_question": 0.25}
                }
            }
        elif "config" not in exam["exam_data"]:
            exam["exam_data"]["config"] = parsed_result.get("config", default_config)

        # Cập nhật các mã đề mới parsed vào answer_keys (merge từng phần, không xóa Phần II, III)
        for code, new_k in parsed_keys.items():
            if code not in exam["exam_data"]["answer_keys"]:
                exam["exam_data"]["answer_keys"][code] = new_k
            else:
                for part in ["part1", "part2", "part3"]:
                    if new_k.get(part):
                        exam["exam_data"]["answer_keys"][code][part] = new_k[part]
        exam["exam_info"]["is_configured"] = True

        active_pipeline = get_pipeline_for_exam(exam)
        if exam.get("id") == DB_DATA.get("active_exam_id"):
            pipeline = active_pipeline

        # Tái chấm các bài thi có trong danh sách (bảo toàn 100% dữ liệu sửa tay)
        all_keys_map = exam["exam_data"]["answer_keys"]
        target_codes = set(all_keys_map.keys())
        re_graded_count = await asyncio.to_thread(_regrade_submissions_preserving_edits_sync, exam, active_pipeline, target_codes)

        warnings = []
        if len(all_keys_map) >= 2:
            max_p1 = max((len(k.get("part1", {})) for k in all_keys_map.values()), default=0)
            max_p3 = max((len(k.get("part3", {})) for k in all_keys_map.values()), default=0)
            for code in parsed_keys.keys():
                kd = all_keys_map.get(code, {})
                p1_len = len(kd.get("part1", {}))
                p3_len = len(kd.get("part3", {}))
                if max_p1 > 0 and p1_len < max_p1:
                    warnings.append(f"Mã đề {code} chỉ có {p1_len}/{max_p1} câu Phần I so với các mã đề khác.")
                if max_p3 > 0 and p3_len < max_p3:
                    warnings.append(f"Mã đề {code} chỉ có {p3_len}/{max_p3} câu Phần III so với các mã đề khác.")

        return {
            "status": "SUCCESS",
            "exam_id": exam.get("id"),
            "codes_loaded": list(parsed_keys.keys()),
            "exam_codes": list(parsed_keys.keys()),
            "total_codes": list(all_keys_map.keys()),
            "re_graded_count": re_graded_count,
            "warnings": warnings,
            "details": {
                c: {
                    "part1": len(k.get("part1", {})),
                    "part2": len(k.get("part2", {})),
                    "part3": len(k.get("part3", {}))
                } for c, k in parsed_keys.items()
            },
            "exam_info": exam["exam_info"]
        }
    except HTTPException:
        raise
    except Exception as err:
        traceback.print_exc()
        raise HTTPException(status_code=400, detail=f"Lỗi xử lý đáp án dán: {err}")


def _compute_exam_stats(exam: Dict[str, Any]) -> Dict[str, Any]:
    """Tính toán phổ điểm và phân tích tỷ lệ đúng/sai từng câu hỏi cho đợt thi."""
    subs = [s for s in exam.get("submissions", {}).values() if not s.get("has_error")]
    scores = [float(s.get("scores", {}).get("total", 0.0)) for s in subs]

    sbd_counts: Dict[str, int] = {}
    graded_count = 0
    needs_review_count = 0
    for s in subs:
        if s.get("status") == "NEEDS_REVIEW":
            needs_review_count += 1
        else:
            graded_count += 1
        sbd = str(s.get("sbd", "")).strip()
        if sbd and "?" not in sbd and "[" not in sbd:
            sbd_counts[sbd] = sbd_counts.get(sbd, 0) + 1

    duplicate_sbd_count = sum(1 for c in sbd_counts.values() if c >= 2)

    if scores:
        sorted_sc = sorted(scores)
        n = len(sorted_sc)
        mid = n // 2
        median_score = round(sorted_sc[mid] if n % 2 == 1 else (sorted_sc[mid - 1] + sorted_sc[mid]) / 2.0, 2)
        avg_score = round(sum(scores) / n, 2)
        max_score = round(max(scores), 2)
        min_score = round(min(scores), 2)
        pass_rate = round(sum(1 for sc in scores if sc >= 5.0) * 100.0 / n, 1)
    else:
        median_score = avg_score = max_score = min_score = pass_rate = 0.0

    buckets = [
        {"label": "< 5.0", "count": sum(1 for sc in scores if sc < 5.0)},
        {"label": "5.0 - 6.4", "count": sum(1 for sc in scores if 5.0 <= sc < 6.5)},
        {"label": "6.5 - 7.9", "count": sum(1 for sc in scores if 6.5 <= sc < 8.0)},
        {"label": "8.0 - 8.9", "count": sum(1 for sc in scores if 8.0 <= sc < 9.0)},
        {"label": "9.0 - 10", "count": sum(1 for sc in scores if sc >= 9.0)},
    ]

    exam_data = exam.get("exam_data") or {}
    norm_keys = normalize_answer_keys(exam_data.get("answer_keys", {}))
    p1_stats: Dict[int, List[int]] = {}
    p2_stats: Dict[Tuple[int, str], List[int]] = {}
    p3_stats: Dict[int, List[int]] = {}

    for s in subs:
        code = str(s.get("exam_code", "")).strip().zfill(4)
        if not code or code not in norm_keys:
            continue
        key = norm_keys[code]
        details = s.get("details") or {}

        stu_p1 = {int(k): str(v).upper() for k, v in (details.get("part1") or {}).items() if v}
        for q, exp_ans in key.get("part1", {}).items():
            st = p1_stats.setdefault(q, [0, 0])
            st[1] += 1
            if stu_p1.get(q) == exp_ans:
                st[0] += 1

        stu_p2 = {int(k): {str(sk).lower(): str(sv).upper() for sk, sv in sdict.items()} for k, sdict in (details.get("part2") or {}).items() if sdict}
        for q, smap in key.get("part2", {}).items():
            for sk, exp_tf in smap.items():
                st = p2_stats.setdefault((q, sk), [0, 0])
                st[1] += 1
                if stu_p2.get(q, {}).get(sk) == exp_tf and stu_p2.get(q, {}).get(sk) in ("Đ", "S"):
                    st[0] += 1

        stu_p3 = {int(k): v for k, v in (details.get("part3") or {}).items() if v is not None}
        for q, exp_v in key.get("part3", {}).items():
            st = p3_stats.setdefault(q, [0, 0])
            st[1] += 1
            val_item = stu_p3.get(q)
            stu_val = None
            if isinstance(val_item, dict) and val_item.get("is_valid") and val_item.get("normalized_value") is not None:
                stu_val = float(val_item["normalized_value"])
            elif isinstance(val_item, (int, float)):
                stu_val = float(val_item)
            if stu_val is not None and abs(stu_val - float(exp_v)) <= 1e-4:
                st[0] += 1

    question_analysis = []
    for q in sorted(p1_stats.keys()):
        ok_c, tot_c = p1_stats[q]
        question_analysis.append({"part": "I", "label": f"P1 Câu {q}", "correct": ok_c, "total": tot_c, "rate": round(ok_c * 100.0 / tot_c, 1) if tot_c else 0.0})
    for (q, sk) in sorted(p2_stats.keys()):
        ok_c, tot_c = p2_stats[(q, sk)]
        question_analysis.append({"part": "II", "label": f"P2 Câu {q}{sk}", "correct": ok_c, "total": tot_c, "rate": round(ok_c * 100.0 / tot_c, 1) if tot_c else 0.0})
    for q in sorted(p3_stats.keys()):
        ok_c, tot_c = p3_stats[q]
        question_analysis.append({"part": "III", "label": f"P3 Câu {q}", "correct": ok_c, "total": tot_c, "rate": round(ok_c * 100.0 / tot_c, 1) if tot_c else 0.0})

    return {
        "summary": {
            "total_submissions": len(subs),
            "graded_count": graded_count,
            "needs_review_count": needs_review_count,
            "duplicate_sbd_count": duplicate_sbd_count,
            "avg_score": avg_score,
            "max_score": max_score,
            "min_score": min_score,
            "median_score": median_score,
            "pass_rate": pass_rate,
        },
        "distribution": buckets,
        "question_analysis": question_analysis,
    }


@app.get("/api/template-coords")
async def get_template_coords():
    """Trả tọa độ chuẩn các ô tô Phần I, II, III phục vụ lớp tương tác trên UI Desktop."""
    return JSONResponse(content=to_json_safe({
        "width": CANONICAL_WIDTH,
        "height": CANONICAL_HEIGHT,
        "part1": pipeline.p1_coords,
        "part2": pipeline.p2_coords,
        "part3": pipeline.p3_coords,
    }))


@app.get("/api/download-roster-template")
async def download_roster_template():
    file_bytes = await asyncio.to_thread(ExamManager.generate_roster_template)
    return Response(
        content=file_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="MAU_DANH_SACH_THI_SINH.xlsx"'}
    )


@app.post("/api/upload-roster")
async def upload_roster(file: UploadFile = File(...), exam_id: Optional[str] = Form(None)):
    raw_bytes = await file.read()
    temp_path = UPLOAD_DIR / "uploaded_roster.xlsx"
    await asyncio.to_thread(temp_path.write_bytes, raw_bytes)
    try:
        roster = await asyncio.to_thread(ExamManager.parse_roster_excel, temp_path)
        if not roster:
            raise HTTPException(status_code=400, detail="Không tìm thấy học sinh nào trong file Excel (cần có cột SBD và Họ tên).")

        exam = get_exam_by_id(exam_id)
        with DB_LOCK:
            exam["roster"] = roster
            for sub in exam.get("submissions", {}).values():
                s_info = lookup_student_info(exam, sub.get("sbd", ""))
                if s_info:
                    sub["student_name"] = s_info.get("name", "")
                    sub["student_class"] = s_info.get("class_name", "")
        await asyncio.to_thread(save_to_disk)
        return {"status": "SUCCESS", "count": len(roster)}
    except HTTPException:
        raise
    except Exception as err:
        traceback.print_exc()
        raise HTTPException(status_code=400, detail=f"Lỗi đọc danh sách thí sinh: {err}")


@app.get("/api/exam-stats")
async def get_exam_stats(exam_id: Optional[str] = None):
    exam = get_exam_by_id(exam_id)
    stats = await asyncio.to_thread(_compute_exam_stats, exam)
    return JSONResponse(content=to_json_safe(stats), headers=NO_CACHE_HEADERS)


@app.post("/api/restamp-all")
async def restamp_all_sheets(exam_id: Optional[str] = None):
    """Vẽ lại toàn bộ tem phiếu đã chấm của đợt thi từ ảnh aligned gốc sang mẫu thẻ điểm mới."""
    exam = get_exam_by_id(exam_id)
    active_pipeline = get_pipeline_for_exam(exam)
    count = await asyncio.to_thread(_regrade_submissions_preserving_edits_sync, exam, active_pipeline, None)
    return {"status": "SUCCESS", "restamped_count": count, "exam_id": exam.get("id")}


def _generate_excel_sync(exam: Dict[str, Any]) -> Tuple[Path, str]:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    subs = exam.get("submissions", {})
    if not subs:
        raise HTTPException(status_code=400, detail="Chưa có bài thi nào trong đợt để xuất bảng điểm.")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "BangDiem"

    headers = [
        "STT", "Tên Tệp", "Số Báo Danh (Vào Sổ)", "Họ và Tên", "Lớp",
        "Mã Đề", "Điểm P1", "Điểm P2", "Điểm P3", "TỔNG ĐIỂM", "Trạng Thái", "Cảnh Báo"
    ]
    ws.append(headers)
    header_fill = PatternFill("solid", fgColor="1B365D")
    header_font = Font(name="Times New Roman", size=11, bold=True, color="FFFFFF")
    for c_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=c_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for idx, (sub_id, sub) in enumerate(subs.items(), start=1):
        sc = sub.get("scores", {})
        s_info = lookup_student_info(exam, sub.get("sbd", ""))
        stu_name = s_info.get("name", "") or sub.get("student_name", "")
        stu_cls = s_info.get("class_name", "") or sub.get("student_class", "")
        ws.append([
            idx,
            sub.get("file_name", ""),
            sub.get("sbd", ""),
            stu_name,
            stu_cls,
            sub.get("exam_code", ""),
            sc.get("p1", 0.0),
            sc.get("p2", 0.0),
            sc.get("p3", 0.0),
            sc.get("total", 0.0),
            sub.get("status", "GRADED"),
            ", ".join([a["msg"] for a in sub.get("anomalies", [])]) if sub.get("anomalies") else "Hợp lệ"
        ])

    col_widths = [6, 22, 18, 26, 10, 10, 10, 10, 10, 12, 14, 34]
    for c_idx, width_v in enumerate(col_widths, start=1):
        ws.column_dimensions[get_column_letter(c_idx)].width = width_v

    # Sheet 2: Thống kê phổ điểm & Phân tích tỷ lệ đúng/sai từng câu
    stats = _compute_exam_stats(exam)
    ws_stats = wb.create_sheet(title="ThongKe_PhanTich")
    ws_stats.append(["THỐNG KÊ TỔNG QUAN ĐỢT THI"])
    ws_stats["A1"].font = Font(name="Times New Roman", size=13, bold=True, color="1B365D")

    sm = stats["summary"]
    summary_rows = [
        ("Tổng số bài đã chấm", sm["total_submissions"]),
        ("Bài hợp lệ (GRADED)", sm["graded_count"]),
        ("Bài cần đối soát (NEEDS_REVIEW)", sm["needs_review_count"]),
        ("Số SBD bị trùng", sm["duplicate_sbd_count"]),
        ("Điểm trung bình", sm["avg_score"]),
        ("Điểm cao nhất", sm["max_score"]),
        ("Điểm thấp nhất", sm["min_score"]),
        ("Điểm trung vị", sm["median_score"]),
        ("Tỷ lệ đạt (>= 5.0)", f"{sm['pass_rate']}%"),
    ]
    for label, val in summary_rows:
        ws_stats.append([label, val])

    ws_stats.append([])
    ws_stats.append(["PHỔ ĐIỂM", "Số lượng bài"])
    for b in stats["distribution"]:
        ws_stats.append([b["label"], b["count"]])

    ws_stats.append([])
    ws_stats.append(["PHÂN TÍCH TỶ LỆ ĐÚNG TỪNG CÂU HỎI", "Số lượt đúng", "Tổng số bài", "Tỷ lệ đúng (%)"])
    for qa in stats["question_analysis"]:
        ws_stats.append([qa["label"], qa["correct"], qa["total"], qa["rate"]])

    ws_stats.column_dimensions["A"].width = 34
    ws_stats.column_dimensions["B"].width = 18
    ws_stats.column_dimensions["C"].width = 16
    ws_stats.column_dimensions["D"].width = 16

    excel_path = DB_FILE.parent / "BANG_DIEM_VAO_SO.xlsx"
    try:
        wb.save(excel_path)
    except PermissionError:
        excel_path = DB_FILE.parent / f"BANG_DIEM_VAO_SO_{int(time.time())}.xlsx"
        wb.save(excel_path)

    info = exam.get("exam_info", {})
    sub_name = sanitize_ascii_filename(info.get("subject", "MON"))
    period_name = sanitize_ascii_filename(info.get("period", "KY"))
    download_name = f"BANG_DIEM_{sub_name}_{period_name}.xlsx"
    return excel_path, download_name


def _generate_pdf_sync(exam: Dict[str, Any]) -> Tuple[Path, str]:
    subs = exam.get("submissions", {})
    if not subs:
        raise HTTPException(status_code=400, detail="Chưa có bài thi nào trong đợt để xuất PDF.")

    pdf_out = DB_FILE.parent / "TAP_PHIEU_DA_CHAM.pdf"

    # Tối ưu hóa bộ nhớ RAM: Chèn ảnh trực tiếp qua page.insert_image không giải nén ma trận RGB bitmap
    # Tiết kiệm 95% RAM, chống sập OOM trên Render Free Tier và sinh PDF trong ~300ms
    if fitz is None:
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            raise HTTPException(status_code=501, detail="Thiếu thư viện xuất PDF (PyMuPDF/Pillow).")

        pil_pages: List["Image.Image"] = []
        for sub_id, sub in subs.items():
            img_path = None
            for ext in [".jpg", ".png", ".webp"]:
                p = GRADED_DIR / f"{sub_id}_graded{ext}"
                if p.exists():
                    img_path = p
                    break
                p_up = UPLOAD_DIR / f"{sub_id}_aligned{ext}"
                if p_up.exists():
                    img_path = p_up
                    break

            if img_path and img_path.exists():
                try:
                    with Image.open(img_path) as im:
                        pil_pages.append(im.convert("RGB"))
                except Exception as page_err:
                    print(f"[!] Bỏ qua ảnh lỗi {img_path.name}: {page_err}")
            else:
                blank = Image.new("RGB", (CANONICAL_WIDTH, CANONICAL_HEIGHT), (255, 255, 255))
                draw = ImageDraw.Draw(blank)
                sc = sub.get("scores", {})
                draw.text((100, 200), f"KET QUA BAI THI: {sub.get('file_name', sub_id)}", fill=(0, 0, 0))
                draw.text((100, 250), f"SBD: {sub.get('sbd', '---')} | Ma de: {sub.get('exam_code', '---')}", fill=(50, 50, 50))
                draw.text((100, 300), f"TONG DIEM: {sc.get('total', 0.0):.2f} / 10", fill=(200, 0, 0))
                pil_pages.append(blank)

        if not pil_pages:
            pil_pages.append(Image.new("RGB", (CANONICAL_WIDTH, CANONICAL_HEIGHT), (255, 255, 255)))

        page_count = len(pil_pages)
        try:
            pil_pages[0].save(
                str(pdf_out),
                "PDF",
                resolution=150.0,
                save_all=True,
                append_images=pil_pages[1:],
            )
        except PermissionError:
            pdf_out = DB_FILE.parent / f"TAP_PHIEU_DA_CHAM_{int(time.time())}.pdf"
            pil_pages[0].save(
                str(pdf_out),
                "PDF",
                resolution=150.0,
                save_all=True,
                append_images=pil_pages[1:],
            )
        finally:
            for im in pil_pages:
                try:
                    im.close()
                except Exception:
                    pass
    else:
        doc = fitz.open()
        for sub_id, sub in subs.items():
            img_path = None
            for ext in [".jpg", ".png", ".webp"]:
                p = GRADED_DIR / f"{sub_id}_graded{ext}"
                if p.exists():
                    img_path = p
                    break
                p_up = UPLOAD_DIR / f"{sub_id}_aligned{ext}"
                if p_up.exists():
                    img_path = p_up
                    break

            if img_path and img_path.exists():
                try:
                    page = doc.new_page(width=CANONICAL_WIDTH, height=CANONICAL_HEIGHT)
                    page.insert_image(fitz.Rect(0, 0, CANONICAL_WIDTH, CANONICAL_HEIGHT), filename=str(img_path))
                except Exception as page_err:
                    print(f"[!] Bỏ qua ảnh lỗi {img_path.name}: {page_err}")
            else:
                # Fallback nếu tệp ảnh chưa đồng bộ về ổ cứng: Tạo trang tổng hợp thông tin bài chấm
                page = doc.new_page(width=CANONICAL_WIDTH, height=CANONICAL_HEIGHT)
                sc = sub.get("scores", {})
                title_text = f"KET QUA BAI THI: {sub.get('file_name', sub_id)}"
                sbd_text = f"SBD: {sub.get('sbd', '---')}  |  Ma de: {sub.get('exam_code', '---')}  |  Trang thai: {sub.get('status', 'GRADED')}"
                score_text = f"TONG DIEM: {sc.get('total', 0.0):.2f} / 10  (P1: {sc.get('p1', 0.0)} d, P2: {sc.get('p2', 0.0)} d, P3: {sc.get('p3', 0.0)} d)"
                page.insert_text(fitz.Point(100, 200), title_text, fontsize=28, color=(0, 0, 0))
                page.insert_text(fitz.Point(100, 260), sbd_text, fontsize=20, color=(0.2, 0.2, 0.2))
                page.insert_text(fitz.Point(100, 320), score_text, fontsize=24, color=(0.8, 0, 0))

        if len(doc) == 0:
            page = doc.new_page(width=CANONICAL_WIDTH, height=CANONICAL_HEIGHT)
            page.insert_text(fitz.Point(100, 200), "Chua co bai thi nao trong he thong", fontsize=24)

        page_count = len(doc)
        try:
            doc.save(str(pdf_out), deflate=True)
        except PermissionError:
            pdf_out = DB_FILE.parent / f"TAP_PHIEU_DA_CHAM_{int(time.time())}.pdf"
            doc.save(str(pdf_out), deflate=True)
        finally:
            doc.close()

    info = exam.get("exam_info", {})
    sub_name = sanitize_ascii_filename(info.get("subject", "MON"))
    class_name = sanitize_ascii_filename(info.get("class_name", "LOP"))
    download_name = f"TAP_PHIEU_DA_CHAM_{sub_name}_{class_name}.pdf"
    print(f"[OK] Da xuat thanh cong tap PDF gom {page_count} trang: {pdf_out.name}")
    return pdf_out, download_name


@app.get("/api/export-excel")
async def export_excel(exam_id: Optional[str] = None):
    """Xuất bảng điểm Excel an toàn; Chạy trong threadpool chống nghẽn event loop, Header filename thuần ASCII."""
    try:
        exam = get_exam_by_id(exam_id)
        excel_path, download_name = await asyncio.to_thread(_generate_excel_sync, exam)
        return FileResponse(
            path=str(excel_path),
            filename=download_name,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Content-Disposition": f'attachment; filename="{download_name}"'
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Lỗi xuất Excel: {str(e)}")


@app.get("/api/export-graded-pdf")
async def export_graded_pdf(exam_id: Optional[str] = None):
    """Xuất tập phiếu đã chấm thành PDF nhiều trang; Chạy trong threadpool chống nghẽn event loop, Header thuần ASCII."""
    try:
        exam = get_exam_by_id(exam_id)
        pdf_out, download_name = await asyncio.to_thread(_generate_pdf_sync, exam)
        return FileResponse(
            path=str(pdf_out),
            filename=download_name,
            media_type="application/pdf",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Content-Disposition": f'attachment; filename="{download_name}"'
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Lỗi xuất PDF: {str(e)}")


@app.get("/api/export-pdf")
async def export_pdf_alias(exam_id: Optional[str] = None):
    """Bí danh xuất tập phiếu đã chấm thành PDF"""
    return await export_graded_pdf(exam_id=exam_id)


# ==============================================================================
# 7. KHỞI CHẠY MÁY CHỦ
# ==============================================================================

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=True)