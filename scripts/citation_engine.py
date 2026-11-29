#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
citation_engine.py — Deterministic citation & reference management engine.

A self-contained, dependency-free (Python 3.8+ stdlib) toolkit used by the
`reference-citation-manager` Skill. It provides atomic, reproducible operations
for scholarly writing workflows:

  parse-library  Parse a reference library (BibTeX / RIS / EndNote XML / CNKI text
                 / JSON / free text) into a canonical JSON record list.
  dedup          Merge duplicate reference records with explainable merge reasons.
  verify         Check DOI format, local metadata consistency, and (optionally)
                 resolve DOIs against Crossref to flag fabricated/mismatched items.
  format         Render references to GB/T 7714-2015 (sequential-numbering) or APA 7.
  renumber       Renumber numeric in-text citations by order of first appearance and
                 re-emit the manuscript plus a synchronized bibliography.
  make-result    Assemble the structured result.json required by the task contract.

All operations are deterministic given the same inputs. Judgment-heavy tasks
(claim-level citation placement, claim-vs-source semantic matching) are performed
by the calling agent using this engine's structured outputs.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from typing import Any, Dict, List, Optional, Tuple
except ImportError:  # pragma: no cover
    pass


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

REF_TYPES = {
    "article": "J",
    "journal": "J",
    "book": "M",
    "monograph": "M",
    "inbook": "M",
    "incollection": "M",
    "thesis": "D",
    "phdthesis": "D",
    "mastersthesis": "D",
    "conference": "C",
    "inproceedings": "C",
    "proceedings": "C",
    "patent": "P",
    "web": "EB/OL",
    "online": "EB/OL",
    "misc": "EB/OL",
    "preprint": "EB/OL",
    "techreport": "R",
    "report": "R",
    "standard": "S",
    "unpublished": "Z",
    "other": "Z",
}

# RIS type code -> canonical type
RIS_TYPES = {
    "JOUR": "article",
    "JFULL": "article",
    "EJOU": "article",
    "BOOK": "book",
    "CHAP": "inbook",
    "CONF": "conference",
    "CPAPER": "conference",
    "THES": "thesis",
    "PAT": "patent",
    "RPRT": "report",
    "ELEC": "web",
    "WEB": "web",
    "GEN": "other",
    "STD": "standard",
    "UNPB": "preprint",
}

DOI_RE = re.compile(r"^10\.\d{4,9}/[-._;()/:A-Za-z0-9]+$")

# GB/T 7714-2015 document-type markers, keyed by canonical type.
GBT_MARKER = {
    "article": "J",
    "book": "M",
    "inbook": "M",
    "thesis": "D",
    "conference": "C",
    "patent": "P",
    "web": "EB/OL",
    "preprint": "EB/OL",
    "report": "R",
    "standard": "S",
    "other": "Z",
}


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------

def _strip_accents(s: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", s)
        if not unicodedata.combining(c)
    )


def norm_text(s: Optional[str]) -> str:
    """Lowercase, remove accents/punctuation/whitespace, keep CJK and alnum."""
    if s is None:
        return ""
    s = unicodedata.normalize("NFKC", str(s))
    s = _strip_accents(s)
    s = s.lower()
    # Keep CJK characters and alphanumerics; drop everything else.
    return "".join(ch for ch in s if ch.isalnum())


def norm_doi(s: Optional[str]) -> str:
    if not s:
        return ""
    s = str(s).strip()
    s = re.sub(r"^https?://(dx\.)?doi\.org/", "", s, flags=re.I)
    s = re.sub(r"^doi:\s*", "", s, flags=re.I)
    s = s.rstrip(".")
    return s.lower().strip()


def norm_name(s: Optional[str]) -> str:
    if not s:
        return ""
    return norm_text(s)


def first_author_family(authors: List[Dict[str, str]]) -> str:
    if not authors:
        return ""
    fam = (authors[0].get("family") or "").strip()
    return norm_name(fam)


def authors_display(authors: List[Dict[str, str]], lang: str = "en") -> str:
    """Render an author list for GB/T 7714 or APA (en)."""
    out = []
    for a in authors:
        fam = (a.get("family") or "").strip()
        giv = (a.get("given") or "").strip()
        if not fam:
            continue
        if lang == "zh":
            out.append(giv + fam if giv else fam)  # Chinese: surname usually already present
        else:
            out.append(fam + (", " + giv if giv else ""))
    return out


# ---------------------------------------------------------------------------
# Reference canonicalisation
# ---------------------------------------------------------------------------

def _split_authors_bibtex(raw: str) -> List[Dict[str, str]]:
    """Split a BibTeX author field like 'Smith, John and 王, 小明 and Jones, A.'."""
    authors: List[Dict[str, str]] = []
    if not raw:
        return authors
    # Protect braces before splitting.
    raw = raw.replace("{", "").replace("}", "")
    parts = re.split(r"\s+and\s+", raw, flags=re.I)
    for p in parts:
        p = p.strip().strip(",").strip()
        if not p:
            continue
        if "," in p:
            # "Family, Given" (Western) or "Family, Given" order ambiguous for CJK.
            fam, giv = p.split(",", 1)
            fam, giv = fam.strip(), giv.strip()
        else:
            toks = p.split()
            if len(toks) >= 2 and re.fullmatch(r"(?:[A-Z]\.?)+", toks[-1]):
                # GB/T plain-text form: "Family AB" (initials follow surname).
                fam = " ".join(toks[:-1])
                giv = toks[-1]
            elif len(toks) >= 2:
                # BibTeX form: "Given Family".
                giv = " ".join(toks[:-1])
                fam = toks[-1]
            else:
                fam = toks[0]
                giv = ""
        # Heuristic: CJK names often have no comma and 2-3 chars; keep whole as family.
        if re.search(r"[\u4e00-\u9fff]", p) and "," not in p:
            fam, giv = p, ""
        authors.append({"family": fam.strip(), "given": giv.strip()})
    return authors


def _split_authors_ris(raw: str) -> List[Dict[str, str]]:
    # RIS: "Family, Given" per AU line, repeated across lines already split.
    a = _split_authors_bibtex(raw.replace("\n", " and "))
    return a


