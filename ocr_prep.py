# -*- coding: utf-8 -*-
"""
2027 巴哈大赛答题本地极速预处理引擎（离线 RapidOCR + 单多选图标像素识别 + 规则原文自动预检索）。
用途：
  在 slice_img.ps1 切完高清切片后自动触发，于本机完成：
  1. 高速离线识别全部切片文字（RapidOCR PP-OCRv4，关闭冗余方向分类器提速）；
  2. 利用 OpenCV 像素几何特征区分选项行首的单选圆圈（○）与多选方框（□/£），避免误判汉字“只/口”；
  3. 剔除切片边界被裁扁的半截残行，利用锚点对齐去重并结合行距切分每道题；
  4. 利用文档频次加权检索为每道题自动附上 2027 规则最相关原文条款，
     输出紧凑、按字节控制大小的 slices/bundle.txt，保留原图切片以便核对。
"""
from rulebook import read_pages
import concurrent.futures
import glob
import math
import os
import re
import sys
import time
from difflib import SequenceMatcher

import cv2
import numpy as np

sys.stdout.reconfigure(encoding="utf-8")

# 两个模式用独立输出目录，练习绝不覆盖真实截图。
DEMO_MODE = sys.argv[1:] == ["--demo"]
CACHE_DIR = os.path.dirname(os.path.abspath(__file__))
SLICES_DIR = os.path.join(CACHE_DIR, "demo-slices" if DEMO_MODE else "slices")
BUNDLE_PATH = os.path.join(SLICES_DIR, "bundle.txt")
MAX_BUNDLE_BYTES = 43500

# 条款号前缀数字提取与常见度量单位判定（无正则回溯，防止 B.1.25mm / B.1.5 mm / B.10.15% 被误判成条款号）
_RULE_ID_NUM_HEAD_RE = re.compile(r"^([A-Fa-f])\s*\.\s*([1-9]\d*(?:\s*\.\s*\d+)*)")
_OPTION_UNIT_AFTER_NUM_RE = re.compile(
    r"^\s*(?:mm|cm|dm|km|m|kg|mg|g|ml|l|rpm|ms|us|ns|s|h|min|kv|mv|v|ma|a|kw|w|kn|n|gpa|mpa|kpa|pa|dba|db|mhz|khz|hz|mω|kω|mΩ|kΩ|Ω|ω|%|％|°|℃|°c|/|毫米|厘米|分米|米|千米|千克|公斤|克|毫升|升|秒|分钟|小时|英寸|英尺|倍|圈|个|次|组|件|支|人|辆|项|天|年|分)(?![A-Za-z])",
    re.IGNORECASE,
)


def _is_rule_id_prefix(text: str) -> bool:
    """无回溯精确判断行首是否为规则条款号（如 A.1.1 赛事目标、B.3.5.1、A.1 管理规则），绝不误伤 B.1.25mm / B.1.5 mm / B.10.15% / A.10mm。"""
    m = _RULE_ID_NUM_HEAD_RE.match(text)
    if not m:
        return False
    rest = text[m.end():]
    # 完整数字串后若紧跟（可选空格+）任意度量/比例/计数单位，必为真实数字选项而非条款号
    if _OPTION_UNIT_AFTER_NUM_RE.match(rest):
        return False
    segs = re.findall(r"\d+", m.group(2))
    seg_cnt = len(segs)
    if seg_cnt >= 3:
        # 三段及以上数字（如 B.3.5.1 / F.1.3.2 / F.1.2.1.2. 错过门），后接行尾、点、空白或中文标点均视为条款号
        return (not rest) or bool(re.match(r"^(?:\.|\s|[\u4e00-\u9fff（(【\[:：-])", rest))
    if seg_cnt == 2:
        # 两段数字（如 A.1.1 赛事目标 / C.3.9 评分）需后接中文标题，保护独立无单位小数选项（如 B.1.25）
        return bool(re.match(r"^\s*\.?\s*[\u4e00-\u9fff]", rest))
    # 单段数字条款（如 A.1 管理规则 / B.10 驾驶舱）需后接空格与至少 2 个中文非单位标题字
    return bool(re.match(r"^\s+[\u4e00-\u9fff]{2,}", rest))


# 手机端多选框 □ 映射为 £ 后，OCR 常将其识成行首“王”或“E”；采用窄黑名单排除极少数真实中文词（如“王某参赛”“E级材料”）
_WANG_CHECK_RE = re.compile(r"^王(?![某者朝牌国室子后府爷])[\u4e00-\u9fff]")
_E_CHECK_RE = re.compile(r"^E(?:OEM|(?![级类档型组区段号项款条])[\u4e00-\u9fff])")
# 仅当行首 0 紧跟典型规则句首长词时视为圆圈误识，绝不损伤 0分 / 0 圈 / 0.9mm / 0° / 0
_ZERO_RADIO_RE = re.compile(r"^0(?=(?:允许|禁止|不得|不能|不可|必须|严禁|所有|任何|车手|车辆|车队|赛车|驾驶|油箱|电池|发动|制动|防滚|灭火|安全|关于|下列))")

# 规则检索高频停用词（过滤无区分度的通用词，提升核心技术词命中精度）
STOPWORDS = {
    "关于", "下列", "说法", "正确", "错误", "的是", "的有", "以下", "哪些", "哪项",
    "巴哈", "大赛", "赛车", "车辆", "车队", "规则", "要求", "规定", "必须", "不得",
    "可以", "允许", "禁止", "应当", "或者", "以及", "任何", "所有", "进行", "采用",
    "使用", "设置", "安装", "满足", "符合", "包括", "属于", "需要", "超过", "小于",
    "大于", "不小", "不大", "不能", "没有", "之间", "以内", "以上", "以下", "其中",
    "赛季", "中国", "汽车", "工程", "学会", "2027", "2026", "2025", "bsc", "相关",
    "结构", "系统", "组成", "功能", "方式", "形式", "情况", "条件", "标准", "时间",
}


