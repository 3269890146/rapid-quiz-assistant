# -*- coding: utf-8 -*-
"""
2027中国汽车工程学会巴哈大赛规则（答题版）极速检索工具。
用途：在答题期间批量检索规则全文、按条款号/页码定位原文。
"""
import re
import sys
from rulebook import read_pages

sys.stdout.reconfigure(encoding="utf-8")

DEMO_MODE = False
MAX_BRIEF_BYTES = 8500

_HEADER_RE = re.compile(r"2027\s*中国汽车工程学会巴哈大赛规则\s*[（(]V1\.0[）)]\s*")
_REF_PREFIX_RE = re.compile(r"(?:见|规则|参见|符合|参照|依据|满足|根据|按照|详见|遵守|违反|参考|按|如|第|条款)\s*[“\"（(【\[]?\s*$")
# 精确区分引用后缀与真实章节标题（防止将 A.2 中国...、B.11.2.2.2 中间传动轴、B.6.2.14.1 要求 误滤为交叉引用）
_REF_SUFFIX_RE = re.compile(
    r"^\s*[）)】\]”\"、，。；]|^\s*(?:和|与|或|至|及|条款|的)"
    r"|^\s*(?:要求|规定)(?=\s*[的，。；、）)】\]”\"])"
    r"|^\s*中(?=\s*(?:[，。；、）)】\]”\"的]|规定|要求|所述|提到|明确|指出|未|已|不))"
)
_RULE_ID_QUERY_RE = re.compile(r"^[A-Fa-f]\s*\.\s*\d+(?:\s*\.\s*\d+)*\.?$")

# 正文大章单调推进顺序与紧凑适用章节标签（避免拿 F.1 氢能专项 / F.2 智能巴哈 / D.5 操控 误套通用规则）
_CHAP_ORDER = {"A": 0, "B": 1, "C": 2, "D": 3, "E": 4, "F": 5}
_MAJOR_CHAP_RE = re.compile(r"(?<![A-Za-z0-9\.])([A-F])\s+(竞赛通则|技术要求|静态项目|动态项目|附录)(?=\s|$)")
_SEC_HEAD_RE = re.compile(
    r"(?<![A-Za-z0-9\.])([A-F])\s*(?:\.|\s)\s*(\d+)(?:\s*\.\s*\d+)*\.?(?=\s*[\u4e00-\u9fffA-Za-z（(])"
)
_APPENDIX_F1_RE = re.compile(r"附件一\s*[：:]\s*氢能巴哈")
_APPENDIX_F2_RE = re.compile(r"附件二\s*[：:]\s*智能巴哈")
_SECTION_SHORT_NAMES = {
    "B.2": "B.2油车",
    "B.3": "B.3电车",
    "B.4": "B.4氢车",
    "B.5": "B.5混动",
    "C.3": "C.3设计",
    "C.4": "C.4营销",
    "D.3": "D.3直线加速",
    "D.4": "D.4爬坡牵引",
    "D.5": "D.5操控",
    "D.6": "D.6专项",
    "D.7": "D.7耐久",
    "F.1": "F.1氢能专项",
    "F.2": "F.2智能巴哈",
}


