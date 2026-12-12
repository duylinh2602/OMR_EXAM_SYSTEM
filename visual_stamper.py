# visual_stamper.py
# -*- coding: utf-8 -*-
"""
MODULE VẼ OVERLAY CHẤM BÚT ĐỎ TRỰC TIẾP LÊN PHIẾU BÀI LÀM (PRODUCTION V6.9)
Quy chuẩn màu sắc trực quan:
- XANH LÁ (COLOR_GREEN)       : Câu/ý học sinh TÔ ĐÚNG.
- ĐỎ (COLOR_RED)              : Ô học sinh TÔ SAI hoặc TÔ ĐÚP vi phạm.
- VÀNG HỔ PHÁCH (COLOR_YELLOW): Đáp án đúng của các câu BỎ TRỐNG (KHÔNG TÔ).
"""
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import cv2
import re
import unicodedata
import numpy as np


class VisualStamper:
    COLOR_GREEN = (0, 180, 0)      # Xanh lá (Học sinh làm ĐÚNG)
    COLOR_RED = (0, 0, 220)        # Đỏ (Học sinh làm SAI / Tô đúp)
    COLOR_YELLOW = (0, 190, 245)   # Vàng hổ phách (BỎ TRỐNG)
    COLOR_ORANGE = (0, 140, 255)   # Cam đậm (NGHI NGỜ / TÔ MỜ)
    COLOR_NAVY = (120, 45, 20)     # Xanh navy (Thông tin hành chính)

    @staticmethod
    def _ascii_safe(text: str) -> str:
        """Chuyển chuỗi tiếng Việt có dấu sang ASCII an toàn cho cv2.putText."""
        if not text:
            return ""
        s = str(text).replace("Đ", "D").replace("đ", "d")
        nfkd = unicodedata.normalize("NFKD", s)
        return nfkd.encode("ASCII", "ignore").decode("ASCII")

    @staticmethod
    def _draw_centered_text(img: np.ndarray, text: str, cx: int, cy: int, font: int, scale: float, color: tuple, thickness: int):
        (tw, th), _ = cv2.getTextSize(text, font, scale, thickness)
        tx = int(round(cx - tw / 2.0))
        ty = int(round(cy + th / 2.0))
        cv2.putText(img, text, (tx, ty), font, scale, color, thickness, cv2.LINE_AA)

    @staticmethod
    def _draw_rounded_rect(img: np.ndarray, pt1: Tuple[int, int], pt2: Tuple[int, int], radius: int, color: tuple, thickness: int = -1):
        """Vẽ hình chữ nhật bo góc mượt bằng OpenCV."""
        x1, y1 = pt1
        x2, y2 = pt2
        r = max(1, min(radius, (x2 - x1) // 2, (y2 - y1) // 2))
        if thickness < 0:
            cv2.rectangle(img, (x1 + r, y1), (x2 - r, y2), color, -1)
            cv2.rectangle(img, (x1, y1 + r), (x2, y2 - r), color, -1)
            for cx, cy in [(x1 + r, y1 + r), (x2 - r, y1 + r), (x1 + r, y2 - r), (x2 - r, y2 - r)]:
                cv2.circle(img, (cx, cy), r, color, -1, cv2.LINE_AA)
        else:
            cv2.line(img, (x1 + r, y1), (x2 - r, y1), color, thickness, cv2.LINE_AA)
            cv2.line(img, (x1 + r, y2), (x2 - r, y2), color, thickness, cv2.LINE_AA)
            cv2.line(img, (x1, y1 + r), (x1, y2 - r), color, thickness, cv2.LINE_AA)
            cv2.line(img, (x2, y1 + r), (x2, y2 - r), color, thickness, cv2.LINE_AA)
            cv2.ellipse(img, (x1 + r, y1 + r), (r, r), 180, 0, 90, color, thickness, cv2.LINE_AA)
            cv2.ellipse(img, (x2 - r, y1 + r), (r, r), 270, 0, 90, color, thickness, cv2.LINE_AA)
            cv2.ellipse(img, (x2 - r, y2 - r), (r, r), 0, 0, 90, color, thickness, cv2.LINE_AA)
            cv2.ellipse(img, (x1 + r, y2 - r), (r, r), 90, 0, 90, color, thickness, cv2.LINE_AA)

    @classmethod
    def _draw_pill_label(
        cls,
        img: np.ndarray,
        text: str,
        cx: int,
        cy: int,
        font: int,
        scale: float,
        text_color: tuple,
        bg_color: tuple = (255, 255, 255),
        border_color: Optional[tuple] = None,
        thickness: int = 2,
        pad_x: int = 6,
        pad_y: int = 4
    ):
        """Vẽ nhãn chữ có hộp nền trắng và viền màu giúp nổi bật, không đè chữ in sẵn."""
        (tw, th), baseline = cv2.getTextSize(text, font, scale, thickness)
        h_img, w_img = img.shape[:2]
        x1 = max(0, int(round(cx - tw / 2.0 - pad_x)))
        y1 = max(0, int(round(cy - th / 2.0 - pad_y)))
        x2 = min(w_img - 1, int(round(cx + tw / 2.0 + pad_x)))
        y2 = min(h_img - 1, int(round(cy + th / 2.0 + pad_y + baseline // 2)))
        if x2 > x1 and y2 > y1:
            cv2.rectangle(img, (x1, y1), (x2, y2), bg_color, -1)
            cv2.rectangle(img, (x1, y1), (x2, y2), border_color or text_color, 1, cv2.LINE_AA)
        tx = int(round(cx - tw / 2.0))
        ty = int(round(cy + th / 2.0))
        cv2.putText(img, text, (tx, ty), font, scale, text_color, thickness, cv2.LINE_AA)

    @staticmethod
    def _expected_p3_slots(exp_v: float) -> Tuple[bool, Optional[int], List[Tuple[int, str]]]:
        """
        Quy đổi đáp án Phần III thành vị trí cột (0..3) theo chuẩn Bộ GD&ĐT 2025:
        Mỗi cột tối đa 1 ký tự ('-', ',', hoặc chữ số). Nếu vượt quá 4 ký tự thì fallback kiểu truyền thống.
        Trả về: (has_minus, comma_pos_1based, [(col_idx, digit_char), ...])
        """
        if abs(exp_v - round(exp_v)) < 1e-6:
            exp_str = str(int(round(exp_v)))
        else:
            exp_str = f"{exp_v:.4f}".rstrip("0").rstrip(".")

        if len(exp_str) <= 4:
            has_minus = False
            comma_pos = None
            digit_slots: List[Tuple[int, str]] = []
            for c_i, ch in enumerate(exp_str):
                if ch == "-":
                    has_minus = True
                elif ch == ".":
                    if c_i in (1, 2):
                        comma_pos = c_i
                elif ch.isdigit():
                    digit_slots.append((c_i, ch))
            return has_minus, comma_pos, digit_slots

        has_minus = exp_v < 0
        val_part = exp_str.lstrip("-")
        dot_idx = val_part.find(".")
        comma_pos = dot_idx if dot_idx in (1, 2) else None
        clean_digits = val_part.replace(".", "")[:4]
        digit_slots = [(c_i, ch) for c_i, ch in enumerate(clean_digits) if ch.isdigit()]
        return has_minus, comma_pos, digit_slots

    @classmethod
    def _highlight_bubble(cls, canvas: np.ndarray, center: Tuple[int, int], color: tuple, radius: int = 13, alpha: float = 0.35):
        cx, cy = center
        h, w = canvas.shape[:2]
        if cx - radius < 0 or cy - radius < 0 or cx + radius >= w or cy + radius >= h:
            return

        # Tối ưu: Chỉ copy ROI nhỏ thay vì toàn bộ canvas (~13MB/lần → ~2KB/lần)
        pad = radius + 3
        x1 = max(0, cx - pad)
        y1 = max(0, cy - pad)
        x2 = min(w, cx + pad + 1)
        y2 = min(h, cy + pad + 1)
        roi = canvas[y1:y2, x1:x2]
        overlay_roi = roi.copy()
        cv2.circle(overlay_roi, (cx - x1, cy - y1), radius, color, -1, cv2.LINE_AA)
        cv2.addWeighted(overlay_roi, alpha, roi, 1.0 - alpha, 0, roi)
        cv2.circle(canvas, (cx, cy), radius, color, 2, cv2.LINE_AA)

    @classmethod
    def stamp_graded_sheet(
        cls,
        aligned_bgr: np.ndarray,
        submission: Dict[str, Any],
        p1_coords: List[Dict[str, Any]],
        p2_coords: List[Dict[str, Any]],
        p3_coords: List[Dict[str, Any]],
        key_dict: Dict[str, Any],
        sbd_columns: Optional[List[Dict[str, Any]]] = None,
        made_columns: Optional[List[Dict[str, Any]]] = None,
        config: Optional[Dict[str, Any]] = None,
        student_name: str = ""
    ) -> np.ndarray:
        canvas = aligned_bgr.copy()
        sc = submission.get("scores", {"total": 0.0, "p1": 0.0, "p2": 0.0, "p3": 0.0})
        cfg = config or {}
        pts_p3 = float(cfg.get("pts_p3", 0.25))
        raw_p2_rule = cfg.get("pts_p2_rule", {0: 0.0, 1: 0.1, 2: 0.25, 3: 0.5, 4: 1.0})
        if isinstance(raw_p2_rule, str):
            parts = [float(p.strip()) for p in raw_p2_rule.split(",") if p.strip()]
            p2_rule = {0: 0.0, 1: parts[0], 2: parts[1], 3: parts[2], 4: parts[3]} if len(parts) == 4 else {0: 0.0, 1: 0.1, 2: 0.25, 3: 0.5, 4: 1.0}
        elif isinstance(raw_p2_rule, dict):
            p2_rule = {int(k): float(v) for k, v in raw_p2_rule.items()}
        else:
            p2_rule = {0: 0.0, 1: 0.1, 2: 0.25, 3: 0.5, 4: 1.0}

        details = submission.get("details", {})
        anomalies = submission.get("anomalies", [])
        status_str = submission.get("status", "GRADED")
        exam_code = str(submission.get("exam_code", "")).strip().zfill(4)
        raw_exam_code = str(submission.get("raw_exam_code", exam_code)).strip()
        sbd_str = str(submission.get("sbd", "????????")).strip()
        if not student_name:
            student_name = str(submission.get("student_name", "")).strip()

        RADIUS = 13

        p1_stu = {int(k): str(v).upper() for k, v in details.get("part1", {}).items() if v}
        p2_stu = {int(k): {str(sk).lower(): str(sv).upper() for sk, sv in sdict.items()} for k, sdict in details.get("part2", {}).items() if sdict}
        p3_stu = {int(k): v for k, v in details.get("part3", {}).items() if v is not None}

        p1_keys = {int(k): str(v).upper() for k, v in key_dict.get("part1", {}).items() if str(v).strip()}
        p2_keys = {int(k): {str(sk).lower(): str(sv).upper() for sk, sv in sdict.items()} for k, sdict in key_dict.get("part2", {}).items() if sdict}
        p3_keys = {}
        for k, v in key_dict.get("part3", {}).items():
            if v is not None and str(v).strip() != "":
                try:
                    p3_keys[int(k)] = float(v)
                except ValueError:
                    pass

        # Tập hợp các câu/ý đang bị cờ nghi ngờ (UNCERTAIN) để khoanh vòng Cam
        p1_uncertain_qs = set()
        p2_uncertain_keys = set()
        for a in anomalies:
            atype = a.get("type", "")
            amsg = a.get("msg", "")
            if atype == "P1_UNCERTAIN":
                m = re.search(r"Câu\s+(\d+)", amsg)
                if m:
                    p1_uncertain_qs.add(int(m.group(1)))
            elif atype == "P2_UNCERTAIN":
                m = re.search(r"Câu\s+(\d+)([a-d])", amsg)
                if m:
                    p2_uncertain_keys.add((int(m.group(1)), m.group(2).lower()))

        # Thống kê số câu đúng từng phần để hiển thị vào khung điểm
        p1_ok = sum(1 for q, ans in p1_keys.items() if p1_stu.get(q) == ans)
        p2_ok = 0
        p2_total_sub = 0
        for q, smap in p2_keys.items():
            for sk, tf in smap.items():
                p2_total_sub += 1
                if p2_stu.get(q, {}).get(sk) == tf and p2_stu.get(q, {}).get(sk) in ("Đ", "S"):
                    p2_ok += 1
        p3_ok = 0
        for q, ev in p3_keys.items():
            sv_item = p3_stu.get(q)
            sv_val = None
            if isinstance(sv_item, dict) and sv_item.get("is_valid") and sv_item.get("normalized_value") is not None:
                sv_val = float(sv_item["normalized_value"])
            elif isinstance(sv_item, (int, float)):
                sv_val = float(sv_item)
            if sv_val is not None and abs(sv_val - ev) <= 1e-4:
                p3_ok += 1

        # 1. THẺ KẾT QUẢ CHẤM HIỆN ĐẠI Ở GÓC TRỐNG TRÊN-TRÁI (KHÔNG ĐÈ Ô GIÁM THỊ KÝ)
        box_tl, box_br = (105, 14), (440, 168)
        x1, y1 = box_tl
        x2, y2 = box_br
        is_review = (status_str == "NEEDS_REVIEW")
        header_bg = (15, 115, 217) if is_review else (110, 48, 30)  # Cam đậm / Indigo đậm (BGR)
        sbd_disp = cls._ascii_safe(sbd_str)
        code_disp = cls._ascii_safe(exam_code)

        # Bóng đổ nhẹ trên ROI cục bộ
        sh_x1, sh_y1, sh_x2, sh_y2 = x1 + 3, y1 + 3, x2 + 3, y2 + 3
        if sh_x2 < canvas.shape[1] and sh_y2 < canvas.shape[0]:
            roi_sh = canvas[sh_y1:sh_y2 + 1, sh_x1:sh_x2 + 1]
            overlay_sh = roi_sh.copy()
            cls._draw_rounded_rect(overlay_sh, (0, 0), (sh_x2 - sh_x1, sh_y2 - sh_y1), 10, (30, 35, 45), -1)
            cv2.addWeighted(overlay_sh, 0.12, roi_sh, 0.88, 0, roi_sh)

        # Thân thẻ trắng bo góc
        cls._draw_rounded_rect(canvas, box_tl, box_br, 10, (255, 255, 255), -1)
        # Thanh Header thẻ bo 2 góc trên
        cls._draw_rounded_rect(canvas, (x1, y1), (x2, y1 + 34), 10, header_bg, -1)
        cv2.rectangle(canvas, (x1, y1 + 20), (x2, y1 + 34), header_bg, -1)
        # Viền thẻ mảnh
        cls._draw_rounded_rect(canvas, box_tl, box_br, 10, (203, 213, 225), 1)

        # Chữ trên Header thẻ
        hdr_title = f"DOI SOAT ({len(anomalies)} co)" if is_review else "KET QUA CHAM"
        cv2.putText(canvas, hdr_title, (x1 + 11, y1 + 23), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (255, 255, 255), 1, cv2.LINE_AA)
        de_txt = f"De: {code_disp}"
        (de_w, _), _ = cv2.getTextSize(de_txt, cv2.FONT_HERSHEY_SIMPLEX, 0.46, 1)
        cv2.putText(canvas, de_txt, (x2 - de_w - 11, y1 + 23), cv2.FONT_HERSHEY_SIMPLEX, 0.46, (180, 235, 255), 1, cv2.LINE_AA)

        # Cột trái: Điểm tổng nổi bật
        cls._draw_centered_text(canvas, f"{sc.get('total', 0.0):.2f}", 171, 90, cv2.FONT_HERSHEY_DUPLEX, 1.05, (38, 38, 210), 2)
        cls._draw_centered_text(canvas, "/ 10 diem", 171, 122, cv2.FONT_HERSHEY_SIMPLEX, 0.43, (120, 125, 135), 1)

        # Đường phân cách dọc mảnh
        cv2.line(canvas, (238, y1 + 42), (238, y1 + 122), (226, 232, 240), 1, cv2.LINE_AA)

        # Cột phải: Điểm thành phần
        cv2.putText(canvas, f"P.I  : {sc.get('p1', 0.0):.2f}d ({p1_ok}/{len(p1_keys)})", (246, y1 + 58), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (75, 45, 30), 1, cv2.LINE_AA)
        cv2.putText(canvas, f"P.II : {sc.get('p2', 0.0):.2f}d ({p2_ok}/{p2_total_sub}y)", (246, y1 + 84), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (75, 45, 30), 1, cv2.LINE_AA)
        cv2.putText(canvas, f"P.III: {sc.get('p3', 0.0):.2f}d ({p3_ok}/{len(p3_keys)})", (246, y1 + 110), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (75, 45, 30), 1, cv2.LINE_AA)

        # Chân thẻ: Tên học sinh hoặc SBD
        cv2.line(canvas, (x1 + 8, y1 + 127), (x2 - 8, y1 + 127), (226, 232, 240), 1, cv2.LINE_AA)
        if student_name:
            name_disp = cls._ascii_safe(student_name)[:26]
            cv2.putText(canvas, f"HS: {name_disp}", (x1 + 11, y1 + 146), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (35, 110, 35), 1, cv2.LINE_AA)
        else:
            cv2.putText(canvas, f"SBD: {sbd_disp}", (x1 + 11, y1 + 146), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (70, 75, 85), 1, cv2.LINE_AA)

        # 2. CHẤM SỐ BÁO DANH
        if sbd_columns:
            for col_idx, col_data in enumerate(sbd_columns):
                char_digit = sbd_str[col_idx] if col_idx < len(sbd_str) else "?"
                if char_digit == "?" or not char_digit.isdigit():
                    pos_0 = col_data["digits"]["0"]
                    cls._highlight_bubble(canvas, (int(round(pos_0[0])), int(round(pos_0[1]))), cls.COLOR_RED, RADIUS)
                else:
                    if char_digit in col_data["digits"]:
                        pos_d = col_data["digits"][char_digit]
                        cls._highlight_bubble(canvas, (int(round(pos_d[0])), int(round(pos_d[1]))), cls.COLOR_GREEN, RADIUS)

        # 3. CHẤM MÃ ĐỀ
        if made_columns:
            is_all_correct = (raw_exam_code == exam_code and "?" not in raw_exam_code and len(raw_exam_code) == 4)
            for col_idx, col_data in enumerate(made_columns):
                raw_char = raw_exam_code[col_idx] if col_idx < len(raw_exam_code) else "?"
                target_char = exam_code[col_idx] if col_idx < len(exam_code) else "?"

                if is_all_correct:
                    if target_char in col_data["digits"]:
                        pos = col_data["digits"][target_char]
                        cls._highlight_bubble(canvas, (int(round(pos[0])), int(round(pos[1]))), cls.COLOR_GREEN, RADIUS)
                else:
                    if raw_char.isdigit() and raw_char in col_data["digits"]:
                        if raw_char != target_char:
                            pos_wrong = col_data["digits"][raw_char]
                            cls._highlight_bubble(canvas, (int(round(pos_wrong[0])), int(round(pos_wrong[1]))), cls.COLOR_RED, RADIUS)
                        else:
                            pos_right = col_data["digits"][raw_char]
                            cls._highlight_bubble(canvas, (int(round(pos_right[0])), int(round(pos_right[1]))), cls.COLOR_GREEN, RADIUS)
                    elif raw_char == "?":
                        pos_0 = col_data["digits"]["0"]
                        cls._highlight_bubble(canvas, (int(round(pos_0[0])), int(round(pos_0[1]))), cls.COLOR_RED, RADIUS)

                    if target_char.isdigit() and target_char in col_data["digits"] and target_char != raw_char:
                        pos_target = col_data["digits"][target_char]
                        cls._highlight_bubble(canvas, (int(round(pos_target[0])), int(round(pos_target[1]))), cls.COLOR_GREEN, RADIUS)

        # 4. CHẤM PHẦN I (TRẮC NGHIỆM): ĐÚNG = XANH | SAI = ĐỎ | KHÔNG TÔ = VÀNG
        for q_item in p1_coords:
            q_num = int(q_item["question"])
            if q_num not in p1_keys:
                continue

            correct_ans = p1_keys[q_num]
            stu_ans = p1_stu.get(q_num, "").strip()
            cx, cy = map(int, map(round, q_item["choices"][correct_ans]))

            if not stu_ans or stu_ans == "":
                cls._highlight_bubble(canvas, (cx, cy), cls.COLOR_YELLOW, RADIUS)
                if q_num in p1_uncertain_qs:
                    cv2.circle(canvas, (cx, cy), RADIUS + 4, cls.COLOR_ORANGE, 2, cv2.LINE_AA)
            elif stu_ans == correct_ans:
                cls._highlight_bubble(canvas, (cx, cy), cls.COLOR_GREEN, RADIUS)
                if q_num in p1_uncertain_qs:
                    cv2.circle(canvas, (cx, cy), RADIUS + 4, cls.COLOR_ORANGE, 2, cv2.LINE_AA)
            elif stu_ans == "MULTIPLE":
                # TÔ ĐÚP: Học sinh tô 2 ô trở lên -> Bị phạt 0 ĐIỂM câu này!
                # Khoanh ĐỎ vào các ô học sinh đã tô vi phạm
                double_opts = []
                for a in submission.get("anomalies", []):
                    if a.get("type") == "P1_DOUBLE_FILL" and f"Câu {q_num} " in a.get("msg", ""):
                        m = re.findall(r'\b([A-D])\b', a.get("msg", ""))
                        if m:
                            double_opts = m
                        break
                if not double_opts:
                    double_opts = ["A", "B", "C", "D"]

                for opt in double_opts:
                    if opt in q_item["choices"]:
                        ox, oy = map(int, map(round, q_item["choices"][opt]))
                        cls._highlight_bubble(canvas, (ox, oy), cls.COLOR_RED, RADIUS)
                # Đánh dấu đáp án chuẩn của barem
                cls._highlight_bubble(canvas, (cx, cy), cls.COLOR_GREEN, RADIUS - 4 if correct_ans in double_opts else RADIUS)
            else:
                if stu_ans in q_item["choices"]:
                    wx, wy = map(int, map(round, q_item["choices"][stu_ans]))
                    cls._highlight_bubble(canvas, (wx, wy), cls.COLOR_RED, RADIUS)
                    if q_num in p1_uncertain_qs:
                        cv2.circle(canvas, (wx, wy), RADIUS + 4, cls.COLOR_ORANGE, 2, cv2.LINE_AA)
                cls._highlight_bubble(canvas, (cx, cy), cls.COLOR_GREEN, RADIUS)

        # 5. CHẤM PHẦN II (ĐÚNG/SAI): ĐÚNG = XANH | SAI = ĐỎ | KHÔNG TÔ = VÀNG | NGHI NGỜ = CAM
        for q_item in p2_coords:
            q_num = int(q_item["question"])
            if q_num not in p2_keys:
                continue

            sub_map = p2_keys[q_num]
            stu_sub_map = p2_stu.get(q_num, {})
            correct_sub_cnt = 0

            for rk in ["a", "b", "c", "d"]:
                if rk not in sub_map:
                    continue
                exp_tf = sub_map[rk]
                stu_tf = stu_sub_map.get(rk, "").strip()

                tx, ty = map(int, map(round, q_item["rows"][rk]["true"]))
                fx, fy = map(int, map(round, q_item["rows"][rk]["false"]))

                correct_pos = (tx, ty) if exp_tf == "Đ" else (fx, fy)
                wrong_pos = (fx, fy) if exp_tf == "Đ" else (tx, ty)
                is_sub_uncertain = (q_num, rk) in p2_uncertain_keys

                if not stu_tf or stu_tf == "":
                    cls._highlight_bubble(canvas, correct_pos, cls.COLOR_YELLOW, RADIUS)
                    if is_sub_uncertain:
                        cv2.circle(canvas, correct_pos, RADIUS + 4, cls.COLOR_ORANGE, 2, cv2.LINE_AA)
                elif stu_tf == exp_tf:
                    correct_sub_cnt += 1
                    cls._highlight_bubble(canvas, correct_pos, cls.COLOR_GREEN, RADIUS)
                    if is_sub_uncertain:
                        cv2.circle(canvas, correct_pos, RADIUS + 4, cls.COLOR_ORANGE, 2, cv2.LINE_AA)
                else:
                    if stu_tf in ["Đ", "S"]:
                        cls._highlight_bubble(canvas, wrong_pos, cls.COLOR_RED, RADIUS)
                        if is_sub_uncertain:
                            cv2.circle(canvas, wrong_pos, RADIUS + 4, cls.COLOR_ORANGE, 2, cv2.LINE_AA)
                    elif stu_tf == "ĐS":
                        cls._highlight_bubble(canvas, (tx, ty), cls.COLOR_RED, RADIUS)
                        cls._highlight_bubble(canvas, (fx, fy), cls.COLOR_RED, RADIUS)
                    cls._highlight_bubble(canvas, correct_pos, cls.COLOR_GREEN, RADIUS)

        # 6. CHẤM PHẦN III (TRẢ LỜI NGẮN): ĐÚNG = XANH | SAI = ĐỎ | KHÔNG TÔ = VÀNG
        for q_item in p3_coords:
            q_num = int(q_item["question"])
            if q_num not in p3_keys:
                continue

            exp_v = p3_keys[q_num]
            stu_item = p3_stu.get(q_num)

            is_valid = False
            stu_v = None
            raw_str = ""
            stu_digits_list = []

            if isinstance(stu_item, dict):
                is_valid = stu_item.get("is_valid", False)
                stu_v = stu_item.get("normalized_value")
                raw_str = stu_item.get("raw_string", "")
                stu_digits_list = stu_item.get("digits")
                if not stu_digits_list and raw_str:
                    # Khôi phục danh sách ô đã tô từ raw_string (VD: "-1,2[34]_") để chấm đỏ chuẩn xác
                    s_clean = raw_str.lstrip("-").replace(",", "")
                    stu_digits_list = []
                    idx_s = 0
                    while idx_s < len(s_clean) and len(stu_digits_list) < 4:
                        ch = s_clean[idx_s]
                        if ch == "[":
                            end_b = s_clean.find("]", idx_s)
                            if end_b != -1:
                                stu_digits_list.append(list(s_clean[idx_s + 1:end_b]))
                                idx_s = end_b + 1
                                continue
                        elif ch == "_":
                            stu_digits_list.append([])
                        elif ch.isdigit():
                            stu_digits_list.append([ch])
                        idx_s += 1
                elif not stu_digits_list:
                    stu_digits_list = [[], [], [], []]
            elif isinstance(stu_item, (int, float)):
                stu_v = float(stu_item)
                is_valid = True
                raw_str = str(stu_item)

            is_correct = (is_valid and stu_v is not None and abs(stu_v - exp_v) <= 1e-4)
            is_blank = (not raw_str or raw_str.replace("_", "").strip() == "") and not is_correct

            has_exp_minus, exp_comma_pos, exp_digit_slots = cls._expected_p3_slots(exp_v)

            def _highlight_expected_p3(color):
                if has_exp_minus:
                    sx, sy = map(int, map(round, q_item["sign"]))
                    cls._highlight_bubble(canvas, (sx, sy), color, RADIUS)
                if exp_comma_pos in [1, 2] and exp_comma_pos <= len(q_item["comma_positions"]):
                    cpos = q_item["comma_positions"][exp_comma_pos - 1]
                    cls._highlight_bubble(canvas, (int(cpos[0]), int(cpos[1])), color, RADIUS)
                for c_i, d_char in exp_digit_slots:
                    if 0 <= c_i < 4 and d_char in q_item["digits"]:
                        pos = q_item["digits"][d_char][c_i]
                        cls._highlight_bubble(canvas, (int(pos[0]), int(pos[1])), color, RADIUS)

            if is_correct:
                _highlight_expected_p3(cls.COLOR_GREEN)

            elif is_blank:
                _highlight_expected_p3(cls.COLOR_YELLOW)

            else:
                stu_has_minus = bool(stu_item.get("has_minus", raw_str.startswith("-"))) if isinstance(stu_item, dict) else (isinstance(stu_item, (int, float)) and float(stu_item) < 0)
                stu_comma_hits = stu_item.get("comma_hits", []) if isinstance(stu_item, dict) else []
                if stu_has_minus:
                    sx, sy = map(int, map(round, q_item["sign"]))
                    cls._highlight_bubble(canvas, (sx, sy), cls.COLOR_RED, RADIUS)
                for c_idx in stu_comma_hits:
                    if 1 <= int(c_idx) <= len(q_item["comma_positions"]):
                        cpos = q_item["comma_positions"][int(c_idx) - 1]
                        cls._highlight_bubble(canvas, (int(cpos[0]), int(cpos[1])), cls.COLOR_RED, RADIUS)
                for c_i, hits in enumerate(stu_digits_list):
                    for d_char in hits:
                        if d_char in q_item["digits"]:
                            pos = q_item["digits"][d_char][c_i]
                            cls._highlight_bubble(canvas, (int(pos[0]), int(pos[1])), cls.COLOR_RED, RADIUS)
                _highlight_expected_p3(cls.COLOR_GREEN)

        # 7. THANH CHÚ THÍCH MÀU SẮC Ở CHÂN PHIẾU (LEGEND BAR)
        cv2.rectangle(canvas, (120, 2472), (1650, 2514), (255, 255, 255), -1)
        cv2.rectangle(canvas, (120, 2472), (1650, 2514), (190, 195, 205), 1)
        legend_items = [
            (170, cls.COLOR_GREEN, "Xanh: Dung / Dap an"),
            (540, cls.COLOR_RED, "Do: Sai / To dup"),
            (890, cls.COLOR_YELLOW, "Vang: Bo trong"),
            (1230, cls.COLOR_ORANGE, "Cam: Nghi ngo (To mo)")
        ]
        for lx, lcolor, ltext in legend_items:
            cv2.circle(canvas, (lx, 2493), 10, lcolor, -1, cv2.LINE_AA)
            cv2.circle(canvas, (lx, 2493), 10, (60, 60, 60), 1, cv2.LINE_AA)
            cv2.putText(canvas, ltext, (lx + 20, 2500), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (40, 45, 55), 2, cv2.LINE_AA)

        return canvas

    @staticmethod
    def export_all_to_pdf(graded_bgr_list: List[np.ndarray], output_pdf_path: Path):
        """Hàm dự phòng xuất PDF bằng PyMuPDF - không phụ thuộc Pillow."""
        import pymupdf

        if not graded_bgr_list:
            return

        doc = pymupdf.open()
        try:
            for bgr in graded_bgr_list:
                h, w = bgr.shape[:2]
                ok, buf = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, 90])
                if not ok:
                    continue
                page = doc.new_page(width=w, height=h)
                page.insert_image(pymupdf.Rect(0, 0, w, h), stream=buf.tobytes())

            if len(doc) > 0:
                output_pdf_path.parent.mkdir(exist_ok=True, parents=True)
                doc.save(str(output_pdf_path), deflate=True)
                print(f"[OK] Da xuat thanh cong tep PDF: {output_pdf_path.name}")
        finally:
            doc.close()