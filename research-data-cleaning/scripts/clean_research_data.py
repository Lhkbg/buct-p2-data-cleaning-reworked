#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""clean_research_data.py -- evidence-preserving cleaning of research aggregate tables.

One deterministic command turns /input (case.json, task.md, tables, dictionary,
per-metric unit/QC rules, cleaning workorder) into /app/output:
  cleaned_<stem>.csv        cleaned table(s), one output row per kept source row (lineage in log)
  cleaning_log.json         every cell change, flag, removed row and file-level event
  quality_report.json/.md   field-level counts recomputed from the written files
  rules_applied.json        aggregated rule table (condition, action, basis, count)
  faults_detected.json      injected storage/encoding fault catalogue with locators
  verification.json         result of the independent consistency verifier
  provenance.json           hashes, versions, command line
  original/                 byte-identical snapshots of every source file
  result.json               case_id + all output_contract fields + status/uncertainty/evidence

Design rules (non-negotiable):
  * the source files are never modified; a byte snapshot + sha256 is taken first
  * field semantics come from the supplied dictionary / workorder; nothing is guessed silently
  * missing != not-detected != measured zero; missing/invalid values are NEVER imputed
  * outliers are flagged, not removed or capped, unless an explicit rule says so
  * every change is logged with raw value, cleaned value, rule id and basis
  * report numbers are recomputed from the files actually written and verified

Only Python 3.8+ standard library is required.
"""
from __future__ import annotations

import argparse
import codecs
import csv
import hashlib
import io
import json
import math
import os
import platform
import re
import shutil
import sqlite3
import sys
import time
import unicodedata
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter, OrderedDict, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext, ROUND_HALF_UP
from pathlib import Path

VERSION = "2.0.0"
TOOL_NAME = "research-data-cleaning"

# =============================================================================
# 0. Small utilities
# =============================================================================

def iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def jdump(obj, path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_json(path: Path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def norm_token(s) -> str:
    """Normalized key token for matching JSON keys / names (keeps CJK)."""
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", str(s).lower())


def norm_name(s) -> str:
    """Normalized column-name token (keeps CJK, strips separators)."""
    return re.sub(r"[\s_\-·\./\\()\[\]{}（）【】]+", "", str(s).strip().lower())


def dedup_keep_order(seq):
    out, seen = [], set()
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def truncate(s, n=160) -> str:
    s = "" if s is None else str(s)
    return s if len(s) <= n else s[: n - 1] + "…"


def to_str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float, Decimal)):
        return decimal_to_str(Decimal(str(v)))
    return str(v)


def decimal_to_str(d: Decimal) -> str:
    """Fixed-point string without exponent, trailing fractional zeros stripped."""
    if not isinstance(d, Decimal):
        d = Decimal(str(d))
    if d == 0:
        return "0"
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    if s in ("", "-0"):
        return "0"
    return s


def factor_to_str(f: Decimal) -> str:
    if f == 0:
        return "0"
    a = abs(f)
    if a >= Decimal("0.001") and a < Decimal("1000000"):
        return decimal_to_str(f)
    s = format(f.normalize(), "E")
    return s


def parse_decimal_loose(v):
    """Parse a number from JSON-like scalar (int/float/str) into Decimal or None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, Decimal):
        return v
    if isinstance(v, (int, float)):
        try:
            return Decimal(str(v))
        except Exception:
            return None
    s = str(v).strip().replace(",", "")
    try:
        d = Decimal(s)
        return d if d.is_finite() else None
    except Exception:
        return None


# =============================================================================
# 1. Encoding detection, decoding and mojibake repair
# =============================================================================

ZERO_WIDTH = ("\u200b", "\u200c", "\u200d", "\ufeff", "\u2060")
NBSP_LIKE = ("\u00a0", "\u202f", "\u2007", "\u2009", "\u3000")
SUP_TRANS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")

_MOJIBAKE_MARKERS = (
    "Ã©", "Ã¨", "Ãª", "Ã«", "Ã¡", "Ã ", "Ã¢", "Ã¤", "Ã£", "Ã¥", "Ã¦", "Ã§",
    "Ã¨", "Ã¯", "Ã±", "Ã³", "Ã´", "Ãµ", "Ã¶", "Ã¹", "Ãº", "Ã»", "Ã¼", "Ã½",
    "Âµ", "Â°", "Â±", "Â²", "Â³", "Â·", "Â»", "Â«", "Â©", "Â®", "Â°", "Â ",
    "â€“", "â€”", "â€˜", "â€™", "â€œ", "â€\x9d", "â€¦", "â‚¬", "â„¢",
    "Ð", "Ñ", "ï»¿", "ï¿½", "ðŸ",
)
_LATIN_SUSPICIOUS = set("ÐÑÆØ¤¦¨¬¯´¶¸¹º»¼½¾¿Þð")


def mojibake_score(text: str) -> int:
    if not text:
        return 0
    sc = 0
    for m in ("Ã", "Â", "â€", "ðŸ", "ï»¿", "ï¿½", "Ð", "Ñ"):
        sc += text.count(m)
    sc += text.count("\ufffd") * 3
    sc += sum(1 for ch in text if 0x80 <= ord(ch) <= 0x9F) * 2
    return sc


def try_mojibake_repair(text: str):
    """Reverse UTF-8-read-as-Latin-1/cp1252 mojibake. Returns (text, changed)."""
    if mojibake_score(text) == 0 and "Ã" not in text and "Â" not in text:
        return text, False

    def _attempt(chunk: str):
        cands = []
        for enc in ("latin-1", "cp1252"):
            try:
                cands.append(chunk.encode(enc, errors="strict").decode("utf-8", errors="strict"))
            except Exception:
                pass
        for c in list(cands):
            if mojibake_score(c) > 0:
                try:
                    cands.append(c.encode("latin-1", errors="strict").decode("utf-8", errors="strict"))
                except Exception:
                    pass
        best, best_sc = chunk, mojibake_score(chunk)
        for c in cands:
            sc = mojibake_score(c)
            if sc < best_sc:
                best, best_sc = c, sc
        return best, best != chunk

    fixed, changed = _attempt(text)
    if changed:
        return fixed, True
    # fall back to line-by-line repair when mixed content blocks whole-file decode
    lines = text.splitlines(keepends=True)
    if len(lines) > 1:
        out, any_changed = [], False
        for ln in lines:
            f, c = _attempt(ln)
            out.append(f)
            any_changed = any_changed or c
        if any_changed:
            return "".join(out), True
    return text, False


def _decode_score(text: str) -> float:
    if not text:
        return 0.0
    sc = 0.0
    sc += text.count("\ufffd") * 100
    sc += sum(1 for ch in text if ord(ch) < 32 and ch not in "\r\n\t") * 30
    sc += sum(1 for ch in text if 0x7F <= ord(ch) <= 0x9F) * 15
    sc += mojibake_score(text) * 8
    sc += sum(1 for ch in text if ch in _LATIN_SUSPICIOUS) * 6
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    alpha = sum(1 for ch in text if ch.isalpha())
    if cjk and cjk < 12 and alpha > 4 * cjk:
        sc += cjk * 4  # isolated CJK among Latin text is almost always a mis-decode
    return sc


def decode_bytes(raw: bytes):
    """Return (text, info). info has encoding, bom, mojibake_repaired, replacement_chars, notes."""
    info = {
        "encoding": None, "bom": None, "mojibake_repaired": False,
        "replacement_chars": 0, "nul_bytes": raw.count(b"\x00"), "notes": [],
    }
    text = None
    if raw.startswith(codecs.BOM_UTF32_LE) or raw.startswith(codecs.BOM_UTF32_BE):
        text = raw.decode("utf-32", errors="strict")
        enc, bom = "utf-32", "utf-32"
    elif raw.startswith(codecs.BOM_UTF8):
        text = raw.decode("utf-8-sig", errors="replace")
        enc, bom = "utf-8-sig", "utf-8"
    elif raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE):
        text = raw.decode("utf-16", errors="strict")
        enc, bom = "utf-16", "utf-16"
    else:
        bom = None
        try:
            text = raw.decode("utf-8")
            enc = "utf-8"
        except UnicodeDecodeError:
            cands = []
            for name in ("gb18030", "big5", "cp1252", "latin-1", "cp1251"):
                try:
                    cands.append((name, raw.decode(name)))
                except Exception:
                    pass
            if cands:
                # prefer gb18030 on exact score ties; otherwise lowest score
                enc, text = min(cands, key=lambda kv: (_decode_score(kv[1]), 0 if kv[0] == "gb18030" else 1))
            else:
                text = raw.decode("utf-8", errors="replace")
                enc = "utf-8-replace"
    # UTF-16 without BOM: lots of NULs in an otherwise single-byte decode
    if "\x00" in text and len(raw) > 0 and raw.count(b"\x00") > len(raw) * 0.2:
        for cand in ("utf-16-le", "utf-16-be"):
            try:
                t2 = raw.decode(cand)
                if _decode_score(t2) < _decode_score(text):
                    text, enc, bom = t2, cand, None
            except Exception:
                pass
    text = text.replace("\x00", "")
    text = text.lstrip("\ufeff")
    repaired, changed = try_mojibake_repair(text)
    if changed:
        text = repaired
        info["mojibake_repaired"] = True
    info["encoding"] = enc
    info["bom"] = bom
    info["replacement_chars"] = text.count("\ufffd")
    return text, info


# =============================================================================
# 2. Unit registry and exact-Decimal conversion
# =============================================================================

# dimension: (base_unit, {canonical_unit_key: factor_to_base})
# NOTE: per-volume concentrations (mg/L) and per-mass fractions (mg/kg) are KEPT IN
# SEPARATE dimensions on purpose: converting between them requires a density / matrix
# assumption that is not present in the data, so such a request is flagged
# UNIT_UNRESOLVED instead of silently multiplied by 1.
UNIT_TABLES = {
    "mass_concentration": ("mg/L", {
        "g/L": Decimal("1000"), "mg/L": Decimal("1"), "ug/L": Decimal("0.001"),
        "ng/L": Decimal("1E-6"), "pg/L": Decimal("1E-9"), "kg/L": Decimal("1000000"),
        "mg/mL": Decimal("1000"), "ug/mL": Decimal("1"), "ng/mL": Decimal("0.001"),
        "pg/mL": Decimal("1E-6"), "g/mL": Decimal("1000000"),
        "kg/m3": Decimal("1000"), "g/m3": Decimal("1"), "mg/m3": Decimal("0.001"),
        "ug/m3": Decimal("1E-6"),
    }),
    "mass_fraction": ("mg/kg", {
        "mg/kg": Decimal("1"), "ug/kg": Decimal("0.001"), "ng/kg": Decimal("1E-6"),
        "pg/kg": Decimal("1E-9"), "g/kg": Decimal("1000"), "kg/kg": Decimal("1000000"),
        "ng/g": Decimal("0.001"), "ug/g": Decimal("1"), "mg/g": Decimal("1000"),
        "g/100g": Decimal("10000"),
        "ppm": Decimal("1"), "ppb": Decimal("0.001"), "ppt": Decimal("1E-6"),
    }),
    "amount_concentration": ("mol/L", {
        "mol/L": Decimal("1"), "mmol/L": Decimal("0.001"), "umol/L": Decimal("1E-6"),
        "nmol/L": Decimal("1E-9"), "pmol/L": Decimal("1E-12"),
        "mol/mL": Decimal("1000"), "mmol/mL": Decimal("1"),
    }),
    "fraction": ("1", {
        "1": Decimal("1"), "fraction": Decimal("1"), "ratio": Decimal("1"),
        "%": Decimal("0.01"), "permille": Decimal("0.001"),
    }),
    "pressure": ("Pa", {
        "Pa": Decimal("1"), "kPa": Decimal("1000"), "MPa": Decimal("1000000"),
        "GPa": Decimal("1000000000"), "bar": Decimal("100000"), "mbar": Decimal("100"),
        "atm": Decimal("101325"), "mmHg": Decimal("133.322387415"),
        "torr": Decimal("133.322368421"), "psi": Decimal("6894.757293168"),
    }),
    "energy": ("J", {
        "J": Decimal("1"), "kJ": Decimal("1000"), "MJ": Decimal("1000000"),
        "cal": Decimal("4.184"), "kcal": Decimal("4184"),
        "eV": Decimal("1.602176634E-19"), "Wh": Decimal("3600"), "kWh": Decimal("3600000"),
    }),
    "length": ("m", {
        "m": Decimal("1"), "km": Decimal("1000"), "cm": Decimal("0.01"),
        "mm": Decimal("0.001"), "um": Decimal("1E-6"), "nm": Decimal("1E-9"),
        "pm": Decimal("1E-12"), "angstrom": Decimal("1E-10"),
    }),
    "mass": ("g", {
        "g": Decimal("1"), "kg": Decimal("1000"), "mg": Decimal("0.001"),
        "ug": Decimal("1E-6"), "ng": Decimal("1E-9"), "pg": Decimal("1E-12"),
        "t": Decimal("1000000"),
    }),
    "volume": ("L", {
        "L": Decimal("1"), "mL": Decimal("0.001"), "uL": Decimal("1E-6"),
        "nL": Decimal("1E-9"), "dL": Decimal("0.1"), "cL": Decimal("0.01"),
        "m3": Decimal("1000"), "cm3": Decimal("0.001"), "mm3": Decimal("1E-6"),
    }),
    "time": ("s", {
        "s": Decimal("1"), "ms": Decimal("0.001"), "us": Decimal("1E-6"),
        "min": Decimal("60"), "h": Decimal("3600"), "d": Decimal("86400"),
    }),
    "angle": ("deg", {
        "deg": Decimal("1"), "rad": Decimal("57.29577951308232"),
        "mrad": Decimal("0.05729577951308232"),
    }),
    "activity": ("Bq", {
        "Bq": Decimal("1"), "kBq": Decimal("1000"), "MBq": Decimal("1000000"),
        "GBq": Decimal("1000000000"), "Ci": Decimal("37000000000"),
        "mCi": Decimal("37000000"), "uCi": Decimal("37000"),
    }),
}

TEMP_UNITS = {"°C", "K", "°F"}

# exact (case-sensitive) aliases checked before lowercase lookup
_EXACT_UNIT_ALIASES = {
    "M": "mol/L", "mM": "mmol/L", "uM": "umol/L", "µM": "umol/L",
    "nM": "nmol/L", "pM": "pmol/L", "mM": "mmol/L",
    "K": "K", "°C": "°C", "°F": "°F", "℃": "°C",
    "Å": "angstrom", "angstrom": "angstrom", "Ångström": "angstrom",
    "PCT": "%", "pct": "%", "percent": "%",
    "Molar": "mol/L", "molar": "mol/L",
}

_LOW_UNIT_ALIASES = {}


def _build_unit_aliases():
    low = {}
    for dim, (base, table) in UNIT_TABLES.items():
        for key in table:
            low[key.lower()] = key
    for k, v in list(low.items()):
        # common textual spellings
        pass
    low.update({
        "liter": "L", "litre": "L", "l": "L",
        "ml": "mL", "ul": "uL", "μl": "uL", "µl": "uL",
        "milliliter": "mL", "microliter": "uL",
        "gram": "g", "grams": "g", "kilogram": "kg", "kilograms": "kg",
        "meter": "m", "meter": "m", "metre": "m", "meters": "m",
        "second": "s", "seconds": "s", "sec": "s", "secs": "s",
        "minute": "min", "minutes": "min", "minute": "min",
        "hour": "h", "hours": "h", "hr": "h", "hrs": "h",
        "day": "d", "days": "d",
        "degree": "deg", "degrees": "deg",
        "celsius": "°C", "fahrenheit": "°F", "kelvin": "K",
        "percent": "%", "percentage": "%", "permille": "permille",
        "rpm": None,
    })
    low.pop("rpm", None)
    low.pop("sec", None)
    low["sec"] = "s"
    _LOW_UNIT_ALIASES.update({k: v for k, v in low.items() if v is not None})


_build_unit_aliases()

_CANON_DISPLAY = {
    "ug/mL": "µg/mL", "ug/L": "µg/L", "ug": "µg", "ug/kg": "µg/kg",
    "ug/m3": "µg/m³", "mmol/L": "mmol/L", "umol/L": "µmol/L",
}


def display_unit(canon: str) -> str:
    return _CANON_DISPLAY.get(canon, canon)


def _prep_unit(u) -> str:
    if u is None:
        return ""
    s = unicodedata.normalize("NFKC", str(u)).strip()
    s = s.strip("()[]{}<>").strip()
    s = s.replace("μ", "µ")               # Greek mu -> micro sign
    s = s.translate(SUP_TRANS)
    for ch in ("−", "–", "—", "﹣"):
        s = s.replace(ch, "-")
    s = s.replace("·", "").replace("•", "").replace("*", "").replace("×", "x").replace("^", "")
    s = s.replace(" ", "").replace("\u00a0", "").replace("\u2009", "")
    s = s.replace("／", "/")
    # "mg L-1" / "µg mL−1" / "mol L-1" -> per-volume forms
    if s.endswith("-1"):
        base = s[:-2]
        for vol in ("dm3", "cm3", "mL", "ml", "µL", "uL", "µl", "ul",
                    "dL", "dl", "cL", "cl", "nL", "nl", "pL", "pl", "fL", "fl", "L", "l"):
            if base.endswith(vol) and len(base) > len(vol):
                s = base[: -len(vol)] + "/" + vol
                break
    # "mg dm-3" / "mg m-3" -> per volume cubed
    if s.endswith("-3"):
        base = s[:-2]
        for vol in ("dm", "cm", "m"):
            if base.endswith(vol) and len(base) > len(vol):
                unit_map = {"dm": "L", "cm": "mL", "m": "m3"}
                s = base[: -len(vol)] + "/" + unit_map[vol]
                break
    s = s.replace("µ", "u")               # ASCII micro for canonical lookup
    s = s.replace("／", "/")
    if s.startswith("per") and len(s) > 3:
        s = "1/" + s[3:]
    return s


def canon_unit(u):
    """Return canonical unit key (ASCII micro) or None if unknown."""
    if u is None:
        return None
    s = _prep_unit(u)
    if not s:
        return None
    if s in _EXACT_UNIT_ALIASES:
        return _EXACT_UNIT_ALIASES[s]
    low = s.lower()
    if low in _LOW_UNIT_ALIASES:
        return _LOW_UNIT_ALIASES[low]
    # "1/xxx" fraction
    if low in ("1/s", "s-1", "1/sec", "hz"):
        return "Hz"
    return None


def unit_dimension(cu):
    if cu in TEMP_UNITS:
        return "temperature"
    for dim, (base, table) in UNIT_TABLES.items():
        if cu in table:
            return dim
    return None


def unit_known(u) -> bool:
    cu = canon_unit(u)
    return cu is not None and unit_dimension(cu) is not None


def looks_like_unit_text(s) -> bool:
    if s is None:
        return False
    t = str(s).strip()
    if not t or len(t) > 28:
        return False
    if re.search(r"[\u4e00-\u9fff]", t):
        return False
    if unit_known(t):
        return True
    return False


def convert_value(value: Decimal, from_u, to_u, molar_mass: Decimal = None):
    """Convert Decimal value between units. Returns (new_value or None, info dict)."""
    cf, ct = canon_unit(from_u), canon_unit(to_u)
    if cf is None or ct is None:
        return None, {"error": "unknown_unit", "from": str(from_u), "to": str(to_u)}
    if cf == ct:
        return value, {"from": cf, "to": ct, "factor": "1", "dimension": unit_dimension(cf), "note": "identical canonical unit"}
    if cf in TEMP_UNITS and ct in TEMP_UNITS:
        # to Celsius
        if cf == "°C":
            c = value
        elif cf == "K":
            c = value - Decimal("273.15")
        else:
            c = (value - Decimal("32")) * Decimal("5") / Decimal("9")
        if ct == "°C":
            out = c
        elif ct == "K":
            out = c + Decimal("273.15")
        else:
            out = c * Decimal("9") / Decimal("5") + Decimal("32")
        with localcontext() as ctx:
            ctx.prec = 28
            out = +out
        return out, {"from": cf, "to": ct, "dimension": "temperature",
                     "formula": f"{cf}->°C->{ct}"}
    for dim, (base, table) in UNIT_TABLES.items():
        if cf in table and ct in table:
            with localcontext() as ctx:
                ctx.prec = 28
                factor = table[cf] / table[ct]
                out = value * factor
            return out, {"from": cf, "to": ct, "dimension": dim,
                         "factor": factor_to_str(factor), "base": base}
    # mass-concentration <-> amount-concentration needs a molar mass
    if molar_mass is not None:
        mc = UNIT_TABLES["mass_concentration"][1]
        ac = UNIT_TABLES["amount_concentration"][1]
        if cf in ac and ct in mc and molar_mass > 0:
            with localcontext() as ctx:
                ctx.prec = 28
                # mol/L -> mg/L: * molar_mass(g/mol) * 1000 mg/g ; then adjust to target
                mol_l = value * ac[cf] / ac["mol/L"]
                mg_l = mol_l * molar_mass * Decimal("1000")
                out = mg_l * Decimal("1") / mc[ct]
            return out, {"from": cf, "to": ct, "dimension": "mass_concentration",
                         "factor": factor_to_str(molar_mass * Decimal("1000")), "molar_mass": decimal_to_str(molar_mass)}
        if cf in mc and ct in ac and molar_mass > 0:
            with localcontext() as ctx:
                ctx.prec = 28
                mg_l = value * mc[cf] / mc["mg/L"]
                mol_l = mg_l / (molar_mass * Decimal("1000"))
                out = mol_l * ac["mol/L"] / ac[ct]
            return out, {"from": cf, "to": ct, "dimension": "amount_concentration",
                         "factor": factor_to_str(Decimal("1") / (molar_mass * Decimal("1000"))), "molar_mass": decimal_to_str(molar_mass)}
    return None, {"error": "incompatible_or_unknown_dimension", "from": cf, "to": ct}


# =============================================================================
# 3. Text hygiene and numeric parsing
# =============================================================================

GENERIC_MISSING_TOKENS = {
    "", "na", "n/a", "n.a.", "n.a", "nan", "null", "none", "nil", "missing",
    "not available", "not measured", "not reported", "not determined", "nr", "n/r",
    "n.r.", "n.m.", "nm", "ns", "n.s.", "?", "??", "???", "-", "--", "---", "----",
    "—", "–", "−", "/", "\\", ".", "..", "...", "…", "缺失", "未测", "未测量",
    "未报告", "不详", "无", "空白", "缺", "缺测", "数据缺失", "未获取", "未提供",
    "not given", "no data", "no value", "undefined",
}
GENERIC_ND_TOKENS = {
    "nd", "n.d.", "n.d", "n/d", "not detected", "not found", "bdl", "b.d.l.",
    "b.d.l", "below detection", "below detection limit", "below detection limits",
    "below lod", "below limit of detection", "lod", "<lod", "< lod", "l.o.d.",
    "l.o.d", "ltd", "未检出", "未检测到", "未检测出", "低于检出限", "低于检测限",
    "低于检出线", "not detectable", "undetected",
}
SENTINEL_NUMBERS_DEFAULT = {
    Decimal("-999"), Decimal("-9999"), Decimal("-99999"), Decimal("-8888"),
    Decimal("99999"), Decimal("-999.0"), Decimal("-9999.0"), Decimal("-99999.0"),
}
CENSORED_RE = re.compile(
    r"^(?P<operator>[<＜≤])\s*=?\s*(?P<number>[-+]?\d[\d\s.,]*(?:[eE][-+]?\d+)?)"
    r"(?:\s+(?P<unit>[A-Za-zµμ°%‰][A-Za-z0-9µμ°%‰/·\^⁰¹²³⁴⁵⁶⁷⁸⁹⁻−\.\-]{0,20}))?\s*$")
BELOW_LOD_RE = CENSORED_RE


def fullwidth_to_ascii(t: str) -> str:
    out = []
    for c in t:
        o = ord(c)
        if 0xFF01 <= o <= 0xFF5E:
            out.append(chr(o - 0xFEE0))
        elif o == 0x3000:
            out.append(" ")
        else:
            out.append(c)
    return "".join(out)


def hygiene_text(raw) -> tuple:
    """Clean storage-level text faults. Returns (text, kinds)."""
    kinds = []
    if raw is None:
        return "", kinds
    t = str(raw)
    orig = t
    if t != t.strip():
        t = t.strip()
        kinds.append("TEXT_WHITESPACE")
    if any(c in t for c in ZERO_WIDTH):
        for z in ZERO_WIDTH:
            t = t.replace(z, "")
        kinds.append("TEXT_WHITESPACE")
    if any(c in t for c in NBSP_LIKE):
        for c in NBSP_LIKE:
            t = t.replace(c, " ")
        t = t.strip()
        if "TEXT_WHITESPACE" not in kinds:
            kinds.append("TEXT_WHITESPACE")
    if any(ord(c) < 32 for c in t):
        t = "".join(" " if ord(c) < 32 else c for c in t)
        if "TEXT_WHITESPACE" not in kinds:
            kinds.append("TEXT_WHITESPACE")
    ft = fullwidth_to_ascii(t)
    if ft != t:
        t = ft
        kinds.append("FULLWIDTH_NORMALIZED")
    t2 = re.sub(r"[ \t]{2,}", " ", t)
    if t2 != t:
        t = t2
        if "TEXT_WHITESPACE" not in kinds:
            kinds.append("TEXT_WHITESPACE")
    return t, dedup_keep_order(kinds)


