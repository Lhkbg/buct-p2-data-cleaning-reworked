#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Independent verifier for the outputs of research-data-cleaning.

This module deliberately does NOT import the cleaning pipeline. Every check
re-reads the files written to the output directory (cleaned CSV, quality
report, cleaning log, rules, result.json) and recomputes counts / arithmetic
from scratch so that a pipeline bug cannot certify itself.

Public API
----------
    verify(input_dir, output_dir, work_dir) -> dict
        {
          "all_passed": bool,
          "checked_at": iso-utc,
          "verifier": {"name": ..., "version": ...},
          "summary": {"checks": n, "passed": k, "failed": m},
          "checks": [{"id": "V01", "name": ..., "passed": bool, "detail": ...}, ...]
        }

CLI
---
    python3 verify_outputs.py --input /input --output /app/output --work /app/work [--sync-result]
"""
import argparse
import csv
import datetime
import hashlib
import json
import math
import re
import sys
import unicodedata
from decimal import Decimal, InvalidOperation
from pathlib import Path

VERIFIER_NAME = "research-data-cleaning-verifier"
VERIFIER_VERSION = "2.0.0"

REQUIRED_JSON_FILES = [
    "result.json", "quality_report.json", "cleaning_log.json",
    "rules_applied.json", "faults_detected.json",
]

ISO_DATE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$")


# ---------------------------------------------------------------------------
# small helpers (independent implementations)
# ---------------------------------------------------------------------------

def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_json_strict(path: Path):
    """Load JSON, rejecting NaN/Infinity literals. Raises on failure."""
    def _bad_const(tok):
        raise ValueError(f"non-finite JSON constant: {tok}")
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh, parse_constant=_bad_const)


def _s(v):
    return "" if v is None else str(v)


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip())


def _looks_like_date_token(t: str) -> bool:
    if ISO_DATE_RE.match(t):
        return True
    if re.match(r"^\d{4}[/.\-]\d{1,2}[/.\-]\d{1,2}([ T]\d{1,2}:\d{2}(:\d{2})?)?$", t):
        return True
    if re.match(r"^\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}(\s+\d{1,2}:\d{2}(:\d{2})?)?$", t):
        return True
    if re.match(r"^\d{4}年\d{1,2}月\d{1,2}日$", t):
        return True
    if re.match(r"^\d{4}(?:11|12|10|09|08|07|06|05|04|03|02|01)\d{2}$", t):  # YYYYMMDD
        return True
    return False


def classify_cell(text: str) -> str:
    """Independent classifier for a WRITTEN cleaned-CSV cell.

    Categories: missing, not_detected, below_lod, numeric, date, other.
    """
    t = _s(text).strip()
    if t == "":
        return "missing"
    low = t.lower()
    if low in ("nd", "n/d", "n.d.", "n.d", "not detected", "未检出", "bdl", "b.d.l.", "below detection limit"):
        return "not_detected"
    if re.match(r"^[<\u2264\uFF1C]\s*=?\s*[-+]?\d", t):
        return "below_lod"
    try:
        d = Decimal(t)
        if d.is_finite():
            return "numeric"
    except (InvalidOperation, ValueError):
        pass
    if _looks_like_date_token(t):
        return "date"
    return "other"


def number_candidates(raw: str):
    """All plausible numeric readings of an ORIGINAL cell (thousands vs decimal comma).

    Returns a list of Decimals; empty when the raw cell is not numeric at all.
    """
    t0 = unicodedata.normalize("NFKC", _s(raw)).strip()
    if not t0:
        return []
    out = []

    def _try(txt):
        try:
            d = Decimal(txt)
            if d.is_finite():
                out.append(d)
        except (InvalidOperation, ValueError):
            pass

    base = t0.replace("\u2212", "-").replace("\u2013", "-").replace("\u2014", "-").strip()
    neg = False
    if base.startswith("(") and base.endswith(")"):
        neg = True
        base = base[1:-1].strip()
    base = base.rstrip("%").strip()
    # reading 1: English style (commas are thousands separators, dot is decimal)
    _try(base.replace(",", "").replace(" ", "").replace("\u00a0", ""))
    # reading 2: European style (dots are thousands separators, comma is decimal)
    if re.fullmatch(r"[-+]?\d{1,3}(\.\d{3})+,\d+", base):
        _try(base.replace(".", "").replace(",", "."))
    elif re.fullmatch(r"[-+]?\d+,\d+([eE][-+]?\d+)?", base):
        _try(base.replace(",", "."))
    if neg and out:
        out = [-d for d in out]
    return out


def loose_number(raw: str):
    c = number_candidates(raw)
    return c[0] if c else None


def quantile(sorted_vals, p):
    n = len(sorted_vals)
    if n == 0:
        return None
    if n == 1:
        return sorted_vals[0]
    pos = (n - 1) * p
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


def _close(a, b, rel=1e-6, abs_tol=1e-8):
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return False
    if math.isnan(a) or math.isnan(b):
        return False
    return abs(a - b) <= max(abs_tol, rel * max(abs(a), abs(b)))


# ---------------------------------------------------------------------------
# context object
# ---------------------------------------------------------------------------

class Ctx:
    def __init__(self, input_dir, output_dir, work_dir):
        self.input_dir = Path(input_dir)
        self.output_dir = Path(output_dir)
        self.work_dir = Path(work_dir)
        self.errors = []
        self.result = None
        self.qr = None
        self.log = None
        self.rules_doc = None
        self.faults = None
        self.prov = None
        self.case = None
        self.case_path = None
        self._csv_cache = {}
        self._load()

    def _load_json(self, path: Path, label):
        if not path.is_file():
            self.errors.append(f"{label} missing: {path.name}")
            return None
        try:
            return _load_json_strict(path)
        except Exception as exc:
            self.errors.append(f"{label} unreadable: {type(exc).__name__}: {exc}")
            return None

    def _load(self):
        self.result = self._load_json(self.output_dir / "result.json", "result.json")
        self.qr = self._load_json(self.output_dir / "quality_report.json", "quality_report.json")
        self.log = self._load_json(self.output_dir / "cleaning_log.json", "cleaning_log.json")
        self.rules_doc = self._load_json(self.output_dir / "rules_applied.json", "rules_applied.json")
        self.faults = self._load_json(self.output_dir / "faults_detected.json", "faults_detected.json")
        if (self.output_dir / "provenance.json").is_file():
            try:
                self.prov = _load_json_strict(self.output_dir / "provenance.json")
            except Exception:
                self.prov = None
        # locate case.json (also accept nested)
        cands = [self.input_dir / "case.json"]
        if self.input_dir.is_dir():
            cands += sorted(self.input_dir.glob("**/case.json"))
        for c in cands:
            if c.is_file():
                self.case_path = c
                try:
                    self.case = _load_json_strict(c)
                except Exception as exc:
                    self.errors.append(f"case.json unreadable: {type(exc).__name__}: {exc}")
                break
        if isinstance(self.case, dict):
            self.case_id = self.case.get("case_id")
        else:
            self.case_id = None

    def read_csv(self, name):
        if name not in self._csv_cache:
            p = self.output_dir / name
            if not p.is_file():
                self._csv_cache[name] = (None, None, "missing file")
            else:
                try:
                    with open(p, "r", encoding="utf-8", newline="") as fh:
                        rows = list(csv.reader(fh))
                    if not rows:
                        self._csv_cache[name] = ([], [], None)
                    else:
                        self._csv_cache[name] = (rows[0], rows[1:], None)
                except Exception as exc:
                    self._csv_cache[name] = (None, None, f"{type(exc).__name__}: {exc}")
        return self._csv_cache[name]


# ---------------------------------------------------------------------------
# individual checks
# ---------------------------------------------------------------------------

def check_v01_result_json(ctx):
    r = ctx.result
    if not isinstance(r, dict):
        return False, f"result.json not a JSON object ({'; '.join(ctx.errors[:2])})"
    need = ["case_id", "status", "generated_at", "tool", "summary", "sources", "rules", "changes",
            "anomalies", "uncertainty", "limitations"]
    missing = [k for k in need if k not in r]
    if missing:
        return False, f"result.json missing keys: {missing}"
    if r.get("status") not in ("complete", "partial", "failed"):
        return False, f"invalid status: {r.get('status')!r}"
    return True, f"status={r['status']}, keys={len(r)}, tool={r.get('tool', {}).get('name')} v{r.get('tool', {}).get('version')}"


def check_v02_case_id(ctx):
    r = ctx.result or {}
    cid_out = r.get("case_id")
    if ctx.case is None:
        if isinstance(cid_out, str) and cid_out:
            return True, f"case.json absent; non-empty case_id present: {cid_out!r}"
        return False, "case.json absent and result.case_id empty"
    cid_in = ctx.case_id
    if not isinstance(cid_in, str) or not cid_in:
        return True, "case.json has no case_id; nothing to compare"
    if cid_out != cid_in:
        return False, f"case_id mismatch: result={cid_out!r} vs case.json={cid_in!r}"
    bad = []
    for label, doc in (("quality_report.json", ctx.qr), ("cleaning_log.json", ctx.log),
                       ("rules_applied.json", ctx.rules_doc)):
        if isinstance(doc, dict) and doc.get("case_id") != cid_in:
            bad.append(f"{label}={doc.get('case_id')!r}")
    if bad:
        return False, "case_id differs in " + ", ".join(bad)
    return True, f"case_id verbatim: {cid_in!r}"


def check_v03_originals(ctx):
    if not ctx.input_dir.is_dir():
        return False, f"input dir missing: {ctx.input_dir}"
    src = ctx.output_dir / "original"
    if not src.is_dir():
        return False, "output/original/ snapshot directory missing"
    problems = []
    n = 0
    for p in sorted(ctx.input_dir.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        rel = p.relative_to(ctx.input_dir)
        n += 1
        snap = src / rel
        if not snap.is_file():
            problems.append(f"not snapshotted: {rel}")
            continue
        h_in, h_snap = _sha256(p), _sha256(snap)
        if h_in != h_snap:
            problems.append(f"hash differs from snapshot (source modified?): {rel}")
    if n == 0:
        return False, "no input files found to compare"
    # provenance input hashes must agree with the input files as they are now
    if isinstance(ctx.prov, dict) and isinstance(ctx.prov.get("input_hashes"), dict):
        for rel, h in ctx.prov["input_hashes"].items():
            p = ctx.input_dir / rel
            if p.is_file() and _sha256(p) != h:
                problems.append(f"provenance hash stale for {rel}")
    if problems:
        return False, "; ".join(problems[:5]) + (f" (+{len(problems)-5} more)" if len(problems) > 5 else "")
    return True, f"{n} source file(s) byte-identical to snapshots in original/"


def check_v04_deliverables(ctx):
    r = ctx.result or {}
    dl = r.get("deliverables")
    if not isinstance(dl, dict):
        return False, "result.json has no deliverables map"
    problems = []
    checked = 0
    for key, val in dl.items():
        items = val if isinstance(val, list) else [val]
        for it in items:
            if not isinstance(it, str) or not it or it in ("", "original/"):
                continue
            if key == "verification":
                continue  # written after this check runs
            target = ctx.output_dir / it
            checked += 1
            if not target.exists():
                problems.append(f"{key}: {it} missing")
    # required top-level files
    for name in ["result.json", "quality_report.json", "quality_report.md", "cleaning_log.json",
                 "rules_applied.json", "faults_detected.json", "provenance.json"]:
        if not (ctx.output_dir / name).is_file():
            problems.append(f"required file missing: {name}")
    if problems:
        return False, "; ".join(problems[:6])
    return True, f"{checked} deliverable reference(s) resolve; required report files present"


def _table_entries(ctx):
    """Return list of dicts describing each cleaned table from result + quality_report."""
    out = []
    r = ctx.result or {}
    qr = ctx.qr or {}
    q_inputs = {i.get("output"): i for i in (qr.get("inputs") or []) if isinstance(i, dict)}
    seen = set()
    for t in (r.get("cleaned_tables") or []):
        if not isinstance(t, dict):
            continue
        out.append(t)
        seen.add(t.get("output"))
    # tables present in quality_report but missing from result
    for name, i in q_inputs.items():
        if name and name not in seen:
            out.append({"table": i.get("table"), "source": i.get("source"), "output": name,
                        "rows_in": i.get("rows_in"), "rows_out": i.get("rows_out"),
                        "rows_removed": i.get("rows_removed"), "columns_count": i.get("columns")})
    return out


def check_v05_csv_parse(ctx):
    tables = _table_entries(ctx)
    if not tables and (ctx.result or {}).get("status") == "failed":
        return True, "pipeline honestly reported failed with no cleaned table"
    if not tables:
        return False, "result.json lists no cleaned_tables"
    problems = []
    total_rows = 0
    for t in tables:
        name = t.get("output")
        header, data, err = ctx.read_csv(name)
        if err:
            problems.append(f"{name}: {err}")
            continue
        if not header or not any(h.strip() for h in header):
            problems.append(f"{name}: empty header")
            continue
        if len(set(h.strip().lower() for h in header)) != len(header):
            problems.append(f"{name}: duplicate column names after cleaning")
        empties = [i for i, h in enumerate(header) if not h.strip()]
        if empties:
            problems.append(f"{name}: unnamed columns at {empties[:4]}")
        widths = {}
        for r_i, row in enumerate(data):
            if len(row) != len(header):
                widths.setdefault(len(row), r_i)
        if widths:
            problems.append(f"{name}: row width(s) {list(widths)[:3]} != header {len(header)}")
        total_rows += len(data)
    if problems:
        return False, "; ".join(problems[:5])
    return True, f"{len(tables)} cleaned table(s) parse as UTF-8 CSV, {total_rows} data row(s), rectangular"


def check_v06_row_accounting(ctx):
    r = ctx.result or {}
    qr = ctx.qr or {}
    log = ctx.log or {}
    if not isinstance(qr, dict) or not isinstance(qr.get("inputs"), list):
        return False, "quality_report.json has no inputs list"
    removed_log = log.get("removed_rows") or []
    problems = []
    table_entries = _table_entries(ctx)
    output_names = [t.get("output") for t in table_entries]
    if len(output_names) != len(set(output_names)):
        problems.append("duplicate cleaned output paths; one table may overwrite another")
    for t in table_entries:
        name = t.get("output")
        header, data, err = ctx.read_csv(name)
        if err:
            problems.append(f"{name}: {err}")
            continue
        n_out = len(data)
        q_in = next((i for i in qr["inputs"] if i.get("output") == name), None)
        if q_in is None:
            problems.append(f"{name}: absent from quality_report.inputs")
            continue
        if t.get("rows_out") != n_out:
            problems.append(f"{name}: result rows_out={t.get('rows_out')} vs file={n_out}")
        if q_in.get("rows_out") != n_out:
            problems.append(f"{name}: report rows_out={q_in.get('rows_out')} vs file={n_out}")
        if q_in.get("columns") != len(header):
            problems.append(f"{name}: report columns={q_in.get('columns')} vs header={len(header)}")
        if not isinstance(q_in.get("rows_in"), int) or q_in["rows_in"] - n_out != q_in.get("rows_removed"):
            problems.append(f"{name}: rows_in({q_in.get('rows_in')}) - rows_out({n_out}) != rows_removed({q_in.get('rows_removed')})")
        n_log_rm = sum(1 for d in removed_log if d.get("table") == q_in.get("table"))
        if n_log_rm != q_in.get("rows_removed"):
            problems.append(f"{name}: removed_rows logged={n_log_rm} vs report={q_in.get('rows_removed')}")
        tot = q_in.get("totals") or {}
        for k in ("missing", "not_detected", "below_lod", "numeric", "other", "changed_cells"):
            if k in tot:
                ssum = sum(f.get(k, 0) for f in (qr.get("fields") or []) if f.get("output_file") == name)
                if ssum != tot[k]:
                    problems.append(f"{name}: totals.{k}={tot[k]} != sum(fields)={ssum}")
    if problems:
        return False, "; ".join(problems[:6])
    return True, "rows_in = rows_out + rows_removed holds for every table; removed rows match cleaning_log; field totals add up"


def check_v07_field_quality(ctx):
    qr = ctx.qr or {}
    fields = qr.get("fields") or []
    tables = _table_entries(ctx)
    if not tables and (ctx.result or {}).get("status") == "failed":
        return True, "no cleaned tables (pipeline reported failed honestly); field-quality check vacuous"
    if not fields:
        return False, "quality_report.json has no fields"
    problems = []
    checked = 0
    for t in _table_entries(ctx):
        name = t.get("output")
        header, data, err = ctx.read_csv(name)
        if err:
            problems.append(f"{name}: {err}")
            continue
        by_col = {}
        for f in fields:
            if f.get("output_file") == name:
                by_col.setdefault(f.get("column"), f)
        if len(by_col) != len(header):
            problems.append(f"{name}: {len(by_col)} field records vs {len(header)} columns")
        for i, col in enumerate(header):
            f = by_col.get(col)
            if not f:
                problems.append(f"{name}: no quality record for column {col!r}")
                continue
            cnt = {"missing": 0, "not_detected": 0, "below_lod": 0, "numeric": 0, "date": 0, "other": 0}
            for row in data:
                cnt[classify_cell(row[i] if i < len(row) else "")] += 1
            for k in ("missing", "not_detected", "below_lod", "numeric", "other"):
                if f.get(k) != cnt[k]:
                    problems.append(f"{name}.{col}: {k} report={f.get(k)} recomputed={cnt[k]}")
            if f.get("rows") != len(data):
                problems.append(f"{name}.{col}: rows={f.get('rows')} vs file={len(data)}")
            accounted = sum(cnt.values())
            if accounted != len(data):
                problems.append(f"{name}.{col}: classified {accounted} != {len(data)}")
            checked += 1
    if problems:
        return False, "; ".join(problems[:6]) + (f" (+{len(problems)-6} more)" if len(problems) > 6 else "")
    return True, f"{checked} field record(s) match independent re-classification of the written CSV"


def check_v08_descriptive(ctx):
    qr = ctx.qr or {}
    problems = []
    checked = 0
    for t in _table_entries(ctx):
        name = t.get("output")
        header, data, err = ctx.read_csv(name)
        if err:
            problems.append(f"{name}: {err}")
            continue
        idx = {h: i for i, h in enumerate(header)}
        for f in (qr.get("fields") or []):
            if f.get("output_file") != name:
                continue
            i = idx.get(f.get("column"))
            if i is None:
                continue
            vals = []
            for row in data:
                cell = row[i] if i < len(row) else ""
                if classify_cell(cell) == "numeric":
                    try:
                        vals.append(float(Decimal(cell.strip())))
                    except (InvalidOperation, ValueError):
                        pass
            desc = f.get("descriptive") or {}
            if not vals or not desc:
                continue
            sv = sorted(vals)
            exp = {
                "min": sv[0], "max": sv[-1], "mean": sum(vals) / len(vals),
                "median": quantile(sv, 0.5), "n_numeric": len(vals),
            }
            if len(vals) >= 2:
                mean = sum(vals) / len(vals)
                exp["sd"] = math.sqrt(sum((x - mean) ** 2 for x in vals) / (len(vals) - 1))
            for k, ev in exp.items():
                rv = desc.get(k)
                if rv is None:
                    problems.append(f"{name}.{f.get('column')}: descriptive.{k} missing")
                elif k == "n_numeric":
                    if rv != ev:
                        problems.append(f"{name}.{f.get('column')}: n_numeric={rv} vs {ev}")
                elif not _close(rv, ev, rel=1e-6, abs_tol=1e-6):
                    problems.append(f"{name}.{f.get('column')}: {k} report={rv} recomputed={ev:.10g}")
            if "sd" in desc and desc["sd"] is None and len(vals) >= 2:
                problems.append(f"{name}.{f.get('column')}: sd missing")
            checked += 1
    if problems:
        return False, "; ".join(problems[:6]) + (f" (+{len(problems)-6} more)" if len(problems) > 6 else "")
    return True, f"descriptive statistics recomputed from file for {checked} field(s) within 1e-6"


def check_v09_traceability(ctx):
    log = ctx.log or {}
    rd = ctx.rules_doc or {}
    rules = rd.get("rules") if isinstance(rd, dict) else None
    if not isinstance(rules, list):
        return False, "rules_applied.json has no rules list"
    if not isinstance(log, dict) or not isinstance(log.get("changes"), list):
        return False, "cleaning_log.json has no changes list"
    rule_ids = {r.get("rule_id") for r in rules if isinstance(r, dict)}
    problems = []
    for c in log["changes"]:
        if not c.get("kinds"):
            problems.append(f"{c.get('change_id')}: no kinds")
        rids = c.get("rule_ids") or []
        if not rids:
            problems.append(f"{c.get('change_id')}: no rule_ids")
        for rid in rids:
            if rid not in rule_ids:
                problems.append(f"{c.get('change_id')}: unknown rule {rid}")
    for f in (log.get("flags") or []):
        if f.get("rule_id") not in rule_ids:
            problems.append(f"{f.get('flag_id')}: unknown rule {f.get('rule_id')}")
        if not f.get("kind"):
            problems.append(f"{f.get('flag_id')}: empty kind")
    for d in (log.get("removed_rows") or []):
        if d.get("rule_id") not in rule_ids:
            problems.append(f"{d.get('removed_id')}: unknown rule {d.get('rule_id')}")
    for e in (log.get("file_events") or []):
        for rid in (e.get("rule_ids") or []):
            if rid not in rule_ids:
                problems.append(f"{e.get('event_id')}: unknown rule {rid}")
    for r in rules:
        if not r.get("code") or not r.get("rule_id"):
            problems.append(f"malformed rule: {r.get('rule_id')}")
    # rules in result.json must mirror rules_applied.json
    res_rules = (ctx.result or {}).get("rules")
    if isinstance(res_rules, list):
        if [r.get("rule_id") for r in res_rules if isinstance(r, dict)] != [r.get("rule_id") for r in rules]:
            problems.append("result.rules rule_id list differs from rules_applied.json")
    if problems:
        return False, "; ".join(problems[:6]) + (f" (+{len(problems)-6} more)" if len(problems) > 6 else "")
    return True, (f"{len(log['changes'])} change(s), {len(log.get('flags') or [])} flag(s), "
                  f"{len(log.get('removed_rows') or [])} removed row(s), {len(log.get('file_events') or [])} event(s) all cite known rules")


def check_v10_rule_counts(ctx):
    log = ctx.log or {}
    rd = ctx.rules_doc or {}
    rules = rd.get("rules") or []
    from collections import Counter
    counts = Counter()
    for c in (log.get("changes") or []):
        for rid in set(c.get("rule_ids") or []):
            counts[rid] += 1
    for f in (log.get("flags") or []):
        counts[f.get("rule_id")] += 1
    for d in (log.get("removed_rows") or []):
        counts[d.get("rule_id")] += 1
    for e in (log.get("file_events") or []):
        for rid in set(e.get("rule_ids") or []):
            counts[rid] += 1
    problems = []
    for r in rules:
        rid = r.get("rule_id")
        # a rule may be cited several times inside one change's kinds list; changes carry rule_ids per kind
        exp = r.get("count")
        if exp != counts.get(rid, 0):
            problems.append(f"{rid}({r.get('code')}): rules_applied count={exp} vs log recompute={counts.get(rid, 0)}")
    if problems:
        return False, "; ".join(problems[:6]) + (f" (+{len(problems)-6} more)" if len(problems) > 6 else "")
    return True, f"counts of {len(rules)} rule(s) agree with log recomputation"


def check_v11_result_summary(ctx):
    r = ctx.result or {}
    qr = ctx.qr or {}
    log = ctx.log or {}
    problems = []
    tot = qr.get("totals") if isinstance(qr.get("totals"), dict) else {}
    summ = r.get("summary") or {}
    if not _table_entries(ctx) and r.get("status") == "failed":
        # honest failure: every summary count must be zero and the log empty
        for k in ("tables", "rows_in", "rows_out", "cells_changed", "missing_cells", "not_detected_cells",
                  "below_lod_cells", "outliers_flagged", "duplicates_removed", "unit_conversions",
                  "dates_normalised", "rules"):
            if summ.get(k) not in (0, None):
                problems.append(f"failed run but summary.{k}={summ.get(k)}")
        for k, arr in (("changes", log.get("changes")), ("flags", log.get("flags")),
                       ("removed_rows", log.get("removed_rows"))):
            if arr:
                problems.append(f"failed run but cleaning_log.{k} has {len(arr)} entries")
        if problems:
            return False, "; ".join(problems[:6])
        return True, "failed run with zeroed counts and empty change log (consistent)"
    pairs = [
        ("rows_in", tot.get("rows_in", 0)), ("rows_out", tot.get("rows_out", 0)),
        ("missing_cells", tot.get("missing", 0)), ("not_detected_cells", tot.get("not_detected", 0)),
        ("below_lod_cells", tot.get("below_lod", 0)), ("outliers_flagged", tot.get("outliers_flagged", 0)),
        ("duplicates_removed", tot.get("duplicates_removed", 0)), ("unit_conversions", tot.get("unit_conversions", 0)),
        ("dates_normalised", tot.get("dates_normalised", 0)), ("cells_changed", tot.get("changed_cells", 0)),
        ("rules", tot.get("rule_count", 0)), ("tables", tot.get("tables", 0)),
    ]
    for k, v in pairs:
        if summ.get(k) != v:
            problems.append(f"summary.{k}={summ.get(k)} vs quality totals={v}")
    cl = r.get("cleaning_log") or {}
    for k, arr in (("changes", log.get("changes")), ("flags", log.get("flags")),
                   ("removed_rows", log.get("removed_rows")), ("file_events", log.get("file_events"))):
        if cl.get(k) != len(arr or []):
            problems.append(f"result.cleaning_log.{k}={cl.get(k)} vs log={len(arr or [])}")
    if summ.get("text") and not isinstance(summ.get("text"), str):
        problems.append("summary.text not a string")
    rcl = r.get("change_log")
    if isinstance(rcl, list) and isinstance(log.get("changes"), list):
        n = min(len(rcl), len(log["changes"]))
        for i in range(n):
            if rcl[i].get("change_id") != log["changes"][i].get("change_id"):
                problems.append(f"result.change_log[{i}] id mismatch")
                break
        if r.get("change_log_truncated") != (len(log["changes"]) > len(rcl)):
            problems.append("change_log_truncated flag inconsistent")
    if problems:
        return False, "; ".join(problems[:6])
    return True, "result.json summary counts equal quality_report totals and cleaning_log lengths"


def check_v12_no_imputation(ctx):
    r = ctx.result or {}
    log = ctx.log or {}
    problems = []
    # 1. policy declaration
    miss = r.get("missing") or {}
    if miss.get("imputed_cells", 0) != 0:
        problems.append(f"result.missing.imputed_cells={miss.get('imputed_cells')} (must be 0)")
    # 2. cleaned cells: missing must be empty string; ND must be exactly "ND"; <LOD must start with "<"
    for t in _table_entries(ctx):
        name = t.get("output")
        header, data, err = ctx.read_csv(name)
        if err:
            problems.append(f"{name}: {err}")
            continue
        for r_i, row in enumerate(data):
            for c_i, cell in enumerate(row):
                if cell != cell.strip() and cell.strip() == "":
                    problems.append(f"{name} row {r_i+1} col {c_i+1}: whitespace-only missing cell")
                low = cell.strip().lower()
                if low in ("nd", "n/d", "n.d.", "n.d", "not detected", "未检出", "bdl") and cell.strip() != "ND":
                    problems.append(f"{name} row {r_i+1} col {c_i+1}: non-canonical ND token {cell!r}")
                if re.match(r"^(nan|inf|-inf|\+inf|none|null|na|n/a)$", low):
                    problems.append(f"{name} row {r_i+1} col {c_i+1}: forbidden placeholder {cell!r}")
    # 3. change records that blank a cell must carry a missing-class kind; no fill/impute kinds
    missing_kinds = {"MISSING_TOKEN", "SENTINEL_MISSING", "INVALID_NONNUMERIC"}
    for c in (log.get("changes") or []):
        kinds = set(c.get("kinds") or [])
        if any("IMPUT" in k or "FILL" in k or "INTERPOLAT" in k for k in kinds):
            problems.append(f"{c.get('change_id')}: imputation-like kind {sorted(kinds)}")
        if c.get("cleaned_value") == "" and _s(c.get("raw_value")) != "":
            if not (kinds & missing_kinds):
                problems.append(f"{c.get('change_id')}: blanked non-empty raw without missing-class kind ({sorted(kinds)})")
        if "NOT_DETECTED_KEEP" in kinds and c.get("cleaned_value") != "ND":
            problems.append(f"{c.get('change_id')}: NOT_DETECTED_KEEP but value={c.get('cleaned_value')!r}")
        if "BELOW_LOD_KEEP" in kinds and not _s(c.get("cleaned_value")).startswith(("<", "≤")):
            problems.append(f"{c.get('change_id')}: BELOW_LOD_KEEP but value={c.get('cleaned_value')!r}")
    if problems:
        return False, "; ".join(problems[:6]) + (f" (+{len(problems)-6} more)" if len(problems) > 6 else "")
    return True, "imputed_cells=0; missing cells are empty; ND and <LOD preserved as tokens; no fill/impute records"


def _reference_unit_factors():
    return [
        ({"g/L": Decimal("1000"), "mg/L": Decimal("1"), "ug/L": Decimal("0.001"),
          "ng/L": Decimal("1E-6"), "kg/m3": Decimal("1000"), "g/m3": Decimal("1"),
          "mg/m3": Decimal("0.001"), "ug/m3": Decimal("1E-6"),
          "mg/mL": Decimal("1000"), "ug/mL": Decimal("1")}, "mg/L"),
        ({"mg/kg": Decimal("1"), "ug/kg": Decimal("0.001"), "ng/kg": Decimal("1E-6"),
          "g/kg": Decimal("1000"), "g/100g": Decimal("10000"), "ppm": Decimal("1"),
          "ppb": Decimal("0.001")}, "mg/kg"),
        ({"1": Decimal("1"), "%": Decimal("0.01"), "permille": Decimal("0.001")}, "1"),
    ]


def _reference_unit_key(unit):
    t = unicodedata.normalize("NFKC", _s(unit)).strip().replace("μ", "u").replace("µ", "u")
    aliases = {"%": "%", "percent": "%", "mg/l": "mg/L", "g/l": "g/L", "ug/l": "ug/L",
               "ng/l": "ng/L", "mg/ml": "mg/mL", "ug/ml": "ug/mL", "kg/m3": "kg/m3",
               "g/m3": "g/m3", "mg/m3": "mg/m3", "ug/m3": "ug/m3", "mg/kg": "mg/kg",
               "ug/kg": "ug/kg", "ng/kg": "ng/kg", "g/kg": "g/kg", "g/100g": "g/100g",
               "ppm": "ppm", "ppb": "ppb", "1": "1", "permille": "permille"}
    return aliases.get(t.lower())


def _reference_convert(raw, from_unit, to_unit):
    fu, tu = _reference_unit_key(from_unit), _reference_unit_key(to_unit)
    if fu is None or tu is None:
        return None
    for table, _base in _reference_unit_factors():
        if fu in table and tu in table:
            return raw * table[fu] / table[tu]
        if (fu in table) != (tu in table):
            return "incompatible"
    return None


def _logged_numeric_parts(text):
    t = unicodedata.normalize("NFKC", _s(text)).strip()
    t = re.sub(r"^[<＜≤~≈∼约]\s*=?\s*", "", t)
    m = re.fullmatch(r"(.+?)(?:\s+([A-Za-zµμ°%‰][A-Za-z0-9µμ°%‰/·\^⁰¹²³⁴⁵⁶⁷⁸⁹⁻−\.\-]{0,20}))?", t)
    return (m.group(1).strip(), m.group(2)) if m else (t, None)


def check_v13_unit_arithmetic(ctx):
    log = ctx.log or {}
    temp_units = {"°C", "K", "°F", "C", "F"}
    problems = []
    checked = unchecked = 0
    table_cache = {t.get("table"): (t.get("output"), ctx.read_csv(t.get("output"))) for t in _table_entries(ctx)}
    for c in (log.get("changes") or []):
        kinds = c.get("kinds") or []
        if "UNIT_CONVERT" not in kinds:
            continue
        det = c.get("detail") or {}
        raw_core, raw_inline = _logged_numeric_parts(c.get("raw_value"))
        actual_cleaned = c.get("cleaned_value")
        if c.get("output_row") is not None:
            cached = table_cache.get(c.get("table"))
            if cached is None:
                problems.append(f"{c.get('change_id')}: table not found for written-cell verification")
                continue
            _name, (header, data, err) = cached
            row_index = c.get("output_row")
            if err or not isinstance(row_index, int) or not (0 <= row_index < len(data)) or c.get("column") not in header:
                problems.append(f"{c.get('change_id')}: cannot locate actual cleaned cell")
                continue
            actual_cleaned = data[row_index][header.index(c.get("column"))]
        cleaned_core, _clean_inline = _logged_numeric_parts(actual_cleaned)
        cands = number_candidates(raw_core)
        try:
            cleaned_num = Decimal(cleaned_core)
        except (InvalidOperation, ValueError):
            problems.append(f"{c.get('change_id')}: cleaned value not numeric: {c.get('cleaned_value')!r}")
            continue
        if not cleaned_num.is_finite():
            problems.append(f"{c.get('change_id')}: non-finite cleaned value")
            continue
        fu = det.get("inline_unit") or det.get("unit_hint") or raw_inline or det.get("from_unit") or det.get("from") or det.get("row_unit_raw")
        tu = det.get("to_unit") or det.get("to")
        factor = det.get("factor")
        expected_list = []
        references = [_reference_convert(raw_num, fu, tu) for raw_num in cands]
        if any(x == "incompatible" for x in references):
            problems.append(f"{c.get('change_id')}: incompatible dimensions {fu!r} -> {tu!r}")
            continue
        expected_list = [x for x in references if x is not None]
        if not expected_list and factor is not None:
            try:
                fdec = Decimal(_s(factor))
                expected_list = [raw_num * fdec for raw_num in cands]
            except (InvalidOperation, ValueError):
                expected_list = []
        if not expected_list and fu in temp_units and tu in temp_units:
            sfu = {"C": "°C", "F": "°F"}.get(fu, fu)
            stu = {"C": "°C", "F": "°F"}.get(tu, tu)
            for raw_num in cands:
                if sfu == "K":
                    cel = raw_num - Decimal("273.15")
                elif sfu == "°C":
                    cel = raw_num
                else:
                    cel = (raw_num - Decimal("32")) * Decimal(5) / Decimal(9)
                if stu == "K":
                    expected_list.append(cel + Decimal("273.15"))
                elif stu == "°C":
                    expected_list.append(cel)
                else:
                    expected_list.append(cel * Decimal(9) / Decimal(5) + Decimal("32"))
        if not expected_list:
            problems.append(f"{c.get('change_id')}: UNIT_CONVERT without usable factor/formula in detail")
            continue
        ok = False
        for expected in expected_list:
            tol = max(abs(expected) * Decimal("1e-9"), Decimal("1e-6"))
            if abs(cleaned_num - expected) <= tol:
                ok = True
                break
        if not ok:
            problems.append(f"{c.get('change_id')}: {c.get('raw_value')} x {factor} = {expected_list[0]}, got {cleaned_num}")
        else:
            checked += 1
    if problems:
        return False, "; ".join(problems[:6]) + (f" (+{len(problems)-6} more)" if len(problems) > 6 else "")
    return True, f"{checked} unit conversion(s) independently recomputed from dimensional references or explicit formulas"


def check_v14_dates(ctx):
    log = ctx.log or {}
    qr = ctx.qr or {}
    problems = []
    n = 0
    for c in (log.get("changes") or []):
        if "DATE_ISO" in (c.get("kinds") or []):
            n += 1
            v = _s(c.get("cleaned_value")).strip()
            if not ISO_DATE_RE.match(v):
                problems.append(f"{c.get('change_id')}: non-ISO date {v!r}")
            else:
                try:
                    datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))
                except ValueError:
                    problems.append(f"{c.get('change_id')}: impossible calendar date/time {v!r}")
    # every cell classified as "date" in the report should be ISO, except the ones the
    # pipeline explicitly flagged as ambiguous / unparseable (those legitimately stay raw)
    ambig = {}
    for f in (log.get("flags") or []):
        if f.get("kind") == "DATE_AMBIGUOUS":
            key = (f.get("table"), f.get("column"))
            ambig[key] = ambig.get(key, 0) + 1
    for t in _table_entries(ctx):
        name = t.get("output")
        header, data, err = ctx.read_csv(name)
        if err:
            continue
        label = t.get("table")
        date_cols = {f.get("column") for f in (qr.get("fields") or [])
                     if f.get("output_file") == name and f.get("date", 0) > 0}
        for i, col in enumerate(header):
            if col not in date_cols:
                continue
            non_iso = 0
            sample_bad = None
            for row in data:
                if i < len(row) and classify_cell(row[i]) == "date":
                    if not ISO_DATE_RE.match(row[i].strip()):
                        non_iso += 1
                        sample_bad = row[i]
                    else:
                        try:
                            datetime.datetime.fromisoformat(row[i].strip().replace("Z", "+00:00"))
                        except ValueError:
                            problems.append(f"{name}.{col}: impossible calendar date/time {row[i]!r}")
            allowed = ambig.get((label, col), 0)
            if non_iso > allowed:
                problems.append(f"{name}.{col}: {non_iso} non-ISO date cell(s) but only {allowed} DATE_AMBIGUOUS flag(s); e.g. {sample_bad!r}")
    if problems:
        return False, "; ".join(problems[:6])
    return True, (f"{n} DATE_ISO change(s); every date-typed output cell is ISO-8601 or carries a DATE_AMBIGUOUS flag"
                  + (f" ({sum(ambig.values())} flagged ambiguous)" if ambig else ""))


def _extract_contract_names(case_json):
    names = []
    key_tokens = {"output_contract", "outputcontract", "output_contracts", "output_fields",
                  "outputfields", "required_output_fields", "required_outputfields", "required_fields",
                  "outputspec", "output_schema", "输出契约", "输出字段"}

    def norm(k):
        return re.sub(r"[\s_\-]+", "", str(k)).lower()

    nt = {norm(k) for k in key_tokens}
    found = []

    def walk(obj, depth):
        if depth > 6:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                if norm(k) in nt and isinstance(v, (dict, list)):
                    found.append(v)
                walk(v, depth + 1)
        elif isinstance(obj, list):
            for x in obj:
                walk(x, depth + 1)

    walk(case_json, 0)
    if not found:
        return names
    v = found[0]
    if isinstance(v, dict):
        for k in ("fields", "required", "properties", "items", "result", "required_fields", "schema"):
            if k in v and isinstance(v[k], (dict, list)):
                v = v[k]
                break
    ok_name = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\-]{0,64}$")
    if isinstance(v, dict):
        for k in v:
            if str(k).lower() in ("description", "notes", "note", "version", "type", "title", "$schema", "spec"):
                continue
            kk = str(k).strip().strip("`'\"“”")
            if ok_name.match(kk):
                names.append(kk)
    elif isinstance(v, list):
        for it in v:
            if isinstance(it, str):
                kk = it.strip().strip("`'\"“”")
                if ok_name.match(kk):
                    names.append(kk)
            elif isinstance(it, dict):
                for nk in ("name", "field", "key", "id", "字段", "名称"):
                    if nk in it and isinstance(it[nk], str) and ok_name.match(it[nk].strip()):
                        names.append(it[nk].strip())
                        break
    return names


def _extract_contract_spec_map(case_json):
    found = []
    tokens = {"outputcontract", "outputcontracts", "outputfields", "requiredoutputfields", "outputschema", "输出契约", "输出字段"}
    def norm(k):
        return re.sub(r"[\s_\-]+", "", str(k)).lower()
    wanted = {norm(x) for x in tokens}
    def walk(obj, depth=0):
        if depth > 6 or found:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                if norm(k) in wanted and isinstance(v, (dict, list)):
                    found.append(v); return
                walk(v, depth + 1)
        elif isinstance(obj, list):
            for item in obj:
                walk(item, depth + 1)
    walk(case_json)
    if not found:
        return {}
    value = found[0]
    if isinstance(value, dict):
        for key in ("fields", "properties", "required", "items", "result", "schema"):
            if isinstance(value.get(key), (dict, list)):
                value = value[key]; break
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    out = {}
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                out[item] = None
            elif isinstance(item, dict):
                for key in ("name", "field", "key", "id", "字段", "名称"):
                    if isinstance(item.get(key), str):
                        out[item[key]] = item; break
    return out


def _contract_type_matches(value, spec):
    if not isinstance(spec, dict):
        return True
    expected = spec.get("type")
    if isinstance(expected, str):
        expected = [expected]
    if not isinstance(expected, list):
        return True
    def one(kind):
        return {"object": lambda: isinstance(value, dict), "array": lambda: isinstance(value, list),
                "string": lambda: isinstance(value, str),
                "integer": lambda: isinstance(value, int) and not isinstance(value, bool),
                "number": lambda: isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value),
                "boolean": lambda: isinstance(value, bool), "null": lambda: value is None}.get(str(kind).lower(), lambda: True)()
    return any(one(kind) for kind in expected)


def check_v15_contract(ctx):
    r = ctx.result or {}
    if not isinstance(ctx.case, dict):
        return True, "case.json absent; output_contract coverage not applicable"
    names = _extract_contract_names(ctx.case)
    if not names:
        return True, "case.json declares no output_contract; nothing to check"
    missing = [n for n in names if n not in r]
    problems = []
    specs = _extract_contract_spec_map(ctx.case)
    for n in names:
        if n in r and not _contract_type_matches(r[n], specs.get(n)):
            expected = specs.get(n, {}).get("type") if isinstance(specs.get(n), dict) else None
            problems.append(f"contract field {n!r} has wrong JSON type; expected {expected}")
    if missing:
        problems.append(f"missing top-level field(s): {missing}")
    unp = []
    for n in names:
        v = r.get(n)
        if isinstance(v, dict) and v.get("_status") == "not_produced":
            unp.append(n)
    if unp and r.get("status") == "complete":
        problems.append(f"unmapped contract field(s) {unp} but status=complete")
    cov = r.get("contract_coverage")
    if isinstance(cov, dict):
        for n in names:
            if n not in cov:
                problems.append(f"contract_coverage lacks {n}")
    if problems:
        return False, "; ".join(problems[:6])
    return True, (f"{len(names)} contract field(s) present at top level of result.json"
                  + (f"; {len(unp)} honestly marked not_produced (status={r.get('status')})" if unp else ""))


def check_v16_status_honesty(ctx):
    r = ctx.result or {}
    status = r.get("status")
    problems = []
    if r.get("summary", {}).get("verification_passed") is False and status == "complete":
        problems.append("verification_passed=false but status=complete")
    qr_for_status = ctx.qr or {}
    if status == "complete" and any((f.get("replacement_chars") or 0) > 0 for f in qr_for_status.get("file_evidence", [])):
        problems.append("lossy decode replacement characters require partial status")
    structural = [e for e in (ctx.log or {}).get("file_events", [])
                  if e.get("kind") in ("RAGGED_EXTRA_COLUMN", "RAGGED_TRUNCATE")
                  or (e.get("kind") == "ARTIFACT_DROPPED" and isinstance(e.get("detail"), dict) and e["detail"].get("error"))]
    if status == "complete" and structural:
        problems.append("structural parse/preservation events require partial status")
    if status == "failed" and r.get("cleaned_tables"):
        problems.append("status=failed but cleaned_tables present")
    qr = ctx.qr or {}
    cons = qr.get("consistency") or {}
    if cons.get("report_matches_output") is False:
        problems.append("quality_report consistency flag false")
    if cons.get("mismatches"):
        problems.append(f"quality_report lists {len(cons['mismatches'])} mismatches")
    if not isinstance(r.get("status_reason"), str) or not (r.get("status_reason") or "").strip():
        problems.append("status_reason empty or absent")
    # a failed run must explain itself in uncertainty
    if status == "failed" and not (r.get("uncertainty") or r.get("uncertainties")):
        problems.append("failed status without uncertainty explanation")
    if problems:
        return False, "; ".join(problems)
    return True, f"status={status}; reason recorded; report/self-consistency flags clean"


def check_v17_evidence_block(ctx):
    r = ctx.result or {}
    problems = []
    unc = r.get("uncertainty")
    if not isinstance(unc, list):
        problems.append("result.uncertainty is not a list")
    lim = r.get("limitations")
    if not isinstance(lim, list) or not lim:
        problems.append("result.limitations missing/empty")
    src = r.get("sources")
    if not isinstance(src, list):
        problems.append("result.sources is not a list")
    else:
        if isinstance(ctx.case, dict) and not src:
            problems.append("sources empty although case.json exists")
        for s in src[:400]:
            if not isinstance(s, dict) or not s.get("path"):
                problems.append("source entry without path")
                break
            if not s.get("sha256"):
                problems.append(f"source without sha256: {s.get('path')}")
                break
    # every flag family that signals doubt must surface in uncertainty
    log = ctx.log or {}
    kinds = {f.get("kind") for f in (log.get("flags") or [])}
    text = " ".join(_s(u) for u in (unc or []))
    for k in ("UNIT_UNRESOLVED", "INVALID_NONNUMERIC", "DATE_AMBIGUOUS", "OUTLIER_IQR", "OUTLIER_MAD", "RANGE_VIOLATION"):
        if k in kinds and k.split("_")[0] not in text and k not in text:
            # lenient: ensure at least some mention of the family exists
            alias = {"UNIT_UNRESOLVED": ["单位", "UNIT_UNRESOLVED"], "INVALID_NONNUMERIC": ["非数值", "无法解析", "INVALID_NONNUMERIC"],
                     "DATE_AMBIGUOUS": ["日期", "DATE_AMBIGUOUS"], "OUTLIER_IQR": ["离群", "OUTLIER", "异常"],
                     "OUTLIER_MAD": ["离群", "OUTLIER", "异常"], "RANGE_VIOLATION": ["越界", "RANGE_VIOLATION", "异常"]}[k]
            if not any(a in text for a in alias):
                problems.append(f"flags of kind {k} exist but uncertainty does not mention them")
    if problems:
        return False, "; ".join(problems[:5])
    return True, f"sources={len(r.get('sources') or [])} with sha256; uncertainty items={len(unc or [])}; limitations={len(lim or [])}"


def check_v18_json_strict(ctx):
    bad = []
    n = 0
    for p in sorted(ctx.output_dir.rglob("*.json")):
        n += 1
        try:
            _load_json_strict(p)
        except Exception as exc:
            bad.append(f"{p.name}: {type(exc).__name__}: {exc}")
    if bad:
        return False, "; ".join(bad[:5])
    return True, f"{n} JSON file(s) parse strictly (no NaN/Infinity)"


def check_v19_aliases(ctx):
    r = ctx.result or {}
    dl = r.get("deliverables") or {}
    aliases = dl.get("cleaned_table_aliases") or []
    tables = r.get("cleaned_tables") or []
    if not aliases:
        if len(tables) > 1:
            return True, "multiple tables; no single-table aliases expected"
        return True, "no aliases declared"
    if len(tables) != 1:
        return False, f"aliases declared ({aliases}) but {len(tables)} tables present"
    primary = ctx.output_dir / tables[0].get("output", "")
    if not primary.is_file():
        return False, f"primary table missing: {primary.name}"
    problems = []
    for a in aliases:
        ap = ctx.output_dir / a
        if not ap.is_file():
            problems.append(f"alias missing: {a}")
        elif _sha256(ap) != _sha256(primary):
            problems.append(f"alias differs from primary: {a}")
    if problems:
        return False, "; ".join(problems)
    return True, f"aliases {aliases} byte-identical to {primary.name}"


def check_v20_removed_audit(ctx):
    log = ctx.log or {}
    qr = ctx.qr or {}
    removed = log.get("removed_rows") or []
    tables = {t.get("table"): t for t in _table_entries(ctx)}
    problems = []
    for d in removed:
        t = tables.get(d.get("table"))
        if not t:
            problems.append(f"{d.get('removed_id')}: table {d.get('table')!r} not in cleaned_tables")
            continue
        ri = t.get("rows_in")
        sr = d.get("source_row")
        ks = d.get("kept_source_row")
        if not isinstance(sr, int) or not isinstance(ri, int) or not (1 <= sr <= ri):
            problems.append(f"{d.get('removed_id')}: source_row {sr} outside 1..{ri}")
        reason = d.get("reason")
        if reason == "RANGE_DROPPED":
            if ks is not None:
                problems.append(f"{d.get('removed_id')}: QC drop must not claim a duplicate keeper")
            if "explicit" not in _s((d.get("detail") or {}).get("policy")):
                problems.append(f"{d.get('removed_id')}: QC drop lacks explicit policy evidence")
        else:
            if ks is None or sr == ks:
                problems.append(f"{d.get('removed_id')}: invalid/missing duplicate keeper ({sr} vs {ks})")
        if not reason:
            problems.append(f"{d.get('removed_id')}: no reason")
        if not d.get("raw_row"):
            problems.append(f"{d.get('removed_id')}: raw_row not retained")
    groups = log.get("duplicate_groups") or []
    if not problems:
        for g in groups:
            if not isinstance(g, dict) or g.get("kept_source_row") is None:
                problems.append("duplicate group without kept_source_row")
                break
            if not (g.get("removed_source_rows") or g.get("members")):
                problems.append("duplicate group lists no removed rows")
                break
    if problems:
        return False, "; ".join(problems[:5])
    return True, f"{len(removed)} removed row(s) audited (in-range source_row, distinct kept row, raw retained); {len(groups)} duplicate group(s)"


CHECKS = [
    ("V01", "result.json valid & complete", check_v01_result_json),
    ("V02", "case_id copied verbatim into every output", check_v02_case_id),
    ("V03", "originals snapshotted, sources unmodified", check_v03_originals),
    ("V04", "declared deliverables exist", check_v04_deliverables),
    ("V05", "cleaned CSVs parse as rectangular UTF-8 CSV", check_v05_csv_parse),
    ("V06", "row accounting rows_in = rows_out + removed", check_v06_row_accounting),
    ("V07", "field quality counts match re-read CSV", check_v07_field_quality),
    ("V08", "descriptive statistics re-derived from file", check_v08_descriptive),
    ("V09", "every change/flag/removal cites a known rule", check_v09_traceability),
    ("V10", "rule usage counts recomputed from log", check_v10_rule_counts),
    ("V11", "result.json summary consistent with reports", check_v11_result_summary),
    ("V12", "no imputation; ND / <LOD / missing kept distinct", check_v12_no_imputation),
    ("V13", "unit conversions recomputed arithmetically", check_v13_unit_arithmetic),
    ("V14", "normalised dates are ISO-8601", check_v14_dates),
    ("V15", "output_contract fields covered honestly", check_v15_contract),
    ("V16", "status honesty and self-consistency", check_v16_status_honesty),
    ("V17", "sources / uncertainty / limitations evidence", check_v17_evidence_block),
    ("V18", "JSON outputs strict (no NaN/Infinity)", check_v18_json_strict),
    ("V19", "single-table aliases identical to primary", check_v19_aliases),
    ("V20", "removed rows fully auditable", check_v20_removed_audit),
]


def verify(input_dir, output_dir, work_dir):
    ctx = Ctx(input_dir, output_dir, work_dir)
    checks = []
    for cid, name, fn in CHECKS:
        try:
            ok, detail = fn(ctx)
        except Exception as exc:  # a broken check must never look like a pass
            ok, detail = False, f"check raised {type(exc).__name__}: {exc}"
        checks.append({"id": cid, "name": name, "passed": bool(ok), "detail": truncate(detail, 600)})
    passed = sum(1 for c in checks if c["passed"])
    report = {
        "all_passed": passed == len(checks),
        "checked_at": _now(),
        "verifier": {"name": VERIFIER_NAME, "version": VERIFIER_VERSION},
        "summary": {"checks": len(checks), "passed": passed, "failed": len(checks) - passed},
        "checks": checks,
    }
    if ctx.errors:
        report["load_notes"] = ctx.errors[:20]
    return report


def truncate(s, n=600):
    s = _s(s)
    return s if len(s) <= n else s[: n - 3] + "..."


def sync_result(output_dir: Path, report: dict):
    """Write verification.json and fold the verdict into result.json."""
    output_dir = Path(output_dir)
    with open(output_dir / "verification.json", "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    rp = output_dir / "result.json"
    if not rp.is_file():
        return
    try:
        r = _load_json_strict(rp)
    except Exception:
        return
    if not isinstance(r, dict):
        return
    r["verification"] = report
    r.setdefault("summary", {})["verification_passed"] = bool(report.get("all_passed"))
    if not report.get("all_passed") and r.get("status") == "complete":
        r["status"] = "partial"
        failed = [f"{c['id']}:{truncate(c.get('detail'), 80)}" for c in report.get("checks", []) if not c.get("passed")]
        reason = (r.get("status_reason") or "").strip()
        extra = "independent verification failed: " + "; ".join(failed)[:300]
        r["status_reason"] = (reason + "; " + extra) if reason else extra
    with open(rp, "w", encoding="utf-8") as fh:
        json.dump(r, fh, ensure_ascii=False, indent=2)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Independent verifier for research-data-cleaning outputs")
    ap.add_argument("--input", help="input directory (default /input or ./input)")
    ap.add_argument("--output", help="output directory (default /app/output or ./output)")
    ap.add_argument("--work", help="work directory (default /app/work or ./work)")
    ap.add_argument("--sync-result", action="store_true",
                    help="also write verification.json and update result.json with the verdict")
    ap.add_argument("--json", action="store_true", help="print the full report as JSON")
    ap.add_argument("--version", action="version", version=f"{VERIFIER_NAME} {VERIFIER_VERSION}")
    args = ap.parse_args(argv)

    def _default(arg, env_path, local):
        if arg:
            return Path(arg)
        if Path(env_path).is_dir():
            return Path(env_path)
        return Path(local)

    inp = _default(args.input, "/input", "input")
    out = _default(args.output, "/app/output", "output")
    work = _default(args.work, "/app/work", "work")
    report = verify(inp, out, work)
    if args.sync_result:
        sync_result(out, report)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for c in report["checks"]:
            print(f"[{'PASS' if c['passed'] else 'FAIL'}] {c['id']} {c['name']}: {c['detail']}")
        s = report["summary"]
        print(f"\nverification: {s['passed']}/{s['checks']} checks passed; all_passed={report['all_passed']}")
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
