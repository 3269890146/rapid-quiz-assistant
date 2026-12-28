"""只使用自编练习及临时数据测试查条、页码、公式判零和切片保护，不需要比赛资料。"""
import importlib.util
from unittest.mock import patch
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import hydrogen
import q
import rulebook

ROOT = Path(__file__).resolve().parents[1]


class RuleTests(unittest.TestCase):
    """不用正式规则库，仍可验证批查是否误吞数字、子条和跨页证据。"""

    def test_demo(self):
        out = subprocess.check_output([sys.executable, str(ROOT / "q.py"), "--demo", "m", "工具箱+27", "归还"], encoding="utf-8")
        self.assertIn("自编练习", out)
        self.assertIn("清点数量", out)
        self.assertNotIn("未命中", out)

    def test_rule_spacing(self):
        pat = q._compile_rule_id_pattern("B.4.1.7")
        for text in ("B.4.1.7", "B 4.1.7", "B4.1.7", "B. 4. 1. 7."):
            self.assertRegex(text, pat)
        for text in ("B.4.1.70", "B.4.1.7.1", "AB.4.1.7"):
            self.assertNotRegex(text, pat)

    def test_page_and_section(self):
        pages = {12: "A 竞赛通则 A.1 练习", 13: "B 技术要求 B.1 工具箱 B.2 记录卡 B.3 归还", 14: "B 4.1.7 箱盖标记", 15: "绿色编号至少 25 mm。"}
        out = q.format_multi_brief_search(["B.4.1.7", "绿色+25mm"], pages=pages)
        self.assertIn("[PDF P14][B.4氢车]", out)
        self.assertIn("[接P15]", out)
        self.assertIn("[PDF P15]", out)

    def test_early_pages_are_searchable(self):
        """新资料第 9～11 页可能全是正文，批查、章标和条款精查都要覆盖。"""
        for n in (9, 10, 11):
            pages = {n - 1: "A 竞赛通则 A.1 练习", n: "B 技术要求 B.1 说明 B.2 说明 B.3 说明 B.4.1.7 绿色编号 25 mm"}
            out = q.format_multi_brief_search(["B.4.1.7", "绿色+25mm"], pages=pages)
            self.assertEqual(out.count(f"[PDF P{n}]"), 2)
            self.assertIn("[B.4氢车]", out)
            with patch.object(q, "load_pages", return_value=pages), patch("builtins.print") as show:
                q.search_rule_id("B.4.1.7")
                show.assert_any_call(pages[n])

    def test_contents_rank_below_body(self):
        """目录位置可以变化，保留目录独有命中，同时优先展示正文。"""
        pages = {2: "目录 B.4.1.7 索引词 ....... 8 另一项 ....... 12 末项 ....... 13",
                 8: "B.4.1.7 实际要求"}
        out = q.format_multi_brief_search(["B.4.1.7", "索引词"], pages=pages)
        self.assertLess(out.index("[PDF P8]"), out.index("[PDF P2]"))
        self.assertIn("索引词", out)

    def test_short_budget(self):
        pages = {12: "A 竞赛通则 A.1 工具箱" + "蓝" * 600, 13: "A.2 数量" + "灰" * 600}
        out = q.format_multi_brief_search(["工具箱", "数量"], pages=pages, max_total_bytes=650)
        self.assertLessEqual(len(out.encode()), 650)
        self.assertIn("未返回查询", out)

    def test_chinese_wrap(self):
        self.assertEqual(rulebook.clean_page("电\n池 组 1\n2"), "电池组 1\n2")

    def test_failed_import_preserves_data(self):
        if not importlib.util.find_spec("pypdf"):
            self.skipTest("未安装 PDF 导入依赖")
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            target = Path(folder) / "rules.json"
            target.write_bytes(b"previous")
            with self.assertRaises(ValueError):
                rulebook.import_book(Path(folder) / "absent.pdf", target)
            self.assertEqual(target.read_bytes(), b"previous")