def _build_section_timeline(flat_pages):
    """
    按页码与字符偏移单调扫描正文二级章（A.1..F.2），构建每页起始章及页内切换点。
    特性：
      - 跳过封面/前言/修订摘要/目录（P1-P11），无法可靠判定时不猜章节；
      - 严格单调防噪，忽略正文内部交叉引用（如 P192 提及 B.4.2.4 / D.8.10 不会破坏 F.1 归属）。
    """
    page_init_sec = {}
    page_events = {}
    cur = None  # (chap_idx, sec_num, sec_str)

    for pno in sorted(flat_pages.keys()):
        if pno <= 11:
            continue
        flat = flat_pages[pno]
        page_init_sec[pno] = cur[2] if cur is not None else ""
        ev_list = []

        # 收集本页所有候选章节切换事件（包含明确一级大章总标题、附件一/二总标题及常规二级条款号）
        raw_cands = []
        for m in _MAJOR_CHAP_RE.finditer(flat):
            prefix = flat[max(0, m.start() - 24):m.start()]
            if _REF_PREFIX_RE.search(prefix):
                continue
            ch = m.group(1).upper()
            if ch in _CHAP_ORDER:
                raw_cands.append((m.start(), _CHAP_ORDER[ch], 0, "", "major"))
        for m in _APPENDIX_F1_RE.finditer(flat):
            raw_cands.append((m.start(), 5, 1, "F.1", "appendix"))
        for m in _APPENDIX_F2_RE.finditer(flat):
            raw_cands.append((m.start(), 5, 2, "F.2", "appendix"))
        for m in _SEC_HEAD_RE.finditer(flat):
            prefix = flat[max(0, m.start() - 24):m.start()]
            suffix = flat[m.end():m.end() + 14]
            if _REF_PREFIX_RE.search(prefix) or _REF_SUFFIX_RE.search(suffix):
                continue
            ch = m.group(1).upper()
            sn = int(m.group(2))
            if ch not in _CHAP_ORDER or sn <= 0 or sn > 30:
                continue
            raw_cands.append((m.start(), _CHAP_ORDER[ch], sn, f"{ch}.{sn}", "sec"))
        raw_cands.sort(key=lambda x: x[0])

        for pos, ci, sn, sec_str, kind in raw_cands:
            accept = False
            if cur is None:
                if (kind == "major" and ci == 0) or (kind == "sec" and ci == 0 and sn == 1):
                    accept = True
            else:
                cur_ci, cur_sn, _ = cur
                if kind == "major":
                    # 明确进入下一大章（如 P158 D 动态项目、P139 C 静态项目）时立即清除上一大章残留二级章节
                    if ci == cur_ci + 1:
                        accept = True
                elif kind == "appendix":
                    if (ci, sn) >= (cur_ci, cur_sn) and (ci == cur_ci or ci == cur_ci + 1):
                        accept = True
                elif ci == cur_ci and cur_sn <= sn <= cur_sn + 2:
                    accept = True
                elif ci == cur_ci + 1 and sn == 1:
                    accept = True
            if accept:
                if cur is None or sec_str != cur[2] or ci != cur[0]:
                    cur = (ci, sn, sec_str)
                    if pos == 0:
                        page_init_sec[pno] = sec_str
                    ev_list.append((pos, sec_str))
        page_events[pno] = ev_list
    return page_init_sec, page_events


def _resolve_section_tag(page_init_sec, page_events, pno: int, anchor_offsets) -> str:
    """根据实际命中锚点偏移（而非整页首条或续页下章）解析紧凑适用章节标签；无法可靠判定时返回空串不猜章节。"""
    if pno <= 11 or pno not in page_init_sec:
        return ""
    init_sec = page_init_sec.get(pno, "")
    events = page_events.get(pno, ())
    found = []
    for pos in anchor_offsets:
        sec = init_sec
        for ev_pos, ev_sec in events:
            if ev_pos <= pos:
                sec = ev_sec
            else:
                break
        if sec and sec not in found:
            found.append(sec)
    if not found:
        return ""
    labels = [_SECTION_SHORT_NAMES.get(s, s) for s in found]
    return "[" + "/".join(labels) + "]"


def _compile_rule_id_pattern(rid: str):
    """构造条款号正则：兼容内部空格（如 B. 3.9.1）与末尾普通标点（如 F.1.2.1.2. 错过门），同时严防误中子条或同前缀长号。"""
    if _RULE_ID_QUERY_RE.match(rid.strip()):
        segs = re.findall(r"[A-Za-z]|\d+", rid)
        # 有些标题印作 B 4.1.7 或 B4.1.7，只放宽首处分隔，防止混入 B.4.1.70。
        body = segs[0] + r"(?:\s*\.\s*|\s+|(?=\d+\.))" + r"\s*\.\s*".join(segs[1:])
    else:
        body = re.escape(rid.strip()).replace(r"\.", r"\s*\.\s*")
    return re.compile(r"(?<![A-Za-z0-9\.])" + body + r"(?!\d|\s*\.\s*\d)", re.IGNORECASE)