def canonicalize(entry: Dict[str, Any], source: str) -> Dict[str, Any]:
    """Normalise a parsed entry into the canonical schema."""
    typ = str(entry.get("type") or "other").strip().lower()
    # Map BibTeX/RIS/CSL aliases.
    typ = {"journal article": "article", "journal": "article",
           "article-journal": "article", "article-magazine": "article",
           "conference paper": "conference", "paper-conference": "conference",
           "book chapter": "inbook", "chapter": "inbook",
           "electronic article": "web", "webpage": "web", "post-weblog": "web",
           "phd thesis": "thesis", "master thesis": "thesis",
           "posted-content": "preprint"}.get(typ, typ)
    if typ not in REF_TYPES:
        typ = "other"

    authors_raw = entry.get("authors") or entry.get("author") or []
    if isinstance(authors_raw, str):
        authors = _split_authors_bibtex(authors_raw)
    elif isinstance(authors_raw, list):
        authors = []
        for a in authors_raw:
            if isinstance(a, str):
                authors.extend(_split_authors_bibtex(a))
            elif isinstance(a, dict):
                authors.append({
                    "family": (a.get("family") or "").strip(),
                    "given": (a.get("given") or "").strip(),
                })
    else:
        authors = []

    doi = norm_doi(entry.get("doi") or entry.get("DO") or entry.get("DOI") or "")
    issued = entry.get("issued") or {}
    issued_year = ""
    if isinstance(issued, dict):
        parts = issued.get("date-parts") or []
        if parts and parts[0]:
            issued_year = str(parts[0][0])

    def _clean_text(v: Any) -> str:
        s = str(v or "").strip()
        # Strip BibTeX capitalization-protection braces ({AlphaFold} -> AlphaFold).
        return s.replace("{", "").replace("}", "").strip()

    rec: Dict[str, Any] = {
        "key": (entry.get("key") or entry.get("ID") or entry.get("id") or "").strip(),
        "type": typ,
        "title": _clean_text(entry.get("title") or entry.get("TI") or ""),
        "authors": authors,
        "year": _coerce_year(entry.get("year") or entry.get("PY") or issued_year),
        "journal": _clean_text(entry.get("journal") or entry.get("booktitle")
                               or entry.get("container-title") or entry.get("article-journal")
                               or entry.get("T2") or entry.get("JF") or ""),
        "volume": _clean_text(entry.get("volume") or entry.get("VL") or ""),
        "issue": _clean_text(entry.get("issue") or entry.get("number") or entry.get("IS") or ""),
        "pages": _clean_text(entry.get("pages") or entry.get("page") or entry.get("SP") or ""),
        "publisher": _clean_text(entry.get("publisher") or entry.get("PB") or ""),
        "place": _clean_text(entry.get("place") or entry.get("address") or entry.get("publisher-place")
                             or entry.get("CY") or ""),
        "school": _clean_text(entry.get("school") or entry.get("institution") or ""),
        "doi": doi,
        "url": _clean_text(entry.get("url") or entry.get("UR") or ""),
        "isbn": _clean_text(entry.get("isbn") or entry.get("SN") or ""),
        "issn": _clean_text(entry.get("issn") or ""),
        "language": _clean_text(entry.get("language") or ""),
        "abstract": _clean_text(entry.get("abstract") or entry.get("AB") or ""),
        "note": _clean_text(entry.get("note") or entry.get("N1") or ""),
        "source": source,
        "raw": entry,
    }

    # Infer language from title.
    if not rec["language"]:
        if re.search(r"[\u4e00-\u9fff]", rec["title"]):
            rec["language"] = "zh"
        else:
            rec["language"] = "en"

    # Ensure a stable key when absent.
    if not rec["key"]:
        rec["key"] = _make_key(rec)
    rec["aliases"] = [rec["key"]]
    return rec


def _coerce_year(v: Any) -> str:
    s = str(v or "").strip()
    m = re.search(r"(1[89]\d{2}|20\d{2})", s)
    return m.group(1) if m else ""


def _make_key(rec: Dict[str, Any]) -> str:
    fam = first_author_family(rec.get("authors") or [])
    title = norm_text(rec.get("title") or "")[:24]
    year = rec.get("year") or "0000"
    base = f"{fam or 'anon'}{year}{title}"
    h = hashlib.sha1(base.encode("utf-8")).hexdigest()[:10]
    return f"ref_{h}"


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------

def parse_bibtex(text: str) -> List[Dict[str, Any]]:
    """Robust BibTeX parser with balanced-brace scanning for nested values."""
    entries: List[Dict[str, Any]] = []
    entry_pat = re.compile(r"@\s*([A-Za-z]+)\s*\{")
    pos = 0
    n = len(text)
    while True:
        m = entry_pat.search(text, pos)
        if not m:
            break
        typ = m.group(1).lower()
        obrace = m.end() - 1
        # Read the citation key: characters up to the first comma.
        km = re.match(r"\s*([^,\s]+)\s*,", text[m.end():])
        if not km:
            pos = m.end()
            continue
        key = km.group(1).strip()
        body_start = m.end() + km.end()
        # Scan for the matching closing brace, tracking nested brace depth.
        depth = 1
        j = obrace + 1
        while j < n and depth > 0:
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
            j += 1
        body = text[body_start:j - 1]
        fields = _parse_bib_fields(body)
        fields["type"] = typ
        fields["key"] = key
        entries.append(fields)
        pos = j
    return entries


def _parse_bib_fields(body: str) -> Dict[str, Any]:
    """Parse `name = {value}` / `name = "value"` / `name = value` fields."""
    fields: Dict[str, Any] = {}
    fpat = re.compile(r"([A-Za-z][A-Za-z0-9_-]*)\s*=")
    n = len(body)
    pos = 0
    while True:
        m = fpat.search(body, pos)
        if not m:
            break
        name = m.group(1).lower()
        vstart = m.end()
        while vstart < n and body[vstart] in " \t\r\n":
            vstart += 1
        if vstart >= n:
            break
        c = body[vstart]
        if c == "{":
            depth = 0
            j = vstart
            while j < n:
                if body[j] == "{":
                    depth += 1
                elif body[j] == "}":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            val = body[vstart + 1:j]
            pos = j + 1
        elif c == '"':
            j = vstart + 1
            while j < n and body[j] != '"':
                j += 1
            val = body[vstart + 1:j]
            pos = j + 1
        else:
            j = vstart
            while j < n and body[j] != ",":
                j += 1
            val = body[vstart:j].strip()
            pos = j + 1
        fields[name] = val.strip()
    return fields


def parse_ris(text: str) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    cur: Dict[str, Any] = {}
    cur_authors: List[str] = []
    for line in text.splitlines():
        if len(line) < 6 or line[2:5] != "  -":
            # Some exports use "  -" with 2 spaces; tolerate single space.
            if not re.match(r"^[A-Z0-9]{2}\s+-\s", line):
                continue
        tag = line[0:2].upper()
        val = line[6:].strip() if len(line) > 6 else ""
        if tag == "ER":
            if cur:
                if cur_authors:
                    cur["authors"] = list(cur_authors)
                cur_authors = []
                entries.append(cur)
                cur = {}
            continue
        if tag == "TY":
            cur["type"] = RIS_TYPES.get(val.upper(), "other")
        elif tag == "AU":
            cur_authors.append(val)
        elif tag == "TI":
            cur["title"] = val
        elif tag == "T1":
            cur["title"] = val
        elif tag == "JF" or tag == "JO" or tag == "T2":
            cur["journal"] = val
        elif tag == "VL":
            cur["volume"] = val
        elif tag == "IS":
            cur["issue"] = val
        elif tag == "SP":
            cur["pages"] = val
        elif tag == "EP":
            cur["pages"] = (cur.get("pages") or "") + "-" + val
        elif tag == "PY" or tag == "Y1":
            cur["year"] = val
        elif tag == "PB":
            cur["publisher"] = val
        elif tag == "CY":
            cur["place"] = val
        elif tag == "DO":
            cur["doi"] = val
        elif tag == "UR":
            cur["url"] = val
        elif tag == "SN":
            cur["isbn"] = val
        elif tag == "AB":
            cur["abstract"] = val
        elif tag == "N1" or tag == "NO":
            cur["note"] = val
        elif tag == "ID":
            cur["key"] = val
    if cur:
        if cur_authors:
            cur["authors"] = cur_authors
        entries.append(cur)
    return entries


ENDNOTE_TYPES = {
    "17": "article", "6": "book", "7": "inbook", "9": "conference",
    "5": "web", "4": "report", "12": "thesis", "32": "thesis",
}


