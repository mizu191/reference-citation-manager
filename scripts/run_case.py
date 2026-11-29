#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run one citation-management case end to end with checkpointed, honest outputs.

Baseline command:
  python3 run_case.py --case /input/case.json --task /input/task.md \
      --work /app/work --output /app/output

Optional second pass after semantic review:
  python3 run_case.py ... --decisions /app/work/semantic_decisions.json [--network]

The runner does not invent claim/source semantic agreement. Unreviewed claim
links remain `unverified`; success requires a clean structural audit and an
explicit review for every claim–source pair.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import shutil
import subprocess
import sys
import traceback
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import xml.etree.ElementTree as ET

import citation_engine as ce

MANUSCRIPT_EXT = {".md", ".markdown", ".tex", ".txt", ".docx", ".pdf"}
LIBRARY_EXT = {".bib", ".ris", ".xml", ".json"}
FILE_RE = re.compile(r"(?m)^\s*(?:path|file|url)\s*:\s*[\"']?([^\s\"']+)")


def read_json(path: Path, default: Any = None) -> Any:
    if not path or not path.exists():
        return default
    return json.loads(ce._read(str(path)))


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def resolve_path(value: str, roots: List[Path]) -> Optional[Path]:
    value = value.strip().strip("\"'")
    if not value or "://" in value:
        return None
    p = Path(value)
    candidates = [p] if p.is_absolute() else [r / p for r in roots]
    for c in candidates:
        try:
            if c.exists() and c.is_file():
                return c.resolve()
        except OSError:
            continue
    return None


def walk_strings(obj: Any) -> List[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, list):
        return [x for v in obj for x in walk_strings(v)]
    if isinstance(obj, dict):
        return [x for v in obj.values() for x in walk_strings(v)]
    return []


def discover_materials(case: Dict[str, Any], case_path: Path, task_path: Optional[Path],
                       resources_path: Optional[Path]) -> Dict[str, Any]:
    roots = [case_path.parent, Path("/input"), Path("/app"), Path.cwd()]
    if resources_path:
        roots.insert(0, resources_path.parent)
    strings = walk_strings(case)
    if task_path and task_path.exists():
        strings += re.findall(r"(?:/[\w.\-]+)+(?:\.[\w]+)", ce._read(str(task_path)))
    if resources_path and resources_path.exists():
        strings += FILE_RE.findall(ce._read(str(resources_path)))
    files: List[Path] = []
    for value in strings:
        p = resolve_path(value, roots)
        if p and p not in files and p.name not in {"case.json", "task.md", "resources.yaml"}:
            files.append(p)
    # Only scan the input directory, never unrelated host files.
    for root in (case_path.parent, Path("/input")):
        if root.exists() and root.is_dir():
            for p in sorted(root.rglob("*")):
                if p.is_file() and p.suffix.lower() in MANUSCRIPT_EXT | LIBRARY_EXT \
                        and p.name not in {"case.json", "task.md"} and p not in files:
                    files.append(p.resolve())

    def manuscript_score(p: Path) -> int:
        n = p.name.lower()
        return (20 if p.suffix.lower() in {".docx", ".md", ".tex", ".pdf"} else 0) + \
               (12 if any(x in n for x in ("manuscript", "draft", "paper", "正文", "稿件")) else 0) - \
               (15 if any(x in n for x in ("reference", "bibliography", "library", "文献")) else 0)

    def library_score(p: Path) -> int:
        n = p.name.lower()
        return (20 if p.suffix.lower() in {".bib", ".ris"} else 0) + \
               (12 if any(x in n for x in ("reference", "bibliography", "library", "文献")) else 0) - \
               (10 if p.name == "case.json" else 0)

    manuscripts = [p for p in files if p.suffix.lower() in MANUSCRIPT_EXT]
    libraries = [p for p in files if p.suffix.lower() in LIBRARY_EXT]
    manuscripts.sort(key=manuscript_score, reverse=True)
    libraries.sort(key=library_score, reverse=True)
    return {"manuscript": manuscripts[0] if manuscripts else None,
            "library": libraries[0] if libraries else None,
            "files": files, "manuscript_candidates": manuscripts,
            "library_candidates": libraries}


