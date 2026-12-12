# android_app/sync_python_core.py
# -*- coding: utf-8 -*-
"""
Đồng bộ mã nguồn Python lõi và thư mục templates/ vào android_app/app/src/main/python/
để Chaquopy đóng gói vào file APK (Single Source of Truth).
"""
import shutil
from pathlib import Path

CORE_PYTHON_FILES = [
    "app.py",
    "android_server.py",
    "align_sheet_v2.py",
    "db_store.py",
    "exam_manager.py",
    "full_grading_pipeline.py",
    "quality_gate.py",
    "restore_coordinates.py",
    "visual_stamper.py",
]


def sync_to_android() -> Path:
    android_dir = Path(__file__).resolve().parent
    repo_root = android_dir.parent
    target_py_dir = android_dir / "app" / "src" / "main" / "python"

    if target_py_dir.exists():
        shutil.rmtree(target_py_dir)
    target_py_dir.mkdir(parents=True, exist_ok=True)

    copied = 0
    for filename in CORE_PYTHON_FILES:
        src = repo_root / filename
        if not src.exists():
            raise FileNotFoundError(f"Thiếu file Python lõi: {src}")
        shutil.copy2(src, target_py_dir / filename)
        copied += 1

    src_templates = repo_root / "templates"
    dst_templates = target_py_dir / "templates"
    if not src_templates.exists():
        raise FileNotFoundError(f"Thiếu thư mục templates: {src_templates}")
    shutil.copytree(src_templates, dst_templates)

    print(f"[OK] Đã đồng bộ {copied} module Python và templates/ -> {target_py_dir}")
    return target_py_dir


if __name__ == "__main__":
    sync_to_android()