def parse_endnote_xml(text: str) -> List[Dict[str, Any]]:
    """Minimal EndNote XML parser (record blocks with <record> ... </record>)."""
    entries: List[Dict[str, Any]] = []
    rec_pat = re.compile(r"<record>(.*?)</record>", re.DOTALL)
    for rm in rec_pat.finditer(text):
        block = rm.group(1)
        fields: Dict[str, Any] = {}
        # <style> ... <titles><title>...</title></titles>
        def grab(tag: str, body: str) -> str:
            m = re.search(rf"<{tag}>(.*?)</{tag}>", body, re.DOTALL)
            return m.group(1).strip() if m else ""

        raw_type = grab("ref-type", block) or "other"
        fields["key"] = grab("rec-number", block) or ""
        fields["type"] = ENDNOTE_TYPES.get(raw_type, raw_type)
        fields["title"] = grab("title", block) or ""
        fields["journal"] = grab("secondary-title", block) or ""
        fields["volume"] = grab("volume", block) or ""
        fields["issue"] = grab("number", block) or ""
        fields["pages"] = grab("pages", block) or ""
        fields["year"] = grab("year", block) or ""
        fields["publisher"] = grab("publisher", block) or ""
        fields["place"] = grab("pub-location", block) or ""
        fields["doi"] = grab("electronic-resource-num", block) or ""
        fields["url"] = grab("url", block) or ""
        # authors
        authors = []
        for am in re.finditer(r"<author>(.*?)</author>", block, re.DOTALL):
            a = am.group(1)
            fam = re.search(r"<style[^>]*>([^<]*)</style>", a)
            authors.append(fam.group(1).strip() if fam else a.strip())
        if authors:
            fields["authors"] = authors
        entries.append(fields)
    return entries


def parse_cnki_text(text: str) -> List[Dict[str, Any]]:
    """Parse numbered CNKI/plain reference records; prose is not a reference."""
    entries: List[Dict[str, Any]] = []
    if not re.search(r"(?m)^\s*\[\d+\]\s*", text):
        return entries
    blocks = re.split(r"(?m)^\s*\[\d+\]\s*", text)
    for b in blocks:
        b = b.strip()
        if not b:
            continue
        entries.append(_parse_cnki_line(b))
    return entries


def _parse_cnki_line(line: str) -> Dict[str, Any]:
    rec: Dict[str, Any] = {"type": "other", "authors": []}
    # Author part: text before first '. ' or '.'
    m = re.match(r"^(.*?)[.．]\s*", line)
    if m:
        author_part = m.group(1)
        # CNKI authors separated by ';' or '，' or ','
        for a in re.split(r"[;；,，]", author_part):
            a = a.strip()
            if a:
                rec.setdefault("authors", []).append(a)
    # Title: between first '.' and the type marker [J]/[M]/...
    tm = re.search(r"[.．]\s*(.*?)\s*\[([A-Z]{1,4}(?:/OL)?)\][.．]?\s*(.*)$", line)
    if tm:
        rec["title"] = tm.group(1).strip()
        marker = tm.group(2).upper()
        rest = tm.group(3).strip()
        # Map marker back to type.
        marker_map = {"J": "article", "M": "book", "D": "thesis", "C": "conference",
                      "P": "patent", "R": "report", "S": "standard",
                      "EB": "web", "N": "web"}
        rec["type"] = marker_map.get(marker.rstrip("/OL"), "other")
        # Parse journal, year, volume(issue): pages for article type.
        if rec["type"] == "article":
            jm = re.match(r"^(.*?)[,，]\s*(20\d{2})", rest)
            if jm:
                rec["journal"] = jm.group(1).strip()
                rec["year"] = jm.group(2)
            vm = re.search(r"(\d+)\s*\(\s*(\d+)\s*\)\s*:\s*([\d\-–—]+)", rest)
            if vm:
                rec["volume"], rec["issue"], rec["pages"] = vm.group(1), vm.group(2), vm.group(3)
    return rec


def parse_json(text: str) -> List[Dict[str, Any]]:
    data = json.loads(text)
    if isinstance(data, dict):
        data = data.get("references") or data.get("items") or data.get("records") or []
    if not isinstance(data, list):
        return []
    return [d for d in data if isinstance(d, dict)]


def parse_free_text(text: str) -> List[Dict[str, Any]]:
    """Fallback: split numbered blocks like '[1] ...'; reject prose-only tails."""
    entries: List[Dict[str, Any]] = []
    if not re.search(r"(?m)^\s*\[\d+\]\s*", text):
        return entries
    for b in re.split(r"(?m)^\s*\[\d+\]\s*", text):
        b = b.strip()
        if b:
            rec = _parse_cnki_line(b)
            if rec.get("title") or rec.get("doi"):
                entries.append(rec)
    return entries


def parse_library(text: str, fmt: str) -> List[Dict[str, Any]]:
    fmt = (fmt or "").lower()
    if fmt in ("bib", "bibtex"):
        raw = parse_bibtex(text)
    elif fmt == "ris":
        raw = parse_ris(text)
    elif fmt in ("endnote", "endnote-xml", "xml"):
        raw = parse_endnote_xml(text)
    elif fmt in ("cnki", "cnki-text", "txt"):
        raw = parse_cnki_text(text)
    elif fmt == "json":
        raw = parse_json(text)
    else:
        raw = parse_free_text(text)
    return [canonicalize(r, fmt) for r in raw]


# ---------------------------------------------------------------------------
# Deduplication
# ---------------------------------------------------------------------------