def extract_docx(path: Path) -> str:
    try:
        from docx import Document  # type: ignore
        from docx.oxml.ns import qn  # type: ignore
        doc = Document(str(path))
        # Include paragraphs in tables as well as the top-level body.
        return "\n\n".join("".join(t.text or "" for t in p.iter(qn("w:t")))
                           for p in doc.element.body.iter(qn("w:p")))
    except ImportError:
        # Read-only fallback using the DOCX package; never decode DOCX as text.
        with zipfile.ZipFile(path) as z:
            root = ET.fromstring(z.read("word/document.xml"))
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        paras = []
        for p in root.iter(ns + "p"):
            paras.append("".join((t.text or "") for t in p.iter(ns + "t")))
        return "\n\n".join(paras)


def extract_manuscript(path: Path, work: Path) -> Tuple[str, str]:
    ext = path.suffix.lower()
    if ext in {".md", ".markdown", ".tex", ".txt"}:
        return ce._read(str(path)), ext.lstrip(".")
    if ext == ".docx":
        return extract_docx(path), "docx"
    if ext == ".pdf":
        target = work / "manuscript_pdf_text.txt"
        proc = subprocess.run(["pdftotext", "-layout", str(path), str(target)],
                              capture_output=True, text=True, timeout=90)
        if proc.returncode != 0:
            raise RuntimeError("pdftotext failed: " + (proc.stderr or "unknown error")[:400])
        text = ce._read(str(target))
        if len(text.strip()) < 20:
            raise RuntimeError("PDF text layer is empty or too short; OCR/manual inspection required")
        return text, "pdf"
    raise ValueError(f"unsupported manuscript format: {ext}")


def _docx_set_span(nodes: List[Any], start: int, end: int, replacement: str) -> None:
    """Replace a text span across w:t nodes while retaining surrounding runs."""
    texts = [n.text or "" for n in nodes]
    offsets = []
    pos = 0
    for value in texts:
        offsets.append((pos, pos + len(value)))
        pos += len(value)
    first = next((i for i, (a, b) in enumerate(offsets) if a <= start < b), None)
    last = next((i for i, (a, b) in enumerate(offsets) if a <= end - 1 < b), None)
    if first is None or last is None:
        raise ValueError("DOCX citation span does not align with text nodes")
    a0, _ = offsets[first]
    b0, _ = offsets[last]
    prefix = texts[first][:start - a0]
    suffix = texts[last][end - b0:]
    if first == last:
        nodes[first].text = prefix + replacement + suffix
    else:
        nodes[first].text = prefix + replacement
        for i in range(first + 1, last):
            nodes[i].text = ""
        nodes[last].text = suffix
    xml_space = "{http://www.w3.org/XML/1998/namespace}space"
    for n in nodes:
        if (n.text or "").startswith((" ", "\t")) or (n.text or "").endswith((" ", "\t")):
            n.set(xml_space, "preserve")


def _docx_set_paragraph(p: Any, text: str, qn: Any) -> None:
    nodes = list(p.iter(qn("w:t")))
    if not nodes:
        r = ET.SubElement(p, qn("w:r"))
        node = ET.SubElement(r, qn("w:t"))
        nodes = [node]
    nodes[0].text = text
    for n in nodes[1:]:
        n.text = ""


def save_docx(sync: Dict[str, Any], source: Path, output: Path) -> str:
    """Edit the original DOCX in place, preserving non-reference body content."""
    try:
        from docx import Document  # type: ignore
        from docx.oxml import OxmlElement  # type: ignore
        from docx.oxml.ns import qn  # type: ignore
    except ImportError:
        return "python-docx unavailable; Markdown mirror delivered instead"
    doc = Document(str(source))
    paragraphs = list(doc.element.body.iter(qn("w:p")))
    texts = ["".join(t.text or "" for t in p.iter(qn("w:t"))) for p in paragraphs]
    ref_index = next((i for i, t in enumerate(texts)
                      if ce.REF_HEADING.fullmatch(t.strip())), None)
    body_end = ref_index if ref_index is not None else len(paragraphs)
    replacements = 0
    for p in paragraphs[:body_end]:
        nodes = list(p.iter(qn("w:t")))
        full = "".join(n.text or "" for n in nodes)
        for m in reversed(ce.iter_body_citations(full)):
            old = ce.expand_citation_content(m.group(1))
            missing = [n for n in old if str(n) not in sync["old_to_new"]]
            if missing:
                raise ValueError(f"DOCX 正文缺新编号映射: {missing}")
            marker = ce.format_citation_numbers([sync["old_to_new"][str(n)] for n in old])
            _docx_set_span(nodes, m.start(), m.end(), marker)
            replacements += 1

    lines = sync["bibliography"].splitlines()
    if ref_index is None:
        heading = OxmlElement("w:p")
        doc.element.body.append(heading)
        _docx_set_paragraph(heading, "参考文献", qn)
        ref_index = len(paragraphs)
        paragraphs.append(heading)
        ref_paras = []
    else:
        heading = paragraphs[ref_index]
        ref_paras = []
        for p in paragraphs[ref_index + 1:]:
            value = "".join(t.text or "" for t in p.iter(qn("w:t"))).strip()
            if not value:
                if ref_paras:
                    break
                continue
            if re.match(r"^\[\d+\]\s*", value):
                ref_paras.append(p)
            else:
                # Preserve appendices or other non-reference sections.
                break
    template = copy.deepcopy(ref_paras[0]) if ref_paras else None
    for p in ref_paras:
        p.getparent().remove(p)
    for line in reversed(lines):
        if template is not None:
            p = copy.deepcopy(template)
        else:
            p = OxmlElement("w:p")
        _docx_set_paragraph(p, line, qn)
        heading.addnext(p)
    doc.save(str(output))
    return f"在原文档上更新 {replacements} 处正文引用并重建参考文献区；复杂域/上标需渲染复核"