def load_pages(use_layout: bool = False):
    """普通模式合并排版空格，pl 和 sl 保留 PDF 提取的原始换行。"""
    return read_pages(demo=DEMO_MODE, raw=use_layout)


def _clean_flat(content: str) -> str:
    """将单页合并为紧凑单行文本并去除重复书名页眉。"""
    flat = re.sub(r"\s+", " ", content)
    flat = _HEADER_RE.sub("", flat)
    return flat.strip()


def _normalize_query_token(tok: str) -> str:
    """规范化检索词：小写并去除数字与相邻单位/汉字/小数点之间的空格（使 150分==150 分、5秒==5 秒）。"""
    s = re.sub(r"\s+", " ", tok.strip()).lower()
    s = re.sub(r"(\d)\s*\.\s*(\d)", r"\1.\2", s)
    s = re.sub(r"(?<=\d)\s+(?=[\u4e00-\u9fffa-z%°Ωω])", "", s)
    s = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=\d)", "", s)
    return s


def _normalize_text_with_map(flat: str):
    """将正文规范化（小写并去除数字旁空格），同时返回 norm 字符索引到 flat 原文偏移的精确映射数组。"""
    norm_chars = []
    pos_map = []
    n = len(flat)
    for i, ch in enumerate(flat):
        if ch.isspace():
            prev_c = norm_chars[-1] if norm_chars else ""
            # 找下一个非空白字符
            j = i + 1
            while j < n and flat[j].isspace():
                j += 1
            next_c = flat[j].lower() if j < n else ""
            # 去除数字与小数点/单位/汉字之间多余空格，使 150 分 -> 150分、5 秒 -> 5秒
            if prev_c and next_c:
                if (prev_c.isdigit() and (next_c == "." or re.match(r"[\u4e00-\u9fffa-z%°Ωω]", next_c))):
                    continue
                if prev_c == "." and next_c.isdigit():
                    continue
                if re.match(r"[\u4e00-\u9fff]", prev_c) and next_c.isdigit():
                    continue
            if prev_c != " ":
                norm_chars.append(" ")
                pos_map.append(i)
        else:
            norm_chars.append(ch.lower())
            pos_map.append(i)
    return "".join(norm_chars), pos_map


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节上限安全截断字符串，绝不截断多字节汉字。"""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    cut = raw[:max_bytes]
    return cut.decode("utf-8", errors="ignore")


def search_keywords(keywords, mode="and", use_layout=False, context=220, limit=12):
    """支持多关键词 AND/OR 检索，输出匹配页码与上下文片段。"""
    pages = load_pages(use_layout=use_layout)
    hits = []
    kws = [k.strip() for k in keywords if k.strip()]
    if not kws:
        print("[错误] 缺少检索关键词。")
        sys.exit(2)
    for pno, content in pages.items():
        flat = re.sub(r"\s+", " ", content)
        low = flat.lower()
        matched_kws = [k for k in kws if k.lower() in low]
        if (mode == "and" and len(matched_kws) == len(kws)) or (mode == "or" and matched_kws):
            score = sum(low.count(k.lower()) for k in matched_kws)
            snippets = []
            for k in matched_kws[:2]:
                for m in re.finditer(re.escape(k), flat, re.IGNORECASE):
                    s = max(0, m.start() - context)
                    e = min(len(flat), m.end() + context)
                    snippets.append(flat[s:e])
                    if len(snippets) >= 3:
                        break
            hits.append((len(matched_kws), score, pno, snippets))
    hits.sort(key=lambda x: (-x[0], -x[1], x[2]))
    print(f"命中页数: {len(hits)} (展示前 {min(limit, len(hits))} 页)")
    for mk, sc, pno, snips in hits[:limit]:
        print(f"\n--- [PDF第{pno}页 | 命中词数:{mk}/{len(kws)} | 频次:{sc}] ---")
        for sn in snips:
            print("  ...", sn, "...")


def show_pages(start_p: int, end_p: int, use_layout: bool = False):
    """打印指定 PDF 页码区间原文。"""
    pages = load_pages(use_layout=use_layout)
    if start_p < 1 or end_p < start_p:
        print(f"[错误] 非法页码范围: {start_p}..{end_p}（要求 1 <= 起页 <= 止页）")
        sys.exit(2)
    shown = 0
    for p in range(start_p, end_p + 1):
        if p in pages:
            print(f"\n===== PDF第{p}页 =====")
            print(pages[p])
            shown += 1
    if shown == 0:
        print(f"[错误] 页码范围 {start_p}..{end_p} 超出规则页数范围（1..{max(pages.keys())}）。")
        sys.exit(2)


def search_rule_id(rule_id: str):
    """按规则条款编号（如 B.6.3.2、D.7.3.9）精确查找（带严格后边界与正文优先排序）。"""
    rid = rule_id.strip()
    if not rid:
        print("[错误] 缺少条款号。")
        sys.exit(2)
    pages = load_pages(use_layout=False)
    pat = _compile_rule_id_pattern(rid)
    matched = []
    for pno, content in pages.items():
        if 9 <= pno <= 11:
            continue
        flat = _clean_flat(content)
        best_sc = -1
        for m in pat.finditer(flat):
            prefix = flat[max(0, m.start() - 24):m.start()]
            suffix = flat[m.end():m.end() + 14]
            if pno == 8:
                sc = 30
            elif _REF_PREFIX_RE.search(prefix) or _REF_SUFFIX_RE.search(suffix):
                sc = 50
            else:
                sc = 200
            if sc > best_sc:
                best_sc = sc
        if best_sc > 0:
            matched.append((best_sc, pno, content))
    if not matched:
        print(f"未找到条款 {rid}")
        return
    matched.sort(key=lambda x: (-x[0], x[1]))
    for _, pno, content in matched:
        print(f"\n===== [条款 {rid}] PDF第{pno}页 =====")
        print(content)


def format_multi_brief_search(queries, radius=95, max_total_bytes=MAX_BRIEF_BYTES, pages=None):
    """
    防截断极简批查核心逻辑（返回最终严格 <= max_total_bytes 的 UTF-8 字符串）：
    1. 进程内单次加载并缓存标准化全书与原文偏移映射（支持 150分==150 分、5秒==5 秒）；
    2. 条款号加严格前后边界且正文标题优先于交叉引用与 P8 修订摘要；
    3. 常规条款命中靠页尾（距页尾 <260 字）自动无缝续接下一页开头 320 字（解决 B.2.10.3 跨页断句）；
    4. 严格按最终编码字节（含所有换行与未返回查询列表）控 <= max_total_bytes，绝不越界。
    """
    if pages is None:
        pages = load_pages(use_layout=False)

    clean_qs = []
    for raw_q in queries:
        q = raw_q.strip()
        if not q:
            continue
        sub_kws = [k.strip() for k in q.split("+") if k.strip()]
        if not sub_kws:
            continue
        clean_qs.append((q, sub_kws))

    if not clean_qs:
        return "[错误] 批查参数无效，请提供至少一个有效关键词或条款号。\n"

    # 进程内单次标准化缓存（跳过真正的目录页 P9–P11，保留 P7 简介与 P8 修订摘要）
    flat_pages = {}
    norm_pages = {}
    map_pages = {}
    for pno, content in pages.items():
        if 9 <= pno <= 11:
            continue
        flat = _clean_flat(content)
        norm_s, pos_map = _normalize_text_with_map(flat)
        flat_pages[pno] = flat
        norm_pages[pno] = norm_s
        map_pages[pno] = pos_map

    # 构建全书正文单调二级章时间轴（用于标明每条命中所属适用章节）
    page_init_sec, page_events = _build_section_timeline(flat_pages)
    q_items = []

    for q, sub_kws in clean_qs:
        is_rule = len(sub_kws) == 1 and bool(_RULE_ID_QUERY_RE.match(sub_kws[0]))
        norm_kws = [_normalize_query_token(k) for k in sub_kws]

        # 选出文档频次最低的子词作为定位锚点（如“设计+150分”选“150分”），避免锚到高频泛词漏掉数字条款
        anchor_norm = norm_kws[0]
        if not is_rule and len(norm_kws) > 1:
            df_cnt = {nk: sum(1 for ns in norm_pages.values() if nk in ns) for nk in norm_kws}
            anchor_norm = min(norm_kws, key=lambda nk: (df_cnt[nk], -len(nk)))

        hits = []
        if is_rule:
            rid = sub_kws[0]
            pat = _compile_rule_id_pattern(rid)
            for pno, flat in flat_pages.items():
                snips = []
                anchors = []
                last_end = -1
                best_sc = 0
                for m in pat.finditer(flat):
                    prefix = flat[max(0, m.start() - 24):m.start()]
                    suffix = flat[m.end():m.end() + 14]
                    if pno == 8:
                        sc = 30
                    elif _REF_PREFIX_RE.search(prefix) or _REF_SUFFIX_RE.search(suffix):
                        sc = 50
                    else:
                        sc = 200
                    if sc > best_sc:
                        best_sc = sc
                    s = max(0, m.start() - 35)
                    e = min(len(flat), m.end() + radius * 2)
                    if s < last_end:
                        if snips and e > last_end:
                            snips[-1] += flat[last_end:e]
                            last_end = e
                        anchors.append(m.start())
                        continue
                    seg = flat[s:e]
                    # 常规条款正文若已接近页尾（距页尾 <260 字），自动补全页尾并续接下一页前 320 字（如 B.2.10.3）
                    if sc >= 200 and (len(flat) - e) < 260 and (pno + 1) in flat_pages:
                        rem = flat[e:].strip()
                        nxt = flat_pages[pno + 1][:320].strip()
                        if rem:
                            seg = f"{seg}{rem}"
                        if nxt:
                            seg = f"{seg} [接P{pno + 1}] {nxt}"
                        e = len(flat)
                    snips.append(seg)
                    anchors.append(m.start())
                    last_end = e
                    if len(snips) >= 2:
                        break
                if snips:
                    sec_tag = _resolve_section_tag(page_init_sec, page_events, pno, anchors)
                    hits.append((best_sc, pno, sec_tag, " | ".join(snips)))
        else:
            for pno, norm_s in norm_pages.items():
                if not all(nk in norm_s for nk in norm_kws):
                    continue
                flat = flat_pages[pno]
                pos_map = map_pages[pno]
                snips = []
                anchors = []
                full_match_anchors = []
                last_end = -1
                for m in re.finditer(re.escape(anchor_norm), norm_s):
                    orig_start = pos_map[m.start()] if m.start() < len(pos_map) else 0
                    end_idx = min(len(pos_map) - 1, max(m.start(), m.end() - 1))
                    orig_end = (pos_map[end_idx] + 1) if pos_map else len(flat)
                    # 多词 AND 查询时，记录在局部窗口内同时满足全部子词的精准命中锚点，防同页无关章仅含单子词造成跨章误标（如 P148 C.4 含 150分 但不含 赛车设计）
                    win_norm = norm_s[max(0, m.start() - radius) : min(len(norm_s), m.end() + radius + 70)]
                    is_full_win = len(norm_kws) == 1 or all(nk in win_norm for nk in norm_kws)
                    s = max(0, orig_start - radius)
                    e = min(len(flat), orig_end + radius + 70)
                    if s < last_end:
                        if snips and e > last_end:
                            snips[-1] += flat[last_end:e]
                            last_end = e
                        anchors.append(orig_start)
                        if is_full_win:
                            full_match_anchors.append(orig_start)
                        continue
                    snips.append(flat[s:e])
                    anchors.append(orig_start)
                    if is_full_win:
                        full_match_anchors.append(orig_start)
                    last_end = e
                    if len(snips) >= 3:
                        break
                if snips:
                    # 修订摘要页 P8 降权，确保正文优先展示；但查专有修订词时仍可命中
                    sc = sum(norm_s.count(nk) for nk in norm_kws) + len(snips) * 5
                    if pno == 8:
                        sc = max(1, sc // 3)
                    sec_tag = _resolve_section_tag(page_init_sec, page_events, pno, full_match_anchors or anchors)
                    hits.append((sc, pno, sec_tag, " | ".join(snips)))

        hits.sort(key=lambda x: (-x[0], x[1]))
        header = f"【查: {q}】"
        label = "练习" if DEMO_MODE else "PDF"
        hit_lines = [f"  [{label} P{pno}]{sec_tag} ...{sn}..." for _, pno, sec_tag, sn in hits[:2]]
        q_items.append({"q": q, "header": header, "hit_lines": hit_lines})

    # 按字节分配批查输出空间：
    # 阶段一优先保护每个查询的首条命中（或未命中行），同时预先为可能需要的最短省略提示留足真实 UTF-8 字节；
    # 阶段二回收剩余预算按原顺序补入已纳入查询的第二命中；任何未返回整词与被省略次命中均分别明示，严禁静默消失。
    def _build_footer(missing_list, partial_list, compact=False):
        if missing_list and partial_list:
            if compact:
                return f"（未返回查询: {','.join(missing_list)}；次命中省略: {','.join(partial_list)}）"
            return f"（已达{max_total_bytes}B上限，未返回查询: {', '.join(missing_list)}；省略次命中: {', '.join(partial_list)}）"
        if missing_list:
            if compact:
                return f"（未返回查询: {','.join(missing_list)}）"
            return f"（已达{max_total_bytes}B防截断上限，未返回查询: {', '.join(missing_list)}；请分批或用 p <页> 查看）"
        if partial_list:
            if compact:
                return f"（次命中省略: {','.join(partial_list)}）"
            return f"（已达{max_total_bytes}B上限，省略次命中: {', '.join(partial_list)}；可单查补看）"
        return ""

    selected = []
    omitted_qs = []
    used_bytes = 0

    for idx, item in enumerate(q_items):
        first_block = f"{item['header']}\n{item['hit_lines'][0]}" if item["hit_lines"] else f"{item['header']} 未命中"
        rem_qs = [x["q"] for x in q_items[idx + 1:]]
        # 预留最坏情况下的最短省略提示字节（包含后续未纳入整词 + 当前已纳入词中存在第二命中的次命中提示）
        shown_has_second = [q_items[k]["q"] for k in range(idx + 1) if len(q_items[k]["hit_lines"]) >= 2]
        min_footer = _build_footer(rem_qs, shown_has_second, compact=True)
        reserve_footer = (len(min_footer.encode("utf-8")) + 1) if min_footer else 0
        sep_b = 1 if selected else 0
        blk_b = len(first_block.encode("utf-8"))
        # +1 预留最终末尾换行符
        if used_bytes + sep_b + blk_b + reserve_footer + 1 <= max_total_bytes:
            selected.append(first_block)
            used_bytes += sep_b + blk_b
        elif not selected:
            # 极端情况：连第 1 个查询的首条自身都超过预算，按字节安全裁切并仍为省略提示留足空间
            avail = max(64, max_total_bytes - reserve_footer - 12)
            clipped = _truncate_utf8(first_block, avail) + "...[截断]"
            selected.append(clipped)
            used_bytes = len(clipped.encode("utf-8"))
        else:
            omitted_qs = [x["q"] for x in q_items[idx:]]
            break

    # 阶段二：回收剩余预算，按原顺序为已纳入首条的查询补入第二命中；补不进的次命中全部记录到 partial_qs
    partial_qs = []
    included_count = len(selected)
    second_indices = [i for i in range(included_count) if len(q_items[i]["hit_lines"]) >= 2]
    for pos_s, qi in enumerate(second_indices):
        line2 = q_items[qi]["hit_lines"][1]
        rem_after = [q_items[k]["q"] for k in second_indices[pos_s + 1:]]
        worst_partial = partial_qs + rem_after
        min_f2 = _build_footer(omitted_qs, worst_partial, compact=True)
        reserve_p = (len(min_f2.encode("utf-8")) + 1) if min_f2 else 0
        add_b = 1 + len(line2.encode("utf-8"))
        if used_bytes + add_b + reserve_p + 1 <= max_total_bytes:
            selected[qi] = selected[qi] + "\n" + line2
            used_bytes += add_b
        else:
            partial_qs.append(q_items[qi]["q"])

    # 阶段三：统一附加明确页脚（绝不静默丢弃省略提示；若完整页脚放不下则回退紧凑页脚并硬守上限）
    if omitted_qs or partial_qs:
        footer_line = _build_footer(omitted_qs, partial_qs, compact=False)
        if len(("\n".join(selected + [footer_line]) + "\n").encode("utf-8")) > max_total_bytes:
            footer_line = _build_footer(omitted_qs, partial_qs, compact=True)
        while selected and len(("\n".join(selected + [footer_line]) + "\n").encode("utf-8")) > max_total_bytes:
            popped_idx = len(selected) - 1
            popped_q = q_items[popped_idx]["q"]
            omitted_qs.insert(0, popped_q)
            if popped_q in partial_qs:
                partial_qs.remove(popped_q)
            selected.pop()
            footer_line = _build_footer(omitted_qs, partial_qs, compact=True)
        selected.append(footer_line)

    final_text = "\n".join(selected) + "\n"
    if len(final_text.encode("utf-8")) > max_total_bytes:
        final_text = _truncate_utf8(final_text, max_total_bytes - 1) + "\n"
    return final_text


def multi_brief_search(queries, radius=95, max_total_bytes=MAX_BRIEF_BYTES):
    """防截断极简批查模式（m）命令行入口：直接输出纯 UTF-8 LF 字节流，确保 Windows stdout 真实字节严格 <= max_total_bytes。"""
    text = format_multi_brief_search(queries, radius=radius, max_total_bytes=max_total_bytes)
    sys.stdout.flush()
    sys.stdout.buffer.write(text.encode("utf-8"))
    sys.stdout.buffer.flush()
    if text.startswith("[错误]"):
        sys.exit(2)


def main():
    """处理命令和显式练习开关，始终标明练习来源。"""
    global DEMO_MODE
    args = sys.argv[1:]
    if args[:1] == ["--demo"]:
        DEMO_MODE = True
        args = args[1:]
        print("【自编练习，非赛事规则】")
    if not args or args[0] in ('-h', '--help'):
        print("用法: python q.py [--demo] m <词1/条款1> [词2/A+B...] | s <关键词...> | or <词...> | r <条款号> | p <起页> [止页]")
        sys.exit(0 if args else 2)
    cmd = args[0]
    if cmd == "m":
        if len(args) < 2:
            print("[错误] m 模式需要至少一个关键词或条款号。")
            sys.exit(2)
        multi_brief_search(args[1:])
    elif cmd == "s":
        search_keywords(args[1:], mode="and")
    elif cmd == "or":
        search_keywords(args[1:], mode="or")
    elif cmd == "sl":
        search_keywords(args[1:], mode="and", use_layout=True)
    elif cmd == "r":
        if len(args) < 2:
            print("[错误] r 模式需要提供条款号，例如: python q.py r B.3.7.1")
            sys.exit(2)
        search_rule_id(args[1])
    elif cmd in ("p", "pl"):
        if len(args) < 2:
            print(f"[错误] {cmd} 模式需要提供页码，例如: python q.py {cmd} 193 194")
            sys.exit(2)
        try:
            s = int(args[1])
            e = int(args[2]) if len(args) > 2 else s
        except ValueError:
            print(f"[错误] 页码必须为整数，收到: {args[1:]}")
            sys.exit(2)
        show_pages(s, e, use_layout=(cmd == "pl"))
    else:
        search_keywords(args, mode="and")


if __name__ == "__main__":
    main()