def _detect_light_solid_web_marker(gray: np.ndarray, box) -> str:
    """
    识别官方在线答题网页选项左侧的浅灰实心选框（多选圆角方框 vs 单选实心圆）。
    仅在已确认行首为 A./A．/A、等选项字母时调用，绝不误伤普通正文或无选框的纯字母题。
    """
    xs = [p[0] for p in box]
    ys = [p[1] for p in box]
    x0, y0 = int(min(xs)), int(min(ys))
    y1 = int(max(ys))
    h = max(12, y1 - y0)
    H, W = gray.shape

    rx0 = max(0, x0 - int(h * 1.85))
    rx1 = max(rx0 + 4, x0 - 4)
    # 网页卡片选项若发生 2 行折行，浅灰选框垂直居中于卡片中部，故向下扩展 1.45*h
    ry0 = max(0, y0 - int(h * 0.30))
    ry1 = min(H, y1 + int(h * 1.45))
    if rx1 - rx0 < 10 or ry1 - ry0 < 10:
        return ""

    roi = gray[ry0:ry1, rx0:rx1]
    # 官方网页卡片背景通常为亮白/极浅灰（>=240），浅灰实心选框灰度多在 180..236 之间
    bg_med = float(np.median(roi))
    if bg_med < 238.0:
        return ""

    hi_thr = min(236, int(bg_med) - 8)
    mask = ((roi >= 170) & (roi <= hi_thr)).astype(np.uint8) * 255
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return ""

    for cnt in contours:
        bx, by, bw_w, bw_h = cv2.boundingRect(cnt)
        if not (10 <= bw_w <= max(28, int(h * 1.35)) and 10 <= bw_h <= max(28, int(h * 1.35))):
            continue
        aspect = bw_w / float(bw_h)
        if not (0.78 <= aspect <= 1.28):
            continue
        patch = mask[by : by + bw_h, bx : bx + bw_w]
        cy0, cy1 = max(1, bw_h // 4), max(2, (bw_h * 3) // 4)
        cx0, cx1 = max(1, bw_w // 4), max(2, (bw_w * 3) // 4)
        center_fill = float(np.mean(patch[cy0:cy1, cx0:cx1] > 0))
        # 实心浅灰选框中心填充率接近 1.0，排除空心边框或细线条
        if center_fill < 0.80:
            continue
        area = cv2.contourArea(cnt)
        fill_ratio = area / float(bw_w * bw_h)
        csz = max(2, int(round(min(bw_w, bw_h) * 0.22)))
        corners = [
            patch[0:csz, 0:csz],
            patch[0:csz, bw_w - csz : bw_w],
            patch[bw_h - csz : bw_h, 0:csz],
            patch[bw_h - csz : bw_h, bw_w - csz : bw_w],
        ]
        corner_hits = sum(1 for cp in corners if np.mean(cp > 0) >= 0.45)
        if fill_ratio >= 0.83 and corner_hits >= 3:
            return "CHECK"
        if 0.62 <= fill_ratio < 0.83 and corner_hits <= 2:
            return "RADIO"
    return ""


def _detect_leading_marker_info(gray: np.ndarray, box, text: str):
    """
    结合 OCR 首字符与 OpenCV 像素几何特征，判断该行左侧是否为单选圆圈(○)或多选方框(□)。
    返回: (marker, is_weak_geo)
      - marker: 'RADIO' (单选○) | 'CHECK' (多选□/£) | 'ALPHA' (A./B./C./D.) | '' (普通正文/题干)
      - is_weak_geo: True 仅表示无明确文字图标、外轮廓面积比极低(<0.15)且无内轮廓的弱几何候选（供切题阶段排除汉字笔画误判）
    """
    t = text.strip()
    # 带圈序号 ①..⑩ 属于题干条件编号，避免其圆形外框被 OpenCV 误判为单选圆圈 ○
    if re.match(r"^[①②③④⑤⑥⑦⑧⑨⑩]", t):
        return "", False
    if re.match(r"^[A-Ea-e][\.．、\s]", t) and not _is_rule_id_prefix(t):
        web_mk = _detect_light_solid_web_marker(gray, box)
        return (web_mk if web_mk else "ALPHA"), False
    # 手机端文档预览常把多选框 □ 映射为 £，OCR 常将其识为 £、“王”或“E”（已排除王某/E级等极少数正常词）
    if t.startswith("£") or _WANG_CHECK_RE.match(t) or _E_CHECK_RE.match(t):
        return "CHECK", False

    xs = [p[0] for p in box]
    ys = [p[1] for p in box]
    x0, y0 = int(min(xs)), int(min(ys))
    x1, y1 = int(max(xs)), int(max(ys))
    h = max(12, y1 - y0)
    H, W = gray.shape

    # 扫描行首及左侧区域
    rx0 = max(0, int(x0 - h * 1.6))
    rx1 = min(W, int(x0 + h * 1.35))
    ry0 = max(0, int(y0 - h * 0.25))
    ry1 = min(H, int(y1 + h * 0.25))
    if rx1 - rx0 < 8 or ry1 - ry0 < 8:
        return "", False

    roi = gray[ry0:ry1, rx0:rx1]
    _, bw = cv2.threshold(roi, 185, 255, cv2.THRESH_BINARY_INV)
    contours, hierarchy = cv2.findContours(bw, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if not contours or hierarchy is None:
        return "", False

    roi_h = ry1 - ry0
    candidates = []
    for idx, cnt in enumerate(contours):
        if hierarchy[0][idx][3] != -1:
            continue
        bx, by, bw_w, bw_h = cv2.boundingRect(cnt)
        # 必须是最靠左的位置
        if bx > (x0 - rx0) + h * 0.45:
            continue
        # 选项符号高度一般至少占标准字高的 44% 以上；用 min(h, 26) 防止含“±”等拉高文本框时误杀正常方框/圆圈
        ref_h = min(h, 26)
        if bw_w < max(8, ref_h * 0.44) or bw_h < max(8, ref_h * 0.44):
            continue
        if bw_w > h * 1.25 or bw_h > h * 1.25:
            continue
        aspect = bw_w / float(bw_h)
        if not (0.80 <= aspect <= 1.25):
            continue

        # 关键防误判：独立选项图标的上方（含向右上微扩以拦截“可”字头顶长横）和下方不应紧贴其他笔画
        rx_check_end = min(bw.shape[1], bx + bw_w + max(3, int(h * 0.28)))
        above_ink = float(np.mean(bw[max(0, by - max(4, int(h * 0.32))) : by, bx : rx_check_end] > 0)) if by > 1 else 0.0
        below_end = min(roi_h, by + bw_h + max(4, int(h * 0.35)))
        below_ink = float(np.mean(bw[by + bw_h : below_end, bx : rx_check_end] > 0)) if below_end > by + bw_h else 0.0
        if above_ink > 0.05 or below_ink > 0.05:
            continue

        # 判断是否空心（内部中心留白）
        patch = bw[by : by + bw_h, bx : bx + bw_w]
        cy0, cy1 = int(bw_h * 0.30), max(int(bw_h * 0.30) + 1, int(bw_h * 0.70))
        cx0, cx1 = int(bw_w * 0.30), max(int(bw_w * 0.30) + 1, int(bw_w * 0.70))
        center_ink = float(np.mean(patch[cy0:cy1, cx0:cx1] > 0))
        if center_ink > 0.25:
            continue

        # 外框四边中点均应有笔画
        mid_y, mid_x = bw_h // 2, bw_w // 2
        pad = max(2, int(min(bw_w, bw_h) * 0.22))
        edges_ok = sum([
            int(np.any(patch[0:pad, mid_x - 1 : mid_x + 2] > 0)),
            int(np.any(patch[bw_h - pad : bw_h, mid_x - 1 : mid_x + 2] > 0)),
            int(np.any(patch[mid_y - 1 : mid_y + 2, 0:pad] > 0)),
            int(np.any(patch[mid_y - 1 : mid_y + 2, bw_w - pad : bw_w] > 0)),
        ])
        if edges_ok < 3:
            continue

        # 区分方框与圆圈：正方形 4 个角点有黑像素，圆形 4 个角点为空白
        c_sz = max(2, int(round(min(bw_w, bw_h) * 0.16)))
        corners = [
            patch[0:c_sz, 0:c_sz],
            patch[0:c_sz, bw_w - c_sz : bw_w],
            patch[bw_h - c_sz : bw_h, 0:c_sz],
            patch[bw_h - c_sz : bw_h, bw_w - c_sz : bw_w],
        ]
        corner_hits = sum(1 for c in corners if np.mean(c > 0) >= 0.18)
        area = cv2.contourArea(cnt)
        fill_ratio = area / float(bw_w * bw_h)
        has_inner = hierarchy[0][idx][2] != -1
        candidates.append((bx, corner_hits, fill_ratio, bw_w, bw_h, has_inner))

    if not candidates:
        if re.match(r"^[○●◎]", t):
            return "RADIO", False
        if re.match(r"^[□■囗]", t):
            return "CHECK", False
        # Word 多选方框 □ 在个别行偶尔被 OCR 直接识成汉字“口”，排除常见“口”开头词后按多选框处理
        if re.match(r"^口(?![头径令号岸述腔罩渴碑袋算红感味试角气才供供])[\u4e00-\u9fff0-9A-Za-z]", t):
            return "CHECK", False
        return "", False

    candidates.sort(key=lambda item: item[0])
    bx, corner_hits, fill_ratio, bw_w, bw_h, has_inner = candidates[0]

    has_explicit_text_icon = bool(re.match(r"^[○●◎□■囗£]", t))
    is_weak_geo = (not has_explicit_text_icon) and (not has_inner) and (fill_ratio < 0.15)

    if corner_hits >= 3 or (corner_hits >= 2 and fill_ratio >= 0.86):
        return "CHECK", is_weak_geo
    if corner_hits <= 1:
        return "RADIO", is_weak_geo
    if re.match(r"^[□■囗口]", t):
        return "CHECK", is_weak_geo
    if re.match(r"^[○●O0◎]", t):
        return "RADIO", is_weak_geo
    return ("CHECK" if fill_ratio >= 0.84 else "RADIO"), is_weak_geo


def detect_leading_marker(gray: np.ndarray, box, text: str) -> str:
    """对外兼容接口：返回该行行首图标类型（RADIO / CHECK / ALPHA / ''）。"""
    mk, _ = _detect_leading_marker_info(gray, box, text)
    return mk


def clean_option_text(text: str, marker: str) -> str:
    """清理 OCR 误附带在选项开头的图标残影及严格位于行尾的 Word 回车符残影（不损伤数值、小数、范围与单位）。"""
    orig = text.strip()
    s = orig
    if marker == "RADIO":
        # 仅剥明确图标符；字母 O/o 后接中文、空格或带单位/两位以上数值时剥除（如 O10mm/O162cm），绝不砍 OEM/O2；数字 0 仅后接句首规则长词时剥除，绝不砍 0分/0 圈/0.9mm/0°/0
        s = re.sub(r"^[○●◎□■]\s*", "", s)
        s = re.sub(r"^口(?![头径令号岸述腔罩渴碑袋算红感味试角气才供])\s*", "", s)
        s = re.sub(
            r"^[Oo](?=\s+|[\u4e00-\u9fff]|\d{2,}|\d+\s*(?:mm|cm|m|kg|rpm|°|%|L|V|A|Ω|kΩ|mΩ|MPa|kPa|dBA|秒|分|天|年|个|次|组|件|支|人|辆))\s*",
            "",
            s,
        )
        s = _ZERO_RADIO_RE.sub("", s)
    elif marker == "CHECK":
        s = re.sub(r"^[□■囗£○●◎]\s*", "", s)
        s = re.sub(r"^口(?![头径令号岸述腔罩渴碑袋算红感味试角气才供])\s*", "", s)
        s = re.sub(
            r"^[Oo](?=\s+|[\u4e00-\u9fff]|\d{2,}|\d+\s*(?:mm|cm|m|kg|rpm|°|%|L|V|A|Ω|kΩ|mΩ|MPa|kPa|dBA|秒|分|天|年|个|次|组|件|支|人|辆))\s*",
            "",
            s,
        )
        s = _ZERO_RADIO_RE.sub("", s)
        if _WANG_CHECK_RE.match(s) or _E_CHECK_RE.match(s):
            s = s[1:]
    # 仅清理严格位于行尾（$）的 Word 段落标记“↵”误识残影，绝不用 \b 且绝不清数字 4 或运算符 +/-
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(mm|cm|kg|rpm|MPa|kPa|dBA|kΩ|mΩ)[eoacput←↵]$", r"\1\2", s)
    s = re.sub(r"(?<=[\u4e00-\u9fff。；，）])([upt←↵]|mmo)$", lambda m: "mm" if m.group(1) == "mmo" else "", s)
    s = s.strip()
    # 绝不因过度清洗把有效单字符（如 "0"）抹成空串
    return s if s else orig


_CPU_OCR = None


def _init_cpu_worker():
    """多进程降级模式初始化：每个 CPU 子进程仅加载一次 RapidOCR 模型。"""
    global _CPU_OCR
    from rapidocr_onnxruntime import RapidOCR

    _CPU_OCR = RapidOCR(use_cls=False, intra_op_num_threads=1, inter_op_num_threads=1, rec_batch_num=16)


def ocr_single_image(task, ocr=None):
    """对单张切片执行 RapidOCR + 选项图标像素检测（优先复用 GPU/子进程已加载模型）。"""
    img_path, idx, total = task
    if ocr is None:
        ocr = _CPU_OCR
    if ocr is None:
        from rapidocr_onnxruntime import RapidOCR

        ocr = RapidOCR(use_cls=False, intra_op_num_threads=1, inter_op_num_threads=1, rec_batch_num=16)
    data = np.fromfile(img_path, dtype=np.uint8)
    img_bgr = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img_bgr is None:
        return os.path.basename(img_path), []
    H, W = img_bgr.shape[:2]

    # 对超宽手机高清截图（如 1440px）等比缩放到 960px 宽再识别，减少推理像素数（磁盘原切片不变）
    if W > 1050:
        scale = 960.0 / float(W)
        img_bgr = cv2.resize(img_bgr, (960, int(round(H * scale))), interpolation=cv2.INTER_AREA)
        H, W = img_bgr.shape[:2]
    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)

    res, _ = ocr(img_bgr, use_det=True, use_cls=False, use_rec=True)
    if not res:
        return os.path.basename(img_path), []

    items = []
    for box, txt, score in res:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        y0, x0, y1, x1 = min(ys), min(xs), max(ys), max(xs)
        # 过滤非首片最顶边或非末片最底边被切片裁扁的半截文字（完整版必存在于相邻切片重叠区）
        if idx > 0 and y0 <= 3:
            continue
        if idx < total - 1 and y1 >= H - 3:
            continue
        t_raw = txt.strip()
        # 过滤浏览器最右边缘的翻译悬浮球（如单字“译”），避免同行合并污染选项行首
        if x0 >= W * 0.90 and (x1 - x0) <= 45 and t_raw in ("译", "翻译"):
            continue
        # 过滤末片底部居中深色按钮（如蓝色“提交”按钮），避免粘入最后一题末项
        if (
            idx == total - 1
            and x0 >= W * 0.28
            and x1 <= W * 0.72
            and t_raw in ("提交", "提交答案", "确认提交")
        ):
            btn_patch = gray[max(0, int(y0) - 6) : min(H, int(y1) + 6), max(0, int(x0) - 18) : min(W, int(x1) + 18)]
            if btn_patch.size > 0 and float(np.median(btn_patch)) < 180.0:
                continue
        items.append((y0, x0, y1, x1, box, txt, float(score)))
    items.sort(key=lambda it: (it[0], it[1]))

    # 合并同一水平行的多个文本框
    merged = []
    for it in items:
        y0, x0, y1, x1, box, txt, score = it
        if merged:
            py0, px0, py1, px1, pbox, ptxt, pscore = merged[-1]
            ph = max(10, py1 - py0)
            if abs(y0 - py0) < ph * 0.55 and x0 > px1 - 10:
                new_box = [[px0, min(py0, y0)], [x1, min(py0, y0)], [x1, max(py1, y1)], [px0, max(py1, y1)]]
                merged[-1] = (min(py0, y0), px0, max(py1, y1), x1, new_box, ptxt + " " + txt, min(pscore, score))
                continue
        merged.append(it)

    lines = []
    for y0, x0, y1, x1, box, txt, score in merged:
        t = txt.strip()
        # 放行所有单汉字、字母、数字与完整数学/物理/单位符号（不误删独立折行的“不/否/E/±/°/Ω/≤/≥/%/+/-/×/÷/=/.等”），仅剔除空白或孤立杂点
        if not t or (len(t) <= 1 and not re.match(r"^[\u4e00-\u9fffA-Za-z0-9±°Ωω≤≥%％<>+−\-×÷=≈≠\.∞√πηΔμφΦøØ℃‰∠/]$", t)):
            continue
        # 严格限定仅在首片最顶栏（idx == 0 且 y0 < 95）过滤手机状态栏（时间/信号/电量/网速/页码前缀），正文 y>=95 绝不误删 75%、1/3 轴距、14:35、205GPa
        if idx == 0 and y0 < 95:
            if (
                re.match(r"^\d{1,2}:\d{2}$", t)
                or re.search(r"(?:\bKB/s\b|\bMB/s\b|\b5G\b|\b4G\b|\bWi-?Fi\b|^\d{1,3}%$|\s\d{1,3}%$)", t, re.IGNORECASE)
                or re.match(r"^\d{1,2}/\d{1,2}$", t)
                or (x0 > W * 0.45 and re.match(r"^[\d\.\s:I|l/%]+$", t))
            ):
                continue
            t = re.sub(r"^\d{1,2}/\d{1,2}\s+", "", t)
        # 仅在首片顶部且明显为孤立文件名时过滤文档标题栏（如 第一套.docx），不误伤正文句子
        if idx == 0 and y0 < 200 and len(t) <= 36 and not re.search(r"[？?。，：:]", t) and re.search(r"\.(docx?|pdf|wps|xlsx?|txt)$", t, re.IGNORECASE):
            continue
        marker, is_weak_geo = _detect_leading_marker_info(gray, box, t)
        cleaned = clean_option_text(t, marker)
        if not cleaned:
            continue
        lines.append({
            "slice": os.path.basename(img_path),
            "x": int(x0),
            "x1": int(x1),
            "y": int(y0),
            "y1": int(y1),
            "h": int(max(10, y1 - y0)),
            "marker": marker,
            "weak_marker": bool(is_weak_geo),
            "raw_text": t,
            "text": cleaned,
            "raw_score": float(score),
            "score": round(score, 3),
        })
    return os.path.basename(img_path), lines


def _has_semantic_conflict(t1: str, t2: str) -> bool:
    """重叠去重防误吞守卫：两行含不同数值或相反否定/约束词与关键符号时，禁止按相似度互相覆盖。"""
    # 先归一化数字与小数点间的偶然空格（如 0. 9mm -> 0.9mm），防止把同一物理行误判为冲突导致重复选项
    s1 = re.sub(r"(\d)\s*\.\s*(\d)", r"\1.\2", t1)
    s2 = re.sub(r"(\d)\s*\.\s*(\d)", r"\1.\2", t2)
    nums1 = re.findall(r"\d+(?:\.\d+)?", s1)
    nums2 = re.findall(r"\d+(?:\.\d+)?", s2)
    if (nums1 or nums2) and nums1 != nums2:
        return True
    # 否定/禁止极性词与关键比较符号集合不一致时禁止覆盖（如 允许使用 vs 不允许使用 / 禁止使用）
    # 注意不把“允许/必须”单列为全等检查项，避免真实切片重叠区 OCR 形近错字（如 允许 vs 充许）误报冲突产生重复行；
    # 改为显式检测“允许 ↔ 必须”两词互斥替换，兼顾语义防误吞与真实去重稳定性
    neg_pat = r"严禁|禁止|不允许|不得|不能|不可|不小|不大|不超|不低|不高|未|无|不|否|非|≤|≥|±|%|<|>"
    k1 = re.findall(neg_pat, s1)
    k2 = re.findall(neg_pat, s2)
    if k1 != k2:
        return True
    if ("允许" in s1 and "必须" in s2 and "必须" not in s1) or ("必须" in s1 and "允许" in s2 and "允许" not in s1):
        return True
    return False


def _is_overlap_frag(short_txt: str, full_txt: str) -> bool:
    """判断 short_txt 是否为 full_txt 在切片边缘被裁截的无冲突残影。"""
    if _has_semantic_conflict(short_txt, full_txt):
        return False
    if len(short_txt) < len(full_txt) and short_txt[: max(2, len(short_txt) - 2)] in full_txt:
        return True
    return SequenceMatcher(None, short_txt, full_txt).ratio() >= 0.60


def merge_slices_dedup(slice_results):
    """合并多张切片文本，基于尾部与头部最佳锚点精准去除重叠重复行（带前后双向数值/否定词冲突守卫与核图标记）。"""
    all_lines = []
    for sname, lines in slice_results:
        if not lines:
            continue
        if not all_lines:
            all_lines.extend(lines)
            continue

        # 在上一切片尾部 12 行与本切片头部 12 行中找最佳对齐重叠块
        tail_n = min(12, len(all_lines))
        head_n = min(12, len(lines))
        best_cut_all = len(all_lines)
        best_start_new = 0
        best_score = 0
        # 若检测到“存在公共锚点但前方或后方对齐行发生语义冲突”，记录最佳冲突偏移 offset = i - j，避免静默吞行或重复公共项
        best_conflict = None  # (match_count, -conflict_count, offset)

        for i in range(len(all_lines) - tail_n, len(all_lines)):
            for j in range(head_n):
                if (
                    not _has_semantic_conflict(all_lines[i]["text"], lines[j]["text"])
                    and SequenceMatcher(None, all_lines[i]["text"], lines[j]["text"]).ratio() >= 0.78
                ):
                    # 统计从 (i, j) 开始连续无冲突匹配了多少行
                    m_cnt = 0
                    while i + m_cnt < len(all_lines) and j + m_cnt < len(lines):
                        if (
                            not _has_semantic_conflict(all_lines[i + m_cnt]["text"], lines[j + m_cnt]["text"])
                            and SequenceMatcher(None, all_lines[i + m_cnt]["text"], lines[j + m_cnt]["text"]).ratio() >= 0.75
                        ):
                            m_cnt += 1
                        else:
                            break

                    # 1) 检查候选锚点前方即将被跳过的对齐行（j > 0），防止后锚点跳过前方数值/否定词冲突
                    front_ok = True
                    front_conflict = False
                    if j > 0:
                        if i < j:
                            front_ok = False
                        else:
                            for k in range(1, j + 1):
                                pa = all_lines[i - k]["text"]
                                pb = lines[j - k]["text"]
                                if _has_semantic_conflict(pa, pb):
                                    front_ok = False
                                    front_conflict = True
                                    break
                                if not _is_overlap_frag(pb, pa) and SequenceMatcher(None, pa, pb).ratio() < 0.75:
                                    front_ok = False
                                    break

                    # 2) 检查候选锚点后方未匹配尾部（dist_to_end > 0），防止前锚点覆盖后续冲突或独立选项
                    dist_to_end = len(all_lines) - (i + m_cnt)
                    back_ok = True
                    back_conflict = False
                    if dist_to_end > 0:
                        if (j + m_cnt) < len(lines) and _has_semantic_conflict(
                            all_lines[i + m_cnt]["text"], lines[j + m_cnt]["text"]
                        ):
                            back_ok = False
                            back_conflict = True
                        elif dist_to_end > 1 or (j + m_cnt) >= len(lines):
                            back_ok = False
                        elif not _is_overlap_frag(all_lines[i + m_cnt]["text"], lines[j + m_cnt]["text"]):
                            back_ok = False

                    if front_ok and back_ok:
                        if m_cnt > best_score:
                            best_score = m_cnt
                            best_cut_all = i
                            best_start_new = j
                    elif (front_conflict or back_conflict) and i >= j:
                        offset = i - j
                        ov_len = min(len(lines), len(all_lines) - offset)
                        m_total = 0
                        c_total = 0
                        for b_idx in range(ov_len):
                            at = all_lines[offset + b_idx]["text"]
                            bt = lines[b_idx]["text"]
                            if not _has_semantic_conflict(at, bt) and SequenceMatcher(None, at, bt).ratio() >= 0.75:
                                m_total += 1
                            elif _has_semantic_conflict(at, bt):
                                c_total += 1
                        if m_total >= 1 and c_total >= 1:
                            cand = (m_total, -c_total, offset)
                            if best_conflict is None or cand[:2] > best_conflict[:2]:
                                best_conflict = cand

        if best_score >= 1:
            # 正常无冲突重叠：用新切片更完整的头部替换上片尾部重叠区（零额外负担）
            all_lines = all_lines[:best_cut_all] + lines[best_start_new:]
        elif best_conflict is not None:
            # 确认存在重叠语义冲突：去重公共锚点行，完整保留冲突证据与顺序，并标记双切片核图提示
            offset = best_conflict[2]
            ov_len = min(len(lines), len(all_lines) - offset)
            match_flags = [
                (
                    not _has_semantic_conflict(all_lines[offset + b_idx]["text"], lines[b_idx]["text"])
                    and SequenceMatcher(None, all_lines[offset + b_idx]["text"], lines[b_idx]["text"]).ratio() >= 0.75
                )
                for b_idx in range(ov_len)
            ]
            last_match = max(idx for idx, ok in enumerate(match_flags) if ok)

            merged_tail = list(all_lines[:offset])
            # A) 从重叠起点到最后一个公共锚点（含夹在公共锚点之间的冲突槽位）：公共行仅留 1 份，冲突行成对保留并标核图
            for b_idx in range(last_match + 1):
                a_ln = all_lines[offset + b_idx]
                b_ln = lines[b_idx]
                if match_flags[b_idx]:
                    merged_tail.append(b_ln)
                else:
                    note = f"重叠冲突待核({a_ln['slice']}/{b_ln['slice']}: {a_ln['text'][:16]} vs {b_ln['text'][:16]})"
                    a_copy = dict(a_ln)
                    b_copy = dict(b_ln)
                    a_copy["conflict_note"] = note
                    a_copy["conflict_slices"] = [a_ln["slice"], b_ln["slice"]]
                    b_copy["conflict_note"] = note
                    b_copy["conflict_slices"] = [a_ln["slice"], b_ln["slice"]]
                    merged_tail.append(a_copy)
                    merged_tail.append(b_copy)

            # B) 最后一个公共锚点之后的开放冲突尾部：按阅读顺序先保上片剩余尾部，再接下片剩余行，首冲突对标核图
            rem_a = [dict(x) for x in all_lines[offset + last_match + 1 :]]
            rem_b = [dict(x) for x in lines[last_match + 1 :]]
            if rem_a and rem_b:
                a0, b0 = rem_a[0], rem_b[0]
                note = f"重叠冲突待核({a0['slice']}/{b0['slice']}: {a0['text'][:16]} vs {b0['text'][:16]})"
                a0["conflict_note"] = note
                a0["conflict_slices"] = [a0["slice"], b0["slice"]]
                b0["conflict_note"] = note
                b0["conflict_slices"] = [a0["slice"], b0["slice"]]
            merged_tail.extend(rem_a)
            merged_tail.extend(rem_b)
            all_lines = merged_tail
        else:
            all_lines.extend(lines)
    return all_lines


def is_stem_hint(text: str) -> bool:
    """判断某行是否为明确的新题干开头。"""
    return bool(
        re.search(
            r"(下列说法(正确|错误)的是|下列(选项|哪项|哪两项|哪几项|哪些|关于)|关于\s*202\d|关于.*?(的|，)|根据\s*202\d|根据.*?要求|以下(哪些|哪项|哪两项|哪几项)|最小.*?为[：:]?$|允许.*?为[：:]?$|不得超过[：:]?$|要求是[：:]?$|是什么[？?]?$|多少[？?]?$|共有几项|(描述正确|要求|符合.*?|正确|错误)的是[？?]?$|(符合|成立|完整|正确|错误|允许)[？?]$)",
            text,
        )
    )


def _is_self_contained_stem_line(text: str, combo_text: str = "") -> bool:
    """判断下一行是否为自包含的完整独立新题干（而非强依赖上一行情景条件的残缺设问，如“下列说法正确的是”“该管材是否符合要求？”）。"""
    t = text.strip()
    if not t:
        return False
    # 以回指代词或承接词开头时，高度依赖前文情景条件，非自包含题干
    if re.match(r"^(?:该|此|上述|以上|其中|其|则|此时|这时|那么|由此|据此)", t):
        return False

    def _core_len(s: str) -> int:
        # 剥离泛指设问壳词与标点，检查剩余具体业务主题实义字数
        cleaned = re.sub(
            r"(?:下列说法|以下说法|下面说法|下列|以下|下面|关于|根据|按照|依据|请问|试问|说法|表述|论述|描述|判断|做法|选项|情形|情况|正确|错误|符合|满足|成立|要求|规定|规则|的是|的有|是否|能否|可否|应如何|如何|什么|多少|哪项|哪两项|哪几项|哪些|几项|几个)",
            "",
            s,
        )
        cleaned = re.sub(r"[\s，。、；：！？,\.;:!\?（）()“”\"'‘’【】\[\]\-—·]+", "", cleaned)
        cleaned = re.sub(r"^[是有为的]+|[是有为的]+$", "", cleaned)
        return len(cleaned)

    if is_stem_hint(t) and _core_len(t) >= 6:
        return True
    # 兼容完整独立新题干自身折成两行的情况（首行以独立主题引导词起头，合句命中题干且含充分具体主题）
    if combo_text and combo_text != t and re.match(r"^(?:关于|根据|按照|依据|202\d)", t):
        if is_stem_hint(combo_text) and _core_len(combo_text) >= 8:
            return True
    return False


def _is_standalone_scenario_line(text: str) -> bool:
    """判断候选跨页行是否具备独立情景条件、适用组别/范围限定或独立数值单位参数特征，避免误吞下一题首行条件。"""
    t = text.strip()
    if not t:
        return False
    # 1) 明确情景假设、题干范围/适用主体限定开头
    if re.match(
        r"^(?:某|若|当|假如|假设|已知|如果|现有|设有|本题|此题|该题|本问|以下仅|仅考虑|仅针对|仅适用|仅限|仅讨论|适用于|针对|在\s*202\d|202\d|关于|根据|按照|依据|一台|一辆|一车队|车队|赛车|所用|某车队|某赛车|某高校)",
        t,
    ):
        return True
    # 2) 含明确题目/组别/适用范围限定短语（如“仅考虑氢能组”“仅针对电动巴哈”）
    if re.search(
        r"(?:本题|此题|该题|本问|仅考虑|仅针对|仅适用|仅限|仅讨论|适用于|针对(?:燃油|油车|电动|电车|氢能|智能|混动|混合动力|静态|动态))",
        t,
    ):
        return True
    # 3) 含阿拉伯数字+中英文度量/工程单位，或规则条款号（覆盖 mm/毫米 等全部常见工程单位写法）
    if len(t) >= 6 and re.search(
        r"(?:\d+(?:\.\d+)?\s*(?:mm|cm|dm|km/h|km|rpm|VDC|VAC|kWh|MPa|GPa|kPa|dBA|kg|mg|Nm|kN|mΩ|kΩ|ms|Hz|kHz|MHz|[mVANLs秒分%°℃]|毫米|厘米|分米|千米|公里|千克|公斤|毫升|分钟|小时|伏特|伏|安培|安|千瓦|瓦|牛米|千牛|牛|兆帕|吉帕|帕|赫兹|欧姆|欧|摄氏度|度|分贝|米|克|升|倍|圈|个|次|组|件|支|人|辆|项|天|年)|[A-F]\.\d+)",
        t,
        re.IGNORECASE,
    ):
        return True
    return False


# 明确无法独立作为新题首行条件的汉语强续接起始成分（列举后缀、助词、并列/从属连词、续接标点）
_STRONG_CONT_HEAD_RE = re.compile(
    r"^(?:等(?![于级待])|的|地|得|以及|或者|并且|而且|否则|直至|直到|以免|以便|从而|并(?![联非])|且|及|与|和|或|、|，|）|\)|》|】|”)"
)
# 上一页末行在语法上硬性悬空未完结的截断尾词/未闭符号
_PREV_DANGLING_TAIL_RE = re.compile(
    r"(?:的|地|得|和|与|及|以及|或|或者|并|并且|且|被|由|从|向|至|于|将|把|对|经|以|、|，|（|\(|《|—|-)$"
)
# 独立主谓/参数/限定陈述特征（命中时不凭悬空尾词直接归并，交由歧义核图提示）
_COND_PREDICATE_RE = re.compile(
    r"(?:仅考虑|仅针对|仅适用|仅限|适用于|壁厚为|直径为|外径为|内径为|长度为|高度为|宽度为|质量为|重量为|电压为|功率为|容量为|不小于|不大于|不超过|不少于)"
)


def _is_strong_continuation_line(ln, r_edge, prev_ln=None) -> bool:
    """判断无独立段距或跨片时的候选跨页行是否具备明确的强续句依据（绝不仅凭短、窄或未命中有限词表就静默归并）。"""
    txt = ln["text"].strip()
    if not txt or _is_standalone_scenario_line(txt) or len(txt) > 18:
        return False
    x1_val = ln.get("x1")
    if x1_val is not None and r_edge is not None:
        if float(x1_val) >= float(r_edge) - max(45.0, ln["h"] * 2.0):
            return False
    # 1) 行首以明确无法独立开句的汉语续接后缀/连词/助词起头（如“等部件改变方向”“并复位”“的要求”）
    if _STRONG_CONT_HEAD_RE.match(txt):
        return True
    # 独立句号/感叹号收尾或含独立参数限定谓词的陈述短句，不直接判强续句，交由双题局部核图提示
    if txt.endswith(("。", "！", "!")) or _COND_PREDICATE_RE.search(txt):
        return False
    # 2) 极短无数字纯词尾碎片（<=4字，不可能构成独立条件前提）
    if len(txt) <= 4 and not re.search(r"\d", txt):
        return True
    # 3) 上一页末行存在明确语法悬空（未闭合左括号/书名号，或以悬空虚词/连词/介词截断）
    if prev_ln is not None:
        pt = prev_ln["text"].rstrip()
        unclosed_pair = (
            pt.count("（") > pt.count("）")
            or pt.count("(") > pt.count(")")
            or pt.count("《") > pt.count("》")
        )
        if unclosed_pair or _PREV_DANGLING_TAIL_RE.search(pt):
            return len(txt) <= 14
    return False


def _estimate_layout_metrics(lines):
    """统计局部与全卷正常行中心距（中位数）及正文右边界估计，供隔行分题、弱图标撤销与跨页续句保护使用。"""
    slice_dys = {}
    all_dys = []
    slice_x1s = {}
    all_x1s = []
    for idx, ln in enumerate(lines):
        sl = ln["slice"]
        x1_val = ln.get("x1")
        if x1_val is not None and x1_val > 0:
            slice_x1s.setdefault(sl, []).append(float(x1_val))
            all_x1s.append(float(x1_val))
        if idx > 0:
            prev = lines[idx - 1]
            if prev["slice"] == sl:
                gap = ln["y"] - prev["y1"]
                dy = (ln["y"] + ln["y1"]) * 0.5 - (prev["y"] + prev["y1"]) * 0.5
                if -4 <= gap <= max(14.0, prev["h"] * 0.75) and dy > 0:
                    slice_dys.setdefault(sl, []).append(dy)
                    all_dys.append(dy)

    def _median(vals):
        sv = sorted(vals)
        n = len(sv)
        mid = n // 2
        return sv[mid] if (n % 2 == 1) else (sv[mid - 1] + sv[mid]) * 0.5

    global_dy = _median(all_dys) if len(all_dys) >= 6 else None
    norm_dy_by_slice = {}
    for sl, vals in slice_dys.items():
        if len(vals) >= 4:
            norm_dy_by_slice[sl] = _median(vals)
        elif global_dy is not None:
            norm_dy_by_slice[sl] = global_dy

    global_right = None
    if len(all_x1s) >= 4:
        sx = sorted(all_x1s)
        global_right = sx[min(len(sx) - 1, int(len(sx) * 0.90))]
    right_by_slice = {}
    for sl, vals in slice_x1s.items():
        smax = max(vals)
        right_by_slice[sl] = max(smax, global_right) if global_right is not None else smax
    return norm_dy_by_slice, global_dy, right_by_slice, global_right


def _has_following_consistent_options(lines, start_idx, norm_dy_by_slice, global_dy, max_stem_cont=2):
    """前瞻确认候选新题干之后紧跟着至少两个正常间距、类型一致的可靠选项，避免切断同一道题。"""
    n = len(lines)
    j = start_idx + 1
    stem_cont = 0
    prev_ref = lines[start_idx]
    # 允许题干自身有 0~max_stem_cont 行正常间距的无图标续行
    while j < n and stem_cont < max_stem_cont:
        cand = lines[j]
        if cand["marker"] in ("RADIO", "CHECK", "ALPHA") and not cand.get("weak_marker") and not cand.get("conflict_note"):
            break
        if cand["marker"] != "" or cand.get("conflict_note"):
            return False
        if cand["slice"] == prev_ref["slice"]:
            ndy = norm_dy_by_slice.get(cand["slice"], global_dy)
            dy = (cand["y"] + cand["y1"]) * 0.5 - (prev_ref["y"] + prev_ref["y1"]) * 0.5
            if ndy is not None and dy > ndy * 1.65:
                return False
        prev_ref = cand
        stem_cont += 1
        j += 1

    # 检查紧随其后的至少两个可靠选项，类型一致且间距正常（与主流程可靠计数保持一致，排除冲突双版本）
    opt_markers = []
    opt_prev = prev_ref
    steps = 0
    while j < n and len(opt_markers) < 2 and steps < 8:
        cand = lines[j]
        steps += 1
        cmk = cand["marker"]
        if cmk in ("RADIO", "CHECK", "ALPHA") and not cand.get("weak_marker") and not cand.get("conflict_note"):
            if cand["slice"] == opt_prev["slice"]:
                ndy = norm_dy_by_slice.get(cand["slice"], global_dy)
                dy = (cand["y"] + cand["y1"]) * 0.5 - (opt_prev["y"] + opt_prev["y1"]) * 0.5
                if ndy is not None and dy > ndy * 1.75:
                    return False
            if opt_markers and cmk != opt_markers[0]:
                return False
            opt_markers.append(cmk)
            opt_prev = cand
            j += 1
            continue
        # 允许第一个选项自身有 1~2 行正常间距的折行续文，再接第二个选项
        if opt_markers and cmk == "" and not cand.get("conflict_note") and not is_stem_hint(cand["text"]):
            if cand["slice"] == opt_prev["slice"]:
                ndy = norm_dy_by_slice.get(cand["slice"], global_dy)
                dy = (cand["y"] + cand["y1"]) * 0.5 - (opt_prev["y"] + opt_prev["y1"]) * 0.5
                if ndy is not None and dy > ndy * 1.60:
                    return False
            opt_prev = cand
            j += 1
            continue
        break
    return len(opt_markers) >= 2


def _alpha_option_ord(text: str):
    """提取 ALPHA 选项行首字母序号（A=0..E=4），兼容全角点，非字母开头返回 None。"""
    m = re.match(r"^\s*([A-Ea-e])[\.．、\s]", text)
    return (ord(m.group(1).upper()) - ord("A")) if m else None


# 明确设问/选定型题干特征（与宽泛的“根据.*?要求”“关于.*?的”区分，避免前瞻把选项折行续文误判成新题干）
_EXPLICIT_STEM_Q_RE = re.compile(
    r"(?:下列说法(?:正确|错误)的(?:是|有)|下列(?:选项|哪项|哪两项|哪几项|哪些|关于)|以下(?:哪些|哪项|哪两项|哪几项)|(?:哪项|哪两项|哪几项|哪些)(?:满足|符合|正确|错误|可行|属于|为)|(?:关于|根据|按照|依据)\s*202\d|是什么[？?]?$|多少[？?]?$|共有几项|(?:描述正确|符合.*?|正确|错误)的是[？?]?$|[？?：:]$)"
)


def _scan_following_option_block(
    lines, start_idx, expected_mk, norm_dy_by_slice, global_dy, prev_alpha_ord=None, right_by_slice=None, global_right=None
):
    """前瞻扫描跨页短行之后紧跟的同类可靠选项块（含各选项正常折行续文），验证是否为当前题剩余选项及后续边界是否清晰。"""
    n = len(lines)
    j = start_idx
    rem_opts = 0
    last_blk_ln = None
    last_alpha_ord = prev_alpha_ord
    alpha_continues = (expected_mk == "ALPHA" and prev_alpha_ord is not None)
    block_slices = []
    wrap_cnt = 0
    _OPT_SENT_END = ("。", "！", "!", "？", "?", "；", ";", "：", ":")

    def _is_unended_near_right(ln_obj):
        """判断当前选项末行是否贴近正文右界且未以句末标点完结（用于识别选项折行续文，防止误切新题边界）。"""
        if ln_obj is None or ln_obj["text"].rstrip().endswith(_OPT_SENT_END):
            return False
        px1 = ln_obj.get("x1")
        r_edge = right_by_slice.get(ln_obj["slice"], global_right) if right_by_slice is not None else global_right
        if px1 is None or r_edge is None:
            return False
        return float(px1) >= (float(r_edge) - max(38.0, ln_obj["h"] * 1.7))

    def _has_cont_syntax_cue(prev_obj, cur_obj):
        """判断上一行与当前行之间是否存在明确语法续接证据（如上行尾悬空连词/助词/未闭括号，或当前行首强续接成分）。"""
        if prev_obj is not None:
            pt = prev_obj["text"].rstrip()
            if (
                pt.count("（") > pt.count("）")
                or pt.count("(") > pt.count(")")
                or pt.count("《") > pt.count("》")
                or _PREV_DANGLING_TAIL_RE.search(pt)
            ):
                return True
        return bool(_STRONG_CONT_HEAD_RE.match(cur_obj["text"].strip()))

    def _has_next_same_reliable_opt(pos):
        """检查 pos 之后是否仍紧跟同类可靠选项（允许中间最多夹 1 行同片紧排无图标续行）。"""
        ref_ln = lines[pos]
        k = pos + 1
        skipped = 0
        while k < n and skipped <= 1:
            nx = lines[k]
            nmk = nx["marker"]
            if nmk == expected_mk and not nx.get("weak_marker") and not nx.get("conflict_note"):
                if expected_mk == "ALPHA" and _alpha_option_ord(nx["text"]) == 0:
                    return False
                if nx["slice"] == ref_ln["slice"]:
                    ndy_n = norm_dy_by_slice.get(nx["slice"], global_dy)
                    ngap = nx["y"] - ref_ln["y1"]
                    ndy_v = (nx["y"] + nx["y1"]) * 0.5 - (ref_ln["y"] + ref_ln["y1"]) * 0.5
                    if (ndy_n is not None and ndy_v > ndy_n * 1.75) or ngap > max(18.0, ref_ln["h"] * 1.45):
                        return False
                return True
            if nmk == "" and not nx.get("conflict_note") and nx["slice"] == ref_ln["slice"]:
                ndy_n = norm_dy_by_slice.get(nx["slice"], global_dy)
                ngap = nx["y"] - ref_ln["y1"]
                ndy_v = (nx["y"] + nx["y1"]) * 0.5 - (ref_ln["y"] + ref_ln["y1"]) * 0.5
                if ngap <= max(12.0, ref_ln["h"] * 0.85) and (ndy_n is None or ndy_v <= ndy_n * 1.55):
                    ref_ln = nx
                    skipped += 1
                    k += 1
                    continue
            break
        return False

    while j < n and rem_opts < 6:
        cand = lines[j]
        cmk = cand["marker"]
        csl = cand["slice"]
        ndy = norm_dy_by_slice.get(csl, global_dy)

        if cmk == expected_mk and not cand.get("weak_marker") and not cand.get("conflict_note"):
            # 若 ALPHA 选项重回 A（如 C -> A）则属于新题选项，立刻停止扫描
            if expected_mk == "ALPHA":
                cord = _alpha_option_ord(cand["text"])
                if cord == 0:
                    if rem_opts == 0:
                        alpha_continues = False
                    break
                if last_alpha_ord is not None and (cord is None or cord != last_alpha_ord + 1):
                    alpha_continues = False
                last_alpha_ord = cord
            # 非本块首项时，若同片出现明显题间距/分页大留白则选项块结束
            if last_blk_ln is not None and csl == last_blk_ln["slice"] and ndy is not None:
                cgap = cand["y"] - last_blk_ln["y1"]
                cdy = (cand["y"] + cand["y1"]) * 0.5 - (last_blk_ln["y"] + last_blk_ln["y1"]) * 0.5
                if cdy > ndy * 1.75 or cgap > max(18.0, last_blk_ln["h"] * 1.45):
                    break
            rem_opts += 1
            last_blk_ln = cand
            wrap_cnt = 0
            if csl not in block_slices:
                block_slices.append(csl)
            j += 1
            continue

        # 吸收当前选项的折行续文（含同片紧排续行与跨片续行）：不能仅凭换片或命中“根据”等宽泛词就提前当作新题边界
        if rem_opts >= 1 and cmk == "" and not cand.get("conflict_note") and wrap_cnt < 3:
            cand_combo = cand["text"]
            if (
                j + 1 < n
                and lines[j + 1]["marker"] == ""
                and not lines[j + 1].get("conflict_note")
                and lines[j + 1]["slice"] == csl
                and (lines[j + 1]["y"] - cand["y1"]) <= max(14.0, cand["h"] * 0.85)
            ):
                cand_combo = cand["text"] + lines[j + 1]["text"]
            prev_unended_right = _is_unended_near_right(last_blk_ln)
            has_cont_cue = _has_cont_syntax_cue(last_blk_ln, cand)
            cand_explicit_q = bool(_EXPLICIT_STEM_Q_RE.search(cand["text"]))
            cand_self_stem = _is_self_contained_stem_line(cand["text"], cand_combo)

            if csl == last_blk_ln["slice"]:
                cgap = cand["y"] - last_blk_ln["y1"]
                cdy = (cand["y"] + cand["y1"]) * 0.5 - (last_blk_ln["y"] + last_blk_ln["y1"]) * 0.5
                if cgap <= max(12.0, last_blk_ln["h"] * 0.85) and (ndy is None or cdy <= ndy * 1.55):
                    if not is_stem_hint(cand["text"]):
                        last_blk_ln = cand
                        wrap_cnt += 1
                        j += 1
                        continue
                    # 仅当上一选项贴右未完、当前紧排行非明确设问新题干（非自包含或带明确语法续接证据）且后方仍有同类可靠选项时，按折行续文继续前瞻
                    if prev_unended_right and not cand_explicit_q and (not cand_self_stem or has_cont_cue) and _has_next_same_reliable_opt(j):
                        last_blk_ln = cand
                        wrap_cnt += 1
                        j += 1
                        continue
                break
            else:
                # 跨片折行续文：上一选项贴右未完、换片行非明确设问新题干且后方紧跟同类可靠选项时，优先按折行续文继续前瞻
                if prev_unended_right and not cand_explicit_q and (not cand_self_stem or has_cont_cue) and _has_next_same_reliable_opt(j):
                    last_blk_ln = cand
                    wrap_cnt += 1
                    if csl not in block_slices:
                        block_slices.append(csl)
                    j += 1
                    continue
                break
        break

    # 验证选项块结束后是否明确抵达新题边界或卷尾（严禁仅凭换片或无题间距的“根据”弱命中直接确认新题边界）
    after_idx = j
    after_boundary_ok = False
    if rem_opts >= 1:
        if after_idx >= n:
            after_boundary_ok = True
        else:
            after_ln = lines[after_idx]
            amk = after_ln["marker"]
            if amk in ("RADIO", "CHECK", "ALPHA") and not after_ln.get("weak_marker") and not after_ln.get("conflict_note"):
                if amk != expected_mk or (expected_mk == "ALPHA" and _alpha_option_ord(after_ln["text"]) == 0):
                    after_boundary_ok = True
            elif amk == "" and not after_ln.get("conflict_note"):
                has_q_boundary = False
                after_prev_unended_right = _is_unended_near_right(last_blk_ln)
                after_combo = after_ln["text"]
                if (
                    after_idx + 1 < n
                    and lines[after_idx + 1]["marker"] == ""
                    and not lines[after_idx + 1].get("conflict_note")
                ):
                    nxt_a = lines[after_idx + 1]
                    if nxt_a["slice"] != after_ln["slice"] or (nxt_a["y"] - after_ln["y1"]) <= max(14.0, after_ln["h"] * 0.85):
                        after_combo = after_ln["text"] + nxt_a["text"]
                after_clear_stem = (
                    _is_self_contained_stem_line(after_ln["text"], after_combo)
                    or bool(_EXPLICIT_STEM_Q_RE.search(after_ln["text"]))
                    or bool(_EXPLICIT_STEM_Q_RE.search(after_combo))
                )
                if after_ln["slice"] != last_blk_ln["slice"]:
                    # 跨片边界必须要求上一选项非贴右未完状态，且换片行本身具有明确新题干或独立情景特征
                    if (not after_prev_unended_right) and (after_clear_stem or _is_standalone_scenario_line(after_ln["text"])):
                        has_q_boundary = True
                else:
                    ndy_a = norm_dy_by_slice.get(after_ln["slice"], global_dy)
                    agap = after_ln["y"] - last_blk_ln["y1"]
                    ady = (after_ln["y"] + after_ln["y1"]) * 0.5 - (last_blk_ln["y"] + last_blk_ln["y1"]) * 0.5
                    has_spacing = (
                        agap > max(18.0, last_blk_ln["h"] * 1.45)
                        or (ndy_a is not None and ady >= ndy_a * 1.65 and agap > ndy_a * 0.70)
                    )
                    if has_spacing or ((not after_prev_unended_right) and after_clear_stem):
                        has_q_boundary = True
                if has_q_boundary and _has_following_consistent_options(lines, after_idx, norm_dy_by_slice, global_dy):
                    after_boundary_ok = True

    return rem_opts, alpha_continues, after_idx, after_boundary_ok, block_slices


def segment_questions(lines):
    """结合选项图标 + 缩进左边界 + 垂直段落间距 + 题干特征词，将行流切分为结构化题目列表。"""
    questions = []
    cur = None
    prev_ln = None
    norm_dy_by_slice, global_dy, right_by_slice, global_right = _estimate_layout_metrics(lines)
    _SENT_END = ("。", "！", "!", "？", "?", "；", ";", "：", ":")

    def flush():
        nonlocal cur
        if cur and (cur["stem"] or cur["options"]):
            # 仅对第 1 题剥离官方抢注网页顶部导语横幅，避免无关文字干扰预检检索
            if not questions and cur["stem"] and ("您好" in cur["stem"][:120] or "正式车号抢注" in cur["stem"][:120]):
                m_intro = re.search(r"^.*(?:相隔\s*30\s*秒以上[。.]?|直到正确为止[。.]?)\s*", cur["stem"])
                if m_intro:
                    stripped_stem = cur["stem"][m_intro.end() :].strip()
                    if stripped_stem:
                        cur["stem"] = stripped_stem
            # 题干明确引用内嵌示意图时，挂低置信/待核提示引导 AI 精准只看对应那张切片
            if cur["stem"] and re.search(r"(?:对照下图|如下图|如图所示|见下图|看下图|下图所示|图中所示)", cur["stem"]):
                fig_hint = f"含配图待核({','.join(cur['slices'])})"
                if fig_hint not in cur["low_conf"]:
                    cur["low_conf"].append(fig_hint)
            markers = [o["marker"] for o in cur["options"] if o["marker"] in ("RADIO", "CHECK")]
            if markers:
                n_check = markers.count("CHECK")
                n_radio = markers.count("RADIO")
                cur["qtype"] = "多选□" if n_check > n_radio else "单选○"
            elif any(o["marker"] == "ALPHA" for o in cur["options"]):
                cur["qtype"] = "待定(ABCD)"
            else:
                cur["qtype"] = "待核对题型"
            questions.append(cur)
        cur = None

    def _record_line_alerts(q_obj, ln_obj, sl_name, r_sc, txt_val):
        """记录低置信度或跨片重叠冲突待核提示（同条冲突提示自动去重）。"""
        if r_sc < 0.85:
            q_obj["low_conf"].append(f"{sl_name}({r_sc:.2f}): {txt_val[:20]}")
        c_note = ln_obj.get("conflict_note")
        if c_note and c_note not in q_obj["low_conf"]:
            q_obj["low_conf"].append(c_note)
        for csl in ln_obj.get("conflict_slices", ()):
            if csl and csl not in q_obj["slices"]:
                q_obj["slices"].append(csl)

    def _is_prev_near_right(p_ln, sl_name):
        """判断上一行是否到达正文右边界（兼容不含 x1 的合成测试行）。"""
        px1 = p_ln.get("x1")
        r_edge = right_by_slice.get(sl_name, global_right)
        if px1 is None or r_edge is None:
            return False
        return float(px1) >= (float(r_edge) - max(38.0, p_ln["h"] * 1.7))

    for idx, ln in enumerate(lines):
        mk = ln["marker"]
        txt = ln["text"]
        sl = ln["slice"]
        raw_sc = ln.get("raw_score", ln["score"])
        lx = ln["x"]
        norm_dy = norm_dy_by_slice.get(sl, global_dy)

        # 计算同切片内与上一行的垂直空白间距与中心距
        gap = None
        dy = None
        has_para_gap = False
        has_mid_gap = False
        if prev_ln is not None and prev_ln["slice"] == sl:
            gap = ln["y"] - prev_ln["y1"]
            dy = (ln["y"] + ln["y1"]) * 0.5 - (prev_ln["y"] + prev_ln["y1"]) * 0.5
            if gap > max(18, prev_ln["h"] * 1.45):
                has_para_gap = True
            if gap >= max(16, prev_ln["h"] * 1.15):
                has_mid_gap = True

        # 排除无明确文字图标、外轮廓面积比极低(<0.15)且无内轮廓的弱几何假图标（仅紧接到达右边界的未完结长选项时撤销并按续行合并）
        if (
            mk in ("RADIO", "CHECK")
            and ln.get("weak_marker")
            and cur is not None
            and len(cur["options"]) >= 1
            and prev_ln is not None
            and prev_ln["slice"] == sl
            and not ln.get("conflict_note")
            and gap is not None
            and gap <= max(12, prev_ln["h"] * 0.85)
            and not prev_ln["text"].rstrip().endswith(_SENT_END)
            and _is_prev_near_right(prev_ln, sl)
        ):
            mk = ""
            if "raw_text" in ln:
                txt = clean_option_text(ln["raw_text"], "")

        if mk in ("RADIO", "CHECK", "ALPHA"):
            # 防粘题护栏：仅当当前题已凑满 >=4 个同类选项（○ 或 □）且突然切换为另一类选项时，自动切开新题
            if cur is not None and len(cur["options"]) >= 4 and mk in ("RADIO", "CHECK"):
                prev_mks = [o["marker"] for o in cur["options"] if o["marker"] in ("RADIO", "CHECK")]
                if prev_mks and all(m == prev_mks[0] for m in prev_mks) and mk != prev_mks[0]:
                    flush()
            if cur is None:
                cur = {"slices": [sl], "stem": "", "options": [], "low_conf": [], "opt_xs": [], "stem_x": None, "reliable_opts": 0}
            if sl not in cur["slices"]:
                cur["slices"].append(sl)
            cur["options"].append({"marker": mk, "text": txt})
            cur["opt_xs"].append(lx)
            if not ln.get("weak_marker") and not ln.get("conflict_note"):
                cur["reliable_opts"] += 1
            _record_line_alerts(cur, ln, sl, raw_sc, txt)
            prev_ln = ln
            continue

        # 无选项标记的行
        if cur is None:
            cur = {"slices": [sl], "stem": txt, "options": [], "low_conf": [], "opt_xs": [], "stem_x": lx, "reliable_opts": 0}
            _record_line_alerts(cur, ln, sl, raw_sc, txt)
            prev_ln = ln
            continue

        # 保护跨 Word 页续句，同时区分分页两行情景题干首行与实质歧义防静默串题
        is_pagebreak_cont = False
        pagebreak_ambig_note = ""
        pagebreak_ambig_slices = ()
        if (
            len(cur["options"]) >= 1
            and prev_ln is not None
            and prev_ln["slice"] == sl
            and not ln.get("conflict_note")
            and norm_dy is not None
            and gap is not None
            and gap >= max(norm_dy * 3.0, prev_ln["h"] * 3.5)
            and not is_stem_hint(txt)
            and not txt.rstrip().endswith(("？", "?", "：", ":"))
            and not prev_ln["text"].rstrip().endswith(_SENT_END)
            and _is_prev_near_right(prev_ln, sl)
            and idx + 1 < len(lines)
        ):
            nxt_ln = lines[idx + 1]
            if nxt_ln["marker"] == "" and not nxt_ln.get("conflict_note"):
                nxt_combo = nxt_ln["text"]
                if (
                    idx + 2 < len(lines)
                    and lines[idx + 2]["marker"] == ""
                    and lines[idx + 2]["slice"] == nxt_ln["slice"]
                    and (lines[idx + 2]["y"] - nxt_ln["y1"]) <= max(14, nxt_ln["h"] * 0.85)
                ):
                    nxt_combo = nxt_ln["text"] + lines[idx + 2]["text"]
                if (is_stem_hint(nxt_ln["text"]) or is_stem_hint(nxt_combo)) and _has_following_consistent_options(
                    lines, idx + 1, norm_dy_by_slice, global_dy
                ):
                    # 跨片绝不直接比较局部 y；同片仅当存在独立段落间隔时记为强排版空行证据
                    same_slice_para_gap = False
                    if nxt_ln["slice"] == sl:
                        nxt_gap = nxt_ln["y"] - ln["y1"]
                        nxt_dy = (nxt_ln["y"] + nxt_ln["y1"]) * 0.5 - (ln["y"] + ln["y1"]) * 0.5
                        if nxt_dy >= norm_dy * 1.45 and nxt_gap > max(12.0, ln["h"] * 0.55):
                            same_slice_para_gap = True
                    nxt_self_stem = _is_self_contained_stem_line(nxt_ln["text"], nxt_combo)
                    ln_scenario = _is_standalone_scenario_line(txt)
                    ln_strong_cont = _is_strong_continuation_line(ln, right_by_slice.get(sl, global_right), prev_ln=prev_ln)
                    if (same_slice_para_gap and not ln_scenario) or (nxt_self_stem and ln_strong_cont):
                        is_pagebreak_cont = True
                    elif nxt_self_stem:
                        # 存在实质歧义（下行为独立完整题干，但当前行无明确强续句证据且无独立空行）：禁止静默串题，标记局部核图
                        sl_pair = f"{sl}/{nxt_ln['slice']}" if nxt_ln["slice"] != sl else sl
                        pagebreak_ambig_note = f"分页断句归属待核({sl_pair}: {txt[:14]})"
                        pagebreak_ambig_slices = (sl, nxt_ln["slice"]) if nxt_ln["slice"] != sl else (sl,)
            elif (
                nxt_ln["marker"] in ("RADIO", "CHECK", "ALPHA")
                and not nxt_ln.get("weak_marker")
                and not nxt_ln.get("conflict_note")
                and nxt_ln["marker"] == cur["options"][-1]["marker"]
            ):
                # 跨 Word 页续句后紧跟同类可靠选项（而非无图标题干），结合后续折行、题间距及完整新题选项组确认边界
                nxt_tight = True
                if nxt_ln["slice"] == sl:
                    nxt_gap = nxt_ln["y"] - ln["y1"]
                    nxt_dy = (nxt_ln["y"] + nxt_ln["y1"]) * 0.5 - (ln["y"] + ln["y1"]) * 0.5
                    nxt_tight = (nxt_gap <= max(16.0, ln["h"] * 1.15)) and (nxt_dy <= norm_dy * 1.75)
                if nxt_tight:
                    prev_alpha_ord = _alpha_option_ord(cur["options"][-1]["text"]) if nxt_ln["marker"] == "ALPHA" else None
                    rem_opts, alpha_cont, _, after_boundary_ok, blk_slices = _scan_following_option_block(
                        lines,
                        idx + 1,
                        nxt_ln["marker"],
                        norm_dy_by_slice,
                        global_dy,
                        prev_alpha_ord=prev_alpha_ord,
                        right_by_slice=right_by_slice,
                        global_right=global_right,
                    )
                    total_opts = len(cur["options"]) + rem_opts
                    r_edge_cur = right_by_slice.get(sl, global_right)
                    ln_narrow_short = (
                        len(txt.strip()) <= 18
                        and not _is_standalone_scenario_line(txt)
                        and (
                            ln.get("x1") is None
                            or r_edge_cur is None
                            or float(ln["x1"]) < float(r_edge_cur) - max(45.0, ln["h"] * 2.0)
                        )
                    )
                    if rem_opts >= 1 and total_opts <= 5 and after_boundary_ok:
                        if ln_narrow_short and (
                            rem_opts == 1 or (rem_opts == 2 and (len(cur["options"]) <= 2 or alpha_cont))
                        ):
                            is_pagebreak_cont = True
                        elif len(cur["options"]) >= 3 and (rem_opts == 1 or (rem_opts == 2 and ln_narrow_short)):
                            # 证据不足的少数边界（如 3 项后仅接 2 项且非 ALPHA 续号，或短行含独立情景特征却仅跟 1 项）：禁止静默并入，局部提示核图
                            amb_sls = [sl] + [s for s in blk_slices if s != sl]
                            sl_pair = "/".join(amb_sls[:2])
                            pagebreak_ambig_note = f"分页断句归属待核({sl_pair}: {txt[:14]})"
                            pagebreak_ambig_slices = tuple(amb_sls[:2])
                    elif rem_opts == 1 and total_opts <= 5 and not after_boundary_ok and len(cur["options"]) >= 3 and ln_narrow_short:
                        # 仅扫到 1 个后续同类选项但后方边界证据不足：禁止强制回吞，保留原切分并复用双题局部核图提示
                        amb_sls = [sl] + [s for s in blk_slices if s != sl]
                        sl_pair = "/".join(amb_sls[:2])
                        pagebreak_ambig_note = f"分页断句归属待核({sl_pair}: {txt[:14]})"
                        pagebreak_ambig_slices = tuple(amb_sls[:2])

        # 切题判定：1) 命中明确题干特征；2) 相对选项列明显向左退格；3) 存在明显段落空行；4) 上一选项已句号完结且有中等空行加新长句；
        # 5) 原逻辑未切开时，若当前题已有 >=4 个可靠选项、同片行中心距为正常行距的 1.7–2.5 倍、当前行无图标且左界合理、后接 >=2 个同类正常间距可靠选项，则切开新题
        start_new = False
        if not is_pagebreak_cont and len(cur["options"]) >= 2:
            opt_min_x = min(cur["opt_xs"]) if cur["opt_xs"] else 0
            dedented_to_stem = opt_min_x > 0 and (opt_min_x - lx) >= 12 and len(txt) >= 6
            prev_opt_ended = bool(cur["options"][-1]["text"].rstrip().endswith(("。", "；", "？", "?", ".")))
            if is_stem_hint(txt):
                start_new = True
            elif dedented_to_stem:
                start_new = True
            elif has_para_gap and len(cur["options"]) >= 3 and len(txt) >= 6:
                start_new = True
            elif has_mid_gap and prev_opt_ended and len(cur["options"]) >= 3 and len(txt) >= 12:
                start_new = True
            elif (
                cur["reliable_opts"] >= 4
                and not ln.get("conflict_note")
                and prev_ln is not None
                and prev_ln["slice"] == sl
                and norm_dy is not None
                and dy is not None
                and gap is not None
                and len(txt) >= 6
                and (norm_dy * 1.68 <= dy <= norm_dy * 2.55)
                and gap > norm_dy * 0.70
            ):
                ref_x = cur["stem_x"] if cur["stem_x"] is not None else opt_min_x
                left_ok = (ref_x <= 0) or (abs(lx - ref_x) <= max(10.0, ln["h"] * 0.55))
                if left_ok and _has_following_consistent_options(lines, idx, norm_dy_by_slice, global_dy):
                    start_new = True

        if start_new:
            if pagebreak_ambig_note:
                if pagebreak_ambig_note not in cur["low_conf"]:
                    cur["low_conf"].append(pagebreak_ambig_note)
                for asl in pagebreak_ambig_slices:
                    if asl and asl not in cur["slices"]:
                        cur["slices"].append(asl)
            flush()
            cur = {"slices": [sl], "stem": txt, "options": [], "low_conf": [], "opt_xs": [], "stem_x": lx, "reliable_opts": 0}
            _record_line_alerts(cur, ln, sl, raw_sc, txt)
            if pagebreak_ambig_note:
                if pagebreak_ambig_note not in cur["low_conf"]:
                    cur["low_conf"].append(pagebreak_ambig_note)
                for asl in pagebreak_ambig_slices:
                    if asl and asl not in cur["slices"]:
                        cur["slices"].append(asl)
            prev_ln = ln
            continue

        if sl not in cur["slices"]:
            cur["slices"].append(sl)
        # 若当前题干已完整结束（如以“下列说法正确的是/错误的是”收尾），则无图标的下一行实为第 1 选项而非题干续行（排除 ①②③④ 条件项）
        if not cur["options"]:
            if (
                re.search(r"(下列说法(正确|错误)的(是|有)|下列(选项|哪项|哪些).*?(是|有)|要求是|如下)[：:（）()\s]*$", cur["stem"])
                and not re.match(r"^[①②③④⑤⑥⑦⑧⑨⑩]", txt)
            ):
                cur["options"].append({"marker": "", "text": txt})
            else:
                cur["stem"] = (cur["stem"] + txt).strip()
        else:
            cur["options"][-1]["text"] += txt
        _record_line_alerts(cur, ln, sl, raw_sc, txt)
        if pagebreak_ambig_note:
            if pagebreak_ambig_note not in cur["low_conf"]:
                cur["low_conf"].append(pagebreak_ambig_note)
            for asl in pagebreak_ambig_slices:
                if asl and asl not in cur["slices"]:
                    cur["slices"].append(asl)
        prev_ln = ln

    flush()
    return questions


def load_rule_pages():
    """从同一套本地索引读取规则，按页计算候选片段。"""
    return {n: re.sub(r"\s+", " ", text).strip() for n, text in read_pages(demo=DEMO_MODE).items()}


def extract_query_terms(q):
    """从题干与选项中提取高区分度技术词、条款号、数值参数（兼顾选项里的专有名词）。"""
    full = q["stem"] + " " + " ".join(o["text"] for o in q["options"])
    terms = {}

    for m in re.findall(r"[A-F]\.\d+(?:\.\d+){1,3}|GB\d+[A-Za-z0-9\-]*|SFI\s*\d+\.\d+|FIA\s*\d+|ISO\s*\d+|CAT\s*III|UL94|IP\d{2}|Docol\s*R8|PNSFC1000|799863|GB460[A-Za-z]*", full, re.I):
        k = re.sub(r"\s+", "", m)
        terms[k] = max(terms.get(k, 0), 8.0)

    for m in re.findall(r"\b(?:TSMP|TSAL|AIR|HVD|LVS|RRH|RHO|SIM|LFS|FAB|FBM|ALC|BLC|LDB|PPAE|HROE|BSPD|BSAC|BSEC|BSHC|IMD|AMS|BMS|OEM|4WD|AWD|CVT|VDC|VAC|kΩ|mΩ|dBA|MPa|rpm)\b", full):
        terms[m] = max(terms.get(m, 0), 6.0)

    # 单位按最长优先排列，防止 25ms / 50mΩ 被前置单字符 m 截断成 25m / 50m
    for m in re.findall(r"\d+(?:\.\d+)?\s*(?:km/h|mm|cm|ms|mΩ|kΩ|MPa|kPa|dBA|VDC|VAC|kW|kg|rpm|工作日|小时|秒|分|Ω|m|V|A|N|L|%|°)", full):
        k = re.sub(r"\s+", "", m)
        terms[k] = max(terms.get(k, 0), 4.5)

    for src, w3, w2 in ((q["stem"], 3.0, 1.8), (" ".join(o["text"] for o in q["options"]), 2.4, 1.3)):
        for seg in re.findall(r"[\u4e00-\u9fff]{2,}", src):
            for wlen in (4, 3, 2):
                for i in range(0, len(seg) - wlen + 1):
                    w = seg[i : i + wlen]
                    if w in STOPWORDS or any(sw in w for sw in ("下列", "说法", "正确", "错误", "巴哈", "大赛", "关于", "的是", "的有", "不得", "可以", "必须", "允许", "禁止")):
                        continue
                    wt = w3 if wlen >= 3 else w2
                    terms[w] = max(terms.get(w, 0), wt)
    return terms


def build_df_cache(pages, all_questions, terms_list=None, page_lows=None):
    """仅为本批题目用到的候选词计算全书文档频次（仅排除真正目录页 P9–P11，并支持复用预提取词与小写页文本）。"""
    cand = set()
    if terms_list is None:
        terms_list = [extract_query_terms(q) for q in all_questions]
    for terms in terms_list:
        for t in terms.keys():
            cand.add(t.lower())
    df_map = {t: 0 for t in cand}
    for pno, content in pages.items():
        if 9 <= pno <= 11:
            continue
        low = page_lows[pno] if page_lows is not None else content.lower()
        for t in cand:
            if t in low:
                df_map[t] += 1
    return df_map


def _strip_page_header(text: str) -> str:
    """去除每页顶部重复的规则书名页眉与页尾页码，把宝贵字符预算留给有效条款正文。"""
    s = re.sub(r"2027\s*中国汽车工程学会巴哈大赛规则\s*[（(]V1\.0[）)]\s*", "", text)
    s = re.sub(r"\b\d{1,3}/200\b\s*$", "", s.strip())
    return s.strip()


def rank_pages_for_question(q, pages, df_map, total_pages, terms=None, page_lows=None):
    """按原基准 IDF 加权算法对全书页面打分排名（与原版保持完全一致的排序口径，并支持缓存复用）。"""
    if terms is None:
        terms = extract_query_terms(q)
    if not terms:
        return []

    valid_terms = []
    for t, w in terms.items():
        tl = t.lower()
        df = df_map.get(tl, 0)
        if 1 <= df <= 55:
            idf = math.log((total_pages + 1) / (df + 0.5)) + 0.5
            valid_terms.append((t, tl, w * idf))
    valid_terms.sort(key=lambda x: -x[2])
    valid_terms = valid_terms[:28]

    scored_pages = []
    for pno, content in pages.items():
        if 9 <= pno <= 11:
            continue
        low = page_lows[pno] if page_lows is not None else content.lower()
        sc = 0.0
        hit_terms = []
        for t, tl, wt in valid_terms:
            if tl in low:
                sc += wt
                hit_terms.append((t, tl, wt))
        if sc > 0:
            scored_pages.append((sc, pno, hit_terms))
    scored_pages.sort(key=lambda x: -x[0])
    return scored_pages


def retrieve_snippets_for_question(q, pages, df_map, total_pages, snip_budget=460, precomputed_scored=None, page_clean_cache=None):
    """基于页面排名提取 2027 规则原文，并将低分噪声第 2 页替换为无缝跨页续文（修复页尾漏字、短窗丢锚点与页码误标）。"""
    if snip_budget <= 0:
        return []
    scored_pages = precomputed_scored if precomputed_scored is not None else rank_pages_for_question(q, pages, df_map, total_pages)
    if not scored_pages:
        return []

    def get_clean(pno):
        if page_clean_cache is not None and pno in page_clean_cache:
            return page_clean_cache[pno]
        return _strip_page_header(pages[pno])

    def extract_window(pno, hit_terms, max_len):
        content = get_clean(pno)
        low = content.lower()
        pos = low.find(hit_terms[0][1])
        if pos < 0:
            pos = 0
        before = int(max_len * 0.30)
        after = max_len - before
        s = max(0, pos - before)
        # 仅当从页首截起仍能完整包含命中锚点时才归零起点，防止短预算把锚点挤出窗口
        if 0 < s <= 220 and pos + len(hit_terms[0][1]) <= max_len:
            s = 0
            e = min(len(content), max_len)
        else:
            e = min(len(content), pos + after)
        return content[s:e], s, e, len(content)

    def build_continuation(pno, after_pos, max_len):
        """从当前页剩余末尾无缝续接到紧邻下一页开头，并返回是否真正拼入下一页。"""
        cur_clean = get_clean(pno)
        tail = cur_clean[after_pos:].strip() if after_pos < len(cur_clean) else ""
        nxt = get_clean(pno + 1) if (pno + 1) in pages else ""
        used_next = False
        if tail and nxt:
            sep = f" [接P{pno + 1}] "
            if len(tail) + len(sep) < max_len:
                combined = f"{tail}{sep}{nxt}"[:max_len].strip()
                used_next = True
            else:
                combined = tail[:max_len].strip()
        elif tail:
            combined = tail[:max_len].strip()
        elif nxt:
            combined = nxt[:max_len].strip()
            used_next = True
        else:
            combined = ""
        return combined, used_next

    out = []
    sc1, p1, hit1 = scored_pages[0]
    snip1, s1, e1, len1 = extract_window(p1, hit1, snip_budget)
    out.append((f"PDF P{p1} | 匹配度{round(sc1, 1)}", snip1))

    # 判断第 2 候选页是否为真正的跨章/跨页高分考点；低分噪声页则替换为无缝跨页续文
    has_valid_p2 = False
    if len(scored_pages) >= 2:
        sc2, p2, hit2 = scored_pages[1]
        if sc2 >= 115.0 or (sc1 > 0 and sc2 >= sc1 * 0.30):
            has_valid_p2 = True
            snip2, s2, e2, len2 = extract_window(p2, hit2, snip_budget)
            c2 = get_clean(p2)
            # 若第 2 页恰为紧邻下一页且起点接近页首且归零不丢锚点，直接从页首截起以防漏掉页顶承接条款（如 B.2.7.13.5）
            if p2 == p1 + 1 and 0 < s2 <= 220:
                pos2 = c2.lower().find(hit2[0][1])
                if pos2 < 0 or pos2 + len(hit2[0][1]) <= snip_budget:
                    snip2 = c2[:snip_budget]
                    s2, e2 = 0, min(len(c2), snip_budget)
            # 若高分第 2 页命中片段已延伸至页尾，先补全本页剩余 1-90 字再续接下一页开头，绝不跳过页尾残文
            if e2 >= len2 - 90 and (p2 + 1) in pages:
                rem2 = c2[e2:].strip() if e2 < len2 else ""
                extra_nxt = get_clean(p2 + 1)[:310].strip()
                if rem2:
                    snip2 = f"{snip2}{rem2}"
                if extra_nxt:
                    snip2 = f"{snip2} [接P{p2 + 1}] {extra_nxt}"
            out.append((f"PDF P{p2} | 匹配度{round(sc2, 1)}", snip2))

    if not has_valid_p2:
        cont, used_next = build_continuation(p1, e1, snip_budget)
        if cont:
            lbl = f"PDF P{p1}续→P{p1 + 1}" if used_next else f"PDF P{p1}续"
            out.append((lbl, cont))

    return out


def _format_bundle(questions, snips_per_q, total, backend_label, ocr_s, total_s, omitted_for_budget=False):
    """格式化组装 bundle.txt 内容（末尾附明确完成标记，所有低置信度项全量展示）。"""
    buf = [
        "【自编练习，非赛事规则】" if DEMO_MODE else "【OCR 预检，须回看原图】",
        f"生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"切片数: {total} | 识别题数: {len(questions)} | 后端: {backend_label} | OCR耗时: {ocr_s:.2f}s | 总耗时: {total_s:.2f}s",
        "提示: 若某题标有 [低置信度] 或规则命中片段未覆盖全部选项，请针对该题补查 q.py 或 查看对应切片 PNG。",
        "=" * 60,
    ]
    for idx, (q, snips) in enumerate(zip(questions, snips_per_q), 1):
        sl_str = ",".join(q["slices"])
        flag = f" | [低置信度待核: {'; '.join(q['low_conf'])}]" if q["low_conf"] else ""
        buf.append(f"\n[Q{idx:02d}] ({q['qtype']} | 切片:{sl_str}{flag})")
        buf.append(f"题干: {q['stem']}")
        for oi, opt in enumerate(q["options"], 1):
            tag = "○" if opt["marker"] == "RADIO" else ("□" if opt["marker"] == "CHECK" else "-")
            buf.append(f"  {oi}) {tag} {opt['text']}")

        if snips:
            buf.append("【预检规则原文】")
            for lbl, snip in snips:
                buf.append(f"  [{lbl}] ...{snip}...")
        elif omitted_for_budget:
            buf.append("【预检规则原文】已因43.5KB体积上限省略，请用 q.py m 补查")
        else:
            buf.append("【预检规则原文】未自动命中，请用 q.py 手动查")
    buf.append(f"\n=== END_OF_BUNDLE (共{len(questions)}题) ===")
    return "\n".join(buf) + "\n"


def _norm_snippet_evidence(snips) -> str:
    """将规则原文片段合并并忽略排版空白与续页标记（仅用于比较关键有效词覆盖度，绝不改写输出原文）。"""
    joined = "".join(sn for _, sn in snips)
    joined = re.sub(r"\[接P\d+\]", "", joined)
    return re.sub(r"\s+", "", joined).lower()


def _split_snippet_page_segments(snips, page_clean_cache):
    """将题目的规则原文片段按实际 PDF 页（含本体页与 [接P...] 续页）拆分为有序页段列表。"""
    main_pages = []
    page_segs = []
    for lbl, sn in snips:
        m_main = re.search(r"PDF P(\d+)", lbl)
        if not m_main:
            return None, None
        p_main = int(m_main.group(1))
        main_pages.append(p_main)
        m_cont = re.search(r"续→P(\d+)", lbl)
        if "[接P" in sn:
            parts_sn = re.split(r"\s*\[接P(\d+)\]\s*", sn)
            if parts_sn[0].strip():
                page_segs.append((p_main, parts_sn[0].strip()))
            for k in range(1, len(parts_sn), 2):
                pn = int(parts_sn[k])
                seg_t = parts_sn[k + 1].strip() if (k + 1) < len(parts_sn) else ""
                if seg_t:
                    page_segs.append((pn, seg_t))
        elif m_cont:
            st = sn.strip()
            p_next = int(m_cont.group(1))
            # 当续段本身已无当前页尾文而完全来自下一页时，归属 p_next；否则归属 p_main
            if st and st not in page_clean_cache.get(p_main, "") and st in page_clean_cache.get(p_next, ""):
                page_segs.append((p_next, st))
            elif st:
                page_segs.append((p_main, st))
        else:
            if sn.strip():
                page_segs.append((p_main, sn.strip()))
    return main_pages, page_segs


def _candidate_preserves_short_pages(short_snips, cand_snips, page_clean_cache) -> bool:
    """
    逐页、按原顺序校验候选窗口是否完整保留短窗口每一页（含实际续页）的旧原文证据。
    规则：禁止用另一页的同名词替代本页丢失原文；无法证明完整覆盖时返回 False 放弃该次替换。
    """
    if not short_snips or not cand_snips or len(cand_snips) != len(short_snips):
        return False
    s_main, s_segs = _split_snippet_page_segments(short_snips, page_clean_cache)
    c_main, c_segs = _split_snippet_page_segments(cand_snips, page_clean_cache)
    if s_main is None or c_main is None or s_main != c_main:
        return False

    # 校验实际涉及页的先后顺序保持一致（短窗涉及的每页含续页均按原序保留在候选中）
    s_order = []
    for pno, _ in s_segs:
        if pno not in s_order:
            s_order.append(pno)
    c_order = []
    c_by_page = {}
    for pno, txt in c_segs:
        if pno not in c_order:
            c_order.append(pno)
        c_by_page.setdefault(pno, []).append(txt)
    pos_c = 0
    for pno in s_order:
        while pos_c < len(c_order) and c_order[pos_c] != pno:
            pos_c += 1
        if pos_c >= len(c_order):
            return False
        pos_c += 1

    # 逐页校验旧原文区间是否被候选窗口在对应同一页内完整覆盖（统一按空白规范化后做严格 0 间隙区间合并，绝不跳过非空白字）
    for pno, stxt in s_segs:
        cand_texts = c_by_page.get(pno)
        if not cand_texts:
            return False
        s_nows = re.sub(r"\s+", "", stxt)
        if not s_nows:
            continue
        pc_nows = re.sub(r"\s+", "", page_clean_cache.get(pno, ""))
        if pc_nows:
            s_spans = [(m.start(), m.end()) for m in re.finditer(re.escape(s_nows), pc_nows)]
            if not s_spans:
                return False
            ivals = []
            for ctxt in cand_texts:
                c_nows = re.sub(r"\s+", "", ctxt)
                if not c_nows:
                    continue
                for m in re.finditer(re.escape(c_nows), pc_nows):
                    ivals.append((m.start(), m.end()))
            if not ivals:
                return False
            ivals.sort()
            merged = [ivals[0]]
            # 严格 0 间隙合并（仅允许重叠或紧邻衔接，所有空白已预先去除，严禁跨越任何非空白字符合并）
            for s, e in ivals[1:]:
                if s <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], e))
                else:
                    merged.append((s, e))
            if not any(ms <= sa and me >= sb for sa, sb in s_spans for ms, me in merged):
                return False
        else:
            # 无页面缓存时兜底：仅在对应同一页内校验候选单段去空白子串覆盖
            if not any(s_nows in re.sub(r"\s+", "", ctxt) for ctxt in cand_texts):
                return False
    return True


