# Hướng dẫn đóng gói file APK Offline (Android Studio + Chaquopy)

## 1. Yêu cầu cài đặt trên máy build APK
- **Android Studio** (bản Ladybug / Meerkat trở lên, đi kèm sẵn JDK 17 và Android SDK).
- **Android SDK Platform 34** và **Android SDK Build-Tools 34.x**.
- Kết nối Internet **chỉ lúc build APK** để Gradle tải plugin Chaquopy và các gói wheel ARM64 (`opencv-python-headless`, `numpy`, `fastapi`, `uvicorn`, `openpyxl`, `Pillow`). Sau khi ra file `.apk`, ứng dụng trên điện thoại chạy **100% offline**.

## 2. Đồng bộ mã nguồn Python trước khi mở Android Studio
Mỗi khi bạn cập nhật code ở thư mục gốc (`app.py`, `full_grading_pipeline.py`, `templates/`, ...), hãy chạy lệnh:

```powershell
.\.venv\Scripts\python.exe .\android_app\sync_python_core.py
```

Lệnh này tự động copy các module Python lõi và `templates/` (bao gồm `templates/static/tailwind.min.css`) vào `android_app/app/src/main/python/`.

## 3. Build file APK trong Android Studio
1. Mở Android Studio -> chọn **Open** -> chọn thư mục `d:\LINH\AI\OMR_EXAM_SYSTEM\android_app`.
2. Đợi Android Studio chạy **Gradle Sync** xong (lần đầu mất khoảng 3–10 phút để tải wheel Python ARM64).
3. Để tạo file APK cài thử ngay:
   - Vào menu **Build -> Build Bundle(s) / APK(s) -> Build APK(s)**.
   - File đầu ra nằm ở: `android_app/app/build/outputs/apk/debug/app-debug.apk`.
4. Để tạo file APK phát hành chính thức (ký keystore):
   - Vào menu **Build -> Generate Signed Bundle / APK... -> APK** -> tạo/chọn keystore -> chọn **release**.

## 4. Lưu ý sử dụng offline trên điện thoại
- Khi mở app lần đầu, màn hình chờ hiển thị trong ~2–5 giây để khởi động FastAPI cục bộ trên `http://127.0.0.1:8765`.
- Cấp quyền **Camera** khi được hỏi để dùng khung ngắm quét phiếu.
- Dữ liệu SQLite (`omr_system.db`) và ảnh bài chấm được lưu trong bộ nhớ riêng của ứng dụng (`filesDir/omr_data`).
- Xuất Excel/PDF sẽ lưu vào `Downloads/OMR_Scanner/` và tự động mở hộp thoại Chia sẻ của Android.
- Chức năng nhập đề từ **file PDF** tạm tắt trên bản APK nhẹ (không đóng gói PyMuPDF); trên điện thoại bạn dùng Camera hoặc chọn ảnh **JPG/PNG**.