def dedup(entries: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Merge duplicates. Returns (merged_records, merge_report)."""
    merged: List[Dict[str, Any]] = []
    report: List[Dict[str, Any]] = []
    # Index by fingerprints.
    doi_index: Dict[str, int] = {}
    tay_index: Dict[str, int] = {}
    title_index: Dict[str, int] = {}

    for rec in entries:
        doi = rec.get("doi") or ""
        tay = f"{norm_text(rec.get('title') or '')}|{first_author_family(rec.get('authors') or [])}|{rec.get('year') or ''}"
        tn = norm_text(rec.get("title") or "")

        target = None
        reason = ""
        confidence = ""

        if doi and doi in doi_index:
            target = doi_index[doi]
            reason = f"DOI 相同 ({doi})"
            confidence = "high"
        elif tn and tay in tay_index:
            target = tay_index[tay]
            reason = "题名+首作者+年份指纹一致"
            confidence = "high"
        elif tn and tn in title_index:
            # Same title but different author/year — ambiguous.
            target = title_index[tn]
            prev = merged[target]
            reason = (f"题名相同但作者/年份不一致 (本条目 {rec.get('year') or '?'} vs "
                      f"已有 {prev.get('year') or '?'}) — 建议人工确认")
            confidence = "medium"
        else:
            # Fuzzy title check against existing.
            best = None
            best_ratio = 0.0
            for i, m in enumerate(merged):
                mt = norm_text(m.get("title") or "")
                if not mt or not tn:
                    continue
                r = difflib.SequenceMatcher(None, tn, mt).ratio()
                if r > best_ratio:
                    best_ratio = r
                    best = i
            if best is not None and best_ratio >= 0.88:
                target = best
                prev = merged[best]
                reason = (f"题名高相似度 ({best_ratio:.2f}) — 可能为同一文献的不同版本/导出"
                          "，建议人工确认")
                confidence = "medium"

        if target is not None and confidence == "high":
            _merge_into(merged[target], rec)
            report.append({
                "merged_key": rec.get("key"),
                "into_key": merged[target].get("key"),
                "reason": reason,
                "confidence": confidence,
                "decision": "auto_merge",
            })
        elif target is not None and confidence == "medium":
            # Keep separate but record the ambiguity.
            merged.append(rec)
            report.append({
                "key": rec.get("key"),
                "possible_duplicate_of": merged[target].get("key"),
                "reason": reason,
                "confidence": confidence,
                "decision": "flag_for_review",
            })
        else:
            merged.append(rec)

        idx = target if target is not None and confidence == "high" else len(merged) - 1
        if doi:
            doi_index.setdefault(doi, idx)
        if tn:
            tay_index.setdefault(tay, idx)
            title_index.setdefault(tn, idx)

    return merged, report


def _merge_into(dst: Dict[str, Any], src: Dict[str, Any]) -> None:
    """Fill missing fields, retain provenance, aliases and conflicting values."""
    conflicts = dict(dst.get("metadata_conflicts") or {})
    for k, v in src.items():
        if k in ("key", "raw", "source", "aliases", "metadata_conflicts"):
            continue
        if not dst.get(k) and v:
            dst[k] = v
        elif k in ("title", "year", "journal", "volume", "issue", "pages", "publisher") \
                and v and dst.get(k) and str(dst[k]) != str(v):
            conflicts.setdefault(k, []).append({"kept": dst[k], "other": v,
                                                "other_key": src.get("key")})
    if conflicts:
        dst["metadata_conflicts"] = conflicts
    dst["aliases"] = sorted(set((dst.get("aliases") or [dst.get("key")]) +
                                (src.get("aliases") or [src.get("key")])))
    if isinstance(dst.get("source"), list):
        dst["source"] = sorted(set(dst["source"] + [src.get("source")]))
    else:
        dst["source"] = sorted(set([dst.get("source"), src.get("source")]))


# ---------------------------------------------------------------------------
# Citation extraction
# ---------------------------------------------------------------------------

CIT_NUMERIC = re.compile(r"\[(\d+(?:\s*[-–—~～,，;；、]\s*\d+)*)\]")
REF_HEADING = re.compile(
    r"(?im)^[ \t]{0,3}(?:#{1,6}[ \t]*)?(?:\d+(?:\.\d+)*[.、]?[ \t]*)?"
    r"(参考文献|参考资料|文献列表|references?|bibliography)[ \t]*[:：]?[ \t]*$"
)


def expand_citation_content(content: str) -> List[int]:
    """Expand comma lists and inclusive ranges; reject malformed groups."""
    numbers: List[int] = []
    for part in re.split(r"\s*[,，;；、]\s*", content.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*[-–—~～]\s*(\d+)", part)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            if lo <= 0 or hi < lo or hi - lo > 1000:
                raise ValueError(f"invalid citation range: {part}")
            numbers.extend(range(lo, hi + 1))
        elif part.isdigit() and int(part) > 0:
            numbers.append(int(part))
        else:
            raise ValueError(f"invalid citation group: [{content}]")
    if not numbers:
        raise ValueError(f"empty citation group: [{content}]")
    return numbers


def format_citation_numbers(numbers: List[int]) -> str:
    """Sort/deduplicate and compress runs of at least three into ranges."""
    vals = sorted(set(numbers))
    if not vals:
        return ""
    chunks: List[str] = []
    start = prev = vals[0]
    for n in vals[1:] + [None]:
        if n is not None and n == prev + 1:
            prev = n
            continue
        if prev - start >= 2:
            chunks.append(f"{start}-{prev}")
        else:
            chunks.extend(str(x) for x in range(start, prev + 1))
        if n is not None:
            start = prev = n
    return "[" + ",".join(chunks) + "]"


def split_reference_section(text: str) -> Dict[str, str]:
    """Split body from a bibliography heading; leave the reference tail untouched."""
    matches = list(REF_HEADING.finditer(text))
    if not matches:
        return {"body": text, "heading": "", "references": "", "found": "false"}
    m = matches[-1]
    return {"body": text[:m.start()], "heading": m.group(0),
            "references": text[m.end():], "found": "true"}


def _protected_spans(text: str) -> List[Tuple[int, int]]:
    """Code spans/fences and Markdown links are not citation locations."""
    spans: List[Tuple[int, int]] = []
    for pat in (r"```.*?```", r"~~~.*?~~~", r"`[^`\n]*`",
                r"!?\[[^\]\n]*\]\([^)\n]*\)", r"https?://[^\s]+"):
        spans.extend((m.start(), m.end()) for m in re.finditer(pat, text, re.DOTALL))
    return spans


def iter_body_citations(body: str) -> List[re.Match]:
    protected = _protected_spans(body)
    out = []
    for m in CIT_NUMERIC.finditer(body):
        if any(a <= m.start() < b for a, b in protected):
            continue
        out.append(m)
    return out


def claim_sentence(text: str, position: int) -> str:
    """Return the sentence containing a citation, for evidence review."""
    left = max(text.rfind(x, 0, position) for x in ("。", "！", "？", ".", "!", "?", "\n"))
    right_candidates = [text.find(x, position) for x in ("。", "！", "？", ".", "!", "?", "\n")]
    rights = [x for x in right_candidates if x >= 0]
    right = min(rights) + 1 if rights else len(text)
    return text[left + 1:right].strip()



def extract_citations(text: str, style: str = "auto") -> Dict[str, Any]:
    """Extract citation markers without treating the bibliography as body text."""
    style = (style or "auto").lower()
    groups: List[Dict[str, Any]] = []
    if style in ("numeric", "auto"):
        section = split_reference_section(text)
        body = section["body"]
        for m in iter_body_citations(body):
            nums = expand_citation_content(m.group(1))
            groups.append({"start": m.start(), "end": m.end(), "raw": m.group(0),
                           "style": "numeric", "numbers": nums, "cited_at": m.start(),
                           "claim": claim_sentence(body, m.start())})
    if style in ("author-year", "authoryear", "apa", "auto") and not (
        style == "auto" and groups
    ):
        paren = re.compile(
            r"\(\s*([A-Z\u00C0-\u017F][A-Za-z\u00C0-\u017F' \-]*(?:et al\.?|and [A-Z][A-Za-z' \-]*)?),\s*(\d{4}[a-z]?)\s*\)"
        )
        narrative = re.compile(r"\b([A-Z][A-Za-z\u00C0-\u017F' \-]*)\s+\((\d{4}[a-z]?)\)")
        for m in paren.finditer(text):
            groups.append({"start": m.start(), "end": m.end(), "raw": m.group(0),
                           "style": "author-year", "author": m.group(1).strip(),
                           "year": m.group(2), "cited_at": m.start()})
        for m in narrative.finditer(text):
            groups.append({"start": m.start(), "end": m.end(), "raw": m.group(0),
                           "style": "author-year-narrative", "author": m.group(1).strip(),
                           "year": m.group(2), "cited_at": m.start()})
    groups.sort(key=lambda g: g["cited_at"])
    return {"style": style, "groups": groups}


# ---------------------------------------------------------------------------
# Renumbering
# ---------------------------------------------------------------------------

def renumber_numeric(text: str, mapping: Dict[str, int]) -> Tuple[str, Dict[str, Any]]:
    """Renumber only body citations; the bibliography tail is never edited here."""
    section = split_reference_section(text)
    body = section["body"]
    changes: List[Dict[str, Any]] = []
    cursor = 0
    pieces: List[str] = []
    for m in iter_body_citations(body):
        old_nums = expand_citation_content(m.group(1))
        missing = [n for n in old_nums if str(n) not in mapping]
        if missing:
            raise ValueError(f"missing renumber mapping for old number(s): {missing}")
        new_nums = [mapping[str(n)] for n in old_nums]
        if any(n <= 0 for n in new_nums):
            raise ValueError(f"new citation numbers must be positive: {new_nums}")
        marker = format_citation_numbers(new_nums)
        pieces.append(body[cursor:m.start()])
        pieces.append(marker)
        cursor = m.end()
        changes.append({"old": m.group(0), "new": marker, "position": m.start(),
                        "claim": claim_sentence(body, m.start()),
                        "numbers": {"old": old_nums, "new": sorted(set(new_nums))}})
    pieces.append(body[cursor:])
    new_body = "".join(pieces)
    tail = (section["heading"] + section["references"]) if section["heading"] else ""
    return new_body + tail, {"total_replacements": len(changes), "changes": changes,
                             "bibliography_untouched": True}


def synchronize_numeric(text: str, old_to_key: Dict[str, str],
                        references: List[Dict[str, Any]], style: str = "gbt7714") -> Dict[str, Any]:
    """Single-source body/bibliography synchronization by first appearance."""
    section = split_reference_section(text)
    body = section["body"]
    by_key = {r.get("key"): r for r in references if r.get("key")}
    key_to_new: Dict[str, int] = {}
    old_to_new: Dict[str, int] = {}
    citations: List[Dict[str, Any]] = []
    pieces: List[str] = []
    cursor = 0
    for m in iter_body_citations(body):
        old_nums = expand_citation_content(m.group(1))
        missing = [n for n in old_nums if str(n) not in old_to_key]
        if missing:
            raise ValueError(f"unmapped citation number(s): {missing}")
        keys: List[str] = []
        for old in old_nums:
            key = old_to_key[str(old)]
            if key not in by_key:
                raise ValueError(f"citation {old} resolves to unknown reference key: {key}")
            if key not in key_to_new:
                key_to_new[key] = len(key_to_new) + 1
            old_to_new[str(old)] = key_to_new[key]
            if key not in keys:
                keys.append(key)
        marker = format_citation_numbers([key_to_new[k] for k in keys])
        pieces.append(body[cursor:m.start()])
        pieces.append(marker)
        cursor = m.end()
        cid = f"c{len(citations) + 1:03d}"
        citations.append({"citation_id": cid, "raw": m.group(0), "new": marker,
                          "position": m.start(), "claim": claim_sentence(body, m.start()),
                          "keys": keys, "numbers": [key_to_new[k] for k in keys]})
    pieces.append(body[cursor:])
    ordered_keys = sorted(key_to_new, key=lambda k: key_to_new[k])
    bibliography = "\n".join(format_gbt7714(by_key[k], key_to_new[k]) for k in ordered_keys)
    heading = section["heading"] or "## 参考文献"
    new_text = "".join(pieces).rstrip() + "\n\n" + heading.strip() + "\n\n" + bibliography + "\n"
    return {"text": new_text, "bibliography": bibliography, "ordered_keys": ordered_keys,
            "key_to_new": key_to_new, "old_to_new": old_to_new, "citations": citations,
            "reference_section_found": section["found"] == "true"}


def audit_numeric_sync(result: Dict[str, Any]) -> Dict[str, Any]:
    """Hard invariants for a completed numeric manuscript."""
    errors: List[str] = []
    citations = result.get("citations") or []
    key_to_new = result.get("key_to_new") or {}
    ordered = result.get("ordered_keys") or []
    values = sorted(key_to_new.values())
    if values != list(range(1, len(values) + 1)):
        errors.append("正文新编号不连续")
    if len(ordered) != len(set(ordered)):
        errors.append("文末列表含重复 key")
    cited_keys = {k for c in citations for k in c.get("keys", [])}
    if cited_keys != set(ordered):
        errors.append("正文引用 key 集合与文末列表不一致")
    if not citations:
        errors.append("未检测到正文数字引用")
    return {"ok": not errors, "errors": errors,
            "citation_points": len(citations), "cited_references": len(ordered)}


def _apa_sort_key(ref: Dict[str, Any]) -> Tuple[str, str, str]:
    fam = ""
    for a in ref.get("authors") or []:
        if a.get("family"):
            fam = a["family"].strip().lower()
            break
    return (fam, ref.get("year") or "0", (ref.get("title") or "").lower())


def _fmt_intext_apa(ref: Dict[str, Any]) -> str:
    authors = ref.get("authors") or []
    year = ref.get("year") or "n.d."
    fams = [(a.get("family") or "").strip() for a in authors if (a.get("family") or "").strip()]
    if not fams:
        label = (ref.get("title") or "Anonymous").strip()[:60]
    elif len(fams) == 1:
        label = fams[0]
    elif len(fams) == 2:
        label = f"{fams[0]} & {fams[1]}"
    else:
        label = f"{fams[0]} et al."
    return f"{label}, {year}"


def synchronize_author_year(text: str, old_to_key: Dict[str, str],
                            references: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Convert numeric body markers to APA author-year and one alphabetized list."""
    section = split_reference_section(text)
    body = section["body"]
    by_key = {r.get("key"): r for r in references if r.get("key")}
    citations: List[Dict[str, Any]] = []
    pieces: List[str] = []
    cursor = 0
    for m in iter_body_citations(body):
        old_nums = expand_citation_content(m.group(1))
        missing = [n for n in old_nums if str(n) not in old_to_key]
        if missing:
            raise ValueError(f"unmapped citation number(s): {missing}")
        keys: List[str] = []
        for old in old_nums:
            key = old_to_key[str(old)]
            if key not in by_key:
                raise ValueError(f"citation {old} resolves to unknown reference key: {key}")
            if key not in keys:
                keys.append(key)
        keys = sorted(keys, key=lambda k: _apa_sort_key(by_key[k]))
        marker = "(" + "; ".join(_fmt_intext_apa(by_key[k]) for k in keys) + ")"
        pieces.append(body[cursor:m.start()])
        pieces.append(marker)
        cursor = m.end()
        citations.append({"citation_id": f"c{len(citations) + 1:03d}", "raw": m.group(0),
                          "new": marker, "position": m.start(),
                          "claim": claim_sentence(body, m.start()), "keys": keys})
    pieces.append(body[cursor:])
    ordered_keys = sorted(by_key, key=lambda k: _apa_sort_key(by_key[k]))
    # Bibliography keeps every cited key, alphabetized, without a sequence number.
    cited = {k for c in citations for k in c["keys"]}
    ordered_keys = [k for k in ordered_keys if k in cited]
    bibliography = "\n".join(format_apa(by_key[k]) for k in ordered_keys)
    heading = section["heading"] or "## 参考文献"
    new_text = "".join(pieces).rstrip() + "\n\n" + heading.strip() + "\n\n" + bibliography + "\n"
    return {"text": new_text, "bibliography": bibliography, "ordered_keys": ordered_keys,
            "citations": citations, "reference_section_found": section["found"] == "true"}


def audit_author_year(result: Dict[str, Any]) -> Dict[str, Any]:
    errors: List[str] = []
    citations = result.get("citations") or []
    ordered = result.get("ordered_keys") or []
    if len(ordered) != len(set(ordered)):
        errors.append("文末列表含重复 key")
    cited_keys = {k for c in citations for k in c.get("keys", [])}
    if cited_keys != set(ordered):
        errors.append("正文引用 key 集合与文末列表不一致")
    if not citations:
        errors.append("未检测到正文引用")
    return {"ok": not errors, "errors": errors,
            "citation_points": len(citations), "cited_references": len(ordered)}


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def _initials(given: str) -> str:
    return " ".join(p[0].upper() + "." for p in re.split(r"[\s.\-]+", given or "") if p)


def _fmt_authors_gbt(authors: List[Dict[str, str]], lang: str = "en") -> str:
    names = []
    for a in authors:
        fam = (a.get("family") or "").strip()
        if not fam:
            continue
        if re.search(r"[\u4e00-\u9fff]", fam):
            names.append(fam)
        else:
            ini = _initials(a.get("given") or "")
            names.append(f"{fam} {ini}".strip())
    if not names:
        return ""
    if len(names) <= 3:
        return ", ".join(names)
    suffix = "等" if lang == "zh" else "et al."
    return ", ".join(names[:3]) + ", " + suffix


def _fmt_authors_apa(authors: List[Dict[str, str]]) -> str:
    names = []
    for a in authors:
        fam = a.get("family", "").strip()
        giv = a.get("given", "").strip()
        if not fam:
            continue
        initials = " ".join(p[0] + "." for p in re.split(r"[\s.]+", giv) if p)
        names.append(f"{fam}, {initials}" if initials else fam)
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]}, & {names[1]}"
    if len(names) > 20:
        return ", ".join(names[:19]) + ", ... " + names[-1]
    return ", ".join(names[:-1]) + ", & " + names[-1]


