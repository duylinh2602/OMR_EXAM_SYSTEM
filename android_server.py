# android_server.py
# -*- coding: utf-8 -*-
"""
Entry point khởi chạy máy chủ FastAPI nội bộ bên trong Android APK (Chaquopy).
"""
import os
import sys
from pathlib import Path

import uvicorn


def start_server(data_dir: str, host: str = "127.0.0.1", port: int = 8765) -> None:
    """Khởi động FastAPI OMR Server trên localhost cho Android WebView."""
    base_dir = Path(__file__).resolve().parent
    if str(base_dir) not in sys.path:
        sys.path.insert(0, str(base_dir))

    data_path = Path(data_dir)
    data_path.mkdir(parents=True, exist_ok=True)
    os.environ["OMR_DATA_DIR"] = str(data_path)
    os.chdir(str(data_path))

    from app import app as fastapi_app

    config = uvicorn.Config(
        fastapi_app,
        host=host,
        port=int(port),
        loop="asyncio",
        http="h11",
        log_level="warning",
    )
    server = uvicorn.Server(config)
    server.run()