def _backfill_compressed_snippets(
    questions,
    cur_snips_per_q,
    long_snips_per_q,
    terms_list,
    pages,
    df_map,
    total_pages,
    ranked_per_q,
    page_clean_cache,
    used_budget,
    total,
    backend_label,
    ocr_s,
    t0,
    max_bytes,
):
    """
    压缩后关键证据回填：
    仅在预算收缩（0 < used_budget < 460）时运行；利用 43.5 KB 剩余字节余量，
    对压缩后丢失高权重有效词或有效长词的题目回填原有更长规则窗口（逐页保真覆盖短窗全部已有原文、不越界、不改排序）。
    """
    if used_budget >= 460 or used_budget <= 0:
        return cur_snips_per_q, None

    candidates = []
    for qi, (short_snips, long_snips, terms) in enumerate(zip(cur_snips_per_q, long_snips_per_q, terms_list)):
        if not short_snips or not long_snips or short_snips == long_snips:
            continue
        short_norm = _norm_snippet_evidence(short_snips)
        long_norm = _norm_snippet_evidence(long_snips)
        all_valid_terms = [
            re.sub(r"\s+", "", t).lower()
            for t in terms.keys()
            if 1 <= df_map.get(t.lower(), 0) <= 55
        ]
        key_terms = [
            (wt, t, re.sub(r"\s+", "", t).lower())
            for t, wt in terms.items()
            if (wt >= 4.5 or (wt >= 2.4 and len(t) >= 4)) and (1 <= df_map.get(t.lower(), 0) <= 55)
        ]
        if not key_terms:
            continue
        # 仅当在短窗口消失的关键有效词可被更长窗口找回时纳入候选；具体是否保留每页旧原文由逐页保真校验把关
        short_hits = [nt for nt in all_valid_terms if nt in short_norm]
        missing = [(wt, nt) for wt, _, nt in key_terms if (nt in long_norm and nt not in short_norm)]
        if not missing:
            continue
        if len(long_snips) < len(short_snips):
            continue
        max_wt = max(wt for wt, _ in missing)
        sum_wt = sum(wt for wt, _ in missing)
        candidates.append((max_wt, sum_wt, -qi, qi, short_hits, {nt for _, nt in missing}))

    if not candidates:
        return cur_snips_per_q, None

    candidates.sort(reverse=True)
    updated_snips = list(cur_snips_per_q)
    best_text = None

    for _, _, _, qi, short_hits, missing_set in candidates:
        # 优先复用 460 字长窗口；若 460 字未通过逐页保真校验或放不下，尝试大于 used_budget 的中间窗口梯度
        trial_list = [long_snips_per_q[qi]]
        for mid_b in (410, 380):
            if mid_b > used_budget:
                mid_snips = retrieve_snippets_for_question(
                    questions[qi], pages, df_map, total_pages,
                    snip_budget=mid_b, precomputed_scored=ranked_per_q[qi], page_clean_cache=page_clean_cache,
                )
                trial_list.append(mid_snips)

        for cand_snips in trial_list:
            if not cand_snips or cand_snips == updated_snips[qi]:
                continue
            # 逐页、按顺序验证候选窗口完整覆盖短窗每一页（含实际续页）的旧原文区间
            if not _candidate_preserves_short_pages(updated_snips[qi], cand_snips, page_clean_cache):
                continue
            cand_norm = _norm_snippet_evidence(cand_snips)
            if not all(nt in cand_norm for nt in short_hits):
                continue
            if not any(nt in cand_norm for nt in missing_set):
                continue
            trial_all = list(updated_snips)
            trial_all[qi] = cand_snips
            trial_text = _format_bundle(
                questions, trial_all, total, backend_label, ocr_s, time.time() - t0,
                omitted_for_budget=False,
            )
            if len(trial_text.encode("utf-8")) <= max_bytes:
                updated_snips[qi] = cand_snips
                best_text = trial_text
                break

    return updated_snips, best_text