def format_gbt7714(ref: Dict[str, Any], num: Optional[int] = None) -> str:
    """Format one reference in GB/T 7714-2015 sequential-numbering style."""
    authors = ref.get("authors") or []
    lang = ref.get("language") or "en"
    a = _fmt_authors_gbt(authors, lang).rstrip(".")
    t = ref.get("title") or ""
    year = ref.get("year") or ""
    typ = ref.get("type") or "other"
    prefix = f"[{num}] " if num is not None else ""
    pages = re.sub(r"\s*[-–—]{2,}\s*", "-", ref.get("pages") or "")
    pages = pages.replace("–", "-").replace("—", "-")
    doi = ref.get("doi") or ""
    doi_text = f" DOI: {doi}." if doi else ""

    if typ in ("article",):
        j = ref.get("journal") or ""
        vol = ref.get("volume") or ""
        iss = ref.get("issue") or ""
        s = (f"{a}. " if a else "") + (f"{t}[J]. " if t else "")
        if j:
            s += j
        if year:
            s += (", " if j else "") + year
        if vol:
            s += f", {vol}"
        if iss:
            s += f"({iss})"
        if pages:
            s += f": {pages}"
        s += "." if not s.endswith(".") else ""
        return prefix + s + doi_text

    if typ in ("book", "inbook"):
        pub = ref.get("publisher") or ""
        place = ref.get("place") or ""
        s = (f"{a}. " if a else "") + (f"{t}[M]. " if t else "")
        if place:
            s += f"{place}: "
        if pub:
            s += f"{pub}, "
        if year:
            s += f"{year}"
        if pages:
            s += f": {pages}"
        s += "."
        return prefix + s

    if typ == "thesis":
        school = ref.get("school") or ""
        place = ref.get("place") or ""
        s = (f"{a}. " if a else "") + (f"{t}[D]. " if t else "")
        if place:
            s += f"{place}: "
        if school:
            s += f"{school}, "
        if year:
            s += f"{year}"
        s += "."
        return prefix + s

    if typ == "conference":
        proceedings = ref.get("journal") or ref.get("publisher") or ""
        place = ref.get("place") or ""
        s = (f"{a}. " if a else "") + (f"{t}[C]" if t else "")
        if proceedings:
            s += f"//{proceedings}"
        s += ". "
        if place:
            s += f"{place}: "
        if year:
            s += f"{year}"
        if pages:
            s += f": {pages}"
        s += "."
        return prefix + s + doi_text

    if typ == "patent":
        s = (f"{a}. " if a else "") + (f"{t}[P]. " if t else "")
        if year:
            s += f"{year}"
        s += "."
        return prefix + s

    if typ in ("web", "preprint"):
        url = ref.get("url") or (f"https://doi.org/{doi}" if doi else "")
        s = (f"{a}. " if a else "") + (f"{t}[EB/OL]. " if t else "")
        if year:
            s += f"({year}). "
        cited_date = ref.get("cited_date") or ""
        if cited_date:
            s += f"[{cited_date}]. "
        if url:
            s += url
        s += "."
        return prefix + s

    if typ == "report":
        pub = ref.get("publisher") or ""
        s = (f"{a}. " if a else "") + (f"{t}[R]. " if t else "")
        if pub:
            s += f"{pub}, "
        if year:
            s += f"{year}"
        s += "."
        return prefix + s

    if typ == "standard":
        s = (f"{a}. " if a else "") + (f"{t}[S]. " if t else "")
        if year:
            s += f"{year}"
        s += "."
        return prefix + s

    s = (f"{a}. " if a else "") + (f"{t}[Z]. " if t else "")
    if year:
        s += f"{year}"
    s += "."
    return prefix + s