def parse_numeric_text(t: str, ctx: dict) -> dict:
    """Parse numeric text tolerating storage faults. Returns dict ok/value/text/kinds/detail."""
    s = t.strip()
    kinds = []
    detail = {}
    if s == "":
        return {"ok": False, "value": None, "text": "", "kinds": kinds, "detail": detail}

    approx_prefix = ""
    m_approx = re.match(r"^([≈~∼约])\s*", s)
    if m_approx:
        approx_prefix = m_approx.group(1)
        s = s[m_approx.end():]
        kinds.append("APPROX_VALUE")
        detail["approximate"] = True
        detail["approx_prefix"] = approx_prefix

    if s[:1] in "−–—﹣":
        s = "-" + s[1:]
        kinds.append("NUM_UNICODE_MINUS")

    m_par = re.fullmatch(r"\(([-+]?\d[\d,\.\s]*)\)", s)
    if m_par:
        s = "-" + m_par.group(1)
        kinds.append("NUM_PAREN_NEGATIVE")

    if s.endswith("%") or s.endswith("％"):
        s = s[:-1].strip()
        kinds.append("NUM_PERCENT_STRIPPED")
        detail["unit_hint"] = "%"

    # textual scientific notation: 1.2 x 10^3 / 1.2×10⁻³ / 1.2·10^+4
    m_sci = re.match(
        r"^([-+]?\d[\d,\.\s]*?)\s*[×xX\*·]\s*10\s*\^?\s*([-+]?\d+|[⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺]+)\s*$", s)
    if m_sci:
        base = m_sci.group(1).strip()
        exp = m_sci.group(2).translate(SUP_TRANS)
        base = base.replace(" ", "")
        if "," in base and "." not in base:
            base = base.replace(",", ".")
        s = base + "E" + exp
        kinds.append("NUM_SCI_NOTATION")

    # spaces inside digits as thousands separators
    if re.search(r"\d\s+\d", s):
        if re.fullmatch(r"[-+]?\d{1,3}([ \u00a0\u2009\u202f]\d{3})+([.,]\d+)?", s):
            s = re.sub(r"[ \u00a0\u2009\u202f]", "", s)
            kinds.append("NUM_THOUSANDS")
        else:
            s = re.sub(r"\s+", "", s)
            if "NUM_FORMAT_CLEANED" not in kinds:
                kinds.append("NUM_FORMAT_CLEANED")

    if "," in s:
        if re.fullmatch(r"[-+]?\d{1,3}(\.\d{3})+,\d+([eE][-+]?\d+)?", s):
            s = s.replace(".", "").replace(",", ".")
            kinds.extend(["NUM_DECIMAL_COMMA", "NUM_THOUSANDS"])
        elif re.fullmatch(r"[-+]?\d{1,3}(,\d{3})+(\.\d+)?([eE][-+]?\d+)?", s):
            s = s.replace(",", "")
            kinds.append("NUM_THOUSANDS")
        elif re.fullmatch(r"[-+]?\d+,\d+([eE][-+]?\d+)?", s):
            frac = s.split(",")[1]
            frac_digits = re.match(r"\d+", frac).group(0)
            mode = ctx.get("comma_decimal")
            if mode is True or (mode is None and len(frac_digits) != 3):
                s = s.replace(",", ".")
                kinds.append("NUM_DECIMAL_COMMA")
            else:
                s = s.replace(",", "")
                kinds.append("NUM_THOUSANDS")
        else:
            s2 = s.replace(",", "")
            try:
                d0 = Decimal(s2)
                if d0.is_finite():
                    s = s2
                    kinds.append("NUM_THOUSANDS")
            except InvalidOperation:
                pass

    # trailing dot or leading dot forms
    if re.fullmatch(r"[-+]?\d+\.", s):
        s = s[:-1]
        kinds.append("NUM_FORMAT_CLEANED")
    if re.fullmatch(r"[-+]?\.\d+", s):
        s = ("-" if s.startswith("-") else "") + "0" + s.lstrip("+-")
        kinds.append("NUM_FORMAT_CLEANED")

    try:
        d = Decimal(s)
    except (InvalidOperation, ValueError):
        return {"ok": False, "value": None, "text": s, "kinds": dedup_keep_order(kinds), "detail": detail}
    if not d.is_finite():
        return {"ok": False, "value": None, "text": s, "kinds": dedup_keep_order(kinds), "detail": detail}

    kinds = dedup_keep_order(kinds)
    text = decimal_to_str(d) if kinds else s
    if approx_prefix:
        text = approx_prefix + text
    return {"ok": True, "value": d, "text": text, "kinds": kinds, "detail": detail}


def split_inline_unit(t: str, ctx: dict):
    """Detect '12.5 mg/L' style cell -> (number text, unit text) or None."""
    m = re.match(r"^([-+]?\d[\d\s.,]*(?:[eE][-+]?\d+)?)\s*([A-Za-zµμ°%‰][A-Za-z0-9µμ°%‰/·\^⁰¹²³⁴⁵⁶⁷⁸⁹⁻−\.\-]{0,14})$", t.strip())
    if not m:
        return None
    num_txt, unit_txt = m.group(1).strip(), m.group(2).strip()
    if unit_known(unit_txt):
        return num_txt, unit_txt
    return None


# =============================================================================
# 4. Table readers (txt/csv, json, xlsx via stdlib, sqlite, markdown fallback)
# =============================================================================

TEXT_EXTS = {".csv", ".tsv", ".txt", ".tab", ".psv", ".dat"}
TABLE_EXTS = TEXT_EXTS | {".json", ".jsonl", ".ndjson", ".xlsx", ".xlsm", ".sqlite", ".sqlite3", ".db"}
DOC_EXTS = {".md", ".markdown", ".rst"}
SKIP_NAME_RE = re.compile(
    r"^(task|instruction|readme|skill|submission|license|note[s]?|workorder|work_order|dictionary|"
    r"data_dictionary|codebook|qc_rules|rules|manifest|output[-_]?contract|example[-_]?input)(\.|$)",
    re.I)


def _csv_rows(text: str, delim: str):
    """Parse CSV text; returns (rows, end_lines)."""
    rows, lines = [], []
    try:
        reader = csv.reader(io.StringIO(text), delimiter=delim)
        while True:
            try:
                row = next(reader)
            except StopIteration:
                break
            rows.append(row)
            lines.append(reader.line_num)
    except csv.Error as exc:
        raise ValueError(f"CSV parsing stopped at physical line {reader.line_num}: {exc}") from exc
    return rows, lines


def sniff_delimiter(text: str):
    lines = text.splitlines()
    non_empty = [ln for ln in lines if ln.strip() != ""]
    sample = "\n".join(non_empty[:100])
    best = (0.0, ",", 1)
    for delim in (",", "\t", ";", "|"):
        rows, _ = _csv_rows(sample, delim)
        rows = [r for r in rows if any(str(c).strip() for c in r)]
        if not rows:
            continue
        counts = Counter(len(r) for r in rows)
        mode, freq = counts.most_common(1)[0]
        if mode < 2:
            continue
        consistency = freq / len(rows)
        score = consistency * min(mode, 40)
        # tiny tie-breakers: prefer tab/comma on exact ties
        score += {"\t": 0.03, ",": 0.02, ";": 0.01, "|": 0.0}[delim]
        if score > best[0]:
            best = (score, delim, mode)
    if best[0] == 0.0:
        return ",", 1
    return best[1], best[2]


def _is_artifact_row(cells):
    non_empty = [c.strip() for c in cells if str(c).strip()]
    if len(non_empty) != 1:
        return False
    s = non_empty[0]
    if re.fullmatch(r"(?i)(?:page\s*\d{1,4}|\d{1,4}\s*(?:of|/)\s*\d{1,4})", s):
        return True
    if re.fullmatch(r"第\s*\d{1,4}\s*页", s):
        return True
    if re.search(r"(?i)^(table|figure|fig\.?|续表|表)\s*[\dA-Za-z.\-]+\s*(\((continued|cont\.?|续)\)|（续）)?$", s):
        return True
    if re.search(r"(?i)(continued|cont'd|cont\.)$", s) and len(s) < 80:
        return True
    return False


FOOTER_START_RE = re.compile(
    r"(?i)^(\*|†|‡|§|¶|#|note[s]?\b|source[s]?\b|abbreviat|data (are|were)|values (are|were)|"
    r"all values|superscripts?|significance|p\s*[<>=]|注\s*[:：]?|备注|说明|数据来源|来源[:：]|表注|"
    r"表中|以上|a\s+[A-Z]|b\s+[A-Z]|c\s+[A-Z])")


def _looks_footer(cells, ncols):
    non_empty = [str(c).strip() for c in cells if str(c).strip()]
    if not non_empty:
        return False
    first = non_empty[0]
    if FOOTER_START_RE.match(first) and (len(non_empty) <= 2 or len(cells) < max(2, ncols - 1)):
        return True
    # single-cell prose after a table
    if len(cells) < max(2, ncols - 1) and len(non_empty) == 1 and len(first) > 18:
        return True
    return False