def build_bundle_with_budget(questions, pages, df_map, total, backend_label, ocr_s, t0, max_bytes=MAX_BUNDLE_BYTES, terms_list=None, page_lows=None, page_clean_cache=None):
    """在严格 UTF-8 最终字节上限内构建 bundle.txt 文本；预算逐级收缩且永不截断题干和选项，压缩后按余量回填丢失的关键原文。"""
    total_pages = len(pages)
    if terms_list is None:
        terms_list = [extract_query_terms(q) for q in questions]
    if page_lows is None:
        page_lows = {pno: c.lower() for pno, c in pages.items()}
    if page_clean_cache is None:
        page_clean_cache = {pno: _strip_page_header(c) for pno, c in pages.items()}

    # 缓存每题页面排名，预算缩减时仅重算截取窗口，避免重复全书扫描（P2-02）
    ranked_per_q = [
        rank_pages_for_question(q, pages, df_map, total_pages, terms=t, page_lows=page_lows)
        for q, t in zip(questions, terms_list)
    ]

    output_text = ""
    used_budget = 460
    long_snips_per_q = None
    for budget in (460, 410, 360, 310, 260, 210, 150, 90, 0):
        used_budget = budget
        snips_per_q = [
            retrieve_snippets_for_question(
                q, pages, df_map, total_pages,
                snip_budget=budget, precomputed_scored=rk, page_clean_cache=page_clean_cache
            )
            for q, rk in zip(questions, ranked_per_q)
        ]
        if budget == 460:
            long_snips_per_q = snips_per_q
        output_text = _format_bundle(
            questions, snips_per_q, total, backend_label, ocr_s, time.time() - t0,
            omitted_for_budget=(budget == 0)
        )
        if len(output_text.encode("utf-8")) <= max_bytes:
            if 0 < used_budget < 460 and long_snips_per_q is not None:
                _, backfilled_text = _backfill_compressed_snippets(
                    questions, snips_per_q, long_snips_per_q, terms_list,
                    pages, df_map, total_pages, ranked_per_q, page_clean_cache,
                    used_budget, total, backend_label, ocr_s, t0, max_bytes,
                )
                if backfilled_text is not None and len(backfilled_text.encode("utf-8")) <= max_bytes:
                    output_text = backfilled_text
            return output_text, used_budget, False

    # 极端情况：仅保留纯题干与选项（已省略全部预检）仍超上限，明确标记超限兜底，绝不谎称单次可读全
    actual_b = len(output_text.encode("utf-8"))
    warn = f"=== BUNDLE_SIZE_EXCEEDED ({actual_b}B > {max_bytes}B，仅题面已超单次直读上限，请分段读取或核对原切片) ===\n"
    return output_text + warn, 0, True