def format_apa(ref: Dict[str, Any]) -> str:
    """Format one reference in APA 7th edition style."""
    authors = ref.get("authors") or []
    a = _fmt_authors_apa(authors)
    t = ref.get("title") or ""
    year = ref.get("year") or ""
    typ = ref.get("type") or "other"
    doi = ref.get("doi") or ""
    # APA prefers a DOI over a landing-page URL when both exist.
    url = f"https://doi.org/{doi}" if doi else (ref.get("url") or "")
    pages = re.sub(r"\s*[-–—]{2,}\s*", "-", ref.get("pages") or "")

    if a:
        a += " "
    if year:
        year = f"({year}). "
    else:
        year = "(n.d.). "

    if typ == "article":
        j = ref.get("journal") or ""
        vol = ref.get("volume") or ""
        iss = ref.get("issue") or ""
        s = f"{a}{year}{t}. "
        if j:
            s += j
        if vol:
            s += (", " if j else "") + vol
            if iss:
                s += f"({iss})"
        if pages:
            s += (", " if (j or vol) else "") + pages
        if j or vol or pages:
            s += ". "
        if url:
            s += url
        return s.strip()

    if typ in ("book", "inbook"):
        pub = ref.get("publisher") or ""
        s = f"{a}{year}{t}. "
        if pub:
            s += f"{pub}. "
        if url:
            s += url
        return s.strip()

    if typ == "conference":
        pub = ref.get("publisher") or ""
        pages = ref.get("pages") or ""
        s = f"{a}{year}{t}. "
        if pub:
            s += f"In {pub}"
            if pages:
                s += f" (pp. {pages})"
            s += ". "
        if url:
            s += url
        return s.strip()

    if typ == "thesis":
        school = ref.get("school") or ""
        s = f"{a}{year}{t}"
        if school:
            s += f" [{ref.get('type') or 'Dissertation'}, {school}]"
        s += ". "
        if url:
            s += url
        return s.strip()

    if typ in ("web", "preprint"):
        s = f"{a}{year}{t}. "
        if url:
            s += url
        return s.strip()

    # Generic.
    s = f"{a}{year}{t}. "
    if ref.get("publisher"):
        s += f"{ref['publisher']}. "
    if url:
        s += url
    return s.strip()


