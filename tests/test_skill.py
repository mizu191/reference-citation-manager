#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local regression tests; these fixtures are public examples, not official cases."""
import json
import shutil
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import citation_engine as ce
import run_case as rc
import package_skill as ps


def ref(key, title, family="Smith", given="A B", year="2020", doi="", **kw):
    value = {"key": key, "type": "article", "title": title, "year": year,
             "authors": [{"family": family, "given": given}], "journal": "Journal",
             "volume": "2", "issue": "1", "pages": "11--19", "doi": doi,
             "language": "en", "aliases": [key]}
    value.update(kw)
    return value


class EngineTests(unittest.TestCase):
    def test_ranges_and_compression(self):
        self.assertEqual(ce.expand_citation_content("3-5, 8"), [3, 4, 5, 8])
        self.assertEqual(ce.expand_citation_content("3–5，8"), [3, 4, 5, 8])
        self.assertEqual(ce.format_citation_numbers([5, 3, 4, 3, 9]), "[3-5,9]")
        self.assertEqual(ce.format_citation_numbers([2, 1]), "[1,2]")
        with self.assertRaises(ValueError):
            ce.expand_citation_content("5-3")

    def test_renumber_excludes_bibliography_code_and_links(self):
        text = "正文[3-5]，代码 `[4]`，链接 [4](https://x)，网页 https://x/[4]。\n\n## 参考文献\n\n[3] 甲\n[4] 乙\n[5] 丙\n"
        out, report = ce.renumber_numeric(text, {"3": 2, "4": 3, "5": 1})
        self.assertIn("正文[1-3]", out)
        self.assertIn("代码 `[4]`", out)
        self.assertIn("链接 [4](https://x)", out)
        self.assertIn("[3] 甲\n[4] 乙\n[5] 丙", out)
        self.assertTrue(report["bibliography_untouched"])

    def test_missing_mapping_is_an_error(self):
        with self.assertRaises(ValueError):
            ce.renumber_numeric("论断[7]。", {"1": 1})

    def test_prose_bibliography_tail_is_not_a_record(self):
        self.assertEqual(ce.parse_free_text("本说明不含任何编号文献。"), [])
        self.assertEqual(ce.parse_cnki_text("（参考文献由工具生成。）"), [])

    def test_sync_uses_first_appearance_and_one_bibliography(self):
        text = "先引乙[2]，再引甲乙[1-2]，重复乙[2]。\n\n# 参考文献\n[1] 甲\n[2] 乙\n"
        refs = [ref("a", "甲"), ref("b", "乙")]
        sync = ce.synchronize_numeric(text, {"1": "a", "2": "b"}, refs)
        self.assertIn("先引乙[1]", sync["text"])
        self.assertIn("再引甲乙[1,2]", sync["text"])
        self.assertEqual(sync["ordered_keys"], ["b", "a"])
        self.assertTrue(ce.audit_numeric_sync(sync)["ok"])
        self.assertTrue(sync["text"].rstrip().endswith("[2] Smith A. B. 甲[J]. Journal, 2020, 2(1): 11-19."))

    def test_csl_json_and_formatting(self):
        raw = [{"id": "x1", "type": "article-journal", "title": "A {Study}",
                "author": [{"family": "Smith", "given": "Ann"}],
                "issued": {"date-parts": [[2021]]}, "container-title": "Nature",
                "volume": "3", "page": "1-5", "DOI": "https://doi.org/10.1000/XYZ"}]
        refs = [ce.canonicalize(raw[0], "json")]
        self.assertEqual(refs[0]["key"], "x1")
        self.assertEqual(refs[0]["year"], "2021")
        self.assertEqual(refs[0]["journal"], "Nature")
        self.assertEqual(refs[0]["pages"], "1-5")
        self.assertEqual(refs[0]["doi"], "10.1000/xyz")
        gbt = ce.format_gbt7714(refs[0], 1)
        self.assertIn("Smith A.", gbt)
        self.assertIn("DOI: 10.1000/xyz", gbt)
        apa = ce.format_apa(ref("p", "No volume", volume="", url="https://example.com",
                                   doi="10.1000/test"))
        self.assertIn("11-19", apa)
        self.assertIn("https://doi.org/10.1000/test", apa)
        self.assertNotIn("https://example.com", apa)
        self.assertNotIn("*", apa)

    def test_endnote_numeric_type_is_mapped(self):
        xml = ("<record><rec-number>1</rec-number><ref-type>17</ref-type>"
               "<title>Alpha</title><secondary-title>Journal</secondary-title>"
               "<year>2020</year><author><style>Smith, Ann</style></author></record>")
        refs = ce.parse_library(xml, "endnote")
        self.assertEqual(refs[0]["type"], "article")
        self.assertEqual(refs[0]["journal"], "Journal")
        self.assertEqual(refs[0]["authors"][0]["family"], "Smith")

    def test_author_year_sync_and_style_detection(self):
        text = "甲先[2]，乙后[1]。\n\n# 参考文献\n[1] Alpha\n[2] Beta\n"
        refs = [ref("a", "Alpha", family="Smith", given="A", year="2020"),
                ref("b", "Beta", family="Jones", given="B", year="2021")]
        sync = ce.synchronize_author_year(text, {"1": "a", "2": "b"}, refs)
        self.assertIn("甲先(Jones, 2021)", sync["text"])
        self.assertIn("乙后(Smith, 2020)", sync["text"])
        self.assertTrue(ce.audit_author_year(sync)["ok"])
        self.assertEqual(rc.detect_style({}, "请使用 APA 第 7 版。", ""), "apa")
        self.assertEqual(rc.detect_style({"format": "APA"}, "", ""), "apa")
        self.assertEqual(rc.detect_style({}, "按照 GB/T 7714 排版。", ""), "gbt7714")