def _load_verified_slice_paths(slices_dir: str):
    """加载切片并核验目录内实际 PNG 与 manifest.txt 清单严格一致，防止被锁旧切片混入 OCR。"""
    disk_pngs = sorted(os.path.basename(p) for p in glob.glob(os.path.join(slices_dir, "*.png")))
    manifest_path = os.path.join(slices_dir, "manifest.txt")
    if os.path.isfile(manifest_path):
        manifest_pngs = []
        with open(manifest_path, encoding="utf-8") as mf:
            for ln in mf:
                m = re.match(r"^\s*([^\s|]+\.png)\s*\|", ln, re.IGNORECASE)
                if m:
                    manifest_pngs.append(m.group(1).strip())
        if not manifest_pngs:
            raise RuntimeError("manifest.txt 中未包含任何有效 PNG 切片记录。")
        if sorted(manifest_pngs) != disk_pngs:
            raise RuntimeError(
                f"目录实际 PNG 集合 {disk_pngs} 与 manifest.txt 清单 {manifest_pngs} 不一致，拒绝混用旧切片！"
            )
        return [os.path.join(slices_dir, fn) for fn in manifest_pngs]
    raise RuntimeError("未找到切片清单，请先完成切片。")


def _remove_stale_bundle(bundle_path: str):
    """删除旧题包及临时文件，若无法删除则抛出异常防止静默残留旧题。"""
    for p in (bundle_path, bundle_path + ".tmp"):
        if os.path.exists(p):
            os.remove(p)