def _today() -> str:
    import datetime
    return datetime.date.today().strftime("%Y-%m-%d")


def format_references(entries: List[Dict[str, Any]], style: str = "gbt7714",
                      order: Optional[List[str]] = None) -> str:
    """Render a full reference list. `order` is an optional list of keys."""
    style = (style or "gbt7714").lower()
    if order:
        key_to_idx = {k: i for i, k in enumerate(order)}
        entries = sorted(entries, key=lambda e: key_to_idx.get(e.get("key"), 10**9))
    elif style == "apa":
        entries = sorted(entries, key=lambda e: (
            norm_name(first_author_family(e.get("authors") or [])), str(e.get("year") or ""),
            norm_text(e.get("title") or "")))
    lines = []
    for i, ref in enumerate(entries, start=1):
        if style == "apa":
            lines.append(format_apa(ref))
        else:
            lines.append(format_gbt7714(ref, num=i))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------

def verify_local(ref: Dict[str, Any]) -> Dict[str, Any]:
    issues: List[str] = []
    warnings: List[str] = []
    doi = ref.get("doi") or ""
    if doi:
        if not DOI_RE.match(doi):
            issues.append(f"DOI 格式异常: {doi}")
    else:
        warnings.append("缺少 DOI")
    typ = ref.get("type") or "other"
    if not (ref.get("title") or "").strip():
        issues.append("缺少题名")
    if not ref.get("authors"):
        warnings.append("缺少作者")
    if not ref.get("year"):
        warnings.append("缺少年份")
    if typ == "article" and not (ref.get("journal") or "").strip():
        warnings.append("期刊论文缺少刊名")
    if typ in ("article",) and doi and not DOI_RE.match(doi):
        issues.append("疑似编造/错误 DOI")
    return {"key": ref.get("key"), "title": ref.get("title"),
            "issues": issues, "warnings": warnings,
            "verdict": "invalid" if issues else ("warn" if warnings else "ok")}