def render_docx_preview(source: Path, work: Path, output: Path) -> Dict[str, str]:
    """Render a DOCX to PDF and a first-page PNG with an available renderer.

    Returns empty dict when no renderer is installed; never fabricates a preview.
    """
    cmd = next((c for c in ("soffice", "libreoffice", "lowriter") if shutil.which(c)), None)
    if not cmd:
        return {}
    try:
        proc = subprocess.run([cmd, "--headless", "--convert-to", "pdf", "--outdir",
                               str(work), str(source)], capture_output=True, text=True,
                              timeout=240)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"DOCX preview renderer failed: {type(exc).__name__}", file=sys.stderr)
        return {}
    rendered = work / (source.stem + ".pdf")
    if proc.returncode != 0 or not rendered.exists():
        return {}
    pdf_out = output / "manuscript_preview.pdf"
    shutil.copy2(rendered, pdf_out)
    preview: Dict[str, str] = {"pdf": str(pdf_out)}
    pdftoppm = shutil.which("pdftoppm")
    if pdftoppm:
        prefix = work / "manuscript_preview"
        png_proc = subprocess.run([pdftoppm, "-png", "-f", "1", "-l", "1", "-r", "100",
                                   str(rendered), str(prefix)], capture_output=True, text=True,
                                  timeout=120)
        png_candidates = sorted(work.glob(prefix.name + "*.png"))
        if png_proc.returncode == 0 and png_candidates:
            png_out = output / "manuscript_preview.png"
            shutil.copy2(png_candidates[0], png_out)
            preview["png"] = str(png_out)
    return preview


def parse_original_references(text: str) -> List[Dict[str, Any]]:
    section = ce.split_reference_section(text)
    if not section["heading"]:
        return []
    refs = [r for r in ce.parse_library(section["references"], "text")
            if r.get("title") or r.get("doi")]
    out = []
    for i, ref in enumerate(refs, start=1):
        ref["key"] = f"bib_{i:03d}"
        ref["aliases"] = [ref["key"]]
        ref["original_number"] = i
        out.append(ref)
    return out