def publish_bundle(output_text: str, exceeded: bool, bundle_path: str, max_bytes: int = MAX_BUNDLE_BYTES) -> int:
    """严格发布题包：超限时拒绝发布并清除旧包（返回非零码 3），正常时纯 LF 原子落盘并二次校验磁盘字节 <= max_bytes。"""
    if exceeded or len(output_text.encode("utf-8")) > max_bytes:
        _remove_stale_bundle(bundle_path)
        actual_b = len(output_text.encode("utf-8"))
        print(f"[错误] 仅题面已达 {actual_b} B（超过 {max_bytes} B 单次直读硬上限），已拒发超限题包！请分批截图或直接核对高清切片。")
        return 3
    tmp_path = bundle_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(output_text)
    if os.path.getsize(tmp_path) > max_bytes:
        _remove_stale_bundle(bundle_path)
        print(f"[错误] 落盘字节超过 {max_bytes} B 硬上限，已拒发超限题包！")
        return 3
    os.replace(tmp_path, bundle_path)
    return 0


def run_pipeline():
    """先验清单与索引，再选择识别后端，防止失败后误用旧结果。"""
    t0 = time.time()
    _remove_stale_bundle(BUNDLE_PATH)
    pages = load_rule_pages()
    try:
        pngs = _load_verified_slice_paths(SLICES_DIR)
    except Exception as e:
        try:
            _remove_stale_bundle(BUNDLE_PATH)
        except OSError as re_err:
            print(f"[严重警告] 无法清除旧题包：{re_err}")
        print(f"[错误] 切片一致性核验失败：{e}")
        sys.exit(4)
    if not pngs:
        try:
            _remove_stale_bundle(BUNDLE_PATH)
        except OSError:
            pass
        print("[错误] slices 目录中没有 PNG 切片！")
        sys.exit(1)

    total = len(pngs)
    tasks = [(p, i, total) for i, p in enumerate(pngs)]

    # 优先启用本机 DirectML 显卡硬件加速（单进程零 spawn 开销，单次加载模型流水线处理全部切片）
    backend_label = "CPU(多进程)"
    slice_results = None
    try:
        import logging
        import onnxruntime as ort

        if "DmlExecutionProvider" in ort.get_available_providers():
            logging.getLogger("OrtInferSession").setLevel(logging.WARNING)
            from rapidocr_onnxruntime import RapidOCR

            gpu_ocr = RapidOCR(use_cls=False, det_use_dml=True, rec_use_dml=True, rec_batch_num=32)
            slice_results = [ocr_single_image(t, ocr=gpu_ocr) for t in tasks]
            backend_label = "GPU(DirectML)"
    except Exception as e:
        print(f"[提示] DirectML GPU 加速初始化回退至 CPU：{e}")
        slice_results = None

    if slice_results is None:
        # CPU 降级路径：每进程仅初始化 1 次模型，避免每张图重复加载 ONNX
        workers = min(8, os.cpu_count() or 4, total)
        if workers == 1:
            _init_cpu_worker()
            slice_results = [ocr_single_image(tasks[0], ocr=_CPU_OCR)]
        else:
            with concurrent.futures.ProcessPoolExecutor(max_workers=workers, initializer=_init_cpu_worker) as ex:
                slice_results = list(ex.map(ocr_single_image, tasks))
    t_ocr = time.time()

    lines = merge_slices_dedup(slice_results)
    questions = segment_questions(lines)
    if not questions:
        try:
            _remove_stale_bundle(BUNDLE_PATH)
        except OSError as re_err:
            print(f"[严重警告] 无法清除旧题包：{re_err}")
        print("[错误] OCR 未识别到任何有效题目，已拒发空题包，请直接核对高清切片！")
        sys.exit(2)

    page_lows = {pno: c.lower() for pno, c in pages.items()}
    page_clean_cache = {pno: _strip_page_header(c) for pno, c in pages.items()}
    terms_list = [extract_query_terms(q) for q in questions]
    df_map = build_df_cache(pages, questions, terms_list=terms_list, page_lows=page_lows)

    output_text, used_budget, exceeded = build_bundle_with_budget(
        questions, pages, df_map, total, backend_label, t_ocr - t0, t0,
        max_bytes=MAX_BUNDLE_BYTES, terms_list=terms_list, page_lows=page_lows, page_clean_cache=page_clean_cache
    )

    # 统一使用 LF 换行原子发布；超限题包一律拒发并返回非零退出码 3
    pub_rc = publish_bundle(output_text, exceeded, BUNDLE_PATH, max_bytes=MAX_BUNDLE_BYTES)
    if pub_rc != 0:
        sys.exit(pub_rc)

    total_s = time.time() - t0
    final_bytes = os.path.getsize(BUNDLE_PATH)
    print(f"OCR+预检完成！共识别 {len(questions)} 题，耗时 {total_s:.2f}s，bundle 大小 {final_bytes/1024:.1f} KB ({final_bytes} B)（窗口={used_budget}字）")
    print(f"输出文件: {BUNDLE_PATH}")


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--demo"]):
        raise SystemExit("用法：python ocr_prep.py [--demo]")
    run_pipeline()