class HydrogenTests(unittest.TestCase):
    """两个评分指标的优劣方向相反，分别验证中位和两个边界。"""

    def test_interpolation(self):
        for x, expected in ((1, 100), (2, 80), (3, 60), (4, 35), (5, 10)):
            self.assertAlmostEqual(hydrogen.segment_score(x, (1, 3, 5), False), expected)
            self.assertAlmostEqual(hydrogen.segment_score((6 - x) / 10, (.5, .3, .1), True), expected)

    def test_indicators(self):
        used, mh, eta = hydrogen.indicators(1250, 1110, 1, 7)
        self.assertEqual((used, mh), (140, 30))
        self.assertAlmostEqual(eta, 2 / 3)

    def test_zero_and_ties(self):
        for tail in (["0"], ["7", "--restart-failed"]):
            result = subprocess.check_output([sys.executable, str(ROOT / "hydrogen.py"), "1250", "1110", "1", *tail], encoding="utf-8")
            self.assertIn("0 分", result)
        with self.assertRaises(ValueError):
            hydrogen.segment_score(5, (4, 4, 9), False)
        with self.assertRaises(ValueError):
            hydrogen.indicators(1200, 1200, 0, 2)


@unittest.skipUnless(os.name == "nt", "切片脚本需要 Windows")
class SliceTests(unittest.TestCase):
    """始终在临时副本中运行切片，不碰用户的上一次输出。"""

    def test_manifest(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            script = Path(folder) / "slice_img.ps1"
            script.write_bytes((ROOT / "slice_img.ps1").read_bytes())
            cmd = ["powershell.exe", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File", str(script)]
            subprocess.run(cmd + [str(ROOT / "examples/practice.png")], check=True, stdout=subprocess.PIPE)
            out = Path(folder) / "slices"
            manifest = out / "manifest.txt"
            self.assertEqual(len(list(out.glob("*.png"))), 2)
            self.assertIn("y=808..1440", manifest.read_text(encoding="utf-8"))
            note = out / "note.txt"
            note.write_bytes(b"keep")
            failed = subprocess.run(cmd + [str(out / "no-image.png")], capture_output=True)
            self.assertNotEqual(failed.returncode, 0)
            self.assertFalse(manifest.exists())
            self.assertEqual(note.read_bytes(), b"keep")


@unittest.skipUnless(importlib.util.find_spec("cv2"), "未安装可选的 OCR 依赖")
class OcrTests(unittest.TestCase):
    """对易混淆的数字和否定词做保护性检查。"""

    def test_ocr_evidence_on_early_pages(self):
        """预检词频、排序与最终摘录都不能丢掉第 9～11 页的唯一证据。"""
        import ocr_prep
        for n in (9, 10, 11):
            pages = {1: "封面", n: "报名截止时间为正午"}
            terms = {"报名截止": 5}
            df = ocr_prep.build_df_cache(pages, [], terms_list=[terms])
            self.assertEqual(df["报名截止"], 1)
            hits = ocr_prep.rank_pages_for_question({}, pages, df, len(pages), terms=terms)
            self.assertEqual(hits[0][1], n)
            snippets = ocr_prep.retrieve_snippets_for_question({}, pages, df, len(pages), precomputed_scored=hits)
            self.assertIn("正午", snippets[0][1])

    def test_conflicts(self):
        import ocr_prep
        for a, b in (("允许更换", "不允许更换"), ("10mm", "100mm"), ("≤5", "≥5")):
            self.assertTrue(ocr_prep._has_semantic_conflict(a, b))
        self.assertFalse(ocr_prep._has_semantic_conflict("0. 9mm", "0.9mm"))

    def test_manifest_mismatch(self):
        import ocr_prep
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            (Path(folder) / "01.png").touch()
            with self.assertRaises(RuntimeError):
                ocr_prep._load_verified_slice_paths(folder)
            (Path(folder) / "manifest.txt").write_text("02.png | 练习", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                ocr_prep._load_verified_slice_paths(folder)


if __name__ == "__main__":
    unittest.main()