def alias_lookup(references: List[Dict[str, Any]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for ref in references:
        for alias in ref.get("aliases") or [ref.get("key")]:
            if alias:
                out[str(alias)] = ref["key"]
    return out


def apply_insertions(text: str, old_to_key: Dict[str, str],
                     references: List[Dict[str, Any]], insertions: List[Dict[str, Any]],
                     next_number: int) -> Tuple[str, Dict[str, str], List[str]]:
    known = {r["key"] for r in references}
    errors: List[str] = []
    for item in insertions:
        anchor = item.get("sentence_exact") or item.get("anchor") or ""
        keys = item.get("keys") or []
        if not anchor or not keys:
            errors.append("insertion requires sentence_exact and non-empty keys")
            continue
        unknown = [k for k in keys if k not in known]
        if unknown:
            errors.append(f"insertion uses unknown reference keys: {unknown}")
            continue
        count = text.count(anchor)
        if count != 1:
            errors.append(f"insertion anchor occurs {count} times: {anchor[:80]}")
            continue
        marker_nums = []
        for key in keys:
            old = next((o for o, k in old_to_key.items() if k == key), None)
            if old is None:
                old = str(next_number)
                next_number += 1
                old_to_key[old] = key
            marker_nums.append(int(old))
        marker = ce.format_citation_numbers(marker_nums)
        insert_at = text.find(anchor) + len(anchor)
        if anchor.endswith(("。", "！", "？", ".", "!", "?")):
            insert_at -= 1
        text = text[:insert_at] + marker + text[insert_at:]
    return text, old_to_key, errors


def detect_style(case: Dict[str, Any], task_text: str, resources_text: str,
                 explicit: Optional[str] = None) -> str:
    if explicit and explicit != "auto":
        return "apa" if explicit.lower() == "apa" else "gbt7714"
    for key in ("style", "citation_style", "target_style", "reference_style", "format"):
        value = str(case.get(key) or "").lower()
        if "apa" in value:
            return "apa"
        if "gbt" in value or "gb/t" in value or "7714" in value:
            return "gbt7714"
    blob = (task_text + "\n" + resources_text + "\n" +
            " ".join(walk_strings(case))).lower()
    if re.search(r"apa|著者[\s-]?出版年|author[\s-]?year", blob):
        return "apa"
    if re.search(r"gbt|gb/t|7714|顺序编码|顺序引用", blob):
        return "gbt7714"
    return "gbt7714"


def contract_fields(case: Dict[str, Any]) -> Dict[str, Any]:
    contract = case.get("output_contract") or case.get("outputContract") or {}
    if isinstance(contract, list):
        return {str(x): {} for x in contract}
    if not isinstance(contract, dict):
        return {}
    fields = contract.get("fields") or contract.get("properties") or contract
    if isinstance(fields, list):
        return {str(x): {} for x in fields}
    if isinstance(fields, dict):
        return {k: v for k, v in fields.items() if k not in {"required", "description"}}
    return {}


def apply_contract(result: Dict[str, Any], case: Dict[str, Any]) -> List[str]:
    missing = []
    for field, spec in contract_fields(case).items():
        if field in result:
            continue
        typ = spec.get("type") if isinstance(spec, dict) else None
        result[field] = {"array": [], "object": {}, "string": "", "boolean": False,
                         "number": 0, "integer": 0}.get(typ)
        missing.append(field)
    return missing


def merge_decisions(result: Dict[str, Any], decisions: Dict[str, Any]) -> None:
    reviews = [dict(r) for r in (decisions.get("claim_reviews") or [])]
    by_id = {(r.get("citation_id"), r.get("key")): i for i, r in enumerate(reviews)}
    by_claim_key = {(r.get("claim"), r.get("key")): i for i, r in enumerate(reviews)
                    if r.get("claim")}
    used: set = set()
    assigned: set = set()
    facts = result.get("fact_source_map", [])
    for fi, fact in enumerate(facts):
        key = fact.get("key")
        idx = by_id.get((fact.get("citation_id"), key))
        if idx is None:
            idx = by_claim_key.get((fact.get("claim"), key))
        if idx is None:
            # Insertions may shift citation_id; accept an unambiguous key match.
            candidates = [i for i, r in enumerate(reviews)
                          if r.get("key") == key and i not in used]
            same_key_facts = [j for j, f in enumerate(facts)
                              if f.get("key") == key and j not in assigned]
            if len(candidates) == 1 and len(same_key_facts) == 1:
                idx = candidates[0]
        if idx is None or idx in used:
            continue
        review = reviews[idx]
        fact["status"] = review.get("status") or fact["status"]
        fact["evidence"] = review.get("evidence") or fact["evidence"]
        if review.get("source_excerpt"):
            fact["source_excerpt"] = review["source_excerpt"]
        fact["reviewed_by"] = "agent"
        used.add(idx)
        assigned.add(fi)
    for name in ("uncertainties", "manual_review", "material_gaps", "errors"):
        extra = decisions.get(name) or []
        result[name] = sorted(set((result.get(name) or []) + [str(x) for x in extra]))
    result.setdefault("changes", []).extend(decisions.get("additional_changes") or [])
    if decisions.get("summary"):
        result["summary"] = decisions["summary"]


def baseline_result(case_id: str, status: str = "partial") -> Dict[str, Any]:
    return ce.make_result(case_id, status, {}, [], [], summary="案例处理已开始；基线结果已落盘。")


def run(args: argparse.Namespace) -> Dict[str, Any]:
    case_path = Path(args.case).resolve()
    task_path = Path(args.task).resolve() if args.task else case_path.parent / "task.md"
    work = Path(args.work).resolve()
    output = Path(args.output).resolve()
    work.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    case = read_json(case_path, {})
    case_id = str(case.get("case_id") or case.get("id") or args.case_id or "unknown_case")
    result_path = output / "result.json"
    ce._write_json(str(result_path), baseline_result(case_id))
    decisions = read_json(Path(args.decisions), {}) if args.decisions else {}
    errors: List[str] = []
    gaps: List[str] = []
    review: List[str] = []

    resources = Path(args.resources).resolve() if args.resources else None
    task_text = ce._read(str(task_path)) if task_path.exists() else ""
    resources_text = ce._read(str(resources)) if resources and resources.exists() else ""
    style = detect_style(case, task_text, resources_text, args.style)
    if decisions.get("style"):
        style = "apa" if str(decisions["style"]).lower() == "apa" else "gbt7714"
    found = discover_materials(case, case_path, task_path if task_path.exists() else None, resources)
    manuscript_path = Path(args.manuscript).resolve() if args.manuscript else found["manuscript"]
    library_path = Path(args.library).resolve() if args.library else found["library"]
    discovery = {"manuscript": str(manuscript_path) if manuscript_path else None,
                 "library": str(library_path) if library_path else None,
                 "manuscript_candidates": [str(x) for x in found["manuscript_candidates"]],
                 "library_candidates": [str(x) for x in found["library_candidates"]]}
    ce._write_json(str(work / "discovery.json"), discovery)
    if not manuscript_path:
        raise RuntimeError("未找到可读取的稿件；请用 --manuscript 显式指定")
    if len(found["manuscript_candidates"]) > 1 and not args.manuscript:
        review.append("存在多个稿件候选，当前按名称与类型选取；请复核 discovery.json")

    snapshot = work / "input_snapshot"
    output_snapshot = output / "input_snapshot"
    snapshot.mkdir(exist_ok=True)
    output_snapshot.mkdir(exist_ok=True)
    provenance = []
    for p in (manuscript_path, library_path):
        if p and p.exists():
            dest = snapshot / p.name
            out_dest = output_snapshot / p.name
            if dest.resolve() != p.resolve():
                shutil.copy2(p, dest)
            if out_dest.resolve() != p.resolve():
                shutil.copy2(p, out_dest)
            provenance.append({"path": str(p), "snapshot": str(out_dest),
                               "sha256": sha256(p), "bytes": p.stat().st_size})

    text, source_format = extract_manuscript(manuscript_path, work)
    ce._write(str(work / "manuscript_extracted.txt"), text)
    original_refs = parse_original_references(text)
    library_refs: List[Dict[str, Any]] = []
    if library_path:
        library_refs = ce.parse_library(ce._read(str(library_path)), ce._detect_format(str(library_path)))
        if not library_refs:
            errors.append("文献库解析为 0 条；未伪造条目")
    combined = original_refs + library_refs
    deduped, dedup_report = ce.dedup(combined)
    ce._write_json(str(work / "library_dedup.json"), {"references": deduped})
    ce._write_json(str(output / "library_normalized.json"),
                   {"before": len(combined), "after": len(deduped), "references": deduped,
                    "alias_to_key": alias_lookup(deduped)})
    ce._write_json(str(output / "dedup_report.json"),
                   {"before": len(combined), "after": len(deduped), "report": dedup_report})
    aliases = alias_lookup(deduped)
    old_to_key: Dict[str, str] = {}
    for ref in original_refs:
        canonical = aliases.get(ref["key"])
        if canonical:
            old_to_key[str(ref["original_number"])] = canonical
    if not original_refs and deduped:
        for i, ref in enumerate(deduped, start=1):
            old_to_key[str(i)] = ref["key"]
        review.append("稿件无原参考文献区，旧号暂按去重后文献库顺序映射；必须人工复核")

    overrides = decisions.get("bibliography_key_map") or {}
    for old, key in overrides.items():
        if key not in {r["key"] for r in deduped}:
            errors.append(f"复核映射含未知 key: {key}")
        else:
            old_to_key[str(old)] = key
    citations_before = ce.extract_citations(text, "numeric")["groups"]
    # A complete explicit key map removes the fallback-order ambiguity.
    cited_old = {str(n) for g in citations_before for n in g["numbers"]}
    if overrides and cited_old and cited_old.issubset({str(k) for k in overrides}):
        review[:] = [r for r in review if not r.startswith("稿件无原参考文献区")]
    max_old = max([n for g in citations_before for n in g["numbers"]] +
                  [int(x) for x in old_to_key] + [0])
    text, old_to_key, insertion_errors = apply_insertions(
        text, old_to_key, deduped, decisions.get("insertions") or [], max_old + 1)
    errors.extend(insertion_errors)

    verification = ce.verify(deduped, network=bool(args.network))
    ce._write_json(str(output / "verification.json"), verification)
    for item in verification["entries"]:
        if item["local"]["verdict"] == "invalid":
            review.append(f"文献 {item['key']} 本地核验异常，请修正或标记来源")

    if style == "apa":
        sync = ce.synchronize_author_year(text, old_to_key, deduped)
        audit = ce.audit_author_year(sync)
    else:
        sync = ce.synchronize_numeric(text, old_to_key, deduped, style="gbt7714")
        audit = ce.audit_numeric_sync(sync)
    ce._write_json(str(work / "sync_report.json"), sync)
    md_path = output / "manuscript_revised.md"
    ce._write(str(md_path), sync["text"])
    ce._write(str(output / "references.txt"), sync["bibliography"] + "\n")
    docx_note = None
    previews: Dict[str, str] = {}
    if source_format == "docx" and style == "gbt7714":
        docx_note = save_docx(sync, manuscript_path, output / "manuscript_revised.docx")
        if "unavailable" in docx_note:
            review.append(docx_note)
        else:
            previews = render_docx_preview(output / "manuscript_revised.docx", work, output)
            if not previews:
                gaps.append("未检测到 LibreOffice/soffice，DOCX 未生成 PDF/PNG 预览；请复核版式")
    elif source_format == "docx" and style == "apa":
        gaps.append("APA 稿件仅交付提取并同步后的 Markdown；DOCX 原文运行级样式与上标需渲染复核")
    elif source_format == "pdf":
        gaps.append("PDF 仅交付提取并同步后的 Markdown，未把文本伪装成 PDF；版式需人工复核")
    elif source_format == "tex":
        ce._write(str(output / "manuscript_revised.tex"), sync["text"])

    fact_map = []
    for c in sync["citations"]:
        for key in c["keys"]:
            ref = next(r for r in deduped if r["key"] == key)
            fact_map.append({"citation_id": c["citation_id"], "claim": c["claim"],
                             "citation": c["new"], "key": key, "source_ref": ref.get("title"),
                             "evidence": "已建立结构映射；尚未阅读原文完成语义核验",
                             "source_locator": ref.get("doi") or ref.get("url") or key,
                             "status": "unverified", "reviewed_by": "none"})
    changes = [{"action": "dedup", "detail": f"{len(combined)} 条解析记录合并为 {len(deduped)} 条",
                "location": "文献库", "before": len(combined), "after": len(deduped),
                "reason": "DOI/题名+首作者+年份指纹；中置信歧义仅标记未合并"},
               {"action": "sync", "detail": f"按 {style} 同步正文与文末列表",
                "location": "全文", "before": len(citations_before),
                "after": len(sync["citations"]), "reason": "统一 canonical key 数据模型"}]
    for c in sync["citations"]:
        if c["raw"] != c["new"]:
            changes.append({"action": "sync", "detail": f"{c['raw']} → {c['new']}",
                            "location": c["claim"][:160], "before": c["raw"], "after": c["new"],
                            "reason": "按目标样式重写正文引用"})
    artifacts = {"manuscript": {"path": str(md_path), "format": "markdown",
                                "source_format": source_format},
                 "references": {"path": str(output / "references.txt"), "format": style},
                 "library": {"path": str(output / "library_normalized.json"), "format": "json",
                             "note": "全量去重记录，含未在正文引用的条目与别名映射"},
                 "audit": {"path": str(output / "audit.json"), "format": "json"},
                 "provenance": {"path": str(output / "provenance.json"), "format": "json"}}
    if source_format == "docx" and (output / "manuscript_revised.docx").exists():
        artifacts["manuscript_docx"] = {"path": str(output / "manuscript_revised.docx"),
                                       "format": "docx", "note": docx_note}
    for kind, path in previews.items():
        artifacts[f"preview_{kind}"] = {"path": path, "format": kind}
    status = "partial"
    result = ce.make_result(case_id, status, artifacts, fact_map, changes,
                            uncertainties=["未复核的论断—来源语义关系保持 unverified"],
                            manual_review=sorted(set(review)), material_gaps=gaps,
                            errors=errors, summary=f"完成真实材料解析、去重、{style} 正文/文末同步与结构审计；语义复核见 review_queue.json。")
    merge_decisions(result, decisions)
    missing_contract = apply_contract(result, case)
    if missing_contract:
        result["errors"].append("以下动态契约字段无可用数据，已保留空值: " + ", ".join(missing_contract))
        result["status"] = "partial"
    facts = result.get("fact_source_map", [])
    unreviewed = [f["citation_id"] + ":" + f["key"] for f in facts if f["status"] == "unverified"]
    if not unreviewed:
        result["uncertainties"] = [u for u in result.get("uncertainties", [])
                                   if "未复核" not in str(u)]
    semantic_complete = not unreviewed and all(f.get("reviewed_by") == "agent" for f in facts)
    if audit["ok"] and semantic_complete and not result["errors"] \
            and not result["manual_review"]:
        result["status"] = "success"
    else:
        result["status"] = "partial"
    audit["semantic"] = {"claim_source_pairs": len(facts), "unreviewed": unreviewed,
                         "all_reviewed": not unreviewed}
    audit["output_contract_missing"] = missing_contract
    audit["ok"] = audit["ok"] and not result["errors"]
    ce._write_json(str(output / "audit.json"), audit)
    ce._write_json(str(output / "provenance.json"), {"case_id": case_id, "inputs": provenance,
                   "discovery": discovery, "work": str(work)})
    ce._write_json(str(output / "review_queue.json"),
                   {"claim_reviews": [{"citation_id": f["citation_id"], "key": f["key"],
                                       "claim": f["claim"], "source_ref": f["source_ref"],
                                       "status": f["status"], "evidence": f["evidence"]}
                                      for f in facts if f["status"] == "unverified"],
                    "dedup_flags": [r for r in dedup_report if r.get("decision") == "flag_for_review"],
                    "metadata_conflicts": [{"key": r["key"], "conflicts": r.get("metadata_conflicts")}
                                           for r in deduped if r.get("metadata_conflicts")],
                    "manual_review": result["manual_review"]})
    lines = ["# 修改记录", "", f"- case_id: {case_id}", f"- status: {result['status']}",
             f"- 引用点: {audit['citation_points']}", f"- 实际引用文献: {audit['cited_references']}", ""]
    for ch in result["changes"]:
        lines.append(f"- **{ch.get('action')}**：{ch.get('detail')}；位置：{ch.get('location')}；依据：{ch.get('reason')}")
    ce._write(str(output / "change_log.md"), "\n".join(lines) + "\n")
    ce._write_json(str(result_path), result)
    return result


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--case", default="/input/case.json")
    p.add_argument("--task", default="/input/task.md")
    p.add_argument("--resources")
    p.add_argument("--work", default="/app/work")
    p.add_argument("--output", default="/app/output")
    p.add_argument("--manuscript")
    p.add_argument("--library")
    p.add_argument("--decisions")
    p.add_argument("--style", choices=["auto", "gbt7714", "apa"], default="auto")
    p.add_argument("--case-id")
    p.add_argument("--network", action="store_true")
    args = p.parse_args(argv)
    try:
        result = run(args)
        print(json.dumps({"case_id": result["case_id"], "status": result["status"],
                          "output": str(Path(args.output).resolve() / "result.json")},
                         ensure_ascii=False))
        return 0 if result["status"] in {"success", "partial"} else 2
    except Exception as exc:
        output = Path(args.output).resolve()
        output.mkdir(parents=True, exist_ok=True)
        case_id = args.case_id or "unknown_case"
        try:
            data = read_json(Path(args.case), {})
            case_id = str(data.get("case_id") or data.get("id") or case_id)
        except Exception:
            pass
        result = baseline_result(case_id, "failed")
        result["summary"] = "执行失败；未伪造完成状态。"
        result["errors"] = [f"{type(exc).__name__}: {exc}"]
        ce._write_json(str(output / "result.json"), result)
        ce._write(str(output / "failure.log"), traceback.format_exc())
        print(f"case failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