def verify_crossref(doi: str, timeout: int = 5) -> Dict[str, Any]:
    """Resolve a DOI via Crossref REST API. Returns a report dict."""
    if not doi:
        return {"ok": False, "error": "no_doi"}
    url = "https://api.crossref.org/works/" + urllib.parse.quote(doi)
    req = urllib.request.Request(url, headers={"User-Agent": "citation-engine/1.0 (mailto:no-reply@example.com)"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        msg = data.get("message", {})
        title = (msg.get("title") or [""])[0] if msg.get("title") else ""
        authors = []
        for a in msg.get("author", []) or []:
            authors.append({"family": a.get("family", ""), "given": a.get("given", "")})
        year = ""
        for k in ("published-print", "published-online", "issued", "created"):
            if msg.get(k) and msg[k].get("date-parts"):
                year = str(msg[k]["date-parts"][0][0])
                break
        container = (msg.get("container-title") or [""])[0] if msg.get("container-title") else ""
        return {"ok": True, "title": title, "authors": authors, "year": year,
                "container": container, "type": msg.get("type", "")}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"http_{e.code}"}
    except Exception as e:  # network / timeout / parse
        return {"ok": False, "error": str(e)}


def crossref_match_score(ref: Dict[str, Any], cr: Dict[str, Any]) -> Dict[str, Any]:
    if not cr.get("ok"):
        return {"verdict": "unresolved", "reason": cr.get("error"), "score": None}
    score = 0
    reasons = []
    rt = norm_text(ref.get("title") or "")
    ct = norm_text(cr.get("title") or "")
    if rt and ct and rt == ct:
        score += 3
    elif rt and ct and difflib.SequenceMatcher(None, rt, ct).ratio() > 0.85:
        score += 2
    else:
        reasons.append("题名不匹配")
    ry = str(ref.get("year") or "")
    cy = str(cr.get("year") or "")
    if ry and cy and ry == cy:
        score += 1
    elif ry and cy:
        reasons.append(f"年份不匹配 ({ry} vs {cy})")
    fam = first_author_family(ref.get("authors") or [])
    cfam = first_author_family(cr.get("authors") or [])
    if fam and cfam and fam == cfam:
        score += 1
    elif fam and cfam:
        reasons.append("首作者不匹配")
    verdict = "match" if score >= 4 else ("partial" if score >= 2 else "mismatch")
    return {"verdict": verdict, "score": score, "reasons": reasons,
            "crossref": cr}


def verify(entries: List[Dict[str, Any]], network: bool = False) -> Dict[str, Any]:
    """Verify every entry; optionally query Crossref for DOI-holding entries."""
    report = []
    for ref in entries:
        local = verify_local(ref)
        item: Dict[str, Any] = {"key": ref.get("key"), "title": ref.get("title"),
                                "local": local}
        doi = ref.get("doi") or ""
        if network and doi and DOI_RE.match(doi):
            cr = verify_crossref(doi)
            item["crossref"] = cr
            item["match"] = crossref_match_score(ref, cr)
        report.append(item)
    return {"entries": report}


# ---------------------------------------------------------------------------
# Result assembly
# ---------------------------------------------------------------------------

def make_result(case_id: str, status: str, artifacts: Dict[str, Any],
                fact_source_map: List[Dict[str, Any]],
                changes: List[Dict[str, Any]],
                uncertainties: Optional[List[str]] = None,
                manual_review: Optional[List[str]] = None,
                material_gaps: Optional[List[str]] = None,
                errors: Optional[List[str]] = None,
                summary: str = "") -> Dict[str, Any]:
    return {
        "case_id": case_id,
        "status": status,
        "summary": summary,
        "target_artifact": artifacts,
        "fact_source_map": fact_source_map,
        "changes": changes,
        "uncertainties": uncertainties or [],
        "manual_review": manual_review or [],
        "material_gaps": material_gaps or [],
        "errors": errors or [],
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _read(path: str) -> str:
    p = Path(path)
    raw = p.read_bytes()
    # Tolerate UTF-8 BOM (common in Windows-exported files) and legacy GBK.
    if raw.startswith(b"\xef\xbb\xbf"):
        text = raw.decode("utf-8-sig")
    else:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("gbk", errors="replace")
    # Structural parsing must treat CRLF/CR and LF identically.
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _write(path: str, content: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def _write_json(path: str, obj: Any) -> None:
    _write(path, json.dumps(obj, ensure_ascii=False, indent=2))


def _detect_format(path: str) -> str:
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".bib":
        return "bibtex"
    if ext == ".ris":
        return "ris"
    if ext == ".xml":
        return "endnote"
    if ext == ".json":
        return "json"
    if ext == ".txt":
        return "cnki"
    return "text"


def cmd_parse_library(args) -> int:
    text = _read(args.input)
    fmt = args.format or _detect_format(args.input)
    entries = parse_library(text, fmt)
    _write_json(args.output, {"format": fmt, "count": len(entries), "references": entries})
    print(f"parsed {len(entries)} references from {args.input} ({fmt}) -> {args.output}")
    return 0


def cmd_dedup(args) -> int:
    data = json.loads(_read(args.input))
    entries = data.get("references") if isinstance(data, dict) else data
    merged, report = dedup(entries)
    out = {"count": len(merged), "dedup_report": report, "references": merged}
    _write_json(args.output, out)
    if args.report:
        _write_json(args.report, {"report": report,
                                  "before": len(entries), "after": len(merged)})
    print(f"dedup: {len(entries)} -> {len(merged)} entries -> {args.output}")
    return 0


def cmd_verify(args) -> int:
    data = json.loads(_read(args.input))
    entries = data.get("references") if isinstance(data, dict) else data
    rep = verify(entries, network=args.network)
    _write_json(args.output, rep)
    n_ok = sum(1 for e in rep["entries"] if e["local"]["verdict"] == "ok")
    n_inv = sum(1 for e in rep["entries"] if e["local"]["verdict"] == "invalid")
    print(f"verify: {len(entries)} entries ({n_ok} ok, {n_inv} invalid) -> {args.output}")
    return 0


def cmd_format(args) -> int:
    data = json.loads(_read(args.input))
    entries = data.get("references") if isinstance(data, dict) else data
    order = None
    if args.order:
        od = json.loads(_read(args.order))
        order = od if isinstance(od, list) else od.get("order")
    text = format_references(entries, style=args.style, order=order)
    _write(args.output, text)
    print(f"formatted {len(entries)} references ({args.style}) -> {args.output}")
    return 0


def cmd_renumber(args) -> int:
    text = _read(args.manuscript)
    mapping = json.loads(_read(args.mapping))
    # mapping may be {"1": 2, ...} or {"old_to_new": {...}}.
    if isinstance(mapping, dict) and "old_to_new" in mapping:
        mapping = mapping["old_to_new"]
    new_text, report = renumber_numeric(text, {str(k): int(v) for k, v in mapping.items()})
    _write(args.output, new_text)
    if args.report:
        _write_json(args.report, report)
    print(f"renumber: {report['total_replacements']} markers replaced -> {args.output}")
    return 0


def cmd_extract(args) -> int:
    text = _read(args.input)
    res = extract_citations(text, style=args.style)
    _write_json(args.output, res)
    print(f"extracted {len(res['groups'])} citation groups -> {args.output}")
    return 0


def cmd_sync(args) -> int:
    text = _read(args.manuscript)
    mapping = json.loads(_read(args.mapping))
    if isinstance(mapping, dict) and "old_to_key" in mapping:
        mapping = mapping["old_to_key"]
    data = json.loads(_read(args.library))
    entries = data.get("references") if isinstance(data, dict) else data
    if args.style == "apa":
        result = synchronize_author_year(text, {str(k): str(v) for k, v in mapping.items()}, entries)
        audit = audit_author_year(result)
    else:
        result = synchronize_numeric(text, {str(k): str(v) for k, v in mapping.items()}, entries,
                                     style=args.style)
        audit = audit_numeric_sync(result)
    _write(args.output, result["text"])
    if args.bibliography:
        _write(args.bibliography, result["bibliography"] + "\n")
    if args.report:
        _write_json(args.report, {**result, "audit": audit})
    if not audit["ok"]:
        print("sync audit failed: " + "; ".join(audit["errors"]), file=sys.stderr)
        return 2
    print(f"sync: {audit['citation_points']} citation points, "
          f"{audit['cited_references']} cited references -> {args.output}")
    return 0


def cmd_make_result(args) -> int:
    artifacts = json.loads(_read(args.artifacts)) if args.artifacts else {}
    fact_map = json.loads(_read(args.fact_map)) if args.fact_map else []
    changes = json.loads(_read(args.changes)) if args.changes else []
    uncertainties = json.loads(_read(args.uncertainties)) if args.uncertainties else []
    manual = json.loads(_read(args.manual)) if args.manual else []
    gaps = json.loads(_read(args.gaps)) if args.gaps else []
    errors = json.loads(_read(args.errors)) if args.errors else []
    res = make_result(
        case_id=args.case_id, status=args.status, artifacts=artifacts,
        fact_source_map=fact_map, changes=changes, uncertainties=uncertainties,
        manual_review=manual, material_gaps=gaps, errors=errors, summary=args.summary,
    )
    _write_json(args.output, res)
    print(f"result.json written -> {args.output}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Citation & reference management engine.")
    sub = p.add_subparsers(dest="command", required=True)

    a = sub.add_parser("parse-library", help="parse a reference library")
    a.add_argument("--input", required=True)
    a.add_argument("--format", choices=["bibtex", "ris", "endnote", "cnki", "json", "text"])
    a.add_argument("--output", required=True)
    a.set_defaults(func=cmd_parse_library)

    a = sub.add_parser("extract", help="extract citation markers from a manuscript")
    a.add_argument("--input", required=True)
    a.add_argument("--style", default="auto", choices=["auto", "numeric", "author-year"])
    a.add_argument("--output", required=True)
    a.set_defaults(func=cmd_extract)

    a = sub.add_parser("dedup", help="deduplicate canonical references")
    a.add_argument("--input", required=True)
    a.add_argument("--output", required=True)
    a.add_argument("--report")
    a.set_defaults(func=cmd_dedup)

    a = sub.add_parser("verify", help="verify references")
    a.add_argument("--input", required=True)
    a.add_argument("--output", required=True)
    a.add_argument("--network", action="store_true", help="query Crossref for DOIs")
    a.set_defaults(func=cmd_verify)

    a = sub.add_parser("format", help="render references to a style")
    a.add_argument("--input", required=True)
    a.add_argument("--output", required=True)
    a.add_argument("--style", default="gbt7714", choices=["gbt7714", "apa"])
    a.add_argument("--order")
    a.set_defaults(func=cmd_format)

    a = sub.add_parser("renumber", help="renumber numeric citations in a manuscript")
    a.add_argument("--manuscript", required=True)
    a.add_argument("--mapping", required=True)
    a.add_argument("--output", required=True)
    a.add_argument("--report")
    a.set_defaults(func=cmd_renumber)

    a = sub.add_parser("sync", help="synchronize body citations and bibliography")
    a.add_argument("--manuscript", required=True)
    a.add_argument("--mapping", required=True, help="JSON old citation number -> canonical key")
    a.add_argument("--library", required=True, help="canonical reference JSON")
    a.add_argument("--output", required=True)
    a.add_argument("--bibliography")
    a.add_argument("--report")
    a.add_argument("--style", default="gbt7714", choices=["gbt7714", "apa"])
    a.set_defaults(func=cmd_sync)

    a = sub.add_parser("make-result", help="assemble result.json")
    a.add_argument("--case-id", required=True)
    a.add_argument("--status", default="partial", choices=["success", "partial", "failed"])
    a.add_argument("--artifacts")
    a.add_argument("--fact-map")
    a.add_argument("--changes")
    a.add_argument("--uncertainties")
    a.add_argument("--manual")
    a.add_argument("--gaps")
    a.add_argument("--errors")
    a.add_argument("--summary", default="")
    a.add_argument("--output", required=True)
    a.set_defaults(func=cmd_make_result)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