class RunnerTests(unittest.TestCase):
    def make_case(self, tmp):
        root = Path(tmp)
        (root / "draft.md").write_text(
            "# 示例\n\n方法甲[1]，方法乙[2-3]。\n\n## 参考文献\n\n"
            "[1] Smith A. Alpha[J]. Journal, 2020, 1(1): 1-2.\n"
            "[2] Jones B. Beta[J]. Journal, 2021, 2(1): 3-4.\n"
            "[3] Brown C. Gamma[J]. Journal, 2022, 3(1): 5-6.\n", encoding="utf-8")
        (root / "library.bib").write_text(
            "@article{alpha, title={Alpha}, author={Smith, Ann}, journal={Journal}, year={2020}, doi={10.1000/alpha}}\n"
            "@article{beta, title={Beta}, author={Jones, Bob}, journal={Journal}, year={2021}, doi={10.1000/beta}}\n"
            "@article{gamma, title={Gamma}, author={Brown, Cal}, journal={Journal}, year={2022}, doi={10.1000/gamma}}\n",
            encoding="utf-8")
        case = {"case_id": "PUBLIC_FIXTURE", "output_contract": {"fields": {"case_id": {"type": "string"},
                "status": {"type": "string"}, "target_artifact": {"type": "object"},
                "fact_source_map": {"type": "array"}, "changes": {"type": "array"}}}}
        (root / "case.json").write_text(json.dumps(case), encoding="utf-8")
        return root

    def test_runner_baseline_and_semantic_second_pass(self):
        root = ROOT / "tests" / "_tmp_baseline"
        root.mkdir(exist_ok=True)
        root = self.make_case(root)
        out, work = root / "out", root / "work"
        argv = ["--case", str(root / "case.json"), "--task", str(root / "none.md"),
                "--manuscript", str(root / "draft.md"), "--library", str(root / "library.bib"),
                "--work", str(work), "--output", str(out)]
        code = rc.main(argv)
        self.assertEqual(code, 0)
        result = json.loads((out / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["case_id"], "PUBLIC_FIXTURE")
        self.assertTrue((out / "manuscript_revised.md").exists())
        self.assertTrue(json.loads((out / "audit.json").read_text(encoding="utf-8"))["citation_points"] > 0)
        queue = json.loads((out / "review_queue.json").read_text(encoding="utf-8"))
        decisions = {"claim_reviews": [
            {"citation_id": q["citation_id"], "key": q["key"], "status": "weak",
             "evidence": "公开 fixture 题名相关，未宣称全文结论匹配", "source_excerpt": q["source_ref"]}
            for q in queue["claim_reviews"]]}
        (work / "decisions.json").write_text(json.dumps(decisions), encoding="utf-8")
        code = rc.main(argv + ["--decisions", str(work / "decisions.json")])
        self.assertEqual(code, 0)
        result2 = json.loads((out / "result.json").read_text(encoding="utf-8"))
        self.assertTrue(all(x["reviewed_by"] == "agent" for x in result2["fact_source_map"]))
        self.assertTrue(all(x["status"] == "weak" for x in result2["fact_source_map"]))
        self.assertEqual(result2["status"], "success")

    def test_runner_selects_apa_style_from_case(self):
        root = ROOT / "tests" / "_tmp_apa"
        root.mkdir(exist_ok=True)
        root = self.make_case(root)
        case = json.loads((root / "case.json").read_text(encoding="utf-8"))
        case["style"] = "APA"
        (root / "case.json").write_text(json.dumps(case), encoding="utf-8")
        code = rc.main(["--case", str(root / "case.json"), "--task", str(root / "none.md"),
                        "--manuscript", str(root / "draft.md"), "--library", str(root / "library.bib"),
                        "--work", str(root / "work"), "--output", str(root / "out")])
        self.assertEqual(code, 0)
        revised = (root / "out" / "manuscript_revised.md").read_text(encoding="utf-8")
        self.assertIn("(Smith, 2020)", revised)
        self.assertIn("Alpha", revised)
        result = json.loads((root / "out" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["target_artifact"]["references"]["format"], "apa")

    def test_explicit_key_map_keeps_fallback_provenance_review(self):
        root = ROOT / "tests" / "_tmp_explicit_map"
        root.mkdir(exist_ok=True)
        (root / "draft.md").write_text("# 示例\n\n方法甲[1]，方法乙[2]。\n", encoding="utf-8")
        (root / "library.bib").write_text(
            "@article{alpha, title={Alpha}, author={Smith, Ann}, journal={Journal}, year={2020}}\n"
            "@article{beta, title={Beta}, author={Jones, Bob}, journal={Journal}, year={2021}}\n",
            encoding="utf-8")
        (root / "case.json").write_text('{"case_id":"NO_REF_SECTION"}', encoding="utf-8")
        argv = ["--case", str(root / "case.json"), "--task", str(root / "none.md"),
                "--manuscript", str(root / "draft.md"), "--library", str(root / "library.bib"),
                "--work", str(root / "work"), "--output", str(root / "out")]
        self.assertEqual(rc.main(argv), 0)
        queue = json.loads((root / "out" / "review_queue.json").read_text(encoding="utf-8"))
        decisions = {
            "bibliography_key_map": {"1": "alpha", "2": "beta"},
            "claim_reviews": [
                {"citation_id": q["citation_id"], "key": q["key"], "status": "matched",
                 "evidence": "题名与论断直接对应", "source_excerpt": q["source_ref"]}
                for q in queue["claim_reviews"]]}
        (root / "decisions.json").write_text(json.dumps(decisions), encoding="utf-8")
        self.assertEqual(rc.main(argv + ["--decisions", str(root / "decisions.json")]), 0)
        result = json.loads((root / "out" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "partial")
        self.assertTrue(any("无原参考文献区" in r for r in result["manual_review"]))
        self.assertTrue(all(f["reviewed_by"] == "agent" for f in result["fact_source_map"]))
        self.assertFalse(any("未复核" in u for u in result["uncertainties"]))

    def test_claim_review_matches_unique_key_after_id_shift(self):
        result = {"fact_source_map": [
            {"citation_id": "c002", "claim": "甲[1]。", "key": "alpha", "status": "unverified",
             "reviewed_by": "none"},
            {"citation_id": "c002", "claim": "甲[1]。", "key": "beta", "status": "unverified",
             "reviewed_by": "none"}]}
        rc.merge_decisions(result, {"claim_reviews": [
            {"key": "beta", "status": "matched", "evidence": "摘要支持", "source_excerpt": "B"},
            {"key": "alpha", "status": "weak", "evidence": "题名相关"}]})
        statuses = {f["key"]: f for f in result["fact_source_map"]}
        self.assertEqual(statuses["alpha"]["status"], "weak")
        self.assertEqual(statuses["beta"]["status"], "matched")
        self.assertTrue(all(f["reviewed_by"] == "agent" for f in result["fact_source_map"]))

    def test_docx_roundtrip_when_python_docx_available(self):
        try:
            from docx import Document
        except ImportError:
            self.skipTest("python-docx not installed")
        root = ROOT / "tests" / "_tmp_docx"
        root.mkdir(exist_ok=True)
        doc = Document()
        doc.add_heading("测试", 1)
        doc.add_paragraph("乙先出现[2]，甲随后[1]。")
        table = doc.add_table(rows=1, cols=1)
        table.cell(0, 0).text = "表内引用[2]"
        doc.add_heading("参考文献", 1)
        doc.add_paragraph("[1] Smith A. Alpha[J]. Journal, 2020, 1(1): 1-2.")
        doc.add_paragraph("[2] Jones B. Beta[J]. Journal, 2021, 2(1): 3-4.")
        doc.save(str(root / "draft.docx"))
        (root / "case.json").write_text('{"case_id":"DOCX_FIXTURE"}', encoding="utf-8")
        code = rc.main(["--case", str(root / "case.json"), "--task", str(root / "none.md"),
                        "--manuscript", str(root / "draft.docx"), "--work", str(root / "w"),
                        "--output", str(root / "o")])
        self.assertEqual(code, 0)
        output_docx = root / "o" / "manuscript_revised.docx"
        self.assertTrue(output_docx.exists())
        reopened = Document(str(output_docx))
        full = "\n".join(p.text for p in reopened.paragraphs)
        self.assertIn("乙先出现[1]", full)
        self.assertIn("甲随后[2]", full)
        self.assertEqual(full.count("参考文献"), 1)
        self.assertEqual(len(reopened.tables), 1)
        self.assertIn("表内引用[1]", reopened.tables[0].cell(0, 0).text)

    def test_packaging_excludes_unsupported_resources(self):
        root = ROOT / "tests" / "_tmp_package"
        if root.exists():
            shutil.rmtree(root)
        source = root / "source"
        (source / "scripts").mkdir(parents=True)
        (source / "SKILL.md").write_text("---\nname: test-skill\ndescription: test\n---\n", encoding="utf-8")
        (source / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        (source / "scripts" / "a.py").write_text("print('ok')\n", encoding="utf-8")
        (source / "unsupported.bin").write_bytes(b"not packaged")
        output = root / "staged"
        copied = ps.package_skill(source, output)
        self.assertIn(Path("SKILL.md"), copied)
        self.assertIn(Path("scripts/a.py"), copied)
        self.assertFalse((output / ".gitignore").exists())
        self.assertFalse((output / "unsupported.bin").exists())
        with self.assertRaises(ValueError):
            ps.package_skill(source, output)

    def test_runner_failure_is_honest(self):
        root = ROOT / "tests" / "_tmp_failure"
        root.mkdir(exist_ok=True)
        (root / "case.json").write_text('{"case_id":"BAD"}', encoding="utf-8")
        code = rc.main(["--case", str(root / "case.json"), "--task", str(root / "none.md"),
                        "--work", str(root / "w"), "--output", str(root / "o")])
        self.assertEqual(code, 2)
        result = json.loads((root / "o" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["errors"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