def parse_delimited_table(text: str, dict_names_norm=None):
    """Parse delimited text into header/rows with structural fault handling."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    dict_names_norm = dict_names_norm or set()
    delim, modal_cols = sniff_delimiter(text)
    rows_all, end_lines = _csv_rows(text, delim)
    n = len(rows_all)
    idx_map = list(range(n))  # (row_index, end_line)
    # non-empty rows with their physical end line
    entries = [([str(c) for c in rows_all[i]], end_lines[i] if i < len(end_lines) else i + 1)
               for i in range(n) if any(str(c).strip() for c in rows_all[i])]
    events = []
    if not entries:
        return {"header": [], "rows": [], "row_lines": [], "delimiter": delim, "events": events, "notes": []}
    # modal width among entries
    widths = Counter(len(r) for r, _ in entries)
    mode_width, _freq = widths.most_common(1)[0] if widths else (0, 0)
    # --- header detection among first 25 non-empty rows --------------------
    best_i, best_score = 0, -1e9
    for i in range(min(25, len(entries))):
        cells, _ln = entries[i]
        w = len(cells)
        non_empty = [c.strip() for c in cells if c.strip()]
        if not non_empty:
            continue
        num_like = 0
        for c in non_empty:
            try:
                float(c.replace(",", ""))
                num_like += 1
            except Exception:
                if re.match(r"^[<≤<>]?\s*[-+]?\d", c):
                    num_like += 1
        texty = 1.0 - num_like / max(1, len(non_empty))
        score = 0.0
        if w == mode_width:
            score += 3.0
        elif abs(w - mode_width) <= 1:
            score += 1.0
        score += 2.0 * texty
        # dictionary match reward
        if dict_names_norm:
            hits = 0
            for c in non_empty:
                nc = norm_name(c)
                if nc in dict_names_norm:
                    hits += 1
            score += min(hits, 5) * 1.5
        # next rows consistent
        nxt = 0
        for j in range(i + 1, min(i + 4, len(entries))):
            if len(entries[j][0]) == w:
                nxt += 1
        score += nxt * 0.6
        if w <= 1 and mode_width > 1:
            score -= 5.0
        # preamble sentences ending with colon/dot are unlikely headers
        if len(non_empty) == 1 and len(non_empty[0]) > 30:
            score -= 3.0
        if score > best_score:
            best_score, best_i = score, i

    header, header_line = entries[best_i]
    for j in range(best_i):
        events.append({"kind": "PREAMBLE_DROPPED", "line": entries[j][1],
                       "text": truncate(" | ".join(entries[j][0]), 300)})
    ncols = len(header)
    notes = []
    data = []
    # units row directly below header?
    unit_row = None
    if best_i + 1 < len(entries):
        cand, _ = entries[best_i + 1]
        if len(cand) == ncols:
            ne = [c.strip() for c in cand if c.strip()]
            if ne and sum(1 for c in ne if looks_like_unit_text(c.strip("()[]"))) >= 0.6 * len(ne):
                # require at least one cell that is NOT numeric and not dict-known value
                if all(not re.fullmatch(r"[-+]?\d+(\.\d+)?", c) for c in ne):
                    unit_row = cand
    start = best_i + 1 + (1 if unit_row is not None else 0)
    header_norm = [norm_name(h) for h in header]
    for k in range(start, len(entries)):
        cells, line = entries[k]
        # trim trailing empty cells for comparison
        raw_cells = list(cells)
        ne = [c.strip() for c in cells if c.strip()]
        if not ne:
            events.append({"kind": "EMPTY_ROW_DROPPED", "line": line})
            continue
        if _is_artifact_row(cells):
            events.append({"kind": "ARTIFACT_DROPPED", "line": line, "text": truncate(" | ".join(ne), 160)})
            continue
        # repeated header
        padded = raw_cells + [""] * max(0, ncols - len(raw_cells))
        if len(cells) == ncols and [norm_name(c) for c in cells] == header_norm:
            events.append({"kind": "REPEATED_HEADER_DROPPED", "line": line})
            continue
        if len(cells) < ncols and all(str(c).strip() == "" for c in cells[len(cells):]):
            pass
        if _looks_footer(cells, ncols) and k > start:
            notes.append(" | ".join(ne))
            events.append({"kind": "FOOTER_DROPPED", "line": line, "text": truncate(" | ".join(ne), 300)})
            continue
        # ragged: too many cells -> try merge numeric fragments
        if len(cells) > ncols:
            merged = _merge_ragged_row(cells, ncols)
            if merged is not None:
                new_cells, merges = merged
                events.append({"kind": "RAGGED_MERGE", "line": line, "detail": merges})
                cells = new_cells
            else:
                extra = cells[ncols:]
                while len(header) < len(cells):
                    header.append(f"extra_column_{len(header) + 1}")
                ncols = len(header)
                for prior_cells, _prior_line in data:
                    prior_cells.extend([""] * (ncols - len(prior_cells)))
                events.append({"kind": "RAGGED_EXTRA_COLUMN", "line": line, "extra": extra,
                               "new_columns": header[len(header) - len(extra):]})
        if len(cells) < ncols:
            missing_n = ncols - len(cells)
            cells = cells + [""] * missing_n
            events.append({"kind": "RAGGED_PAD", "line": line, "padded": missing_n})
        data.append((cells, line))
    return {
        "header": [str(c) for c in header],
        "rows": [c for c, _ in data],
        "row_lines": [ln for _, ln in data],
        "delimiter": delim,
        "events": events,
        "notes": notes,
        "unit_row": unit_row,
        "header_line": header_line,
    }


def _merge_ragged_row(cells, ncols):
    """Rejoin cells split by an unquoted thousands separator, e.g. '1,234'."""
    work = list(cells)
    merges = []
    guard = 0
    while len(work) > ncols and guard < 8:
        guard += 1
        joined = False
        for i in range(len(work) - 1):
            a, b = str(work[i]).strip(), str(work[i + 1]).strip()
            if re.fullmatch(r"[-+]?\d{1,3}([\s]\d{3})*", a) and re.fullmatch(r"\d{3}(\.\d+)?", b):
                work[i:i + 2] = [a + "," + b]
                merges.append({"index": i, "joined": a + "," + b})
                joined = True
                break
            if re.fullmatch(r"[-+]?\d+", a) and re.fullmatch(r"\d{3}", b) and len(a) <= 3:
                work[i:i + 2] = [a + "," + b]
                merges.append({"index": i, "joined": a + "," + b})
                joined = True
                break
        if not joined:
            break
    if len(work) == ncols:
        return work, merges
    # last resort: merge last two cells at the end
    if len(work) == ncols + 1:
        a, b = str(work[-2]).strip(), str(work[-1]).strip()
        if re.fullmatch(r"[-+]?\d+(\.\d+)?", a) and re.fullmatch(r"\d+", b):
            merges.append({"index": ncols - 1, "joined": a + "," + b})
            return work[:-2] + [a + "," + b], merges
    return None


def parse_json_table(text: str):
    """Parse JSON/NDJSON table; returns dict(header, rows, ...) or None."""
    stripped = text.strip()
    if not stripped:
        return None
    data = None
    try:
        data = json.loads(stripped)
    except Exception:
        # NDJSON
        objs = []
        try:
            for ln in stripped.splitlines():
                ln = ln.strip()
                if ln:
                    objs.append(json.loads(ln))
            data = objs
        except Exception:
            return None
    records = None
    if isinstance(data, list):
        records = data
    elif isinstance(data, dict):
        for key in ("data", "rows", "records", "values", "items", "table", "result", "results"):
            v = data.get(key)
            if isinstance(v, list) and v and isinstance(v[0], dict):
                records = v
                break
        if records is None and all(isinstance(v, (str, int, float, type(None))) for v in data.values()):
            # single record
            records = [data]
    if not records or not all(isinstance(r, dict) for r in records):
        return None
    header = []
    for r in records:
        for k in r.keys():
            if k not in header:
                header.append(k)
    rows = []
    for r in records:
        rows.append([to_str(r.get(k)) for k in header])
    return {"header": [str(h) for h in header], "rows": rows, "events": [], "delimiter": "json",
            "notes": [], "row_lines": [None] * len(rows), "unit_row": None, "header_line": 1}


_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
       "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}


def parse_xlsx(path: Path):
    """Minimal stdlib xlsx reader -> list of parsed tables (one per non-empty sheet)."""
    out = []
    try:
        zf = zipfile.ZipFile(path)
    except Exception:
        return out
    try:
        shared = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", _NS):
                txt = "".join(t.text or "" for t in si.iter("{%s}t" % _NS["m"]))
                shared.append(txt)
        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        rels = {}
        if "xl/_rels/workbook.xml.rels" in zf.namelist():
            rroot = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rroot:
                rels[rel.attrib.get("Id")] = rel.attrib.get("Target", "")
        sheets = wb.findall("m:sheets/m:sheet", _NS)
        for si, sh in enumerate(sheets):
            name = sh.attrib.get("name", f"sheet{si+1}")
            rid = sh.attrib.get("{%s}id" % _NS["r"])
            target = rels.get(rid, f"worksheets/sheet{si+1}.xml")
            if not target.startswith("xl/"):
                target = "xl/" + target.lstrip("/")
            if target not in zf.namelist():
                continue
            sroot = ET.fromstring(zf.read(target))
            rows = []
            for row in sroot.findall(".//m:sheetData/m:row", _NS):
                cells = {}
                maxc = 0
                for c in row.findall("m:c", _NS):
                    ref = c.attrib.get("r", "")
                    col = 0
                    for ch in ref:
                        if ch.isalpha():
                            col = col * 26 + (ord(ch.upper()) - 64)
                        else:
                            break
                    col = max(col - 1, 0)
                    t = c.attrib.get("t", "")
                    v = c.find("m:v", _NS)
                    isv = c.find("m:is", _NS)
                    val = ""
                    if t == "s" and v is not None:
                        try:
                            val = shared[int(v.text)]
                        except Exception:
                            val = v.text or ""
                    elif t == "inlineStr" and isv is not None:
                        val = "".join(x.text or "" for x in isv.iter("{%s}t" % _NS["m"]))
                    elif t == "b" and v is not None:
                        val = "true" if v.text == "1" else "false"
                    elif v is not None:
                        val = v.text or ""
                    cells[col] = val
                    maxc = max(maxc, col)
                if cells:
                    rows.append([cells.get(i, "") for i in range(maxc + 1)])
                else:
                    rows.append([])
            # drop trailing empty rows
            while rows and not any(str(x).strip() for x in rows[-1]):
                rows.pop()
            if not rows:
                continue
            if len(rows) < 2:
                continue
            header = rows[0]
            data = rows[1:]
            out.append({"header": header, "rows": data, "events": [], "delimiter": "xlsx",
                        "notes": [f"sheet={name}"], "row_lines": [None] * len(data),
                        "unit_row": None, "header_line": 1, "sheet": name})
    finally:
        zf.close()
    return out


def parse_sqlite_tables(path: Path):
    out = []
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except Exception:
        return out
    try:
        cur = con.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%'")
        names = [r[0] for r in cur.fetchall()]
        for name in names:
            try:
                safe_name = name.replace('"', '""')
                cur.execute(f'SELECT * FROM "{safe_name}"')
                rows = cur.fetchall()
                header = [d[0] for d in cur.description]
                data = [[to_str(v) for v in r] for r in rows]
                if header:
                    out.append({"header": header, "rows": data, "events": [], "delimiter": "sqlite",
                                "notes": [f"table={name}"], "row_lines": [None] * len(data),
                                "unit_row": None, "header_line": 1, "sheet": name})
            except Exception:
                continue
    except Exception:
        pass
    finally:
        con.close()
    return out


def parse_markdown_tables(text: str):
    """Extract pipe tables from markdown -> list of {header, rows}."""
    lines = text.splitlines()
    tables, i = [], 0
    while i < len(lines):
        ln = lines[i].strip()
        if "|" in ln and ln.count("|") >= 1:
            block = []
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                block.append(lines[i].strip())
                i += 1
            if len(block) >= 2:
                parsed = []
                for b in block:
                    s = b.strip()
                    if s.startswith("|"):
                        s = s[1:]
                    if s.endswith("|"):
                        s = s[:-1]
                    parsed.append([c.strip() for c in s.split("|")])
                if len(parsed) >= 2 and all(re.fullmatch(r":?-{2,}:?", c.strip()) for c in parsed[1] if c.strip()):
                    header = parsed[0]
                    rows = [r for r in parsed[2:] if any(c.strip() for c in r)]
                    if rows:
                        tables.append({"header": header, "rows": rows})
        else:
            i += 1
    return tables


# =============================================================================
# 5. Case model: dictionary, rules, workorder, output contract
# =============================================================================

DICT_CONTAINER_TOKENS = {
    "dictionary", "datadictionary", "datadict", "codebook", "variabledictionary",
    "fielddictionary", "fielddefinitions", "variabledefinitions", "dictionaryfields",
    "数据字典", "字典",
}
NAME_KEYS = ["name", "field", "column", "variable", "key", "id", "header", "field_name",
             "column_name", "变量", "字段", "名称", "指标", "列名", "参数"]
TYPE_KEYS = ["type", "dtype", "data_type", "datatype", "kind", "value_type", "valuetype", "类型", "数据类型"]
UNIT_KEYS = ["unit", "units", "uom", "measurement_unit", "measurementunit", "单位", "量纲"]
LABEL_KEYS = ["label", "display_name", "displayname", "short_name", "title", "名称", "标签"]
DESC_KEYS = ["description", "desc", "definition", "meaning", "note", "notes", "remark",
             "comments", "说明", "描述", "含义", "备注"]
MISSING_KEYS = ["missing_values", "missingvalues", "missing_codes", "missingcodes", "sentinels",
                "sentinel_values", "sentinelvalues", "sentinel", "na_values", "null_values",
                "缺失码", "缺失值", "缺失标识", "哨兵值", "缺失代码"]
ND_KEYS = ["not_detected", "notdetected", "not_detected_values", "nd_values", "censored_values",
           "below_lod", "未检出", "未检出码", "检出限标识"]
RANGE_KEYS = ["range", "valid_range", "validrange", "plausible_range", "physical_range",
              "allowed_range", "qc_range", "limits", "bounds", "range_limits",
              "允许范围", "有效范围", "量程", "范围", "合理范围", "物理范围"]
MIN_KEYS = ["min", "minimum", "lower", "lower_bound", "lowerbound", "min_value", "下限", "最小值"]
MAX_KEYS = ["max", "maximum", "upper", "upper_bound", "upperbound", "max_value", "上限", "最大值"]
LOD_KEYS = ["lod", "loq", "detection_limit", "dl", "detectionlimit", "检出限", "定量限"]
MOLAR_KEYS = ["molar_mass", "mw", "molecular_weight", "moleculer_weight", "摩尔质量"]
KEY_FLAG_KEYS = ["key", "is_key", "primary_key", "primarykey", "unique", "is_unique", "identifier",
                 "pk", "主键", "唯一", "是否主键"]
OUTLIER_ACTION_KEYS = ["outlier", "outlier_action", "outlier_handling", "outlier_rule", "异常处理", "异常值处理"]
MISSING_ACTION_KEYS = ["missing_action", "missing_handling", "missing_rule", "缺失处理"]
DATE_FORMAT_KEYS = ["date_format", "dateformat", "日期格式"]
TARGET_UNIT_KEYS = ["target_unit", "to_unit", "output_unit", "canonical_unit", "convert_to",
                    "unit_target", "targetunit", "tounit", "目标单位"]
UNIT_COLUMN_KEYS = ["unit_column", "unit_col", "unitcolumn", "unit_field", "单位列"]

ACTION_OUTLIER = {
    "flag": "flag", "mark": "flag", "keep": "flag", "report": "flag", "warn": "flag",
    "标记": "flag", "保留": "flag", "仅标记": "flag", "标": "flag",
    "cap": "cap", "clip": "cap", "clamp": "cap", "winsorize": "cap", "盖帽": "cap", "截尾": "cap", "缩尾": "cap",
    "drop": "drop", "remove": "drop", "exclude": "drop", "delete": "drop", "剔除": "drop", "删除": "drop",
    "none": "none", "skip": "none", "off": "none", "ignore": "none", "不处理": "none", "忽略": "none",
}
ACTION_MISSING = {
    "flag": "flag", "mark": "flag", "keep": "flag", "null": "flag", "na": "flag", "missing": "flag",
    "标记": "flag", "保留": "flag",
    "zero": "zero", "fill_zero": "zero", "填0": "zero", "补零": "zero",
    "mean": "impute", "median": "impute", "column_mean": "impute", "impute": "impute", "fill": "impute",
    "插补": "impute", "均值填补": "impute", "填补": "impute",
}


def _get_ci(d: dict, names):
    """Case-insensitive/normalized key lookup in dict. Returns (key, value) or (None, None)."""
    if not isinstance(d, dict):
        return None, None
    low = {norm_token(k): k for k in d.keys()}
    for n in names:
        nt = norm_token(n)
        if nt in low:
            k = low[nt]
            return k, d[k]
    return None, None


def _as_str(v):
    if v is None:
        return None
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float, Decimal)):
        return str(v)
    return None


def _as_bool(v):
    if isinstance(v, bool):
        return v
    if v is None:
        return False
    return str(v).strip().lower() in {"true", "yes", "1", "y", "是", "主键", "unique", "primary", "pk", "key", "唯一"}


def _as_token_list(v):
    if v is None:
        return []
    if isinstance(v, (list, tuple, set)):
        out = []
        for x in v:
            if isinstance(x, (str, int, float)):
                s = str(x).strip()
                if s:
                    out.append(s)
        return out
    if isinstance(v, (str, int, float)):
        s = str(v)
        parts = re.split(r"[,;，；、\|\n]+", s)
        return [p.strip() for p in parts if p.strip()]
    return []


def parse_range_value(v):
    """Parse a range spec into (lo, hi) Decimals (either can be None)."""
    if v is None:
        return None
    if isinstance(v, dict):
        _, lo = _get_ci(v, MIN_KEYS + ["lo", "low", "from", "start"])
        _, hi = _get_ci(v, MAX_KEYS + ["hi", "high", "to", "end", "stop"])
        lo_d, hi_d = parse_decimal_loose(lo), parse_decimal_loose(hi)
        if lo_d is not None or hi_d is not None:
            return (lo_d, hi_d)
        return None
    if isinstance(v, (list, tuple)) and len(v) >= 2:
        return (parse_decimal_loose(v[0]), parse_decimal_loose(v[1]))
    if isinstance(v, (int, float, Decimal)):
        return None
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        nums = re.findall(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", s)
        if len(nums) >= 2:
            a, b = Decimal(nums[0]), Decimal(nums[1])
            if a <= b:
                return (a, b)
            return (b, a)
        m = re.match(r"^\s*(>=|≥|>|<=|≤|<)\s*([-+]?\d+(?:\.\d+)?)", s)
        if m:
            val = Decimal(m.group(2))
            if m.group(1) in (">=", "≥", ">"):
                return (val, None)
            return (None, val)
    return None


def parse_spec_entry(entry: dict, name_hint=None):
    """Normalize one dictionary entry / QC rule dict into a field spec."""
    if not isinstance(entry, dict):
        return None
    _, name_v = _get_ci(entry, NAME_KEYS)
    name = _as_str(name_v) or (str(name_hint) if name_hint else None)
    if not name:
        return None
    spec = {
        "name": name,
        "names": [name],
        "type": None, "unit": None, "label": None, "description": None,
        "missing_codes": [], "nd_codes": [], "missing_action": None,
        "outlier_action": None, "range": None, "lod": None, "molar_mass": None,
        "key": False, "date_format": None, "target_unit": None, "raw": entry,
    }
    _, tv = _get_ci(entry, TYPE_KEYS)
    spec["type"] = _as_str(tv)
    _, uv = _get_ci(entry, UNIT_KEYS)
    if isinstance(uv, str):
        spec["unit"] = uv.strip()
    _, lv = _get_ci(entry, LABEL_KEYS)
    spec["label"] = _as_str(lv)
    if spec["label"]:
        spec["names"].append(spec["label"])
    _, dv = _get_ci(entry, DESC_KEYS)
    spec["description"] = _as_str(dv)

    # missing codes / nd codes
    for key in MISSING_KEYS:
        _, mv = _get_ci(entry, [key])
        if mv is None:
            continue
        if isinstance(mv, str) and norm_token(mv) in ACTION_MISSING:
            spec["missing_action"] = ACTION_MISSING[norm_token(mv)]
            continue
        spec["missing_codes"].extend(_as_token_list(mv))
    _, mav = _get_ci(entry, MISSING_ACTION_KEYS)
    if isinstance(mav, str) and norm_token(mav) in ACTION_MISSING:
        spec["missing_action"] = ACTION_MISSING[norm_token(mav)]
    for key in ND_KEYS:
        _, nv = _get_ci(entry, [key])
        if nv is not None:
            if isinstance(nv, bool):
                if nv:
                    spec["nd_codes"].extend(["nd", "not detected", "未检出"])
            else:
                spec["nd_codes"].extend(_as_token_list(nv))
    # range
    for key in RANGE_KEYS:
        _, rv = _get_ci(entry, [key])
        rng = parse_range_value(rv)
        if rng:
            spec["range"] = rng
            break
    lo_v = _get_ci(entry, MIN_KEYS)[1]
    hi_v = _get_ci(entry, MAX_KEYS)[1]
    if spec["range"] is None:
        lo_d = parse_decimal_loose(lo_v)
        hi_d = parse_decimal_loose(hi_v)
        if lo_d is not None or hi_d is not None:
            spec["range"] = (lo_d, hi_d)
    _, lodv = _get_ci(entry, LOD_KEYS)
    spec["lod"] = parse_decimal_loose(lodv)
    _, mmv = _get_ci(entry, MOLAR_KEYS)
    spec["molar_mass"] = parse_decimal_loose(mmv)
    _, kv = _get_ci(entry, KEY_FLAG_KEYS)
    if isinstance(kv, str) and norm_token(kv) in {"primary", "unique", "pk", "key", "主键"}:
        spec["key"] = True
    elif _as_bool(kv):
        spec["key"] = True
    _, ov = _get_ci(entry, OUTLIER_ACTION_KEYS)
    if isinstance(ov, str) and norm_token(ov) in ACTION_OUTLIER:
        spec["outlier_action"] = ACTION_OUTLIER[norm_token(ov)]
    elif isinstance(ov, dict):
        _, oa = _get_ci(ov, ["action", "policy", "handling", "处理", "动作"])
        if isinstance(oa, str) and norm_token(oa) in ACTION_OUTLIER:
            spec["outlier_action"] = ACTION_OUTLIER[norm_token(oa)]
    _, dfv = _get_ci(entry, DATE_FORMAT_KEYS)
    spec["date_format"] = _as_str(dfv)
    _, tuv = _get_ci(entry, TARGET_UNIT_KEYS)
    if isinstance(tuv, str) and unit_known(tuv):
        spec["target_unit"] = tuv.strip()
    return spec


def normalize_dictionary_value(v):
    entries = []
    if isinstance(v, dict):
        for k, item in v.items():
            nk = str(k)
            if norm_token(nk) in {"fields", "columns", "variables", "items", "metrics", "entries"} \
                    and isinstance(item, (dict, list)):
                entries.extend(normalize_dictionary_value(item))
                continue
            if isinstance(item, dict):
                e = {"_name": nk}
                e.update(item)
                entries.append(e)
            elif isinstance(item, str):
                entries.append({"_name": nk, "description": item})
    elif isinstance(v, list):
        for item in v:
            if isinstance(item, str):
                entries.append({"_name": item.strip()})
            elif isinstance(item, dict):
                entries.append(dict(item))
    return entries


def iter_dicts(obj, path="$", depth=0, max_depth=8):
    if depth > max_depth:
        return
    if isinstance(obj, dict):
        yield path, obj
        for k, v in obj.items():
            yield from iter_dicts(v, f"{path}/{k}", depth + 1, max_depth)
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:50]):
            yield from iter_dicts(v, f"{path}[{i}]", depth + 1, max_depth)


def find_blocks_by_keys(case_json, key_tokens, max_depth=5):
    out = []
    key_tokens = {norm_token(k) for k in key_tokens}
    for path, d in iter_dicts(case_json, max_depth=max_depth):
        for k, v in d.items():
            if norm_token(k) in key_tokens:
                out.append((f"{path}/{k}", v))
    return out


def parse_workorder_value(v, source="case.json"):
    items = []

    def add(text, idv=None):
        text = re.sub(r"^\s*(?:[-*•·]|\d+[\.\)、:：]|\([0-9a-zA-Z]+\)|[a-zA-Z][\.\)])\s*", "", str(text)).strip()
        if text and len(text) >= 2:
            items.append({"id": str(idv) if idv is not None else str(len(items) + 1), "text": text, "source": source})

    if isinstance(v, str):
        for ln in v.splitlines():
            ln = ln.strip()
            if ln and not re.fullmatch(r"[-=_*#\s]+", ln):
                add(ln)
    elif isinstance(v, list):
        for it in v:
            if isinstance(it, str):
                add(it)
            elif isinstance(it, dict):
                _, txt = _get_ci(it, ["text", "task", "step", "instruction", "description", "action",
                                      "requirement", "detail", "content", "内容", "要求", "描述", "说明", "步骤", "任务"])
                if txt is None:
                    txt = "; ".join(f"{k}={it[k]}" for k in list(it.keys())[:4])
                _, idv = _get_ci(it, ["id", "step_id", "no", "number", "index", "编号"])
                add(txt if isinstance(txt, str) else json.dumps(txt, ensure_ascii=False), idv)
    elif isinstance(v, dict):
        sub_keys = ["steps", "items", "instructions", "tasks", "requirements", "workorder", "operations",
                    "步骤", "任务", "要求", "items_list"]
        found = False
        for sk in sub_keys:
            _, sv = _get_ci(v, [sk])
            if isinstance(sv, (list, dict)) and sv is not v:
                items.extend(parse_workorder_value(sv, source)["items"])
                found = True
        if not found:
            _, txt = _get_ci(v, ["text", "task", "instruction", "description", "requirement", "content", "内容", "要求", "描述"])
            if isinstance(txt, str):
                add(txt)
            else:
                for k, val in v.items():
                    if isinstance(val, str) and len(val) > 1:
                        add(f"{k}: {val}", k)
    return {"items": items}


def parse_markdown_dictionary(tables, source="markdown"):
    """Parse dictionary markdown tables into raw spec entries."""
    entries = []
    for tbl in tables:
        header = [norm_token(h) for h in tbl["header"]]
        colmap = {}
        for i, h in enumerate(header):
            if h in {norm_token(x) for x in ["field", "name", "column", "variable", "variable name", "字段", "变量", "字段名", "列名", "指标", "参数", "名称", "参数名"]}:
                colmap.setdefault("name", i)
            elif h in {norm_token(x) for x in ["type", "dtype", "data type", "数据类型", "类型"]}:
                colmap.setdefault("type", i)
            elif h in {norm_token(x) for x in ["unit", "units", "uom", "单位"]}:
                colmap.setdefault("unit", i)
            elif h in {norm_token(x) for x in ["missing", "missing values", "missing codes", "sentinels", "na values", "缺失", "缺失值", "缺失码", "缺失标识", "哨兵"]}:
                colmap.setdefault("missing_values", i)
            elif h in {norm_token(x) for x in ["range", "valid range", "allowed range", "范围", "有效范围", "允许范围", "量程", "合理范围", "物理范围"]}:
                colmap.setdefault("range", i)
            elif h in {norm_token(x) for x in ["lod", "detection limit", "检出限", "定量限"]}:
                colmap.setdefault("lod", i)
            elif h in {norm_token(x) for x in ["description", "meaning", "definition", "note", "notes", "说明", "描述", "含义", "备注", "定义"]}:
                colmap.setdefault("description", i)
            elif h in {norm_token(x) for x in ["label", "short name", "标签", "简称", "名称"]}:
                colmap.setdefault("label", i)
            elif h in {norm_token(x) for x in ["key", "primary key", "unique", "主键", "唯一"]}:
                colmap.setdefault("key", i)
            elif h in {norm_token(x) for x in ["outlier", "outlier handling", "异常处理", "异常值处理", "qc", "qc rule", "质控规则", "质控"]}:
                colmap.setdefault("qc", i)
        if "name" not in colmap or len(colmap) < 2:
            continue
        for r in tbl["rows"]:
            def cell(pos):
                return r[pos].strip() if pos < len(r) else ""
            e = {"_name": cell(colmap["name"]).strip("` ")}
            if not e["_name"]:
                continue
            if "type" in colmap and cell(colmap["type"]):
                e["type"] = cell(colmap["type"])
            if "unit" in colmap and cell(colmap["unit"]):
                e["unit"] = cell(colmap["unit"])
            if "missing_values" in colmap and cell(colmap["missing_values"]):
                e["missing_values"] = cell(colmap["missing_values"])
            if "range" in colmap and cell(colmap["range"]):
                e["range"] = cell(colmap["range"])
            if "lod" in colmap and cell(colmap["lod"]):
                e["lod"] = cell(colmap["lod"])
            if "description" in colmap and cell(colmap["description"]):
                e["description"] = cell(colmap["description"])
            if "label" in colmap and cell(colmap["label"]):
                e["label"] = cell(colmap["label"])
            if "key" in colmap and cell(colmap["key"]):
                e["key"] = cell(colmap["key"])
            if "qc" in colmap and cell(colmap["qc"]):
                e["outlier"] = cell(colmap["qc"])
            entries.append(e)
    return entries


def _clean_contract_field_name(s: str):
    s = str(s).strip().strip("`'\"“”")
    return s if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_\.\-]{0,64}", s) else None


def extract_contract(case_json, task_text):
    """Return (fields: dict name->spec_text, raw, source)."""
    fields = OrderedDict()
    raw = None
    source = None
    blocks = find_blocks_by_keys(
        case_json,
        ["output_contract", "outputcontract", "output_contracts", "outputschema", "output_fields",
         "outputfields", "required_output_fields", "requiredoutputfields", "required_fields", "outputspec",
         "输出契约", "输出字段"],
        max_depth=5)
    if blocks:
        source, raw = blocks[0]
        v = raw
        if isinstance(v, dict):
            inner = None
            for k in ("fields", "required", "properties", "items", "result.json", "result", "required_fields", "schema"):
                _, iv = _get_ci(v, [k])
                if isinstance(iv, (dict, list)):
                    inner = iv
                    break
            if inner is not None:
                v = inner
        if isinstance(v, dict):
            for k, spec in v.items():
                nk = norm_token(k)
                if nk in {"description", "notes", "note", "version", "type", "title", "$schema", "spec"}:
                    continue
                fn = _clean_contract_field_name(k)
                if fn:
                    fields[fn] = json.dumps(spec, ensure_ascii=False) if not isinstance(spec, str) else spec
        elif isinstance(v, list):
            for it in v:
                if isinstance(it, str):
                    fn = _clean_contract_field_name(it)
                    if fn:
                        fields[fn] = ""
                elif isinstance(it, dict):
                    _, nm = _get_ci(it, ["name", "field", "key", "id", "字段", "名称"])
                    fn = _clean_contract_field_name(nm) if nm else None
                    if fn:
                        _, ds = _get_ci(it, ["description", "desc", "requirement", "note", "说明", "要求", "描述"])
                        fields[fn] = str(ds) if ds is not None else json.dumps(it, ensure_ascii=False)
    # low-confidence hints from task.md: backticked identifiers on lines mentioning result.json / 输出字段
    if task_text:
        for ln in task_text.splitlines():
            if re.search(r"(result\.json|输出字段|字段|必须包含|must contain|required)", ln, re.I):
                for tok in re.findall(r"`([A-Za-z_][A-Za-z0-9_]{1,40})`", ln):
                    if tok not in fields and tok not in ("result.json", "case.json", "task.md", "json", "csv"):
                        fields[tok] = "hint from task.md: " + truncate(ln.strip(), 160)
    return {"fields": dict(fields), "raw": raw, "source": source}


def _extract_range_from_text(v):
    return parse_range_value(v)


def harvest_metric_rules(case_json):
    """Find per-metric rule dicts anywhere in case.json (range/unit/lod/actions)."""
    harvested = []
    rule_keys = {norm_token(x) for x in (RANGE_KEYS + MIN_KEYS + MAX_KEYS + LOD_KEYS + UNIT_KEYS +
                                         OUTLIER_ACTION_KEYS + MISSING_ACTION_KEYS + TARGET_UNIT_KEYS +
                                         MISSING_KEYS + ND_KEYS + ["molar_mass", "mw", "molecular_weight"])}
    name_keys = {norm_token(x) for x in ["metric", "field", "column", "variable", "analyte", "parameter",
                                         "indicator", "name", "指标", "参数", "字段", "变量"]}
    for path, d in iter_dicts(case_json, max_depth=7):
        keys_norm = {norm_token(k): k for k in d.keys()}
        if not (set(keys_norm) & rule_keys):
            continue
        # this dict itself may be a dictionary entry; harvest anyway
        metric = None
        for nk, orig in keys_norm.items():
            if nk in name_keys:
                val = d[orig]
                if isinstance(val, str) and len(val) <= 80 and val.strip():
                    metric = val.strip()
                    break
        if metric is None:
            # parent key from path like $/qc_rules/yield
            seg = path.rsplit("/", 1)[-1]
            if seg and not seg.startswith("$") and re.fullmatch(r"[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\-\u4e00-\u9fff ]{0,60}", seg):
                if norm_token(seg) not in (rule_keys | name_keys | {"rules", "qc", "qc_rules", "columns", "fields", "metrics"}):
                    metric = seg
        if metric is None:
            continue
        spec = parse_spec_entry({**d, "_harvested_metric": metric}, name_hint=metric)
        if spec:
            spec["_path"] = path
            harvested.append(spec)
    return harvested


def extract_unit_rules_structured(case_json):
    """Structured unit rules: {metric: {target, unit_column, factors}} plus target-unit dicts anywhere."""
    rules = {}
    blocks = find_blocks_by_keys(case_json, ["units", "unit_rules", "unit_conversion", "unit_conversions",
                                             "conversions", "unit_rules"], max_depth=3)
    for path, v in blocks:
        if not isinstance(v, dict):
            continue
        for k, spec in v.items():
            if not isinstance(spec, dict):
                continue
            _, tgt = _get_ci(spec, TARGET_UNIT_KEYS + ["to", "unit", "target"])
            _, ucol = _get_ci(spec, UNIT_COLUMN_KEYS)
            _, factors = _get_ci(spec, ["factors", "factor_map", "factors_map", "conversion_factors", "换算系数", "系数"])
            _, single_factor = _get_ci(spec, ["factor", "multiplier", "scale", "系数"])
            metric = _as_str(_get_ci(spec, ["metric", "field", "column", "name"])[1]) or str(k)
            if norm_token(metric) in {"units", "unitrules", "unitconversion"}:
                continue
            rec = {
                "metric": metric,
                "target": tgt.strip() if isinstance(tgt, str) and tgt.strip() else None,
                "unit_column": ucol.strip() if isinstance(ucol, str) else None,
                "factor": parse_decimal_loose(single_factor),
                "factors": None,
                "source": path + "/" + str(k),
            }
            if isinstance(factors, dict):
                rec["factors"] = {str(fk): parse_decimal_loose(fv) for fk, fv in factors.items()}
            rules[norm_token(metric)] = rec
    # target_unit keys anywhere
    target_keys = {norm_token(x) for x in TARGET_UNIT_KEYS}
    for path, d in iter_dicts(case_json, max_depth=6):
        for k, v in d.items():
            if norm_token(k) in target_keys and isinstance(v, str) and unit_known(v):
                metric = None
                for nk in ["metric", "field", "column", "name"]:
                    _, mv = _get_ci(d, [nk])
                    if isinstance(mv, str) and norm_token(mv) not in target_keys:
                        metric = mv
                        break
                key = norm_token(metric) if metric else "*"
                if key not in rules:
                    rules[key] = {"metric": metric, "target": v.strip(), "unit_column": None,
                                  "factor": None, "factors": None, "source": path}
                elif not rules[key].get("target"):
                    rules[key]["target"] = v.strip()
    return rules


def extract_target_units_from_text(text: str, known_names):
    """Find '换算为/统一为/convert ... to <unit>' targets; map to metric if named nearby."""
    out = []
    if not text:
        return out
    pat = re.compile(
        r"(?:换算|转换|统一|归一化?|折算|convert(?:ed|ing)?|convert\s+all|expressed|express|express(?:ed)?|report(?:ed)?|rescale)"
        r"[^。；;\n]{0,45}?(?:为|成|到|至|to|into|in)\s*[`'\"“”「」]?\s*"
        r"([A-Za-zµμ°%‰][A-Za-z0-9µμ°%‰/·\^⁰¹²³⁴⁵⁶⁷⁸⁹⁻−\.\-]{0,16})", re.I)
    known_sorted = sorted([k for k in known_names if k], key=len, reverse=True)
    for m in pat.finditer(text):
        cand = m.group(1).strip(".,;:)〉」")
        if not unit_known(cand):
            continue
        ctx = text[max(0, m.start() - 90): m.start()]
        # only look inside the same clause: cut at the last sentence/clause boundary
        cut = max(ctx.rfind(ch) for ch in "。；;\n")
        if cut >= 0:
            ctx = ctx[cut + 1:]
        # nearest known name to the match (rightmost occurrence wins; ties -> longer name)
        metric = None
        best = (-1, -1)
        for kn in known_sorted:
            pos = ctx.rfind(kn)
            if pos < 0:
                continue
            # reject matches glued inside a longer identifier (e.g. 'pH' inside 'pH值' is fine, 'N' inside 'NH3_N' is not the issue here)
            score = (pos + len(kn), len(kn))
            if score > best:
                best = score
                metric = kn
        out.append({"metric": metric, "target": cand, "context": truncate(m.group(0), 120)})
    return out


def build_case_model(case_path: Path, input_dir: Path, docs_text: str, task_text: str):
    """Load case.json flexibly and return a normalized case model."""
    raw_text = ""
    case_json = {}
    if case_path is not None and case_path.is_file():
        try:
            raw_text, dinfo = decode_bytes(case_path.read_bytes())
            case_json = json.loads(raw_text)
            if not isinstance(case_json, dict):
                case_json = {"value": case_json}
        except Exception:
            case_json = {}
    model = {
        "case_id": None, "case_json": case_json, "dictionary_specs": [], "workorder_items": [],
        "workorder_text": "", "task_text": task_text or "", "docs_text": docs_text or "",
        "contract": {"fields": {}, "raw": None, "source": None},
        "key_candidates": [], "unit_rules": {}, "dimension_targets": {}, "global": {
            "keep_policy": "most_complete", "outlier_action": "flag", "missing_action": "flag",
            "date_formats": {},
        },
        "notes": [],
    }
    # case_id verbatim
    cid = None
    if isinstance(case_json, dict):
        for k in ("case_id", "caseId", "caseID", "id"):
            if k in case_json and case_json[k] not in (None, ""):
                cid = case_json[k]
                break
        if cid is None and isinstance(case_json.get("case"), dict):
            for k in ("case_id", "caseId", "caseID", "id"):
                if k in case_json["case"] and case_json["case"][k] not in (None, ""):
                    cid = case_json["case"][k]
                    break
    if cid is None:
        m = re.search(r"case[_\s-]*id\s*[:：=]\s*[`'\"“]?([A-Za-z0-9_\-\.]+)", (task_text or "") + "\n" + (docs_text or ""), re.I)
        if m:
            cid = m.group(1)
    model["case_id"] = str(cid) if cid is not None else "unknown"

    # ---- dictionary blocks ------------------------------------------------
    blocks = []
    for path, d in iter_dicts(case_json, max_depth=5):
        for k, v in d.items():
            if norm_token(k) in {norm_token(x) for x in DICT_CONTAINER_TOKENS}:
                entries = normalize_dictionary_value(v)
                if entries:
                    blocks.append((f"{path}/{k}", entries))
    best_block = max(blocks, key=lambda b: len(b[1])) if blocks else None
    # supplement with markdown dictionary tables in docs
    md_entries = []
    if docs_text:
        try:
            md_entries = parse_markdown_dictionary(parse_markdown_tables(docs_text), source="markdown")
        except Exception:
            md_entries = []
    if best_block or md_entries:
        entries = (best_block[1] if best_block else []) + md_entries
        for e in entries:
            nh = e.get("_name") if isinstance(e, dict) else None
            spec = parse_spec_entry(e, name_hint=nh)
            if spec:
                model["dictionary_specs"].append(spec)
    # ---- harvested QC rules ----------------------------------------------
    harvested = harvest_metric_rules(case_json)
    model["harvested_specs"] = harvested

    # ---- workorder --------------------------------------------------------
    wo_items = []
    wo_text_parts = []
    wo_blocks = find_blocks_by_keys(
        case_json, ["workorder", "work_order", "cleaning_workorder", "cleaning_work_order",
                    "workorder_steps", "work_order_steps", "workplan", "work_plan",
                    "cleaning_steps", "instructions", "工单", "清洗工单"], max_depth=4)
    if wo_blocks:
        # prefer the most specific "workorder" key
        wo_blocks.sort(key=lambda b: (0 if "workorder" in b[0].lower() and "step" not in b[0].lower() else 1, len(b[0])))
        src, wv = wo_blocks[0]
        parsed = parse_workorder_value(wv, source=src)
        wo_items.extend(parsed["items"])
        if isinstance(wv, str):
            wo_text_parts.append(wv)
        else:
            wo_text_parts.append(json.dumps(wv, ensure_ascii=False))
    # task.md numbered/instruction lines as supplementary items
    if task_text:
        extra = []
        for ln in task_text.splitlines():
            s = ln.strip()
            if not s:
                continue
            if re.match(r"^(?:[-*•]|\d+[\.\)、]|\(\d+\))\s+", s) and len(s) >= 8:
                extra.append(s)
            elif re.search(r"(请|需要|必须|完成|输出|生成|清洗|处理|检查|修复|换算|去重|标记)", s) and len(s) <= 180 and not s.startswith("#"):
                extra.append(s)
        for it in extra[:40]:
            parsed = parse_workorder_value(it, source="task.md")
            for pi in parsed["items"]:
                if pi["text"] not in {x["text"] for x in wo_items}:
                    pi["id"] = f"T{len(wo_items) + 1}"
                    wo_items.append(pi)
    model["workorder_items"] = wo_items
    model["workorder_text"] = "\n".join(wo_text_parts)

    # ---- output contract --------------------------------------------------
    model["contract"] = extract_contract(case_json, task_text)

    # ---- global rules: keys, keep policy, actions -------------------------
    key_candidates = []
    key_blocks = find_blocks_by_keys(
        case_json, ["key_columns", "keycolumns", "primary_key", "primary_keys", "primarykey",
                    "unique_key", "unique_keys", "uniquekey", "id_columns", "dedup_keys",
                    "dedupkeys", "key", "keys", "主键", "唯一键", "唯一标识"], max_depth=4)
    for path, kv in key_blocks:
        if isinstance(kv, str) and kv.strip():
            key_candidates.extend([x.strip() for x in re.split(r"[,，、;；]+", kv) if x.strip()])
        elif isinstance(kv, list):
            for x in kv:
                if isinstance(x, str) and x.strip():
                    key_candidates.append(x.strip())
    # dictionary key flags
    for spec in model["dictionary_specs"]:
        if spec.get("key"):
            key_candidates.append(spec["name"])
    # free text hints
    corpus = "\n".join([task_text or "", docs_text or "", model["workorder_text"]])
    for m in re.finditer(r"(?:主键|唯一键|唯一标识|primary\s*key|unique\s*key|key\s*columns?)\s*(?:为|是|:|：|=|按|使用|用)?\s*[「\"'`]?([^\n。；;]{1,40})", corpus, re.I):
        phrase = m.group(1)
        phrase = re.split(r"(?:去重|识别|判定|重复|的|进行|并|，|,|。|；|;|\()", phrase)[0].strip()
        for part in re.split(r"[,，、/和与\s]+", phrase):
            part = part.strip(" `'\"「」")
            if part and len(part) <= 30:
                key_candidates.append(part)
    for m in re.finditer(r"按\s*[「\"'`]?([A-Za-z0-9_\u4e00-\u9fff\- ]{1,30}?)[」\"'`]?\s*(?:列|字段)?\s*(?:去重|判重|识别重复|合并|唯一)", corpus):
        key_candidates.append(m.group(1).strip())
    model["key_candidates"] = dedup_keep_order(key_candidates)

    # keep policy
    for path, d in iter_dicts(case_json, max_depth=4):
        _, kv = _get_ci(d, ["keep_policy", "keep", "dedup_keep", "duplicate_policy", "保留策略", "去重保留"])
        if isinstance(kv, str):
            lowk = kv.strip().lower()
            if lowk in {"first", "keep_first", "first_occurrence", "首次", "第一条"}:
                model["global"]["keep_policy"] = "first"
            elif lowk in {"last", "keep_last", "最后", "最后一条"}:
                model["global"]["keep_policy"] = "last"
            elif lowk in {"most_complete", "complete", "最完整"}:
                model["global"]["keep_policy"] = "most_complete"

    # ---- unit rules -------------------------------------------------------
    base_known = []
    for spec in model["dictionary_specs"] + model["harvested_specs"]:
        if spec.get("name"):
            base_known.append(spec["name"])
        if spec.get("label"):
            base_known.append(spec["label"])
    unit_rules = extract_unit_rules_structured(case_json)
    text_targets = extract_target_units_from_text(corpus, dedup_keep_order(base_known))
    model["text_unit_targets"] = text_targets
    for ut in text_targets:
        if ut["metric"]:
            k = norm_token(ut["metric"])
            if k not in unit_rules:
                unit_rules[k] = {"metric": ut["metric"], "target": ut["target"], "unit_column": None,
                                 "factor": None, "factors": None, "source": "text"}
        else:
            cu = canon_unit(ut["target"])
            dim = unit_dimension(cu) if cu else None
            if dim:
                model["dimension_targets"].setdefault(dim, ut["target"].strip())
    model["unit_rules"] = unit_rules

    # date format hints from text: "日期格式为 YYYY-MM-DD / DMY"
    for m in re.finditer(r"(?:日期格式|date\s*format)\s*(?:为|是|:|：|=)?\s*[`'\"]?(YYYY[-/]MM[-/]DD|DD[-/]MM[-/]YYYY|MM[-/]DD[-/]YYYY|DMY|MDY|YMD)", corpus, re.I):
        fmt = m.group(1).upper()
        model["global"]["date_formats"]["*"] = fmt

    # refusal policies requested by dict/rules
    model["requested_missing_actions"] = []
    for spec in model["dictionary_specs"] + model["harvested_specs"]:
        if spec.get("missing_action") in ("impute", "zero"):
            model["requested_missing_actions"].append({"field": spec["name"], "action": spec["missing_action"]})
    for path, d in iter_dicts(case_json, max_depth=4):
        _, mv = _get_ci(d, MISSING_ACTION_KEYS)
        if isinstance(mv, str) and norm_token(mv) in ACTION_MISSING and ACTION_MISSING[norm_token(mv)] in ("impute", "zero"):
            model["requested_missing_actions"].append({"field": "*", "action": ACTION_MISSING[norm_token(mv)], "path": path})
    # free-text requests to impute / zero-fill / drop missing (detected so they can be explicitly refused)
    _NEG = ("不", "勿", "禁", "严禁", "禁止", "不要", "不得", "切勿", "无须", "无需", "不用",
            "never", "not ", "no ", "without", "avoid", "don't", "do not", "refuse", "cannot", "can't")
    _IMP_PATTERNS = [
        (r"(?:均值|中位数|众数|平均数|mean|median|mode)[^。；;\n]{0,8}(?:插补|填补|填充|替换|imput\w*|fill\w*)", "impute"),
        (r"(?:插补|填补|imput(?:e|ing|ation))\s*(?:缺失值?|missing|空值|na)?", "impute"),
        (r"(?:补零|填\s*0|填零|zero[- ]?fill\w*|fill\w*\s+(?:missing\w*|na|nan)?\s*with\s+(?:0|zero))", "zero"),
        (r"(?:fillna|replace\w*\s+(?:missing|na|nan)[^。；;\n]{0,20}with\s+(?:the\s+)?(?:mean|median|zero|0))", "impute"),
    ]
    if corpus:
        seen_req = {(r.get("field"), r.get("action")) for r in model["requested_missing_actions"]}
        for sent in re.split(r"[。\n；;]", corpus):
            s = sent.strip()
            if not s or not re.search(r"(缺失|缺测|空值|missing|空\s*值|\bna\b|\bnan\b|无效值)", s, re.I):
                continue
            for pat, act in _IMP_PATTERNS:
                m = re.search(pat, s, re.I)
                if not m:
                    continue
                prefix = s[max(0, m.start() - 12):m.start()].lower()
                if any(ng in prefix for ng in _NEG):
                    continue
                if ("*", act) not in seen_req:
                    model["requested_missing_actions"].append(
                        {"field": "*", "action": act, "source": "free_text", "evidence": truncate(s, 140)})
                    seen_req.add(("*", act))
                break
    return model


# =============================================================================
# 6. Column context and cell cleaning
# =============================================================================

NUMERIC_TYPE_TOKENS = {"numeric", "number", "float", "double", "decimal", "int", "integer", "real",
                       "continuous", "measurement", "quantity", "value", "数值", "数字", "浮点", "整数",
                       "连续", "实数", "测量值"}
TEXT_TYPE_TOKENS = {"text", "string", "str", "categorical", "category", "nominal", "identifier",
                    "id", "code", "label", "name", "boolean", "bool", "文本", "分类", "字符", "标识",
                    "标识符", "名称", "代码"}
DATE_TYPE_TOKENS = {"date", "datetime", "timestamp", "time", "日期", "时间", "时间戳"}


def _dtype_kind(t):
    if not t:
        return None
    n = norm_token(t)
    if n in NUMERIC_TYPE_TOKENS:
        return "numeric"
    if n in TEXT_TYPE_TOKENS:
        return "text"
    if n in DATE_TYPE_TOKENS:
        return "date"
    if any(k in n for k in ("numeric", "float", "decimal", "integer", "number", "double")):
        return "numeric"
    if any(k in n for k in ("date", "time", "日期", "时间")):
        return "date"
    if any(k in n for k in ("text", "string", "categor", "char", "文本", "分类", "字符")):
        return "text"
    return None


def _spec_matches_name(spec, header, header_core):
    """Does a dictionary spec match a column header?"""
    targets = {norm_name(header), norm_name(header_core)} - {""}
    for nm in spec.get("names", []) + [spec.get("name"), spec.get("label")]:
        if not nm:
            continue
        nn = norm_name(nm)
        if nn and (nn in targets or norm_name(re.sub(r"[\(\[].*?[\)\]]", "", str(nm))) in targets):
            return True
    return False


def resolve_spec_for_column(header, header_core, specs):
    """Pick and merge (dictionary first, then harvested rules) specs matching a column."""
    matched = []
    for spec in specs:
        if _spec_matches_name(spec, header, header_core):
            matched.append(spec)
    if not matched:
        # relaxed: header_core without trailing unit words equals spec name
        hc = norm_name(header_core)
        for spec in specs:
            for nm in [spec.get("name")] + spec.get("names", []):
                nn = norm_name(re.sub(r"[\(\[].*?[\)\]]", "", str(nm))) if nm else ""
                if nn and len(nn) >= 2 and (nn == hc or (len(hc) >= 3 and (nn in norm_name(header) or hc in nn))):
                    matched.append(spec)
                    break
    if not matched:
        return None
    merged = {
        "name": matched[0]["name"], "names": [], "type": None, "unit": None, "label": None,
        "description": None, "missing_codes": [], "nd_codes": [], "missing_action": None,
        "outlier_action": None, "range": None, "lod": None, "molar_mass": None, "key": False,
        "date_format": None, "target_unit": None, "raw": matched[0].get("raw"),
    }
    for spec in matched:
        for nm in [spec.get("name")] + spec.get("names", []):
            if nm and nm not in merged["names"]:
                merged["names"].append(nm)
        for attr in ("type", "unit", "label", "description", "missing_action", "outlier_action",
                     "lod", "molar_mass", "date_format", "target_unit"):
            if merged.get(attr) in (None, "", []) and spec.get(attr) not in (None, "", []):
                merged[attr] = spec.get(attr)
        if spec.get("range") and not merged["range"]:
            merged["range"] = spec["range"]
        if spec.get("missing_codes"):
            merged["missing_codes"].extend(x for x in spec["missing_codes"] if x not in merged["missing_codes"])
        if spec.get("nd_codes"):
            merged["nd_codes"].extend(x for x in spec["nd_codes"] if x not in merged["nd_codes"])
        merged["key"] = merged["key"] or bool(spec.get("key"))
    return merged


DATE_PATTERNS = [
    ("YMD", re.compile(r"^(\d{4})[-/\.年](\d{1,2})[-/\.月](\d{1,2})日?(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?$")),
    ("DMY", re.compile(r"^(\d{1,2})[-/\.](\d{1,2})[-/\.](\d{4})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?$")),
]
MONTH_NAMES = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}


def _iso_datetime(y, mo, d, hh=None, mm=None, ss=None):
    """Return an ISO string only for a real calendar date and valid time."""
    try:
        dt = datetime(int(y), int(mo), int(d), int(hh or 0), int(mm or 0), int(ss or 0))
    except (TypeError, ValueError):
        return None
    iso = f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}"
    if hh is not None:
        iso += f"T{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}"
    return iso


def try_parse_date(s: str, fmt=None, default_fmt=None):
    """Return (iso, ambiguous) or (None, False). fmt in YMD/DMY/MDY."""
    t = s.strip()
    m = DATE_PATTERNS[0][1].match(t)
    if m:
        y, mo, d, hh, mm, ss = m.groups()
        return _iso_datetime(y, mo, d, hh, mm, ss), False
    m = DATE_PATTERNS[1][1].match(t)
    if m:
        a, b, y, hh, mm, ss = m.groups()
        a_i, b_i, y_i = int(a), int(b), int(y)
        if a_i > 12 and b_i <= 12:
            d, mo = a_i, b_i
        elif b_i > 12 and a_i <= 12:
            mo, d = a_i, b_i
        else:
            mode = (fmt or default_fmt or "").upper()
            if mode in ("DMY", "DD/MM/YYYY", "DD-MM-YYYY"):
                d, mo = a_i, b_i
            elif mode in ("MDY", "MM/DD/YYYY", "MM-DD-YYYY"):
                mo, d = a_i, b_i
            else:
                return None, True
        return _iso_datetime(y_i, mo, d, hh, mm, ss), False
    # "5 Mar 2024" / "Mar 5, 2024"
    m = re.match(r"^(\d{1,2})[\s\-]([A-Za-z]{3,9})[\s\-,]+(\d{4})$", t)
    if m and m.group(2)[:3].lower() in MONTH_NAMES:
        return _iso_datetime(m.group(3), MONTH_NAMES[m.group(2)[:3].lower()], m.group(1)), False
    m = re.match(r"^([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})$", t)
    if m and m.group(1)[:3].lower() in MONTH_NAMES:
        return _iso_datetime(m.group(3), MONTH_NAMES[m.group(1)[:3].lower()], m.group(2)), False
    return None, False


def _looks_date_like(s: str) -> bool:
    t = s.strip()
    if re.match(r"^\d{4}[-/\.年]\d{1,2}[-/\.月]\d{1,2}日?", t):
        return True
    if re.match(r"^\d{1,2}[-/\.]\d{1,2}[-/\.]\d{4}", t):
        return True
    if re.match(r"^\d{1,2}[\s\-][A-Za-z]{3,9}[\s\-,]+\d{4}$", t):
        return True
    if re.match(r"^[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4}$", t):
        return True
    return False


def build_column_context(idx, header, col_units, raw_values, spec, model, header_core):
    """Derive a cleaning context for one column."""
    declared_kind = _dtype_kind(spec.get("type")) if spec else None
    header_unit = col_units.get(idx) if col_units else None
    if not header_unit:
        hu = None
        m = re.match(r"^\s*(.*?)\s*[\(\[\{]\s*([^\(\)\[\]\{\}]{1,28})\s*[\)\]\}]\s*$", header)
        if m and looks_like_unit_text(m.group(2)):
            hu = m.group(2).strip()
        header_unit = hu
    ctx = {
        "index": idx, "name": header, "header_core": header_core, "spec": spec or {},
        "numeric": False, "kind": "text",
        "missing_codes": set(), "nd_codes": set(),
        "sentinel_values": set(SENTINEL_NUMBERS_DEFAULT),
        "comma_decimal": None,
        "declared_kind": declared_kind,
        "header_unit": header_unit,
        "dict_unit": (spec or {}).get("unit"),
        "unit_column": None, "target_unit": None, "unit_factors": None, "unit_factor": None,
        "outlier_action": (spec or {}).get("outlier_action") or "flag",
        "range": (spec or {}).get("range"),
        "lod": (spec or {}).get("lod"),
        "molar_mass": (spec or {}).get("molar_mass"),
        "key": bool((spec or {}).get("key")),
        "date_format": (spec or {}).get("date_format") or model["global"]["date_formats"].get("*"),
        "default_fmt": model["global"]["date_formats"].get("*"),
    }
    sp = spec or {}
    for tok in sp.get("missing_codes", []):
        t = str(tok).strip().lower()
        if t:
            ctx["missing_codes"].add(t)
        dnum = parse_decimal_loose(str(tok).replace(" ", ""))
        if dnum is not None:
            ctx["sentinel_values"].add(dnum)
    for tok in sp.get("nd_codes", []):
        t = str(tok).strip().lower()
        if t:
            ctx["nd_codes"].add(t)

    # unit rule resolution
    ur = None
    for key in (norm_token(header_core), norm_token(header), norm_token(sp.get("name", "")), norm_token(sp.get("label", ""))):
        if key and key in model["unit_rules"]:
            ur = model["unit_rules"][key]
            break
    if ur:
        if ur.get("unit_column"):
            ctx["unit_column"] = ur["unit_column"]
        if ur.get("factors"):
            ctx["unit_factors"] = ur["factors"]
        if ur.get("factor") is not None:
            ctx["unit_factor"] = ur["factor"]
        if ur.get("target"):
            ctx["target_unit"] = ur["target"]
    if not ctx["target_unit"] and sp.get("target_unit"):
        ctx["target_unit"] = sp["target_unit"]
    # dictionary unit is the canonical target when a different source unit is present
    if not ctx["target_unit"] and sp.get("unit"):
        if header_unit and canon_unit(header_unit) != canon_unit(sp["unit"]):
            ctx["target_unit"] = sp["unit"]
        elif ctx["unit_column"]:
            ctx["target_unit"] = sp["unit"]
    # dimension-level target from free text
    src_u = header_unit or (ur or {}).get("target")
    if not ctx["target_unit"] and model["dimension_targets"]:
        su = canon_unit(src_u) if src_u else None
        dim = unit_dimension(su) if su else None
        if dim and dim in model["dimension_targets"]:
            if canon_unit(model["dimension_targets"][dim]) != su:
                ctx["target_unit"] = model["dimension_targets"][dim]

    # ---- decide numeric / date / text ------------------------------------
    sample = [str(v) for v in raw_values[:400] if v is not None and str(v).strip() != ""]
    draft = dict(ctx)
    # comma-decimal column detection
    strong_dec = 0
    only_thousands = 0
    numericish = 0
    for raw in sample:
        t, _k = hygiene_text(raw)
        if t.lower() in GENERIC_MISSING_TOKENS or t.lower() in GENERIC_ND_TOKENS:
            continue
        if BELOW_LOD_RE.match(t):
            continue
        if re.fullmatch(r"[-+]?\d{1,3}(\.\d{3})+,\d+", t) or re.fullmatch(r"[-+]?\d+,\d{1,2}", t):
            strong_dec += 1
            numericish += 1
        elif re.fullmatch(r"[-+]?\d{1,3}(,\d{3})+(\.\d+)?", t):
            only_thousands += 1
            numericish += 1
        else:
            pr = parse_numeric_text(t, draft)
            if pr["ok"]:
                numericish += 1
    if strong_dec > 0:
        ctx["comma_decimal"] = True
        draft["comma_decimal"] = True
    elif only_thousands > 0:
        ctx["comma_decimal"] = False
        draft["comma_decimal"] = False

    # numeric parse ratio with definitive context
    ok_n = 0
    considered = 0
    leading_zero_like = 0
    digit_like = 0
    for raw in sample:
        t, _k = hygiene_text(raw)
        if t == "" or t.lower() in GENERIC_MISSING_TOKENS or t.lower() in GENERIC_ND_TOKENS:
            continue
        if BELOW_LOD_RE.match(t):
            continue
        if re.fullmatch(r"0\d{1,}", t):
            leading_zero_like += 1
        if re.fullmatch(r"0\d{1,}", t) or re.fullmatch(r"\d+", t):
            digit_like += 1
        considered += 1
        pr = parse_numeric_text(t, draft)
        if not pr["ok"]:
            iu = split_inline_unit(t, draft)
            if iu:
                pr2 = parse_numeric_text(iu[0], draft)
                if pr2["ok"]:
                    ok_n += 1
        elif pr["value"] in ctx["sentinel_values"]:
            pass
        else:
            ok_n += 1
    ratio = ok_n / max(1, considered)
    name_lower = (header + " " + str(sp.get("name", "")) + " " + str(sp.get("label", ""))).lower()
    id_name_hint = bool(re.search(r"(^|[\s_\-\(])(id|no|code|编号|序号|代码|name|名称|sample|样本|样品)([\s_\)\-]|$)", name_lower))
    leading_zero_problem = digit_like > 0 and leading_zero_like / max(1, digit_like) > 0.3

    if declared_kind == "numeric":
        ctx["numeric"] = True
        ctx["kind"] = "numeric"
    elif declared_kind in ("text", "date"):
        ctx["numeric"] = False
        ctx["kind"] = declared_kind
    else:
        if ratio >= 0.6 and not leading_zero_problem and not (id_name_hint and ratio < 0.95):
            ctx["numeric"] = True
            ctx["kind"] = "numeric"
        else:
            # date detection for text-ish columns
            date_like = sum(1 for raw in sample if _looks_date_like(hygiene_text(raw)[0]))
            if sample and date_like / max(1, len(sample)) >= 0.6:
                ctx["kind"] = "date"
            else:
                ctx["kind"] = "text"
    # declared date but numeric-looking? keep date
    if declared_kind == "date":
        ctx["kind"] = "date"
        ctx["numeric"] = False
    # ID-like columns that are purely numeric but declared nowhere and small ratio guard done above
    return ctx


# =============================================================================
# 7. Evidence registry and rule definitions
# =============================================================================

RULE_DEFS = {
    "ENCODING_DECODE": ("file bytes are not plain UTF-8/ASCII or carry a BOM/UTF-16", "decode with selected encoding; strip BOM", "byte-level decode scoring across candidate encodings"),
    "MOJIBAKE_REPAIR": ("text contains UTF-8 mojibake (e.g. Âµ, â€“)", "reverse-mojibake re-encode/decode; marker score must decrease", "mojibake marker score"),
    "DELIMITER_SNIFF": ("delimiter is not declared", "sniff delimiter by modal consistent column width", "per-candidate CSV width distribution"),
    "PREAMBLE_DROPPED": ("title/preamble lines precede the table header", "keep out of data grid; record full text in file events", "header detection"),
    "FOOTER_DROPPED": ("footnote/source lines follow the data", "keep out of data grid; record full text in file events", "footer pattern + width mismatch"),
    "REPEATED_HEADER_DROPPED": ("header row repeated inside data (page continuation)", "drop repeated header row; keep record", "row equals cleaned header"),
    "ARTIFACT_DROPPED": ("page number / 'continued' artifact row", "drop artifact row; keep record", "artifact regex"),
    "EMPTY_ROW_DROPPED": ("fully empty row", "drop; record physical line", "empty row"),
    "UNIT_ROW_ABSORBED": ("row below header lists units", "capture as column unit metadata; remove from data", "unit token check"),
    "RAGGED_PAD": ("data row has fewer cells than header", "pad missing trailing cells as empty; record", "row width < header width"),
    "RAGGED_MERGE": ("data row has extra cells from an unquoted thousands separator", "merge split numeric fragment back; record before/after", "numeric boundary rejoin"),
    "RAGGED_TRUNCATE": ("legacy irreparable extra-cell handling", "not used in v2; retained for audit compatibility", "deprecated"),
    "RAGGED_EXTRA_COLUMN": ("data row has irreparable extra cells", "preserve extras in named extra_column fields; require partial/review", "no silent truncation"),
    "HEADER_CLEANED": ("header cell has stray whitespace/NBSP/full-width/mojibake", "normalize header text; keep unit token", "text hygiene"),
    "HEADER_DEDUP": ("duplicate column names", "suffix later duplicates _2..", "header uniqueness"),
    "HEADER_EMPTY_NAMED": ("empty header cell", "assign column_N name", "header completeness"),
    "TEXT_WHITESPACE": ("cell has leading/trailing/NBSP/zero-width/control whitespace", "trim and normalize whitespace", "text hygiene"),
    "FULLWIDTH_NORMALIZED": ("cell contains full-width ASCII forms", "convert to ASCII equivalents", "Unicode width"),
    "MISSING_TOKEN": ("explicit missing token (NA/N/A/空/…)", "write empty cell; classify as missing; no imputation", "dictionary or generic missing token list"),
    "SENTINEL_MISSING": ("numeric missing sentinel (-999 family / dictionary sentinel)", "write empty cell; classify as missing; no imputation", "dictionary sentinel list or conventional sentinel"),
    "NOT_DETECTED_KEEP": ("not-detected token (ND, 未检出, …)", "keep as explicit ND marker; never convert to 0 or impute", "dictionary or generic not-detected tokens"),
    "BELOW_LOD_KEEP": ("censored value written as <LOD", "keep as '<value' marker; never convert to 0 or impute", "censoring pattern"),
    "INVALID_NONNUMERIC": ("non-numeric text in a numeric field", "write empty cell and flag invalid; no imputation", "field is numeric but token unparseable"),
    "NUM_THOUSANDS": ("numeric text contains thousands separators", "remove separators; preserve value", "numeric format parse"),
    "NUM_DECIMAL_COMMA": ("numeric text uses decimal comma", "convert comma decimal to dot", "column/cell comma pattern"),
    "NUM_UNICODE_MINUS": ("numeric text uses Unicode minus/dash", "convert to ASCII minus", "Unicode minus"),
    "NUM_SCI_NOTATION": ("numeric text written as a×10^b", "rewrite as plain/E-notation number preserving value", "scientific notation regex"),
    "NUM_PERCENT_STRIPPED": ("percent sign stored inside numeric cell", "strip % and retain numeric value; unit recorded", "percent suffix"),
    "NUM_PAREN_NEGATIVE": ("parentheses used as negative sign", "convert to leading minus", "accounting negative"),
    "NUM_FORMAT_CLEANED": ("numeric formatting fault (internal spaces/other)", "canonicalize numeric text", "numeric parse"),
    "APPROX_VALUE": ("value carries an approximation marker", "preserve marker and flag; do not present as exact", "scientific measurement semantics"),
    "INLINE_UNIT_STRIPPED": ("unit written inside a numeric cell", "separate unit and apply unit rule", "numeric+unit regex"),
    "UNIT_CONVERT": ("source unit differs from target/canonical unit", "multiply by exact factor (or affine formula); log factor", "dictionary/QC/workorder unit rule"),
    "UNIT_SYMBOL_CANONICAL": ("unit symbol spelling variant (µg/mL, ug/ml, …)", "rewrite to canonical symbol", "unit alias table"),
    "UNIT_LABEL_UPDATED": ("per-row unit column after conversion", "set to target unit", "unit conversion record"),
    "UNIT_UNRESOLVED": ("unit missing, unknown or dimension-incompatible", "leave value unconverted; record uncertainty", "unit registry"),
    "DATE_ISO": ("date/datetime not in ISO 8601", "parse unambiguous date and write ISO 8601", "date pattern / dictionary format"),
    "DATE_AMBIGUOUS": ("day/month order ambiguous", "keep original text; flag for confirmation", "ambiguous date pattern"),
    "DEDUP_EXACT": ("byte-identical cleaned row (no key declared)", "keep first; remove later copies; record", "full-row comparison"),
    "DEDUP_KEY_EXACT": ("duplicate key with identical payload", "keep first; remove later copies; record", "declared/derived key"),
    "DEDUP_KEY_CONFLICT": ("duplicate key with conflicting values", "keep most complete (then first) row; record differences", "key uniqueness rule + completeness"),
    "DEDUP_KEY_MISSING": ("row has empty key", "keep row; flag missing key (never collapse empty keys)", "key completeness"),
    "OUTLIER_IQR": ("value outside Tukey fences on cleaned numeric values", "flag only by default; cap/drop only if rule explicitly says so", "Q1-1.5/3.0*IQR .. Q3+1.5/3.0*IQR"),
    "OUTLIER_MAD": ("modified z-score |0.6745*(x-median)/MAD| > 3.5", "flag only; never silent removal", "robust MAD diagnostic"),
    "RANGE_VIOLATION": ("value outside physical/QC bound from dictionary/rules", "flag only by default; cap/drop only if explicit rule", "per-metric unit/QC rule"),
    "RANGE_CAPPED": ("value outside bound and explicit cap rule", "cap to bound; log before->after", "explicit QC action"),
    "RANGE_DROPPED": ("row violates a bound with explicit drop action", "remove row; retain complete raw row and bound evidence", "explicit QC action"),
    "BELOW_LOD_RULE": ("value below dictionary/workorder LOD threshold", "flag; keep value", "per-metric LOD rule"),
}


class Evidence:
    """Collects rules, cell changes, flags, removed rows and file events for one case."""

    def __init__(self, case_id):
        self.case_id = case_id
        self.rules = OrderedDict()      # key (code, table, column) -> rule dict
        self.changes = []
        self.flags = []
        self.removed_rows = []
        self.file_events = []
        self.duplicate_groups = []
        self.refused = []
        self._counters = Counter()

    def _next(self, prefix, counter_key):
        self._counters[counter_key] += 1
        return f"{prefix}{self._counters[counter_key]:04d}"

    def rule_id(self, code, table=None, column=None, condition=None, action=None, basis=None):
        if code not in RULE_DEFS:
            RULE_DEFS[code] = (condition or code, action or "", basis or "")
        key = (code, table, column)
        if key not in self.rules:
            dc, da, db = RULE_DEFS[code]
            self.rules[key] = {
                "rule_id": f"R{len(self.rules) + 1:02d}", "code": code, "table": table,
                "column": column, "condition": condition or dc, "action": action or da,
                "basis": basis or db, "count": 0,
            }
        r = self.rules[key]
        if condition and condition != r["condition"]:
            pass
        return r["rule_id"]

    def add_change(self, table, source_file, source_row, source_line, output_row, column, column_index,
                   raw_value, cleaned_value, kinds, rule_ids, detail=None):
        rec = {
            "change_id": self._next("C", "change"), "table": table, "source_file": source_file,
            "source_row": source_row, "source_line": source_line, "output_row": output_row,
            "column": column, "column_index": column_index,
            "raw_value": "" if raw_value is None else str(raw_value),
            "cleaned_value": "" if cleaned_value is None else str(cleaned_value),
            "kinds": dedup_keep_order(kinds), "rule_ids": dedup_keep_order(rule_ids),
            "detail": detail or {},
        }
        self.changes.append(rec)
        return rec

    def add_flag(self, table, source_file, source_row, source_line, output_row, column, column_index,
                 kind, value, rule_id, detail=None):
        rec = {
            "flag_id": self._next("F", "flag"), "table": table, "source_file": source_file,
            "source_row": source_row, "source_line": source_line, "output_row": output_row,
            "column": column, "column_index": column_index, "kind": kind,
            "value": "" if value is None else str(value), "rule_id": rule_id,
            "detail": detail or {},
        }
        self.flags.append(rec)
        return rec

    def add_removed(self, table, source_file, source_row, source_line, reason, kept_source_row,
                    raw_row, key_columns, key_values, rule_id, detail=None):
        rec = {
            "removed_id": self._next("D", "removed"), "table": table, "source_file": source_file,
            "source_row": source_row, "source_line": source_line, "reason": reason,
            "kept_source_row": kept_source_row, "raw_row": raw_row,
            "key_columns": key_columns, "key_values": key_values, "rule_id": rule_id,
            "detail": detail or {},
        }
        self.removed_rows.append(rec)
        return rec

    def add_event(self, table, kind, detail, rule_ids):
        rec = {
            "event_id": self._next("E", "event"), "table": table, "kind": kind,
            "detail": detail, "rule_ids": dedup_keep_order(rule_ids),
        }
        self.file_events.append(rec)
        return rec

    def finalize_rules(self):
        """Recompute rule counts from log arrays; assign ids deterministically."""
        counts = Counter()
        for c in self.changes:
            for rid in c["rule_ids"]:
                counts[rid] += 1
        for f in self.flags:
            counts[f["rule_id"]] += 1
        for d in self.removed_rows:
            counts[d["rule_id"]] += 1
        for e in self.file_events:
            for rid in e["rule_ids"]:
                counts[rid] += 1
        out = []
        for r in self.rules.values():
            r = dict(r)
            r["count"] = counts.get(r["rule_id"], 0)
            out.append(r)
        return out


# =============================================================================
# 8. Core cleaning of a single table
# =============================================================================

def _norm_key_value(v: str) -> str:
    t, _ = hygiene_text(v)
    t = unicodedata.normalize("NFKC", t).strip()
    t = re.sub(r"\s+", " ", t).casefold()
    # numeric canonicalization for values like "1.0" vs "1"
    try:
        if re.fullmatch(r"[-+]?\d+(\.\d+)?", t):
            d = Decimal(t)
            if d == d.to_integral():
                return str(d.to_integral())
            return decimal_to_str(d)
    except Exception:
        pass
    return t


def clean_cell(raw, ctx):
    """Clean one cell according to its column context. Returns dict."""
    raw_s = "" if raw is None else str(raw)
    t, hk = hygiene_text(raw)
    kinds = list(hk)
    detail = {}
    if t == "":
        return {"cleaned": "", "status": "missing", "kinds": kinds, "detail": detail, "value": None}
    low = t.lower()

    # dictionary ND codes override everything
    if low in ctx["nd_codes"]:
        return {"cleaned": "ND", "status": "not_detected", "kinds": kinds, "detail": {"matched": "dictionary_nd"}, "value": None}
    if low in ctx["missing_codes"]:
        return {"cleaned": "", "status": "missing", "kinds": kinds + ["MISSING_TOKEN"],
                "detail": {"matched": "dictionary_missing"}, "value": None}

    # Censored bounds: preserve < versus ≤ and any cell-specific unit.
    m_lod = CENSORED_RE.match(t)
    if m_lod:
        num_txt = m_lod.group("number").strip()
        unit_txt = m_lod.group("unit")
        if unit_txt and not unit_known(unit_txt):
            unit_txt = None
        pr = parse_numeric_text(num_txt, ctx)
        if not pr["ok"]:
            return {"cleaned": t, "status": "invalid", "kinds": kinds + ["INVALID_NONNUMERIC"],
                    "detail": {"raw": raw_s, "flagged": "invalid_non_numeric"}, "value": None}
        operator = "≤" if m_lod.group("operator") == "≤" else "<"
        bound = pr["text"]
        cleaned = operator + bound
        detail = {"bound_text": num_txt, "censor_operator": operator}
        if unit_txt:
            detail["inline_unit"] = unit_txt
            cleaned += " " + display_unit(canon_unit(unit_txt))
            kinds.append("INLINE_UNIT_STRIPPED")
        if cleaned != raw_s:
            kinds.append("BELOW_LOD_KEEP")
        kinds.extend(pr["kinds"])
        return {"cleaned": cleaned, "status": "below_lod",
                "kinds": dedup_keep_order(kinds), "detail": detail, "value": pr["value"]}

    # generic not-detected tokens
    low_stripped = low.rstrip(".")
    if low in GENERIC_ND_TOKENS or low_stripped in GENERIC_ND_TOKENS or re.match(r"^(nd|未检出|bdl)\b", low):
        if raw_s != "ND":
            kinds.append("NOT_DETECTED_KEEP")
        return {"cleaned": "ND", "status": "not_detected", "kinds": dedup_keep_order(kinds),
                "detail": {"matched": "generic_nd"}, "value": None}

    # generic missing tokens
    if low in GENERIC_MISSING_TOKENS or re.fullmatch(r"[-—–−/\\?\.]+", t) or low in ctx["missing_codes"]:
        return {"cleaned": "", "status": "missing", "kinds": kinds + ["MISSING_TOKEN"],
                "detail": {"matched": "generic_missing"}, "value": None}

    # ---------------- date column ----------------
    if ctx["kind"] == "date":
        iso, amb = try_parse_date(t, ctx.get("date_format"), ctx.get("default_fmt"))
        if amb:
            return {"cleaned": raw_s if t == raw_s else t, "status": "date_ambiguous",
                    "kinds": kinds, "detail": {"flagged": "date_ambiguous", "raw": raw_s}, "value": None}
        if iso:
            if iso != t or t != raw_s:
                if iso != t:
                    kinds.append("DATE_ISO")
                cleaned = iso
            else:
                cleaned = raw_s
            return {"cleaned": cleaned, "status": "date", "kinds": dedup_keep_order(kinds),
                    "detail": {"iso": iso}, "value": None}
        # unparseable in date column -> keep text, flag invalid date
        return {"cleaned": t, "status": "invalid_date", "kinds": kinds,
                "detail": {"flagged": "invalid_date", "raw": raw_s}, "value": None}

    # ---------------- text column ----------------
    if not ctx["numeric"]:
        return {"cleaned": t, "status": "text", "kinds": kinds, "detail": detail, "value": None}

    # ---------------- numeric column ----------------
    pr = parse_numeric_text(t, ctx)
    if not pr["ok"] and pr["kinds"]:
        kinds.extend(pr["kinds"])
        detail.update(pr["detail"])
    if not pr["ok"]:
        iu = split_inline_unit(t, ctx)
        if iu:
            num_txt, unit_txt = iu
            pr2 = parse_numeric_text(num_txt, ctx)
            if pr2["ok"]:
                kinds.extend(pr2["kinds"])
                kinds.append("INLINE_UNIT_STRIPPED")
                detail.update(pr2["detail"])
                detail["inline_unit"] = unit_txt
                pr = pr2
        if not pr["ok"]:
            return {"cleaned": "", "status": "invalid",
                    "kinds": dedup_keep_order(kinds + ["INVALID_NONNUMERIC"]),
                    "detail": {"raw": raw_s, "flagged": "invalid_non_numeric"}, "value": None}
    kinds.extend(pr["kinds"])
    detail.update(pr["detail"])
    val = pr["value"]
    if val is not None and val in ctx["sentinel_values"]:
        return {"cleaned": "", "status": "missing",
                "kinds": dedup_keep_order(kinds + ["SENTINEL_MISSING"]),
                "detail": {"sentinel": pr["text"], "matched": "sentinel_number"}, "value": None}
    # choose output text
    if pr["kinds"]:
        cleaned = pr["text"]
    elif t != raw_s:
        cleaned = t                       # only hygiene changed (trim etc.)
    else:
        cleaned = raw_s                   # untouched: preserve exact text/precision
    return {"cleaned": cleaned, "status": "approximate" if detail.get("approximate") else "number",
            "kinds": dedup_keep_order(kinds), "detail": detail, "value": val}


def _assign_converted_value(row, index, new_value, target_unit=None):
    """Write a converted number without erasing censoring or approximation semantics."""
    text = decimal_to_str(new_value)
    status = row["status"][index]
    detail = row["detail"][index]
    if status == "below_lod":
        text = (detail.get("censor_operator") or "<") + text
        unit = detail.get("inline_unit")
        if unit:
            output_unit = target_unit or unit
            canon = canon_unit(output_unit)
            text += " " + (display_unit(canon) if canon else str(output_unit))
    elif status == "approximate":
        text = (detail.get("approx_prefix") or "~") + text
    row["cleaned"][index] = text
    row["num"][index] = new_value


def process_table(raw_path: Path, table_label: str, parsed: dict, model: dict, ev: Evidence,
                  out_dir: Path, overrides: dict, table_meta: dict):
    """Clean one parsed table; returns dict with rows/summary for reporting."""
    header_raw = parsed["header"]
    rows_raw = parsed["rows"]
    row_lines = parsed.get("row_lines") or [None] * len(rows_raw)
    cases = model["case_id"]

    # --- normalize header names -------------------------------------------
    header_clean = []
    header_units = {}
    header_changed = 0
    empty_named = 0
    dup_renamed = 0
    seen = Counter()
    for i, h in enumerate(header_raw):
        t, hk = hygiene_text(h)
        if t != str(h):
            header_changed += 1
        if t == "":
            t = f"column_{i+1}"
            empty_named += 1
        base = t
        seen[base.lower()] += 1
        if seen[base.lower()] > 1:
            n = seen[base.lower()]
            t = f"{base}_{n}"
            dup_renamed += 1
        header_clean.append(t)
        # header unit
        m = re.match(r"^\s*(.*?)\s*[\(\[\{]\s*([^\(\)\[\]\{\}]{1,28})\s*[\)\]\}]\s*$", t)
        if m and looks_like_unit_text(m.group(2)):
            header_units[i] = m.group(2).strip()
    if header_changed:
        rid = ev.rule_id("HEADER_CLEANED", table_label)
        ev.add_event(table_label, "HEADER_CLEANED", {"count": header_changed}, [rid])
    if empty_named:
        rid = ev.rule_id("HEADER_EMPTY_NAMED", table_label)
        ev.add_event(table_label, "HEADER_EMPTY_NAMED", {"count": empty_named}, [rid])
    # absorb a units row directly below the header BEFORE column contexts are built
    if parsed.get("unit_row"):
        for i, c in enumerate(parsed["unit_row"]):
            t, _ = hygiene_text(c)
            t = t.strip("()[] ")
            if looks_like_unit_text(t):
                header_units.setdefault(i, t)
    if dup_renamed:
        rid = ev.rule_id("HEADER_DEDUP", table_label)
        ev.add_event(table_label, "HEADER_DEDUP", {"count": dup_renamed}, [rid])
    ncols = len(header_clean)
    nrows = len(rows_raw)

    # --- resolve specs per column -----------------------------------------
    table_specs = []
    col_ctx = []
    all_specs = model["dictionary_specs"] + model.get("harvested_specs", [])
    for i, h in enumerate(header_clean):
        hcore = h
        m = re.match(r"^\s*(.*?)\s*[\(\[\{]\s*([^\(\)\[\]\{\}]{1,28})\s*[\)\]\}]\s*$", h)
        if m and looks_like_unit_text(m.group(2)):
            hcore = m.group(1).strip()
        spec = resolve_spec_for_column(h, hcore, all_specs)
        ov = overrides.get("columns", {}).get(h) or overrides.get("columns", {}).get(hcore)
        if ov:
            spec = dict(spec or {"name": h, "names": [h]})
            spec.update({k: v for k, v in ov.items() if k in ("type", "unit", "target_unit", "range", "outlier_action", "key", "date_format")})
            if "range" in ov and isinstance(ov["range"], list) and len(ov["range"]) == 2:
                spec["range"] = tuple(parse_decimal_loose(x) for x in ov["range"])
        col_vals = [r[i] if i < len(r) else "" for r in rows_raw]
        ctx = build_column_context(i, h, header_units, col_vals, spec, model, hcore)
        if ov:
            if ov.get("key") is not None:
                ctx["key"] = bool(ov["key"])
            if ov.get("target_unit"):
                ctx["target_unit"] = ov["target_unit"]
        table_specs.append(spec)
        col_ctx.append(ctx)
    # overrides: key columns, target unit
    if overrides.get("key_columns"):
        for ki in overrides["key_columns"]:
            for i, h in enumerate(header_clean):
                if norm_name(h) == norm_name(ki) or h == ki:
                    col_ctx[i]["key"] = True
                    if table_specs[i]:
                        table_specs[i]["key"] = True
    for colname, tgt in (overrides.get("target_unit") or {}).items():
        for i, h in enumerate(header_clean):
            if norm_name(h) == norm_name(colname) or h == colname:
                col_ctx[i]["target_unit"] = tgt

    # --- structural events → file events ----------------------------------
    for e in parsed.get("events", []):
        kind = e.get("kind")
        if kind not in RULE_DEFS:
            continue
        rid = ev.rule_id(kind, table_label)
        ev.add_event(table_label, kind, e, [rid])
    if parsed.get("unit_row"):
        rid = ev.rule_id("UNIT_ROW_ABSORBED", table_label)
        ev.add_event(table_label, "UNIT_ROW_ABSORBED", {"cells": parsed["unit_row"]}, [rid])

    # --- rows --------------------------------------------------------------
    rows = []
    for r_i, cells in enumerate(rows_raw):
        row = {
            "source_row": r_i + 1, "source_line": row_lines[r_i] if r_i < len(row_lines) else None,
            "raw": [cells[i] if i < len(cells) else "" for i in range(ncols)],
            "cleaned": [""] * ncols, "status": ["text"] * ncols, "kinds": [[] for _ in range(ncols)],
            "detail": [{} for _ in range(ncols)], "num": [None] * ncols,
            "flags": [], "removed": False, "removed_reason": None, "output_row": None,
        }
        for i in range(ncols):
            res = clean_cell(row["raw"][i], col_ctx[i])
            row["cleaned"][i] = res["cleaned"]
            row["status"][i] = res["status"]
            row["kinds"][i] = res["kinds"]
            row["detail"][i] = res["detail"]
            row["num"][i] = res.get("value")
            if res["status"] == "not_detected":
                key = "ND"
                rid = ev.rule_id("NOT_DETECTED_KEEP", table_label, header_clean[i])
                row["flags"].append({"col": i, "kind": "NOT_DETECTED_KEEP", "detail": {"action": "keep marker, not 0"}, "code": "NOT_DETECTED_KEEP"})
            elif res["status"] == "below_lod":
                row["flags"].append({"col": i, "kind": "BELOW_LOD_KEEP", "detail": {"bound_text": res["detail"].get("bound_text")}, "code": "BELOW_LOD_KEEP"})
            elif res["status"] == "approximate":
                row["flags"].append({"col": i, "kind": "APPROX_VALUE", "detail": res["detail"], "code": "APPROX_VALUE"})
            elif res["status"] == "invalid":
                row["flags"].append({"col": i, "kind": "INVALID_NONNUMERIC", "detail": res["detail"], "code": "INVALID_NONNUMERIC"})
            elif res["status"] == "date_ambiguous":
                row["flags"].append({"col": i, "kind": "DATE_AMBIGUOUS", "detail": res["detail"], "code": "DATE_AMBIGUOUS"})
            elif res["status"] == "invalid_date":
                row["flags"].append({"col": i, "kind": "DATE_AMBIGUOUS", "detail": res["detail"], "code": "DATE_AMBIGUOUS"})
        rows.append(row)

    # --- unit conversion pass ---------------------------------------------
    unit_summary = {"converted_cells": 0, "rows_converted": 0, "unresolved": 0, "columns": {}}
    unit_col_indices = {}
    for ctx in col_ctx:
        if ctx.get("unit_column"):
            uc = ctx["unit_column"]
            for j, h in enumerate(header_clean):
                if norm_name(h) == norm_name(uc) or h == uc:
                    unit_col_indices[ctx["index"]] = j
                    break
    # canonicalize unit-column text (and mark as text)
    for i, ctx in enumerate(col_ctx):
        if ctx.get("unit_column"):
            pass
    for i, ctx in enumerate(col_ctx):
        if not ctx["numeric"] and ctx.get("unit_column"):
            # treat unit column cells as unit labels
            pass
    # determine which columns are unit label columns
    unit_label_cols = set(unit_col_indices.values())
    for j in unit_label_cols:
        for r in rows:
            t = r["cleaned"][j]
            if t:
                cu = canon_unit(t)
                if cu:
                    disp = display_unit(cu)
                    if disp.lower() != t.lower():
                        r["cleaned"][j] = disp
                        r["kinds"][j].append("UNIT_SYMBOL_CANONICAL")
                        ctxj = col_ctx[j]
                        ctxj["_unit_display_touched"] = True
                else:
                    r["flags"].append({"col": j, "kind": "UNIT_UNRESOLVED",
                                       "detail": {"unit_text": t}, "code": "UNIT_UNRESOLVED"})
                    ctxj = col_ctx[j]
                    ctxj["_unit_unresolved"] = ctxj.get("_unit_unresolved", 0) + 1

    for i, ctx in enumerate(col_ctx):
        if not ctx["numeric"]:
            continue
        target = ctx.get("target_unit")
        factors_override = ctx.get("unit_factors")
        single_factor = ctx.get("unit_factor")
        ucol_idx = unit_col_indices.get(i)
        fixed_src = ctx.get("header_unit") or ctx.get("dict_unit")
        col_info = {"column": header_clean[i], "target_unit": target, "source_unit": fixed_src,
                    "mode": None, "converted": 0, "unresolved": 0}
        if factors_override and target:
            col_info["mode"] = "factor_map"
        elif single_factor is not None and target:
            col_info["mode"] = "single_factor"
        elif target and ucol_idx is not None:
            col_info["mode"] = "per_row_unit_column"
        elif target and fixed_src and canon_unit(fixed_src) != canon_unit(target):
            col_info["mode"] = "fixed_unit"
        elif ucol_idx is not None:
            col_info["mode"] = "normalize_only"
        for r in rows:
            if r["removed"]:
                continue
            if r["status"][i] not in ("number", "below_lod", "approximate") or r["num"][i] is None:
                continue
            val = r["num"][i]
            handled = False
            cell_src = r["detail"][i].get("inline_unit") or r["detail"][i].get("unit_hint")
            if cell_src and target:
                newv, info = convert_value(val, cell_src, target, ctx.get("molar_mass"))
                if newv is None:
                    r["flags"].append({"col": i, "kind": "UNIT_UNRESOLVED",
                                       "detail": {"unit_text": cell_src, "to_unit": target,
                                                  "reason": info.get("error")}, "code": "UNIT_UNRESOLVED"})
                    col_info["unresolved"] += 1
                else:
                    _assign_converted_value(r, i, newv, target)
                    r["kinds"][i].append("UNIT_CONVERT")
                    r["detail"][i].update(info)
                    col_info["converted"] += 1
                handled = True
            if handled:
                pass
            elif col_info["mode"] == "single_factor":
                with localcontext() as dctx:
                    dctx.prec = 28
                    newv = val * single_factor
                _assign_converted_value(r, i, newv, target)
                r["num"][i] = newv
                r["kinds"][i].append("UNIT_CONVERT")
                r["detail"][i].update({"from_unit": fixed_src, "to_unit": target,
                                       "factor": factor_to_str(single_factor)})
                col_info["converted"] += 1
                handled = True
            elif col_info["mode"] == "factor_map":
                src_u = None
                if ucol_idx is not None:
                    src_u = r["cleaned"][ucol_idx].strip()
                else:
                    src_u = fixed_src
                f = None
                if src_u and factors_override:
                    for fk, fv in factors_override.items():
                        if fv is not None and (norm_name(fk) == norm_name(src_u) or canon_unit(fk) == canon_unit(src_u)):
                            f = fv
                            break
                if f is None and factors_override.get("*") is not None:
                    f = factors_override["*"]
                if f is None:
                    r["flags"].append({"col": i, "kind": "UNIT_UNRESOLVED",
                                       "detail": {"unit_text": src_u, "reason": "no factor for source unit"}, "code": "UNIT_UNRESOLVED"})
                    col_info["unresolved"] += 1
                else:
                    with localcontext() as dctx:
                        dctx.prec = 28
                        newv = val * f
                    _assign_converted_value(r, i, newv, target)
                    r["num"][i] = newv
                    r["kinds"][i].append("UNIT_CONVERT")
                    r["detail"][i].update({"from_unit": src_u, "to_unit": target, "factor": factor_to_str(f)})
                    col_info["converted"] += 1
                handled = True
            elif col_info["mode"] in ("per_row_unit_column", "normalize_only"):
                src_u = r["cleaned"][ucol_idx].strip() if ucol_idx is not None else ""
                if not src_u:
                    if target:
                        r["flags"].append({"col": i, "kind": "UNIT_UNRESOLVED",
                                           "detail": {"reason": "empty per-row unit"}, "code": "UNIT_UNRESOLVED"})
                        col_info["unresolved"] += 1
                    handled = True
                else:
                    cu_s = canon_unit(src_u)
                    if cu_s is None:
                        r["flags"].append({"col": i, "kind": "UNIT_UNRESOLVED",
                                           "detail": {"unit_text": src_u, "reason": "unknown unit"}, "code": "UNIT_UNRESOLVED"})
                        col_info["unresolved"] += 1
                        handled = True
                    elif target:
                        cu_t = canon_unit(target)
                        if cu_s == cu_t:
                            # update label only
                            if r["cleaned"][ucol_idx] != target:
                                r["cleaned"][ucol_idx] = target
                                r["kinds"][ucol_idx].append("UNIT_LABEL_UPDATED")
                                r["detail"][ucol_idx] = {"to_unit": target}
                            handled = True
                        else:
                            newv, info = convert_value(val, cu_s, target, ctx.get("molar_mass"))
                            if newv is None:
                                r["flags"].append({"col": i, "kind": "UNIT_UNRESOLVED",
                                                   "detail": {"unit_text": src_u, "to_unit": target,
                                                              "reason": info.get("error")}, "code": "UNIT_UNRESOLVED"})
                                col_info["unresolved"] += 1
                            else:
                                _assign_converted_value(r, i, newv, target)
                                r["num"][i] = newv
                                r["kinds"][i].append("UNIT_CONVERT")
                                det = dict(info)
                                det["row_unit_raw"] = src_u
                                r["detail"][i].update(det)
                                col_info["converted"] += 1
                                if r["cleaned"][ucol_idx] != target:
                                    r["cleaned"][ucol_idx] = target
                                    r["kinds"][ucol_idx].append("UNIT_LABEL_UPDATED")
                            handled = True
            elif col_info["mode"] == "fixed_unit":
                newv, info = convert_value(val, fixed_src, target, ctx.get("molar_mass"))
                if newv is None:
                    r["flags"].append({"col": i, "kind": "UNIT_UNRESOLVED",
                                       "detail": {"unit_text": fixed_src, "to_unit": target,
                                                  "reason": info.get("error")}, "code": "UNIT_UNRESOLVED"})
                    col_info["unresolved"] += 1
                else:
                    _assign_converted_value(r, i, newv, target)
                    r["num"][i] = newv
                    r["kinds"][i].append("UNIT_CONVERT")
                    r["detail"][i].update(info)
                    col_info["converted"] += 1
                handled = True
            # inline unit handled during cell cleaning: convert if inline unit stored
            if not handled and r["detail"][i].get("inline_unit"):
                raw_u = r["detail"][i]["inline_unit"]
                det = {"from_unit": raw_u}
                if target:
                    newv, info = convert_value(val, raw_u, target, ctx.get("molar_mass"))
                    if newv is not None:
                        _assign_converted_value(r, i, newv, target)
                        r["num"][i] = newv
                        r["kinds"][i].append("UNIT_CONVERT")
                        r["detail"][i].update(info)
                        col_info["converted"] += 1
                    else:
                        r["flags"].append({"col": i, "kind": "UNIT_UNRESOLVED",
                                           "detail": {"unit_text": raw_u, "to_unit": target,
                                                      "reason": info.get("error")}, "code": "UNIT_UNRESOLVED"})
                        col_info["unresolved"] += 1
                elif header_units.get(i) or ctx.get("dict_unit"):
                    src_fixed = ctx.get("header_unit") or ctx.get("dict_unit")
                    if canon_unit(raw_u) == canon_unit(src_fixed):
                        col_info["converted"] += 0
                    else:
                        r["flags"].append({"col": i, "kind": "UNIT_UNRESOLVED",
                                           "detail": {"unit_text": raw_u, "reason": "no target unit for inline unit"},
                                           "code": "UNIT_UNRESOLVED"})
                        col_info["unresolved"] += 1
                # inline unit handled
        # target present but no source unit at all -> if header/dict unit absent, note only when unit rules mention this metric
        if target and col_info["mode"] is None and fixed_src and canon_unit(fixed_src) == canon_unit(target):
            col_info["mode"] = "already_target"
        if target and col_info["mode"] is None and ucol_idx is None and not fixed_src:
            col_info["mode"] = "no_source_unit"
            # row-level unresolved flag for first numeric cell only (avoid noise)? record one event
            rid = ev.rule_id("UNIT_UNRESOLVED", table_label, header_clean[i])
            ev.add_event(table_label, "UNIT_UNRESOLVED",
                         {"column": header_clean[i], "target_unit": target, "reason": "no source unit could be determined"}, [rid])
            col_info["unresolved"] += 1
        if target and col_info["mode"] is None and fixed_src is None and not ucol_idx:
            pass
        unit_summary["columns"][header_clean[i]] = col_info
        unit_summary["converted_cells"] += col_info["converted"]
        if col_info["converted"]:
            unit_summary["rows_converted"] += 1
        unit_summary["unresolved"] += col_info["unresolved"]

    # --- deduplication -----------------------------------------------------
    # resolve key columns
    key_indices, key_names = resolve_key_columns(header_clean, col_ctx, model, overrides)
    dup_summary = {"key_columns": key_names, "removed": 0, "groups": 0, "exact_removed": 0, "conflict_removed": 0}
    keep_policy = overrides.get("keep_policy") or model["global"].get("keep_policy") or "most_complete"
    removed_rows_raw = []
    if key_indices:
        groups = OrderedDict()
        for r in rows:
            kv = [_norm_key_value(r["cleaned"][k]) for k in key_indices]
            if any(x == "" for x in kv):
                missing_index = next(j for j, x in enumerate(kv) if x == "")
                rid = ev.rule_id("DEDUP_KEY_MISSING", table_label, "+".join(key_names))
                r["flags"].append({"col": key_indices[missing_index], "kind": "DEDUP_KEY_MISSING",
                                   "detail": {"key_columns": key_names, "missing_component": key_names[missing_index]},
                                   "code": "DEDUP_KEY_MISSING"})
                continue
            groups.setdefault(tuple(kv), []).append(r)
        for kv, grp in groups.items():
            if len(grp) < 2:
                continue
            dup_summary["groups"] += 1
            # keeper choice
            def completeness(r):
                return sum(1 for i in range(ncols) if r["status"][i] not in ("missing", "not_detected", "below_lod", "invalid"))
            if keep_policy == "first":
                keeper = grp[0]
            elif keep_policy == "last":
                keeper = grp[-1]
            else:
                keeper = max(grp, key=lambda r: (completeness(r), -r["source_row"]))
            identical_payload = all(
                [x["cleaned"][i] for i in range(ncols) if i not in key_indices] ==
                [keeper["cleaned"][i] for i in range(ncols) if i not in key_indices]
                for x in grp
            )
            diffs = {}
            if not identical_payload:
                for x in grp:
                    if x is keeper:
                        continue
                    for i in range(ncols):
                        if i in key_indices:
                            continue
                        if x["cleaned"][i] != keeper["cleaned"][i]:
                            diffs.setdefault(header_clean[i], []).append(
                                {"source_row": x["source_row"], "value": x["cleaned"][i], "kept_value": keeper["cleaned"][i]})
            code = "DEDUP_KEY_EXACT" if identical_payload else "DEDUP_KEY_CONFLICT"
            rid = ev.rule_id(code, table_label, "+".join(key_names))
            ev.duplicate_groups.append({
                "table": table_label, "key_columns": key_names, "key_values": list(kv),
                "kept_source_row": keeper["source_row"], "removed_source_rows": [x["source_row"] for x in grp if x is not keeper],
                "reason": "identical payload" if identical_payload else "conflicting payload; kept most complete / first",
                "differences": truncate(json.dumps(diffs, ensure_ascii=False), 600) if diffs else None,
            })
            for x in grp:
                if x is keeper:
                    continue
                x["removed"] = True
                x["removed_reason"] = code
                ev.add_removed(table_label, table_label, x["source_row"], x["source_line"], code,
                               keeper["source_row"], x["raw"], key_names, list(kv), rid,
                               {"differences": diffs if not identical_payload else None,
                                "policy": keep_policy if not identical_payload else "first occurrence"})
                dup_summary["removed"] += 1
                if identical_payload:
                    dup_summary["exact_removed"] += 1
                else:
                    dup_summary["conflict_removed"] += 1
    else:
        # no key declared: exact duplicate full cleaned rows only
        seen = {}
        rid = ev.rule_id("DEDUP_EXACT", table_label)
        for r in rows:
            sig = tuple(r["cleaned"])
            if sig in seen:
                r["removed"] = True
                r["removed_reason"] = "DEDUP_EXACT"
                ev.add_removed(table_label, table_label, r["source_row"], r["source_line"], "DEDUP_EXACT",
                               seen[sig], r["raw"], [], [], rid, {"policy": "keep first occurrence"})
                dup_summary["removed"] += 1
                dup_summary["exact_removed"] += 1
            else:
                seen[sig] = r["source_row"]
    # assign output_row
    kept = []
    for r in rows:
        if r["removed"]:
            continue
        r["output_row"] = len(kept)
        kept.append(r)

    # --- outlier / range pass on kept rows ---------------------------------
    outlier_summary = {"columns": {}, "total_flags": 0}
    for i, ctx in enumerate(col_ctx):
        if not ctx["numeric"]:
            continue
        vals = []
        for r in kept:
            if r["status"][i] == "number":
                try:
                    d = Decimal(r["cleaned"][i])
                    if d.is_finite():
                        r["num"][i] = d
                        vals.append(d)
                except Exception:
                    pass
        col_stat = {"n_numeric": len(vals), "range_violations": 0, "outliers_iqr": 0,
                    "outliers_mad": 0, "below_lod_rule": 0, "flagged_cells": 0, "capped": 0, "dropped": 0}
        if not vals:
            outlier_summary["columns"][header_clean[i]] = col_stat
            continue
        nums_f = sorted(float(v) for v in vals)
        n = len(nums_f)
        # --- physical/QC range ---
        rng = ctx.get("range")
        if rng:
            lo, hi = rng
            action = ctx.get("outlier_action") or "flag"
            rid_rv = ev.rule_id("RANGE_VIOLATION", table_label, header_clean[i])
            rid_cap = ev.rule_id("RANGE_CAPPED", table_label, header_clean[i])
            for r in kept:
                if r.get("removed"):
                    continue
                if r["status"][i] != "number" or r["num"][i] is None:
                    continue
                val = r["num"][i]
                hit = None
                if lo is not None and val < lo:
                    hit = ("min", lo)
                elif hi is not None and val > hi:
                    hit = ("max", hi)
                if hit is None:
                    continue
                col_stat["range_violations"] += 1
                bound_kind, bound_val = hit
                if action == "cap":
                    r["cleaned"][i] = decimal_to_str(bound_val)
                    r["num"][i] = bound_val
                    r["kinds"][i].append("RANGE_CAPPED")
                    r["detail"][i].update({"bound": bound_kind, "limit": decimal_to_str(bound_val), "rule": "explicit cap"})
                    col_stat["capped"] += 1
                elif action == "drop":
                    r["removed"] = True
                    r["removed_reason"] = "RANGE_DROPPED"
                    rid_drop = ev.rule_id("RANGE_DROPPED", table_label, header_clean[i])
                    ev.add_removed(table_label, str(raw_path), r["source_row"], r["source_line"],
                                   "RANGE_DROPPED", None, r["raw"], [], [], rid_drop,
                                   {"column": header_clean[i], "bound": bound_kind,
                                    "limit": decimal_to_str(bound_val), "value": decimal_to_str(val),
                                    "policy": "explicit outlier_action=drop"})
                    col_stat["dropped"] += 1
                else:
                    r["flags"].append({"col": i, "kind": "RANGE_VIOLATION",
                                       "detail": {"bound": bound_kind, "limit": decimal_to_str(bound_val),
                                                  "action": "flag (value kept)"}, "code": "RANGE_VIOLATION"})
        # --- LOD rule ---
        lod = ctx.get("lod")
        if lod is not None:
            for r in kept:
                if r.get("removed"):
                    continue
                if r["status"][i] != "number" or r["num"][i] is None:
                    continue
                if r["num"][i] < lod:
                    r["flags"].append({"col": i, "kind": "BELOW_LOD_RULE",
                                       "detail": {"lod": decimal_to_str(lod), "value": r["cleaned"][i]}, "code": "BELOW_LOD_RULE"})
                    col_stat["below_lod_rule"] += 1
        # --- IQR ---
        if n >= 4:
            q1 = _quantile(nums_f, 0.25)
            q3 = _quantile(nums_f, 0.75)
            iqr = q3 - q1
            if iqr > 0:
                lo15, hi15 = q1 - 1.5 * iqr, q3 + 1.5 * iqr
                lo30, hi30 = q1 - 3.0 * iqr, q3 + 3.0 * iqr
                action = ctx.get("outlier_action") or "flag"
                for r in kept:
                    if r.get("removed"):
                        continue
                    if r["status"][i] != "number" or r["num"][i] is None:
                        continue
                    fval = float(r["num"][i])
                    if fval < lo15 or fval > hi15:
                        severe = fval < lo30 or fval > hi30
                        if action == "cap":
                            newv = min(max(fval, lo15), hi15)
                            r["cleaned"][i] = decimal_to_str(Decimal(repr(round(newv, 12))))
                            r["num"][i] = Decimal(r["cleaned"][i])
                            r["kinds"][i].append("RANGE_CAPPED")
                            r["detail"][i].update({"method": "IQR 1.5 fence", "bounds": [round(lo15, 10), round(hi15, 10)]})
                            col_stat["capped"] += 1
                        elif action == "drop":
                            r["removed"] = True
                            r["removed_reason"] = "RANGE_DROPPED"
                            rid_drop = ev.rule_id("RANGE_DROPPED", table_label, header_clean[i])
                            ev.add_removed(table_label, str(raw_path), r["source_row"], r["source_line"],
                                           "RANGE_DROPPED", None, r["raw"], [], [], rid_drop,
                                           {"column": header_clean[i], "method": "IQR 1.5 fence",
                                            "value": decimal_to_str(r["num"][i]),
                                            "policy": "explicit outlier_action=drop"})
                            col_stat["dropped"] += 1
                        else:
                            r["flags"].append({"col": i, "kind": "OUTLIER_IQR",
                                               "detail": {"fences_1.5": [round(lo15, 10), round(hi15, 10)],
                                                          "fences_3.0": [round(lo30, 10), round(hi30, 10)],
                                                          "severe": bool(severe), "action": "flag (value kept)"},
                                               "code": "OUTLIER_IQR"})
                        col_stat["outliers_iqr"] += 1
        # --- modified z-score (MAD) ---
        if n >= 8:
            med = _quantile(nums_f, 0.5)
            devs = sorted(abs(x - med) for x in nums_f)
            mad = _quantile(devs, 0.5)
            if mad > 0:
                for r in kept:
                    if r.get("removed"):
                        continue
                    if r["status"][i] != "number" or r["num"][i] is None:
                        continue
                    fval = float(r["num"][i])
                    mz = 0.6745 * (fval - med) / mad
                    if abs(mz) > 3.5:
                        r["flags"].append({"col": i, "kind": "OUTLIER_MAD",
                                           "detail": {"modified_z": round(mz, 4), "median": med, "mad": mad,
                                                      "action": "flag (value kept)"}, "code": "OUTLIER_MAD"})
                        col_stat["outliers_mad"] += 1
        flagged_rows = {r["source_row"] for r in kept if not r.get("removed")
                        for f in r["flags"] if f["col"] == i and f["kind"] in ("OUTLIER_IQR", "OUTLIER_MAD", "RANGE_VIOLATION")}
        col_stat["flagged_cells"] = len(flagged_rows)
        outlier_summary["columns"][header_clean[i]] = col_stat
        outlier_summary["total_flags"] += len(flagged_rows)

    # Explicit drop actions are applied after diagnostics; rebuild output lineage.
    kept = []
    for r in rows:
        if r["removed"]:
            r["output_row"] = None
            continue
        r["output_row"] = len(kept)
        kept.append(r)

    # --- finalize logs for this table --------------------------------------
    stats_rows = []
    for r in rows:
        if not r["removed"]:
            stats_rows.append(r)
    # changes & flags
    for r in rows:
        for i in range(ncols):
            raw_val = r["raw"][i]
            cleaned_val = r["cleaned"][i]
            kinds = dedup_keep_order(r["kinds"][i] or [])
            if kinds:
                # filter kinds for rules that exist
                rule_ids = []
                for k in kinds:
                    if k in RULE_DEFS or k in ev.rules:
                        rule_ids.append(ev.rule_id(k, table_label, header_clean[i]))
                if rule_ids:
                    ev.add_change(table_label, table_label, r["source_row"], r["source_line"],
                                  r["output_row"], header_clean[i], i, raw_val, cleaned_val,
                                  kinds, rule_ids, r["detail"][i] or {})
        for f in r["flags"]:
            i = f["col"]
            rid = ev.rule_id(f["code"], table_label, header_clean[i])
            ev.add_flag(table_label, table_label, r["source_row"], r["source_line"],
                        r["output_row"], header_clean[i], i, f["kind"], r["cleaned"][i], rid, f["detail"])

    # --- write cleaned csv -------------------------------------------------
    out_name = f"cleaned_{table_meta.get('stem', raw_path.stem)}.csv"
    if table_meta.get("multi"):
        out_name = f"cleaned_{table_meta.get('stem', raw_path.stem)}_{table_meta.get('part', 1)}.csv"
    out_path = out_dir / out_name
    with open(out_path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header_clean)
        for r in kept:
            w.writerow(r["cleaned"])

    table_result = {
        "label": table_label,
        "source": str(raw_path),
        "output": out_name,
        "raw_path": str(raw_path),
        "header": header_clean,
        "header_original": [str(h) for h in header_raw],
        "rows_in": nrows,
        "rows_out": len(kept),
        "rows_removed": nrows - len(kept),
        "columns": ncols,
        "col_ctx": col_ctx,
        "kept_rows": kept,
        "all_rows": rows,
        "unit_summary": unit_summary,
        "dup_summary": dup_summary,
        "outlier_summary": outlier_summary,
        "key_columns": key_names,
        "out_name": out_name,
        "out_path": out_path,
        "header_units": header_units,
    }
    return table_result


def _quantile(sorted_vals, p):
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_vals[0])
    pos = (n - 1) * p
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo]) * (1 - frac) + float(sorted_vals[hi]) * frac


def resolve_key_columns(header_clean, col_ctx, model, overrides):
    """Return (indices, names) of key columns."""
    cands = []
    if overrides.get("key_columns"):
        cands.extend(overrides["key_columns"])
    cands.extend(model.get("key_candidates", []))
    for i, ctx in enumerate(col_ctx):
        if ctx.get("key"):
            cands.insert(0, header_clean[i])
    idxs, names = [], []
    for cand in cands:
        nc = norm_name(cand)
        if not nc:
            continue
        for i, h in enumerate(header_clean):
            if i in idxs:
                continue
            if norm_name(h) == nc or norm_name(re.sub(r"[\(\[].*?[\)\]]", "", h)) == nc:
                idxs.append(i)
                names.append(h)
                break
    return idxs, names


# =============================================================================
# 9. Quality report (recomputed from written file), workorder mapping, result
# =============================================================================

def classify_clean_cell(s: str) -> str:
    """Independent textual classifier used on the WRITTEN cleaned CSV."""
    t = (s or "").strip()
    if t == "":
        return "missing"
    low = t.lower()
    if low in ("nd", "n/d", "not detected", "未检出"):
        return "not_detected"
    if re.match(r"^[<≤]\s*[-+]?\d", t):
        return "below_lod"
    try:
        d = Decimal(t)
        if d.is_finite():
            return "numeric"
    except Exception:
        pass
    if _looks_date_like(t):
        return "date"
    return "other"


def read_cleaned_csv(path: Path):
    with open(path, "r", encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    if not rows:
        return [], []
    return rows[0], rows[1:]


def compute_field_quality(table_res, ev: Evidence):
    """Re-read the written cleaned CSV and compute per-field stats from the file itself."""
    header, data_rows = read_cleaned_csv(table_res["out_path"])
    nrows = len(data_rows)
    per_field = OrderedDict()
    out_name = table_res["out_name"]
    for i, col in enumerate(header):
        ctx = table_res["col_ctx"][i] if i < len(table_res["col_ctx"]) else {}
        spec = ctx.get("spec") or {}
        counts = Counter()
        nums = []
        for r in data_rows:
            cell = r[i] if i < len(r) else ""
            cls = classify_clean_cell(cell)
            counts[cls] += 1
            if cls == "numeric":
                try:
                    nums.append(float(Decimal(cell)))
                except Exception:
                    pass
        # log-derived counts
        changes = [c for c in ev.changes if c["table"] == table_res["label"] and c["column"] == col and c["output_row"] is not None]
        flags = [f for f in ev.flags if f["table"] == table_res["label"] and f["column"] == col]
        outlier_methods = Counter(f["kind"] for f in flags if f["kind"] in ("OUTLIER_IQR", "OUTLIER_MAD", "RANGE_VIOLATION"))
        outlier_cells = len({f["output_row"] for f in flags if f["kind"] in ("OUTLIER_IQR", "OUTLIER_MAD", "RANGE_VIOLATION") and f["output_row"] is not None})
        unit_conv = sum(1 for c in changes if "UNIT_CONVERT" in c["kinds"])
        date_iso = sum(1 for c in changes if "DATE_ISO" in c["kinds"])
        desc = {"n_numeric": len(nums)}
        if nums:
            desc.update({
                "min": round(min(nums), 10), "max": round(max(nums), 10),
                "mean": round(sum(nums) / len(nums), 10),
                "median": round(_quantile(sorted(nums), 0.5), 10),
            })
            if len(nums) >= 2:
                mean = sum(nums) / len(nums)
                var = sum((x - mean) ** 2 for x in nums) / (len(nums) - 1)
                desc["sd"] = round(math.sqrt(var), 10)
            else:
                desc["sd"] = None
        per_field[col] = {
            "table": table_res["label"],
            "output_file": out_name,
            "column": col,
            "dictionary_field": spec.get("name") if spec else None,
            "declared_type": spec.get("type") if spec else None,
            "unit": ctx.get("dict_unit") or ctx.get("header_unit"),
            "target_unit": ctx.get("target_unit"),
            "rows": nrows,
            "cells": nrows,
            "numeric": counts.get("numeric", 0),
            "missing": counts.get("missing", 0),
            "not_detected": counts.get("not_detected", 0),
            "below_lod": counts.get("below_lod", 0),
            "date": counts.get("date", 0),
            "other": counts.get("other", 0),
            "missing_rate": round(counts.get("missing", 0) / nrows, 6) if nrows else 0.0,
            "changed_cells": len(changes),
            "outliers_flagged": outlier_cells,
            "outlier_methods": dict(outlier_methods),
            "unit_conversions": unit_conv,
            "dates_normalised": date_iso,
            "descriptive": desc,
        }
    return per_field, nrows


def build_quality_report(case_id, tables_res, ev: Evidence, per_field_all, model):
    inputs = []
    totals = Counter()
    all_field = []
    for t in tables_res:
        pf = per_field_all.get(t["out_name"], OrderedDict())
        all_field.extend(pf.values())
        t_tot = {
            "rows": t["rows_out"],
            "missing": sum(f["missing"] for f in pf.values()),
            "not_detected": sum(f["not_detected"] for f in pf.values()),
            "below_lod": sum(f["below_lod"] for f in pf.values()),
            "numeric": sum(f["numeric"] for f in pf.values()),
            "other": sum(f["other"] for f in pf.values()),
            "changed_cells": sum(f["changed_cells"] for f in pf.values()),
            "outliers_flagged": sum(f["outliers_flagged"] for f in pf.values()),
            "unit_conversions": sum(f["unit_conversions"] for f in pf.values()),
            "dates_normalised": sum(f["dates_normalised"] for f in pf.values()),
        }
        inputs.append({
            "table": t["label"], "source": t["source"], "output": t["out_name"],
            "rows_in": t["rows_in"], "rows_out": t["rows_out"], "rows_removed": t["rows_removed"],
            "columns": t["columns"], "header": t["header"],
            "duplicates": t["dup_summary"], "units": t["unit_summary"],
            "outliers": t["outlier_summary"],
            "totals": t_tot,
        })
        totals["rows_in"] += t["rows_in"]
        totals["rows_out"] += t["rows_out"]
        totals["rows_removed"] += t["rows_removed"]
        for k in ("missing", "not_detected", "below_lod", "numeric", "other", "changed_cells",
                  "outliers_flagged", "unit_conversions", "dates_normalised"):
            totals[k] += t_tot[k]
        totals["cells_out"] += t["rows_out"] * t["columns"]
    totals["tables"] = len(tables_res)
    totals["rule_count"] = len(ev.rules)
    totals["change_count"] = len(ev.changes)
    totals["flag_count"] = len(ev.flags)
    totals["duplicates_removed"] = sum(1 for d in ev.removed_rows if str(d.get("reason", "")).startswith("DEDUP_"))
    totals["quality_control_removed"] = sum(1 for d in ev.removed_rows if not str(d.get("reason", "")).startswith("DEDUP_"))
    totals["approximate"] = sum(1 for f in ev.flags if f["kind"] == "APPROX_VALUE")
    report = {
        "case_id": case_id,
        "generated_at": iso_now(),
        "tool": {"name": TOOL_NAME, "version": VERSION},
        "inputs": inputs,
        "totals": dict(totals),
        "fields": all_field,
        "consistency": {"checked": True, "mismatches": []},
    }
    # internal consistency: in-memory status counts vs re-read counts
    mismatches = []
    for t in tables_res:
        pf = per_field_all.get(t["out_name"], {})
        for i, col in enumerate(t["header"]):
            mem = Counter(r["status"][i] for r in t["kept_rows"])
            mem_map = {
                "missing": mem.get("missing", 0),
                "not_detected": mem.get("not_detected", 0),
                "below_lod": mem.get("below_lod", 0),
            }
            f = pf.get(col)
            if not f:
                continue
            for k, mv in mem_map.items():
                if f[k] != mv:
                    mismatches.append({"table": t["label"], "column": col, "kind": k,
                                       "in_memory": mv, "re_read_file": f[k]})
    report["consistency"]["mismatches"] = mismatches
    report["consistency"]["report_matches_output"] = len(mismatches) == 0
    return report


def build_faults_summary(ev: Evidence, tables_res):
    """Group detected faults by category with locators."""
    by_kind = defaultdict(list)
    for c in ev.changes:
        for k in c["kinds"]:
            by_kind[k].append({"change_id": c["change_id"], "table": c["table"],
                               "source_row": c["source_row"], "column": c["column"],
                               "raw": truncate(c["raw_value"], 60), "cleaned": truncate(c["cleaned_value"], 60)})
    for f in ev.flags:
        by_kind[f["kind"]].append({"flag_id": f["flag_id"], "table": f["table"],
                                   "source_row": f["source_row"], "column": f["column"],
                                   "value": truncate(f["value"], 60)})
    for e in ev.file_events:
        by_kind[e["kind"]].append({"event_id": e["event_id"], "table": e["table"],
                                   "detail": truncate(json.dumps(e["detail"], ensure_ascii=False), 160)})
    for d in ev.removed_rows:
        by_kind[d["reason"]].append({"removed_id": d["removed_id"], "table": d["table"],
                                     "source_row": d["source_row"],
                                     "duplicate_of": d["kept_source_row"]})
    out = []
    for kind, locs in sorted(by_kind.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        out.append({"kind": kind, "count": len(locs), "examples": locs[:5]})
    return out


WORKORDER_TOPICS = [
    ("encoding", ["编码", "乱码", "encoding", "utf-8", "utf8", "gbk", "gb18030", "mojibake", "bom"]),
    ("missing", ["缺失", "缺测", "空值", "未检出", "检出限", "哨兵", "插补", "填补", "missing", "sentinel", "not detected", "imput", "na "]),
    ("outlier", ["异常", "离群", "极值", "质控", "qc", "范围", "越界", "超限", "界限", "阈值", "outlier", "range", "iqr", "mad", "bound"]),
    ("duplicate", ["重复", "去重", "主键", "唯一键", "duplicate", "dedup", "primary key", "unique key"]),
    ("unit", ["单位", "换算", "转换", "归一", "unit", "convert", "mg/l", "μg", "µg", "ug/", "mg/kg", "mol/l"]),
    ("date", ["日期", "时间", "date", "iso"]),
    ("format", ["精度", "有效位", "小数", "科学计数", "千分位", "thousands", "decimal", "precision", "格式"]),
    ("report", ["报告", "质量", "对账", "一致", "report", "quality", "consistency"]),
    ("rules", ["规则", "可复现", "复跑", "日志", "快照", "版本", "rule", "reproduc", "log", "snapshot"]),
    ("structure", ["表头", "行", "列", "结构", "header", "column", "delimiter", "分隔符", "表注", "脚注"]),
    ("stats", ["统计", "均值", "汇总", "summary", "mean", "median", "平均"]),
]


def map_workorder_completion(workorder_items, quality_report):
    totals = quality_report["totals"]
    evidence_map = {
        "encoding": "quality_report.json#inputs[*].faults / cleaning_log.json#file_events",
        "missing": "quality_report.json#fields[*].missing,not_detected,below_lod",
        "outlier": "quality_report.json#fields[*].outliers_flagged / cleaning_log.json#flags",
        "duplicate": "quality_report.json#inputs[*].duplicates / cleaning_log.json#removed_rows",
        "unit": "quality_report.json#inputs[*].units / cleaning_log.json#changes(kind=UNIT_CONVERT)",
        "date": "cleaning_log.json#changes(kind=DATE_ISO)",
        "format": "cleaning_log.json#changes(kind=NUM_*)",
        "report": "quality_report.json + verification.json",
        "rules": "rules_applied.json + provenance.json",
        "structure": "quality_report.json#inputs[*].header / cleaning_log.json#file_events",
        "stats": "quality_report.json#fields[*].descriptive",
    }
    count_map = {
        "missing": totals.get("missing", 0) + totals.get("not_detected", 0) + totals.get("below_lod", 0),
        "outlier": totals.get("outliers_flagged", 0),
        "duplicate": totals.get("duplicates_removed", 0),
        "unit": totals.get("unit_conversions", 0),
        "date": totals.get("dates_normalised", 0),
        "format": sum(1 for k in ("changed_cells",) if True) and totals.get("changed_cells", 0),
        "report": len(quality_report.get("consistency", {}).get("mismatches", [])),
        "rules": totals.get("rule_count", 0),
        "structure": totals.get("tables", 0),
        "stats": totals.get("rows_out", 0),
        "encoding": totals.get("tables", 0),
    }
    out = []
    for it in workorder_items:
        text = it["text"]
        low = text.lower()
        matched = []
        for topic, kws in WORKORDER_TOPICS:
            if any(kw in low for kw in kws):
                matched.append(topic)
        if matched:
            out.append({
                "id": it["id"], "text": truncate(text, 200), "source": it.get("source"),
                "topics": matched,
                "status": "covered",
                "handled_by": [evidence_map[t] for t in matched],
                "evidence_counts": {t: count_map.get(t, 0) for t in matched},
            })
        elif re.search(r"(清洗|处理|整理|规范|clean|process|prepare|harmoni[sz]e)[^。；;\n]{0,30}"
                       r"(输入|数据|表|文件|csv|tsv|xlsx|json|输出|output|目录)|"
                       r"(写入|输出到|保存到|放到|write\s+to|save\s+to|place\s+in)[^。；;\n]{0,25}(输出|output|目录|/app)", low):
            # generic goal sentence ("请清洗输入目录中的数据并写入输出目录") - covered by the default pipeline itself
            out.append({
                "id": it["id"], "text": truncate(text, 200), "source": it.get("source"),
                "topics": ["general"], "status": "covered",
                "handled_by": ["default full pipeline (clean_research_data.py run_pipeline)"],
                "evidence_counts": {"tables": totals.get("tables", 0), "rows_out": totals.get("rows_out", 0)},
                "note": "generic overall instruction; no specific requirement keyword, executed by the default pipeline",
            })
        else:
            out.append({
                "id": it["id"], "text": truncate(text, 200), "source": it.get("source"),
                "topics": [], "status": "review",
                "handled_by": ["general cleaning pipeline; no keyword-matched capability"],
                "evidence_counts": {},
            })
    return out


# ---- contract field resolution -------------------------------------------

CONTRACT_TOPIC_KEYWORDS = [
    ("cleaned_table", ["cleaned", "清洗后", "清洗结果", "clean_table", "clean_data", "cleaned_data", "cleaned_table", "清洗表"]),
    ("quality_report", ["quality_report", "质量报告", "report", "质量"]),
    ("cleaning_log", ["cleaning_log", "change_log", "changelog", "日志", "改动", "changes", "变更"]),
    ("rules", ["rules", "规则", "rule_table", "规则表"]),
    ("anomalies", ["anomal", "异常", "issue", "问题"]),
    ("uncertainty", ["uncertain", "不确定", "limitation", "限制"]),
    ("verification", ["verif", "self_check", "自查", "校验", "复核"]),
    ("sources", ["source", "来源", "input", "输入"]),
    ("statistics", ["stat", "统计", "summary", "汇总", "均值"]),
    ("faults", ["fault", "故障", "缺陷", "defect"]),
    ("charts", ["chart", "figure", "图", "可视"]),
    ("code", ["code", "script", "代码", "脚本"]),
    ("status", ["status", "状态"]),
    ("summary", ["summary", "摘要", "结论", "answer", "回答"]),
    ("workorder", ["workorder", "work_order", "工单", "完成情况"]),
    ("evidence", ["evidence", "证据", "provenance"]),
    ("missing", ["missing", "缺失", "未检出"]),
    ("outliers", ["outlier", "异常值", "离群"]),
    ("duplicates", ["duplicate", "重复", "去重"]),
    ("conversions", ["convert", "单位", "换算"]),
]


def _contract_expected_type(spec_text):
    if not isinstance(spec_text, str) or not spec_text.strip().startswith("{"):
        return None
    try:
        spec = json.loads(spec_text)
    except Exception:
        return None
    if not isinstance(spec, dict):
        return None
    value = spec.get("type")
    if isinstance(value, str):
        return value.lower()
    if isinstance(value, list):
        return [str(x).lower() for x in value]
    return None


def _matches_contract_type(value, expected):
    if expected is None:
        return True
    choices = expected if isinstance(expected, list) else [expected]
    checks = {
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v),
        "boolean": lambda v: isinstance(v, bool),
        "null": lambda v: v is None,
    }
    return any(checks.get(choice, lambda _v: True)(value) for choice in choices)


def resolve_contract_value(field, spec_text, ctx):
    """Map only semantically related evidence and enforce declared JSON Schema primitive types."""
    name = field.lower()
    desc = (spec_text or "").lower()

    def pick(hay, allow_code=False):
        if name in ("case_id", "caseid"):
            return ctx["case_id"]
        if name in ("status", "状态"):
            return ctx["result"]["status"]
        if name in ("summary", "结论", "answer", "摘要"):
            return ctx["result"]["summary"]
        if "duplicate" in name or "dedup" in name:
            if any(k in name for k in ("count", "number", "total", "removed", "rows")):
                return ctx["result"]["duplicates"]["removed_rows"]
        if "missing" in name and any(k in name for k in ("count", "number", "total", "cells")):
            return ctx["result"]["missing"]["missing_cells"]
        if "outlier" in name and any(k in name for k in ("count", "number", "total", "cells")):
            return ctx["result"]["outliers"]["flagged_cells"]
        for topic, kws in CONTRACT_TOPIC_KEYWORDS:
            if topic == "code" and not allow_code:
                continue
            if any(kw in hay for kw in kws):
                return ctx["topics"].get(topic)
        return None

    # Field name is authoritative. Description text is only a secondary hint and
    # can never select unrelated code merely because the key is "description".
    val = pick(name, allow_code=True)
    if val is None:
        val = pick(name + " " + desc, allow_code=False)
    if val is None:
        return None, "unmapped"
    expected = _contract_expected_type(spec_text)
    if not _matches_contract_type(val, expected):
        return None, f"type_mismatch: expected {expected}, got {type(val).__name__}"
    if isinstance(val, str) and val in ctx["file_refs"]:
        return ctx["file_refs"][val], "mapped"
    return val, "mapped"


# =============================================================================
# 10. Input discovery
# =============================================================================

def discover_inputs(input_dir: Path):
    """Return dict(case_file, task_text, docs_text, data_files, doc_files, all_files)."""
    case_file = None
    if (input_dir / "case.json").is_file():
        case_file = input_dir / "case.json"
    else:
        cands = sorted([p for p in input_dir.glob("*.json") if p.name.lower() in ("case.json", "input.json", "task.json")])
        if cands:
            case_file = cands[0]
    task_text = ""
    for cand in ("task.md", "task.txt", "instruction.md", "instructions.md", "prompt.md", "README.md"):
        p = input_dir / cand
        if p.is_file():
            try:
                t, _ = decode_bytes(p.read_bytes())
                task_text = (task_text + "\n" + t).strip()
            except Exception:
                pass
    docs_text = ""
    doc_files = []
    for p in sorted(input_dir.rglob("*")):
        if not p.is_file():
            continue
        if p.is_symlink():
            continue
        ext = p.suffix.lower()
        if ext in DOC_EXTS and p.name.lower() != "task.md":
            try:
                t, _ = decode_bytes(p.read_bytes())
                docs_text += "\n" + t
                doc_files.append(p)
            except Exception:
                pass
    if not case_file and task_text:
        # maybe case json named differently: find a json that parses to dict with case_id/dictionary
        for p in sorted(input_dir.glob("*.json")):
            try:
                d = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                if isinstance(d, dict) and any(k in d for k in ("case_id", "dictionary", "workorder", "inputs", "data_dictionary")):
                    case_file = p
                    break
            except Exception:
                continue
    return {"case_file": case_file, "task_text": task_text, "docs_text": docs_text,
            "doc_files": doc_files}


def discover_tables(input_dir: Path, model: dict, skip_paths):
    """Find candidate table sources. Returns list of (raw_path, parsed_dict, table_label, meta)."""
    results = []
    skip = {p.resolve() for p in skip_paths if p}
    candidate_files = []
    for p in sorted(input_dir.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        if p.resolve() in skip:
            continue
        ext = p.suffix.lower()
        if ext not in TABLE_EXTS:
            continue
        if SKIP_NAME_RE.match(p.name):
            continue
        if p.name in (model.get("_case_name"), "task.md"):
            continue
        candidate_files.append(p)
    # case.json may be a table? no, skip the case file itself
    for p in candidate_files:
        ext = p.suffix.lower()
        relative_name = p.relative_to(input_dir).as_posix()
        label = relative_name
        stem = p.stem
        if p.parent.resolve() != input_dir.resolve():
            slug = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", str(Path(relative_name).with_suffix(""))).strip("_")
            stem = f"{slug}_{sha256_bytes(relative_name.encode('utf-8'))[:8]}"
        try:
            if ext in (".xlsx", ".xlsm"):
                parts = parse_xlsx(p)
                for pi, parsed in enumerate(parts):
                    if not parsed.get("rows"):
                        continue
                    multi = len(parts) > 1
                    lab = f"{label}#{parsed.get('sheet', pi+1)}" if multi else label
                    results.append((p, parsed, lab, {"stem": f"{stem}_{re.sub(r'[^A-Za-z0-9]+','_', str(parsed.get('sheet', pi+1)))}" if multi else stem,
                                                      "multi": multi, "part": pi + 1, "form": "xlsx"}))
                continue
            if ext in (".sqlite", ".sqlite3", ".db"):
                parts = parse_sqlite_tables(p)
                for pi, parsed in enumerate(parts):
                    multi = len(parts) > 1
                    results.append((p, parsed, f"{label}#{parsed.get('sheet', pi+1)}" if multi else label,
                                    {"stem": stem, "multi": multi, "part": pi + 1, "form": "sqlite"}))
                continue
            raw = p.read_bytes()
            text, dinfo = decode_bytes(raw)
            if ext in (".json", ".jsonl", ".ndjson"):
                parsed = parse_json_table(text)
                if parsed and parsed.get("rows") is not None:
                    parsed["_decode"] = dinfo
                    parsed["_format"] = "json"
                    results.append((p, parsed, label, {"stem": stem, "multi": False, "part": 1, "form": "json"}))
                continue
            # text-like: must look tabular (>=2 lines with delimiter or consistent width)
            if not text.strip():
                continue
            delim, modal_cols = sniff_delimiter(text)
            non_empty_lines = [ln for ln in text.splitlines() if ln.strip()]
            if modal_cols < 2 and len(non_empty_lines) < 2:
                continue
            parsed = parse_delimited_table(text)
            if not parsed["header"] or not parsed["rows"]:
                continue
            parsed["_decode"] = dinfo
            parsed["_format"] = ext.lstrip(".")
            results.append((p, parsed, label, {"stem": stem, "multi": False, "part": 1, "form": ext.lstrip(".")}))
        except Exception as exc:
            # record a failed file event later via special entry
            results.append((p, {"_error": f"{type(exc).__name__}: {exc}"}, label, {"stem": stem, "form": ext.lstrip(".")}))
            continue
    # fallback 1: inline tables inside case.json
    if not results and isinstance(model.get("case_json"), dict):
        inline = extract_inline_tables(model["case_json"])
        for idx, (name, header, rows) in enumerate(inline):
            parsed = {"header": header, "rows": rows, "events": [], "delimiter": "inline-json",
                      "notes": ["embedded in case.json"], "row_lines": [None] * len(rows), "unit_row": None}
            results.append((Path(f"case.json#{name}"), parsed, f"inline_{name}", {"stem": f"inline_{name}", "multi": False, "part": 1, "form": "inline"}))
    # fallback 2: markdown tables in docs/task text if still nothing
    if not results:
        combined = (model.get("docs_text") or "") + "\n" + (model.get("task_text") or "")
        for ti, tbl in enumerate(parse_markdown_tables(combined)):
            header_tokens = {norm_token(h) for h in tbl["header"]}
            if ({"name", "type"} & header_tokens and {"unit", "description", "units", "range", "说明", "单位"} & header_tokens) \
                    or {"字段", "类型"}.issubset(header_tokens):
                continue  # data dictionary / field documentation, not observations
            if len(tbl["rows"]) >= 1 and len(tbl["header"]) >= 2:
                parsed = {"header": tbl["header"], "rows": tbl["rows"], "events": [], "delimiter": "markdown",
                          "notes": ["markdown fallback"], "row_lines": [None] * len(tbl["rows"]), "unit_row": None}
                results.append((Path(f"markdown_table_{ti+1}"), parsed, f"markdown_table_{ti+1}",
                                {"stem": f"markdown_table_{ti+1}", "multi": False, "part": 1, "form": "markdown"}))
    return results


def extract_inline_tables(case_json):
    """Find only explicit record-data containers; never treat metadata as measurements."""
    out = []
    allowed = {"data", "rows", "records", "values", "items", "table", "measurements", "observations",
               "dataset", "recordsdata", "实验数据", "测量数据", "观测数据"}
    metadata = DICT_CONTAINER_TOKENS | {"workorder", "workorders", "rules", "units", "outputcontract",
                                       "fields", "variables", "steps", "instructions", "工单", "规则"}
    for path, d in iter_dicts(case_json, max_depth=4):
        for k, v in d.items():
            nk = norm_token(k)
            if nk in metadata or nk not in allowed:
                continue
            if isinstance(v, list) and len(v) >= 1 and all(isinstance(x, dict) for x in v):
                keys = []
                for x in v[:20]:
                    for kk in x.keys():
                        if kk not in keys:
                            keys.append(kk)
                if len(keys) >= 2 and all(len(x) >= 1 for x in v):
                    header = [str(kk) for kk in keys]
                    rows = [[to_str(x.get(kk)) for kk in keys] for x in v]
                    out.append((str(k), header, rows))
    return out[:20]


# =============================================================================
# 11. Main pipeline
# =============================================================================

class UnsafePathError(ValueError):
    pass


def _path_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def validate_work_paths(input_dir: Path, output_dir: Path, work_dir: Path):
    inp, out, work = input_dir.resolve(), output_dir.resolve(), work_dir.resolve()
    if _path_within(out, inp) or _path_within(inp, out):
        raise UnsafePathError("input and output directories must be disjoint; no path may contain the other")
    if _path_within(work, inp) or _path_within(inp, work):
        raise UnsafePathError("input and work directories must be disjoint; no path may contain the other")
    if out == work:
        raise UnsafePathError("output and work directories must differ")


def run_pipeline(input_dir: Path, output_dir: Path, work_dir: Path, overrides_path: Path = None):
    validate_work_paths(input_dir, output_dir, work_dir)
    t0 = time.time()
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "original").mkdir(parents=True, exist_ok=True)
    overrides = {}
    if overrides_path and overrides_path.is_file():
        try:
            overrides = load_json(overrides_path)
        except Exception:
            overrides = {}
    # backup previous result
    prev = output_dir / "result.json"
    if prev.is_file():
        try:
            shutil.copy2(prev, work_dir / "result.prev.json")
        except Exception:
            pass

    disc = discover_inputs(input_dir)
    case_path = disc["case_file"]
    model = build_case_model(case_path, input_dir, disc["docs_text"], disc["task_text"]) if True else None
    model["_case_name"] = case_path.name if case_path else None
    early_result = {
        "case_id": model["case_id"], "task": "科研数据清洗与处理", "status": "partial",
        "status_reason": "in_progress: input/model discovered; cleaning and verification not yet complete",
        "generated_at": iso_now(), "tool": {"name": TOOL_NAME, "version": VERSION},
        "summary": {"text": "部分结果：已读取输入与案例模型，清洗尚未完成。", "verification_passed": False},
        "sources": [], "uncertainty": ["run in progress; no cleaned table should be consumed yet"],
        "limitations": ["partial early result"], "changes": [], "rules": [], "anomalies": [],
        "output_contract": model["contract"].get("raw"),
    }
    for contract_name in model["contract"].get("fields", {}):
        early_result.setdefault(contract_name, {"_status": "not_produced", "note": "run in progress"})
    jdump(early_result, output_dir / "result.json")
    ev = Evidence(model["case_id"])

    # snapshot every source file in /input
    snap_dir = output_dir / "original"
    sources = []
    snap_hashes = {}
    for p in sorted(input_dir.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        rel = p.relative_to(input_dir)
        try:
            target = snap_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, target)
            h = sha256_file(p)
            snap_hashes[str(rel)] = h
        except Exception:
            h = None
        role = "case" if p == case_path else ("task" if p.name.lower() in ("task.md", "task.txt") else
                                             ("doc" if p.suffix.lower() in DOC_EXTS else "data"))
        sources.append({"path": str(p), "relative_path": str(rel), "role": role, "sha256": h})

    # discover tables
    skip_paths = {case_path} if case_path else set()
    tables_found = discover_tables(input_dir, model, skip_paths)
    # error entries from discovery
    valid_tables = []
    for raw_path, parsed, label, meta in tables_found:
        if "_error" in parsed:
            ev.add_event(label, "ARTIFACT_DROPPED", {"error": parsed["_error"], "path": str(raw_path)}, [])
            continue
        valid_tables.append((raw_path, parsed, label, meta))

    tables_res = []
    file_infos = []
    for raw_path, parsed, label, meta in valid_tables:
        dinfo = parsed.get("_decode") or {}
        try:
            tmeta = dict(meta)
            tmeta.setdefault("stem", raw_path.stem)
            tr = process_table(raw_path, label, parsed, model, ev, output_dir, overrides, tmeta)
            tables_res.append(tr)
            # record file-level events for decode/delimiter/encoding
            rid_list = []
            if dinfo.get("encoding") and dinfo["encoding"] not in ("utf-8",):
                rid = ev.rule_id("ENCODING_DECODE", label)
                rid_list.append(rid)
            if dinfo.get("bom"):
                rid = ev.rule_id("ENCODING_DECODE", label)
                if rid not in rid_list:
                    rid_list.append(rid)
            if dinfo.get("mojibake_repaired"):
                rid = ev.rule_id("MOJIBAKE_REPAIR", label)
                rid_list.append(rid)
            if rid_list:
                ev.add_event(label, "ENCODING_DECODE", {
                    "encoding": dinfo.get("encoding"), "bom": dinfo.get("bom"),
                    "mojibake_repaired": dinfo.get("mojibake_repaired"),
                    "replacement_chars": dinfo.get("replacement_chars"),
                    "delimiter": parsed.get("delimiter"),
                }, rid_list)
            file_infos.append({
                "table": label, "path": str(raw_path), "format": meta.get("form"),
                "encoding": dinfo.get("encoding"), "bom": dinfo.get("bom"),
                "mojibake_repaired": dinfo.get("mojibake_repaired"),
                "replacement_chars": dinfo.get("replacement_chars"),
                "delimiter": parsed.get("delimiter"),
                "preamble_events": sum(1 for e in parsed.get("events", []) if e.get("kind") == "PREAMBLE_DROPPED"),
                "footer_events": sum(1 for e in parsed.get("events", []) if e.get("kind") == "FOOTER_DROPPED"),
                "notes": parsed.get("notes", [])[:20],
                "sha256": sha256_file(raw_path) if raw_path.is_file() else None,
                "decode_notes": dinfo.get("notes", []),
            })
        except Exception as exc:
            ev.add_event(label, "ARTIFACT_DROPPED", {"error": f"{type(exc).__name__}: {exc}", "stage": "clean"}, [])

    # single table: alias copies
    alias_files = []
    if len(tables_res) == 1:
        src_csv = tables_res[0]["out_path"]
        for alias in ("cleaned_table.csv", "cleaned_data.csv"):
            try:
                shutil.copy2(src_csv, output_dir / alias)
                alias_files.append(alias)
            except Exception:
                pass

    # ---- quality report -----------------------------------------------
    per_field_all = OrderedDict()
    for tr in tables_res:
        pf, _n = compute_field_quality(tr, ev)
        per_field_all[tr["out_name"]] = pf
    quality_report = build_quality_report(model["case_id"], tables_res, ev, per_field_all, model)
    quality_report["file_evidence"] = file_infos
    # anomalies aggregated for result.json
    anomalies = []
    for f_sum in build_faults_summary(ev, tables_res):
        anomalies.append({"kind": f_sum["kind"], "count": f_sum["count"],
                          "examples": f_sum["examples"][:3]})
    faults = build_faults_summary(ev, tables_res)

    # ---- rules & notes -----------------------------------------------
    rules_list = ev.finalize_rules()
    refused = model.get("requested_missing_actions", [])
    rules_doc = {
        "case_id": model["case_id"],
        "tool_version": VERSION,
        "rules": rules_list,
        "refused_actions": [
            {"requested": r, "reason": "organizer constraint: do not impute missing/invalid source values; kept as missing marker"}
            for r in refused
        ],
        "precedence": [
            "1. dictionary / per-metric QC rules (field semantics, unit, bounds, sentinels, key)",
            "2. explicit cleaning workorder (target units, dedup/keep policy, output contract)",
            "3. organizer constraint (never overwrite source, never impute missing/invalid values)",
            "4. conservative defaults (flag missing, flag outliers, keep first duplicate, no deletion)",
        ],
    }

    # ---- uncertainty & limitations ------------------------------------
    uncertainties = []
    limitations = []
    if not model["dictionary_specs"] and not model.get("harvested_specs"):
        uncertainties.append("未在 case.json/材料中识别到数据字典；字段类型仅按表头与取值分布保守判定，建议人工复核。")
    if not model["unit_rules"] and not any(ctx.get("target_unit") for tr in tables_res for ctx in tr["col_ctx"]):
        uncertainties.append("未发现明确的单位换算目标；保留原单位，仅规范化单位符号。")
    if not model["workorder_items"]:
        uncertainties.append("未解析到明确清洗工单；按通用清洗流程与案例约束执行。")
    if refused:
        uncertainties.append(f"字典/规则要求对缺失值执行插补/补零（{len(refused)} 处），因赛题约束禁止插补源缺失/无效值，已拒绝执行并保留缺失标记。")
    for tr in tables_res:
        for col, info in tr["unit_summary"]["columns"].items():
            if info.get("unresolved"):
                uncertainties.append(f"{tr['label']}:{col} 有 {info['unresolved']} 个单元格单位缺失/未知/维度不兼容，未换算，保留原值（见 cleaning_log flags UNIT_UNRESOLVED）。")
        # ambiguous / invalid dates
        for f in ev.flags:
            pass
    flagged_ambiguous = [f for f in ev.flags if f["kind"] in ("DATE_AMBIGUOUS",)]
    if flagged_ambiguous:
        uncertainties.append(f"{len(flagged_ambiguous)} 个日期存在日/月顺序歧义或无法解析，已保留原值并标记 DATE_AMBIGUOUS。")
    conflict_groups = [g for g in ev.duplicate_groups if g.get("differences")]
    if conflict_groups:
        uncertainties.append(f"{len(conflict_groups)} 组重复主键记录内容不一致；已按最完整（其次首次出现）保留并在 duplicate_groups 中列出差异，建议人工确认。")
    if any(f["kind"] == "OUTLIER_IQR" or f["kind"] == "OUTLIER_MAD" or f["kind"] == "RANGE_VIOLATION" for f in ev.flags):
        uncertainties.append("统计离群/越界值仅标记未删除未改值；其真实性需结合领域知识人工确认。")
    if any(f["kind"] == "INVALID_NONNUMERIC" for f in ev.flags):
        n_inv = sum(1 for f in ev.flags if f["kind"] == "INVALID_NONNUMERIC")
        uncertainties.append(f"{n_inv} 个数值列单元格无法解析为数值，已置空并标记 INVALID_NONNUMERIC（未插补）。")
    if any(f["kind"] == "UNIT_UNRESOLVED" for f in ev.flags):
        n_uu = sum(1 for f in ev.flags if f["kind"] == "UNIT_UNRESOLVED")
        uncertainties.append(f"{n_uu} 个单元格触发了 UNIT_UNRESOLVED 标记。")
    approximate_values = [f for f in ev.flags if f["kind"] == "APPROX_VALUE"]
    if approximate_values:
        uncertainties.append(f"{len(approximate_values)} 个数值带近似标记；已保留 ~ / ≈ / ∼，并不将其纳入普通数值离群与描述统计。")
    structural_reviews = [e for e in ev.file_events if e.get("kind") == "RAGGED_EXTRA_COLUMN"
                          or (e.get("kind") == "ARTIFACT_DROPPED" and isinstance(e.get("detail"), dict) and e["detail"].get("error"))]
    if structural_reviews:
        uncertainties.append(f"{len(structural_reviews)} 个文件/行发生结构解析或额外列保留事件；内容未静默丢弃，但需人工确认列语义。")
    if any(fi.get("replacement_chars") for fi in file_infos):
        uncertainties.append("部分输入字节无法无损解码，替换字符已保留并降级为 partial；请提供正确编码后重跑。")
    # workorder items not covered
    wo_completion = map_workorder_completion(model["workorder_items"], quality_report)
    review_items = [w for w in wo_completion if w["status"] == "review"]
    if review_items:
        uncertainties.append(f"{len(review_items)} 条工单条目未命中自动处理能力关键词，需人工复核（见 result.json#workorder_completion）。")
    # unreviewed contract fields handled later
    limitations = [
        "仅做规则驱动的清洗、格式/单位换算与描述性质量统计；不做统计建模、假设检验、图表美化或数据库运维。",
        "缺失/未检出/低于检出限均不插补；离群值默认仅标记，不删除、不盖帽（除非字典/工单显式要求 cap/drop）。",
        "所有改动均可在 cleaning_log.json 中按 source_row/column 回溯到原始文件快照（output/original/）；源文件未被修改。",
        "单位换算仅覆盖内置单位表内的同一量纲；未知/不兼容量纲保留原值并记入不确定性。",
    ]

    # ---- write deterministic logs -------------------------------------
    cleaning_log = {
        "case_id": model["case_id"],
        "tool_version": VERSION,
        "summary": {
            "changes": len(ev.changes), "flags": len(ev.flags),
            "removed_rows": len(ev.removed_rows), "file_events": len(ev.file_events),
            "rules": len(rules_list),
        },
        "changes": ev.changes,
        "flags": ev.flags,
        "removed_rows": ev.removed_rows,
        "duplicate_groups": ev.duplicate_groups,
        "file_events": ev.file_events,
    }
    jdump(cleaning_log, output_dir / "cleaning_log.json")
    jdump(rules_doc, output_dir / "rules_applied.json")
    jdump(rules_doc, output_dir / "rules_snapshot.json")
    jdump(faults, output_dir / "faults_detected.json")

    # quality report md
    md_lines = [f"# 数据质量报告 — `{model['case_id']}`", "",
                f"生成时间(UTC): {quality_report['generated_at']} · 工具: {TOOL_NAME} v{VERSION}", ""]
    t = quality_report["totals"]
    md_lines += ["## 总览", "",
                 "| 指标 | 数值 |", "|---|---|",
                 f"| 表数量 | {t.get('tables', 0)} |",
                 f"| 输入行 → 输出行 | {t.get('rows_in', 0)} → {t.get('rows_out', 0)} |",
                 f"| 删除重复行 | {t.get('duplicates_removed', 0)} |",
                 f"| 改动单元格 | {t.get('changed_cells', 0)} |",
                 f"| 缺失(空)单元格 | {t.get('missing', 0)} |",
                 f"| 未检出(ND) | {t.get('not_detected', 0)} |",
                 f"| 低于检出限(<LOD) | {t.get('below_lod', 0)} |",
                 f"| 异常/越界标记 | {t.get('outliers_flagged', 0)} |",
                 f"| 单位换算单元格 | {t.get('unit_conversions', 0)} |",
                 f"| 日期规范化 | {t.get('dates_normalised', 0)} |",
                 f"| 规则数 | {t.get('rule_count', 0)} |", ""]
    md_lines += ["## 字段级质量", "",
                 "| 表 | 字段 | 输出类型 | 单位→目标 | 数值 | 缺失 | 未检出 | <LOD | 其他 | 改动 | 异常标记 |",
                 "|---|---|---|---|---|---|---|---|---|---|---|"]
    for f in quality_report["fields"]:
        md_lines.append(f"| {f['table']} | {f['column']} | {f.get('declared_type') or ''} | "
                        f"{(f.get('unit') or '')}→{(f.get('target_unit') or '')} | {f['numeric']} | {f['missing']} | "
                        f"{f['not_detected']} | {f['below_lod']} | {f['other']} | {f['changed_cells']} | {f['outliers_flagged']} |")
    md_lines += ["", "## 一致性自查", "",
                 f"- report_matches_output: `{quality_report['consistency']['report_matches_output']}`",
                 f"- mismatches: `{len(quality_report['consistency']['mismatches'])}`", ""]
    md_lines += ["## 文件与编码证据", ""]
    for fi in file_infos:
        md_lines.append(f"- `{fi['table']}`: encoding={fi.get('encoding')}, bom={fi.get('bom')}, "
                        f"mojibake_repaired={fi.get('mojibake_repaired')}, delimiter={fi.get('delimiter')!r}")
    md_lines += ["", "## 不确定性 / 人工确认", ""] + ([f"- {u}" for u in uncertainties] or ["- 无"])
    md_lines += ["", "## 局限", ""] + [f"- {x}" for x in limitations]
    (output_dir / "quality_report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    jdump(quality_report, output_dir / "quality_report.json")

    # ---- tables summary for result.json --------------------------------
    cleaned_tables = []
    for tr in tables_res:
        cleaned_tables.append({
            "table": tr["label"], "source": tr["source"], "output": tr["out_name"],
            "rows_in": tr["rows_in"], "rows_out": tr["rows_out"], "rows_removed": tr["rows_removed"],
            "columns": tr["header"], "columns_count": tr["columns"],
            "sha256": sha256_file(tr["out_path"]),
            "key_columns": tr["key_columns"],
            "duplicates": tr["dup_summary"],
            "units": {"converted_cells": tr["unit_summary"]["converted_cells"],
                      "unresolved": tr["unit_summary"]["unresolved"]},
            "outliers": {"total_flagged_cells": tr["outlier_summary"]["total_flags"]},
        })

    # ---- status determination -----------------------------------------
    status = "complete"
    status_reasons = []
    if not tables_res:
        status = "failed"
        status_reasons.append("no readable data table found in input directory")
    else:
        if quality_report["consistency"]["mismatches"]:
            status = "partial"
            status_reasons.append("in-memory vs re-read count mismatch")
        if quality_report["totals"].get("tables", 0) > 0 and any(fi.get("replacement_chars") for fi in file_infos):
            status = "partial"
            status_reasons.append("lossy decode replacement characters present; affected text requires review")
        structural_reviews = [e for e in ev.file_events if e.get("kind") == "RAGGED_EXTRA_COLUMN"
                              or (e.get("kind") == "ARTIFACT_DROPPED" and isinstance(e.get("detail"), dict) and e["detail"].get("error"))]
        if structural_reviews:
            status = "partial"
            status_reasons.append(f"{len(structural_reviews)} structural parse/preservation event(s) require review")
        if review_items:
            status = "partial" if status == "complete" else status
            status_reasons.append(f"{len(review_items)} workorder item(s) require manual review")
        # if contract fields unresolved -> partial (after resolution below)

    # ---- assemble result.json -----------------------------------------
    totals = quality_report["totals"]
    summary_text = (
        f"已处理 {len(tables_res)} 张表：{totals.get('rows_in', 0)} 行 → {totals.get('rows_out', 0)} 行"
        f"（去重删除 {totals.get('duplicates_removed', 0)} 行），改动 {totals.get('changed_cells', 0)} 个单元格，"
        f"缺失 {totals.get('missing', 0)}、未检出 {totals.get('not_detected', 0)}、低于检出限 {totals.get('below_lod', 0)}，"
        f"异常/越界标记 {totals.get('outliers_flagged', 0)}，单位换算 {totals.get('unit_conversions', 0)}，"
        f"日期规范化 {totals.get('dates_normalised', 0)}；所有改动可逐格回溯，未插补任何缺失/无效值。"
    ) if tables_res else "未在输入目录中找到可解析的数据表；已写出诚实失败结果与原因。"

    artifacts = {}
    for p in sorted(output_dir.rglob("*")):
        if p.is_file():
            artifacts[str(p.relative_to(output_dir)).replace("\\", "/")] = sha256_file(p)

    pending_result = {
        "case_id": model["case_id"],
        "task": "科研数据清洗与处理",
        "status": status,
        "status_reason": "; ".join(status_reasons) if status_reasons else "all stages completed; verification pending",
        "generated_at": iso_now(),
        "tool": {"name": TOOL_NAME, "version": VERSION, "script": "scripts/clean_research_data.py"},
        "summary": {
            "text": summary_text,
            "tables": len(tables_res),
            "rows_in": totals.get("rows_in", 0), "rows_out": totals.get("rows_out", 0),
            "rows_removed": totals.get("rows_removed", 0),
            "cells_changed": totals.get("changed_cells", 0),
            "missing_cells": totals.get("missing", 0),
            "not_detected_cells": totals.get("not_detected", 0),
            "below_lod_cells": totals.get("below_lod", 0),
            "outliers_flagged": totals.get("outliers_flagged", 0),
            "duplicates_removed": totals.get("duplicates_removed", 0),
            "unit_conversions": totals.get("unit_conversions", 0),
            "dates_normalised": totals.get("dates_normalised", 0),
            "rules": totals.get("rule_count", 0),
            "verification_passed": None,
        },
        "sources": sources,
        "source_files": [s["path"] for s in sources],
        "cleaned_tables": cleaned_tables,
        "deliverables": {
            "result": "result.json",
            "cleaned_tables": [t["out_name"] for t in tables_res],
            "cleaned_table_aliases": alias_files,
            "quality_report": "quality_report.json",
            "quality_report_md": "quality_report.md",
            "cleaning_log": "cleaning_log.json",
            "rules_applied": "rules_applied.json",
            "faults_detected": "faults_detected.json",
            "verification": "verification.json",
            "provenance": "provenance.json",
            "original_snapshots": "original/",
        },
        "quality_report": {
            "path": "quality_report.json",
            "totals": quality_report["totals"],
            "report_matches_output": quality_report["consistency"]["report_matches_output"],
            "fields": quality_report["fields"],
        },
        "cleaning_log": {
            "path": "cleaning_log.json",
            "changes": len(ev.changes), "flags": len(ev.flags),
            "removed_rows": len(ev.removed_rows), "file_events": len(ev.file_events),
        },
        "change_log": ev.changes[:300],
        "change_log_truncated": len(ev.changes) > 300,
        "changes": [{"change_id": c["change_id"], "table": c["table"], "source_row": c["source_row"],
                     "output_row": c["output_row"], "column": c["column"], "raw_value": c["raw_value"],
                     "cleaned_value": c["cleaned_value"], "kinds": c["kinds"]} for c in ev.changes[:300]],
        "rules": rules_list,
        "rules_applied": rules_list,
        "anomalies": anomalies,
        "faults_detected": faults,
        "missing": {
            "missing_cells": totals.get("missing", 0),
            "not_detected_cells": totals.get("not_detected", 0),
            "below_lod_cells": totals.get("below_lod", 0),
            "invalid_non_numeric": sum(1 for f in ev.flags if f["kind"] == "INVALID_NONNUMERIC"),
            "imputed_cells": 0,
            "policy": "missing != not_detected != measured zero; nothing imputed",
        },
        "outliers": {
            "flagged_cells": totals.get("outliers_flagged", 0),
            "removed_rows": totals.get("quality_control_removed", 0),
            "policy": "flag by default; cap/drop only on explicit rule",
            "by_table_column": {tr["label"]: tr["outlier_summary"]["columns"] for tr in tables_res},
        },
        "duplicates": {
            "removed_rows": totals.get("duplicates_removed", 0),
            "groups": len(ev.duplicate_groups),
            "details": ev.duplicate_groups,
        },
        "conversions": {
            "unit_conversions": totals.get("unit_conversions", 0),
            "date_normalisations": totals.get("dates_normalised", 0),
            "by_table_column": {tr["label"]: tr["unit_summary"]["columns"] for tr in tables_res},
        },
        "statistics": {
            "note": "descriptive summaries of cleaned values only; no population inference, no imputation",
            "fields": [{k: f.get(k) for k in ("table", "column", "numeric", "missing", "not_detected", "below_lod",
                                              "mean", "sd", "median", "min", "max", "descriptive")} for f in quality_report["fields"]],
        },
        "uncertainty": uncertainties,
        "uncertainties": uncertainties,
        "limitations": limitations,
        "workorder_completion": wo_completion,
        "contract_coverage": {},
        "output_contract": model["contract"].get("raw"),
        "evidence": {
            "original_snapshots": "original/",
            "source_hashes": snap_hashes,
            "rules": "rules_applied.json",
            "log": "cleaning_log.json",
            "quality_report": "quality_report.json",
            "verification": "verification.json",
            "provenance": "provenance.json",
            "reproduce_command": f"python3 /skills/weekly-skill/scripts/clean_research_data.py --input /input --output /app/output --work /app/work",
            "verify_command": f"python3 /skills/weekly-skill/scripts/verify_outputs.py --input /input --output /app/output --work /app/work --sync-result",
        },
        "notes": [],
    }
    # add descriptive fields at top level of statistics item
    for item, f in zip(pending_result["statistics"]["fields"], quality_report["fields"]):
        item.update(f.get("descriptive", {}))

    # ---- resolve output_contract fields --------------------------------
    topics = {
        "cleaned_table": {"files": [t["out_name"] for t in tables_res], "aliases": alias_files,
                          "tables": cleaned_tables, "path": "cleaned_table.csv" if len(tables_res) == 1 else None},
        "quality_report": pending_result["quality_report"],
        "cleaning_log": {"path": "cleaning_log.json", "changes": len(ev.changes), "flags": len(ev.flags),
                         "removed_rows": len(ev.removed_rows), "file_events": len(ev.file_events)},
        "rules": {"path": "rules_applied.json", "count": len(rules_list), "rules": rules_list},
        "anomalies": anomalies,
        "uncertainty": uncertainties,
        "verification": {"path": "verification.json", "status": "pending"},
        "sources": sources,
        "statistics": pending_result["statistics"],
        "faults": faults,
        "charts": {"files": [], "requested": True,
                   "note": "not produced: this skill performs rule-driven cleaning and tabular quality reporting; it does not render plots or figures. Numeric series are available in the cleaned tables and quality_report.json#fields[*].descriptive.",
                   "_status": "not_produced_but_mapped"},
        "code": {"scripts": ["scripts/clean_research_data.py", "scripts/verify_outputs.py"], "version": VERSION},
        "status": status,
        "summary": pending_result["summary"],
        "workorder": wo_completion,
        "evidence": pending_result["evidence"],
        "missing": pending_result["missing"],
        "outliers": pending_result["outliers"],
        "duplicates": pending_result["duplicates"],
        "conversions": pending_result["conversions"],
    }
    file_refs = {"cleaned_table": "cleaned_table.csv"}
    contract_fields = model["contract"].get("fields", {})
    coverage = {}
    if contract_fields:
        for fname, fspec in contract_fields.items():
            if fname in pending_result:
                expected = _contract_expected_type(fspec)
                if _matches_contract_type(pending_result[fname], expected):
                    coverage[fname] = {"status": "provided", "source": "native_top_level"}
                else:
                    coverage[fname] = {"status": "unmapped", "spec": truncate(fspec or "", 200)}
                    pending_result[fname] = {"_status": "not_produced",
                                             "note": f"native value type {type(pending_result[fname]).__name__} does not satisfy contract type {expected}"}
                    status = "partial"
                    uncertainties.append(f"output_contract 字段 `{fname}` 的原生值类型不符合声明 {expected}，已降级并标记 not_produced。")
                continue
            val, st = resolve_contract_value(fname, fspec, {"case_id": model["case_id"], "result": pending_result,
                                                            "topics": topics, "file_refs": {}})
            if val is not None and st == "mapped":
                pending_result[fname] = val
                if isinstance(val, dict) and str(val.get("_status", "")).startswith("not_produced"):
                    coverage[fname] = {"status": "not_produced", "source": "contract_alias_mapping"}
                    status = "partial"
                    uncertainties.append(f"output_contract 字段 `{fname}` 请求的交付物不在本 Skill 的自动产出范围内（例如绘图），已如实标注 not_produced。")
                else:
                    coverage[fname] = {"status": "provided", "source": "contract_alias_mapping"}
            else:
                pending_result[fname] = {
                    "_status": "not_produced",
                    "note": f"contract field '{fname}' was not mapped to an automated deliverable; see result.json for available evidence, and review " + truncate(fspec or "", 120),
                }
                coverage[fname] = {"status": "unmapped", "spec": truncate(fspec or "", 200)}
                status = "partial"
                uncertainties.append(f"output_contract 字段 `{fname}` 未能自动映射到具体交付物，已如实标注 not_produced。")
                if "output_contract 字段" not in summary_text:
                    pass
        pending_result["status"] = status
        n_unres = len([c for c in coverage.values() if c["status"] in ("unmapped", "not_produced")])
        pending_result["status_reason"] = ("; ".join(status_reasons + ([f"{n_unres} contract field(s) unresolved or not produced"] if n_unres else [])) or pending_result["status_reason"])
        pending_result["uncertainty"] = uncertainties
        pending_result["uncertainties"] = uncertainties
        pending_result["summary"]["text"] = summary_text + (f" 注意：{n_unres} 个契约字段未能自动填充或不在能力范围。" if n_unres else "")
    pending_result["contract_coverage"] = coverage
    pending_result["contract_fields"] = {k: ("provided" if v["status"] == "provided" else ("not_produced" if v["status"] == "not_produced" else "unmapped")) for k, v in coverage.items()}
    pending_result["answer"] = pending_result["summary"]["text"]

    # provenance
    prov = {
        "case_id": model["case_id"], "tool": {"name": TOOL_NAME, "version": VERSION},
        "generated_at": iso_now(), "python": platform.python_version(), "platform": platform.platform(),
        "command": " ".join([sys.executable] + sys.argv),
        "input_dir": str(input_dir), "output_dir": str(output_dir), "work_dir": str(work_dir),
        "input_hashes": snap_hashes,
        "script_sha256": sha256_file(Path(__file__)) if Path(__file__).is_file() else None,
        "overrides_used": bool(overrides),
        "deterministic": True,
        "elapsed_s_initial": round(time.time() - t0, 3),
    }
    jdump(prov, output_dir / "provenance.json")

    # write provisional result.json
    jdump(pending_result, output_dir / "result.json")
    # state
    jdump({"stage": "pipeline_done", "case_id": model["case_id"], "status": pending_result["status"],
           "tables": len(tables_res), "elapsed_s": round(time.time() - t0, 3)},
          work_dir / "pipeline_state.json")

    # ---- run verifier and sync ----------------------------------------
    ver_report = None
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import verify_outputs  # type: ignore
        ver_report = verify_outputs.verify(input_dir, output_dir, work_dir)
        jdump(ver_report, output_dir / "verification.json")
        # sync into result
        pending_result["verification"] = ver_report
        pending_result["summary"]["verification_passed"] = bool(ver_report.get("all_passed"))
        if not ver_report.get("all_passed"):
            if pending_result["status"] == "complete":
                pending_result["status"] = "partial"
                pending_result["status_reason"] = (pending_result.get("status_reason") or "") + "; independent verification failed: " + "; ".join(
                    c["id"] + ":" + truncate(c.get("detail", ""), 80) for c in ver_report.get("checks", []) if not c.get("passed"))[:300]
        else:
            base_reason = (pending_result.get("status_reason") or "")
            base_reason = base_reason.replace("verification pending", "independent verification passed").strip("; ")
            if not base_reason:
                base_reason = "all stages completed; independent verification passed"
            pending_result["status_reason"] = base_reason
        jdump(pending_result, output_dir / "result.json")
        jdump(ver_report, output_dir / "verification.json")
    except Exception as exc:
        ver_report = {"all_passed": False, "error": f"{type(exc).__name__}: {exc}", "checks": []}
        pending_result["verification"] = ver_report
        jdump(pending_result, output_dir / "result.json")
        jdump(ver_report, output_dir / "verification.json")

    # refresh artifact hashes after everything
    prov["output_hashes"] = {str(p.relative_to(output_dir)).replace("\\", "/"): sha256_file(p)
                             for p in sorted(output_dir.rglob("*")) if p.is_file() and p.name != "provenance.json"}
    prov["elapsed_s"] = round(time.time() - t0, 3)
    jdump(prov, output_dir / "provenance.json")
    print(json.dumps({
        "case_id": model["case_id"], "status": pending_result["status"],
        "tables": len(tables_res), "rows_in": totals.get("rows_in", 0), "rows_out": totals.get("rows_out", 0),
        "changes": len(ev.changes), "flags": len(ev.flags), "rules": len(rules_list),
        "verification_passed": (ver_report or {}).get("all_passed"),
        "output_dir": str(output_dir), "elapsed_s": round(time.time() - t0, 3),
    }, ensure_ascii=False))
    return pending_result


def resolve_default_dirs(args):
    if args.input:
        inp = Path(args.input)
    elif Path("/input").is_dir():
        inp = Path("/input")
    elif Path("input").is_dir():
        inp = Path("input")
    elif Path("inputs").is_dir():
        inp = Path("inputs")
    else:
        inp = Path("/input")
    if args.output:
        out = Path(args.output)
    elif Path("/app").is_dir() and os.access("/app", os.W_OK):
        out = Path("/app/output")
    else:
        out = Path("output")
    if args.work:
        work = Path(args.work)
    elif Path("/app").is_dir() and os.access("/app", os.W_OK):
        work = Path("/app/work")
    else:
        work = Path("work")
    return inp, out, work


def main(argv=None):
    ap = argparse.ArgumentParser(description="Evidence-preserving cleaning of research aggregate tables")
    ap.add_argument("--input", help="input directory containing case.json / task.md / tables (default /input or ./input)")
    ap.add_argument("--output", help="output directory (default /app/output or ./output)")
    ap.add_argument("--work", help="work directory (default /app/work or ./work)")
    ap.add_argument("--overrides", help="optional JSON overrides file")
    ap.add_argument("--version", action="version", version=f"{TOOL_NAME} {VERSION}")
    args = ap.parse_args(argv)
    inp, out, work = resolve_default_dirs(args)
    try:
        run_pipeline(inp, out, work, Path(args.overrides) if args.overrides else None)
        return 0
    except Exception as exc:
        if isinstance(exc, UnsafePathError):
            print(f"clean_research_data: UNSAFE PATH: {exc}", file=sys.stderr)
            return 2
        # never leave the output directory without an honest result.json
        try:
            out.mkdir(parents=True, exist_ok=True)
            case_path = inp / "case.json"
            cid = "unknown"
            if case_path.is_file():
                try:
                    cid = str(json.loads(case_path.read_text(encoding="utf-8")).get("case_id") or "unknown")
                except Exception:
                    pass
            jdump({
                "case_id": cid, "task": "科研数据清洗与处理", "status": "failed",
                "status_reason": f"pipeline crashed: {type(exc).__name__}: {exc}",
                "generated_at": iso_now(),
                "tool": {"name": TOOL_NAME, "version": VERSION},
                "summary": {"text": "清洗流水线发生未捕获异常，未产出清洗表；请查看错误信息。"},
                "sources": [], "uncertainty": [f"pipeline crashed: {type(exc).__name__}: {exc}"],
                "uncertainties": [f"pipeline crashed: {type(exc).__name__}: {exc}"],
                "limitations": ["pipeline crashed before completion"], "changes": [], "rules": [],
                "anomalies": [], "verification": {"all_passed": False, "checks": []},
            }, out / "result.json")
            jdump({"all_passed": False, "checks": [{"id": "V00", "passed": False,
                                                    "detail": f"pipeline crashed: {type(exc).__name__}: {exc}"}]},
                  out / "verification.json")
        except Exception:
            pass
        print(f"clean_research_data: FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
