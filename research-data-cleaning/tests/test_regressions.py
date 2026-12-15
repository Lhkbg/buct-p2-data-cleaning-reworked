#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for the confirmed research-data-cleaning v1 defects.

These tests specify the corrected, externally observable behaviour.  They are
intentionally written against the public functions and generated artefacts,
not against the current (known defective) results.

Run from the package root with:
    python -m unittest discover -s tests -p test_regressions.py -v
"""

import contextlib
import csv
import hashlib
import importlib.util
import io
import json
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest
import uuid
from decimal import Decimal
from pathlib import Path


TESTS_DIR = Path(__file__).resolve().parent
PACKAGE_DIR = TESTS_DIR.parent
SCRIPTS_DIR = PACKAGE_DIR / "scripts"
EXAMPLES_DIR = PACKAGE_DIR / "examples"

# Imports are explicitly by path so discovery works without installing the
# package.  Prevent incidental __pycache__ writes in the packaged scripts.
sys.dont_write_bytecode = True


def _load_module(module_name, path):
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError("cannot load %s" % path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


cleaner = _load_module(
    "research_data_cleaning_regression", SCRIPTS_DIR / "clean_research_data.py"
)
# run_pipeline imports this canonical name; preloading it also keeps the
# verifier and cleaner on exactly the same path-loaded implementation.
verifier = _load_module("verify_outputs", SCRIPTS_DIR / "verify_outputs.py")


class RegressionTestCase(unittest.TestCase):
    """Temporary-directory and artefact assertions shared by all tests."""

    def setUp(self):
        # Package-local unique directories avoid Windows tempfile ACL failures in
        # the execution sandbox. Every case is removed after its assertions.
        runtime_root = TESTS_DIR / ".runtime"
        runtime_root.mkdir(exist_ok=True)
        self.root = runtime_root / ("rdc-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def make_case(self, case, files=None, directory_name="case"):
        base = self.root / directory_name
        input_dir = base / "input"
        output_dir = base / "output"
        work_dir = base / "work"
        input_dir.mkdir(parents=True, exist_ok=True)
        case_path = input_dir / "case.json"
        case_path.write_text(
            json.dumps(case, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        for relative_name, content in (files or {}).items():
            path = input_dir / relative_name
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content, encoding="utf-8", newline="")
        return input_dir, output_dir, work_dir

    def run_pipeline(self, input_dir, output_dir, work_dir):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = cleaner.run_pipeline(input_dir, output_dir, work_dir)
        self.assertIsInstance(result, dict, stderr.getvalue())
        return result

    def run_case(self, case, files=None, directory_name="case"):
        input_dir, output_dir, work_dir = self.make_case(
            case, files=files, directory_name=directory_name
        )
        result = self.run_pipeline(input_dir, output_dir, work_dir)
        return result, input_dir, output_dir, work_dir

    def read_rows(self, output_dir, table_entry):
        path = output_dir / table_entry["output"]
        self.assertTrue(path.is_file(), "missing cleaned table: %s" % path)
        with path.open("r", encoding="utf-8", newline="") as handle:
            return list(csv.DictReader(handle))

    def only_rows(self, result, output_dir):
        self.assertEqual(
            len(result.get("cleaned_tables") or []),
            1,
            "expected exactly one cleaned table; result=%r" % result.get("cleaned_tables"),
        )
        return self.read_rows(output_dir, result["cleaned_tables"][0])

    @staticmethod
    def load_json(output_dir, name):
        with (output_dir / name).open("r", encoding="utf-8") as handle:
            return json.load(handle)


class UnitAndCensoringRegressions(RegressionTestCase):
    def test_01_mass_concentration_and_fraction_factors(self):
        expected = {
            "g/m3": Decimal("1"),
            "kg/m3": Decimal("1000"),
            "mg/m3": Decimal("0.001"),
            "ug/m3": Decimal("1E-6"),
        }
        for source_unit, expected_value in expected.items():
            with self.subTest(source_unit=source_unit, target_unit="mg/L"):
                actual, info = cleaner.convert_value(
                    Decimal("1"), source_unit, "mg/L"
                )
                self.assertIsNotNone(actual, info)
                self.assertEqual(actual, expected_value)
                self.assertEqual(Decimal(str(info["factor"])), expected_value)
        with self.subTest(source_unit="g/100g", target_unit="mg/kg"):
            actual, info = cleaner.convert_value(
                Decimal("1"), "g/100g", "mg/kg"
            )
            self.assertIsNotNone(actual, info)
            self.assertEqual(actual, Decimal("10000"))
            self.assertEqual(Decimal(str(info["factor"])), Decimal("10000"))

    def test_02_inline_unit_overrides_fixed_column_source(self):
        case = {
            "case_id": "inline-unit-precedence",
            "data_dictionary": [
                {"name": "id", "type": "string", "key": True},
                {
                    "name": "value",
                    "type": "float",
                    "unit": "g/L",
                    "target_unit": "mg/L",
                },
            ],
        }
        result, _, output_dir, _ = self.run_case(
            case, {"data.csv": "id,value\nA,1 mg/L\n"}
        )
        rows = self.only_rows(result, output_dir)
        self.assertEqual(rows, [{"id": "A", "value": "1"}])
        log = self.load_json(output_dir, "cleaning_log.json")
        inline_changes = [
            change
            for change in log["changes"]
            if change["column"] == "value"
            and change["detail"].get("inline_unit")
        ]
        self.assertEqual(len(inline_changes), 1)
        self.assertEqual(inline_changes[0]["detail"]["inline_unit"], "mg/L")

    def test_03_percent_suffix_is_the_source_unit_hint(self):
        case = {
            "case_id": "percent-unit-hint",
            "data_dictionary": [
                {"name": "id", "type": "string", "key": True},
                {"name": "fraction", "type": "float", "target_unit": "1"},
            ],
        }
        result, _, output_dir, _ = self.run_case(
            case, {"data.csv": "id,fraction\nA,50%\n"}
        )
        rows = self.only_rows(result, output_dir)
        self.assertEqual(rows, [{"id": "A", "fraction": "0.5"}])
        log = self.load_json(output_dir, "cleaning_log.json")
        changes = [
            change
            for change in log["changes"]
            if change["column"] == "fraction" and change["raw_value"] == "50%"
        ]
        self.assertTrue(changes)
        self.assertTrue(
            any(change["detail"].get("unit_hint") == "%" for change in changes)
        )
        conversions = [
            change for change in changes if "UNIT_CONVERT" in change["kinds"]
        ]
        self.assertEqual(len(conversions), 1)
        detail = conversions[0]["detail"]
        self.assertEqual(detail.get("from_unit") or detail.get("from"), "%")

    def test_04_inclusive_lod_bounds_convert_and_keep_semantics(self):
        case = {
            "case_id": "inclusive-lod-conversion",
            "data_dictionary": [
                {"name": "id", "type": "string", "key": True},
                {
                    "name": "value",
                    "type": "float",
                    "unit": "g/L",
                    "target_unit": "mg/L",
                },
            ],
        }
        result, _, output_dir, _ = self.run_case(
            case, {"data.csv": 'id,value\nA,"≤2"\nB,"≤2 g/L"\n'}
        )
        rows = self.only_rows(result, output_dir)
        self.assertEqual(len(rows), 2)
        for row in rows:
            cell = row["value"]
            self.assertTrue(cell.startswith("≤"), cell)
            match = re.search(r"[-+]?\d+(?:\.\d+)?", cell)
            self.assertIsNotNone(match, cell)
            self.assertEqual(Decimal(match.group(0)), Decimal("2000"))
        self.assertNotRegex(rows[0]["value"], r"[A-Za-z]")
        self.assertIn("mg/L", rows[1]["value"])
        quality = self.load_json(output_dir, "quality_report.json")
        value_field = next(
            field for field in quality["fields"] if field["column"] == "value"
        )
        self.assertEqual(value_field["below_lod"], 2)
        self.assertEqual(value_field["missing"], 0)


class StructureAndDedupRegressions(RegressionTestCase):
    def test_05_same_named_csvs_in_different_directories_are_distinct(self):
        case = {
            "case_id": "same-basename",
            "data_dictionary": [
                {"name": "id", "type": "string"},
                {"name": "value", "type": "float"},
            ],
        }
        result, _, output_dir, _ = self.run_case(
            case,
            {
                "a/data.csv": "id,value\nA,1\n",
                "b/data.csv": "id,value\nB,2\n",
            },
        )
        tables = result.get("cleaned_tables") or []
        self.assertEqual(len(tables), 2)
        output_names = [table["output"] for table in tables]
        self.assertEqual(len(set(output_names)), 2, output_names)
        observed = set()
        for table in tables:
            for row in self.read_rows(output_dir, table):
                observed.add((row["id"], row["value"]))
        self.assertEqual(observed, {("A", "1"), ("B", "2")})
        self.assertTrue((output_dir / "original/a/data.csv").is_file())
        self.assertTrue((output_dir / "original/b/data.csv").is_file())

    def test_06_single_numeric_cell_1234_is_data_not_page_artifact(self):
        case = {
            "case_id": "numeric-not-artifact",
            "data_dictionary": [
                {"name": "id", "type": "string", "key": True},
                {"name": "value", "type": "float"},
            ],
        }
        result, _, output_dir, _ = self.run_case(
            case, {"data.csv": "id,value\n1234,\n"}
        )
        self.assertNotEqual(result["status"], "failed")
        self.assertEqual(
            self.only_rows(result, output_dir), [{"id": "1234", "value": ""}]
        )
        log = self.load_json(output_dir, "cleaning_log.json")
        artifact_text = json.dumps(log["file_events"], ensure_ascii=False)
        self.assertNotIn('"kind": "ARTIFACT_DROPPED"', artifact_text)

    def test_07_irreparable_extra_csv_cells_are_not_silently_truncated(self):
        case = {
            "case_id": "ragged-extra-cells",
            "data_dictionary": [
                {"name": "id", "type": "string", "key": True},
                {"name": "value", "type": "float"},
            ],
        }
        result, _, output_dir, _ = self.run_case(
            case, {"data.csv": "id,value\nA,1,EXTRA\n"}
        )
        rows = self.only_rows(result, output_dir)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "A")
        self.assertEqual(rows[0]["value"], "1")
        cleaned_text = "\n".join(
            str(cell) for row in rows for cell in row.values()
        )
        log_text = json.dumps(
            self.load_json(output_dir, "cleaning_log.json"), ensure_ascii=False
        )
        # Preservation in a named extra column is preferred; an audited event
        # is the minimum acceptable fallback, but either way status is partial.
        self.assertIn("EXTRA", cleaned_text + "\n" + log_text)
        self.assertEqual(result["status"], "partial")

    def test_08_partial_composite_keys_are_not_collapsed(self):
        case = {
            "case_id": "partial-composite-key",
            "key_columns": ["sample_id", "site"],
            "data_dictionary": [
                {"name": "sample_id", "type": "string"},
                {"name": "site", "type": "string"},
                {"name": "value", "type": "float"},
            ],
        }
        csv_text = (
            "sample_id,site,value\n"
            "A,,1\n"
            "A,,2\n"
            "A,X,3\n"
        )
        result, _, output_dir, _ = self.run_case(case, {"data.csv": csv_text})
        rows = self.only_rows(result, output_dir)
        self.assertEqual(len(rows), 3)
        self.assertEqual({row["value"] for row in rows}, {"1", "2", "3"})
        self.assertEqual(result["summary"]["duplicates_removed"], 0)
        log = self.load_json(output_dir, "cleaning_log.json")
        missing_key_flags = [
            flag for flag in log["flags"] if flag["kind"] == "DEDUP_KEY_MISSING"
        ]
        self.assertEqual(len(missing_key_flags), 2)
        self.assertEqual(
            {flag["source_row"] for flag in missing_key_flags}, {1, 2}
        )

    def test_09_explicit_range_drop_executes_with_auditable_raw_row(self):
        case = {
            "case_id": "explicit-range-drop",
            "data_dictionary": [
                {"name": "id", "type": "string", "key": True},
                {
                    "name": "value",
                    "type": "float",
                    "range": [0, 10],
                    "outlier_action": "drop",
                },
            ],
        }
        result, _, output_dir, _ = self.run_case(
            case, {"data.csv": "id,value\nA,5\nB,20\n"}
        )
        self.assertEqual(
            self.only_rows(result, output_dir), [{"id": "A", "value": "5"}]
        )
        log = self.load_json(output_dir, "cleaning_log.json")
        self.assertEqual(len(log["removed_rows"]), 1)
        removed = log["removed_rows"][0]
        self.assertEqual(removed["source_row"], 2)
        self.assertIn("20", removed["raw_row"])
        self.assertTrue(removed["reason"])
        self.assertNotEqual(removed["kept_source_row"], removed["source_row"])


class HonestyAndValidationRegressions(RegressionTestCase):
    def test_10_dictionary_only_input_fails_without_emitting_dictionary_data(self):
        case = {
            "case_id": "dictionary-only",
            "data_dictionary": [
                {"name": "id", "type": "string"},
                {"name": "value", "type": "float", "unit": "mg/L"},
            ],
        }
        result, _, output_dir, _ = self.run_case(case)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result.get("cleaned_tables") or [], [])
        self.assertEqual(result["summary"]["rows_out"], 0)
        self.assertFalse(list(output_dir.glob("cleaned_*.csv")))

    def test_11_lossy_decode_is_partial_and_row_remains_accounted(self):
        case = {
            "case_id": "lossy-decode",
            "data_dictionary": [
                {"name": "id", "type": "string", "key": True},
                {"name": "note", "type": "string"},
            ],
        }
        raw = b"\xef\xbb\xbfid,note\n1,bad:\xff\n"
        result, _, output_dir, _ = self.run_case(case, {"data.csv": raw})
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(self.only_rows(result, output_dir)), 1)
        quality = self.load_json(output_dir, "quality_report.json")
        self.assertGreaterEqual(
            sum(
                int(item.get("replacement_chars") or 0)
                for item in quality["file_evidence"]
            ),
            1,
        )
        self.assertIn("replacement", result["status_reason"].lower())

    def test_12_impossible_date_and_invalid_time_are_rejected_and_flagged(self):
        for value in ("2024-02-31", "2024-01-01 25:61:00"):
            with self.subTest(value=value, check="parser"):
                iso, _ = cleaner.try_parse_date(value)
                self.assertIsNone(iso)
        case = {
            "case_id": "invalid-calendar-values",
            "data_dictionary": [
                {"name": "id", "type": "string", "key": True},
                {"name": "observed", "type": "date"},
            ],
        }
        raw_values = ["2024-02-31", "2024-01-01 25:61:00"]
        result, _, output_dir, _ = self.run_case(
            case,
            {"data.csv": "id,observed\nA,%s\nB,%s\n" % tuple(raw_values)},
        )
        rows = self.only_rows(result, output_dir)
        self.assertEqual([row["observed"] for row in rows], raw_values)
        log = self.load_json(output_dir, "cleaning_log.json")
        date_flags = [
            flag
            for flag in log["flags"]
            if "DATE" in flag["kind"] and flag["column"] == "observed"
        ]
        self.assertEqual(len(date_flags), 2)
        self.assertEqual({flag["source_row"] for flag in date_flags}, {1, 2})

    def test_13_duplicate_count_contract_is_actual_integer(self):
        case = {
            "case_id": "duplicate-count-contract",
            "key_columns": ["id"],
            "output_contract": ["duplicate_count"],
            "data_dictionary": [
                {"name": "id", "type": "string"},
                {"name": "value", "type": "float"},
            ],
        }
        result, _, output_dir, _ = self.run_case(
            case, {"data.csv": "id,value\nA,1\nA,2\nB,3\n"}
        )
        self.assertIn("duplicate_count", result)
        self.assertIs(type(result["duplicate_count"]), int)
        self.assertEqual(result["duplicate_count"], 1)
        self.assertEqual(result["duplicates"]["removed_rows"], 1)
        self.assertEqual(len(self.only_rows(result, output_dir)), 2)

    def test_14_approximate_values_keep_marker_or_explicit_flag(self):
        case = {
            "case_id": "approximation-preservation",
            "data_dictionary": [
                {"name": "id", "type": "string", "key": True},
                {"name": "value", "type": "float"},
            ],
        }
        result, _, output_dir, _ = self.run_case(
            case, {"data.csv": "id,value\nA,~12.5\nB,≈2.5\n"}
        )
        rows = self.only_rows(result, output_dir)
        log = self.load_json(output_dir, "cleaning_log.json")
        for index, row in enumerate(rows, start=1):
            with self.subTest(source_row=index):
                cell = row["value"].strip()
                marker_kept = cell.startswith(("~", "≈", "∼"))
                approximation_flags = [
                    flag
                    for flag in log["flags"]
                    if flag["source_row"] == index
                    and flag["column"] == "value"
                    and "APPROX" in flag["kind"].upper()
                ]
                self.assertTrue(
                    marker_kept or approximation_flags,
                    "approximation silently became exact: %r" % cell,
                )
                numeric = Decimal(re.sub(r"^[~≈∼]\s*", "", cell))
                self.assertEqual(numeric, Decimal("12.5" if index == 1 else "2.5"))

    def test_15_outlier_flagged_cells_counts_distinct_rows(self):
        case = {
            "case_id": "outlier-distinct-rows",
            "data_dictionary": [
                {"name": "id", "type": "string", "key": True},
                {"name": "value", "type": "float", "range": [0, 10]},
            ],
        }
        result, _, output_dir, _ = self.run_case(
            case, {"data.csv": "id,value\nA,1\nB,20\nC,-5\nD,5\n"}
        )
        rows = self.only_rows(result, output_dir)
        self.assertEqual(len(rows), 4)
        self.assertEqual({row["value"] for row in rows}, {"1", "20", "-5", "5"})
        table_name = result["cleaned_tables"][0]["table"]
        column_summary = result["outliers"]["by_table_column"][table_name]["value"]
        self.assertEqual(column_summary["flagged_cells"], 2)
        self.assertEqual(result["outliers"]["flagged_cells"], 2)
        log = self.load_json(output_dir, "cleaning_log.json")
        range_flags = [
            flag for flag in log["flags"] if flag["kind"] == "RANGE_VIOLATION"
        ]
        self.assertEqual(len({flag["source_row"] for flag in range_flags}), 2)

    def test_16_provenance_has_no_stale_self_hash(self):
        case = {
            "case_id": "provenance-self-hash",
            "data_dictionary": [
                {"name": "id", "type": "string", "key": True}
            ],
        }
        _, _, output_dir, _ = self.run_case(case, {"data.csv": "id\nA\n"})
        provenance = self.load_json(output_dir, "provenance.json")
        recorded = (provenance.get("output_hashes") or {}).get("provenance.json")
        if recorded is not None:
            actual = hashlib.sha256(
                (output_dir / "provenance.json").read_bytes()
            ).hexdigest()
            self.assertEqual(
                recorded,
                actual,
                "provenance.json contains a stale hash of its own prior bytes",
            )


class EncodingScaleAndPathRegressions(RegressionTestCase):
    def _make_sqlite(self, path, table_rows):
        connection = sqlite3.connect(str(path))
        try:
            for table_name, row_count in table_rows:
                connection.execute(
                    'CREATE TABLE "%s" (id TEXT, value TEXT)' % table_name
                )
                connection.executemany(
                    'INSERT INTO "%s" (id, value) VALUES (?, ?)' % table_name,
                    ((str(index), str(index)) for index in range(row_count)),
                )
            connection.commit()
        finally:
            connection.close()

    def test_17_sqlite_more_than_5000_rows_are_all_retained(self):
        input_dir, output_dir, work_dir = self.make_case(
            {"case_id": "sqlite-large-table"}
        )
        self._make_sqlite(input_dir / "large.sqlite", [("measurements", 5005)])
        result = self.run_pipeline(input_dir, output_dir, work_dir)
        rows = self.only_rows(result, output_dir)
        self.assertEqual(len(rows), 5005)
        self.assertEqual(rows[0], {"id": "0", "value": "0"})
        self.assertEqual(rows[-1], {"id": "5004", "value": "5004"})
        self.assertEqual(result["summary"]["rows_in"], 5005)
        self.assertEqual(result["summary"]["rows_out"], 5005)

    def test_18_sqlite_more_than_ten_tables_are_all_retained(self):
        input_dir, output_dir, work_dir = self.make_case(
            {"case_id": "sqlite-many-tables"}
        )
        table_names = ["t%02d" % index for index in range(11)]
        self._make_sqlite(
            input_dir / "many.sqlite", [(name, 1) for name in table_names]
        )
        result = self.run_pipeline(input_dir, output_dir, work_dir)
        tables = result.get("cleaned_tables") or []
        self.assertEqual(len(tables), 11)
        outputs = [table["output"] for table in tables]
        self.assertEqual(len(set(outputs)), 11)
        labels = {table["table"].rsplit("#", 1)[-1] for table in tables}
        self.assertEqual(labels, set(table_names))
        total_rows = sum(
            len(self.read_rows(output_dir, table)) for table in tables
        )
        self.assertEqual(total_rows, 11)

    def test_19_utf32_bom_csv_roundtrips_emoji(self):
        case = {
            "case_id": "utf32-emoji",
            "data_dictionary": [
                {"name": "id", "type": "string", "key": True},
                {"name": "note", "type": "string"},
            ],
        }
        source_text = "id,note\n1,hello 😀\n"
        result, _, output_dir, _ = self.run_case(
            case, {"data.csv": source_text.encode("utf-32")}
        )
        self.assertNotEqual(result["status"], "failed")
        self.assertEqual(
            self.only_rows(result, output_dir),
            [{"id": "1", "note": "hello 😀"}],
        )
        quality = self.load_json(output_dir, "quality_report.json")
        evidence = next(
            item for item in quality["file_evidence"] if item["table"] == "data.csv"
        )
        self.assertEqual(evidence["encoding"], "utf-32")
        self.assertEqual(evidence["bom"], "utf-32")

    def test_20_same_or_nested_output_paths_are_rejected_without_source_writes(self):
        for mode in ("same", "nested"):
            with self.subTest(mode=mode):
                input_dir, output_dir, work_dir = self.make_case(
                    {
                        "case_id": "unsafe-path-%s" % mode,
                        "data_dictionary": [
                            {"name": "id", "type": "string", "key": True}
                        ],
                    },
                    {"data.csv": "id\nA\n"},
                    directory_name="path-%s" % mode,
                )
                requested_output = input_dir if mode == "same" else input_dir / "nested-output"

                def source_manifest():
                    return {
                        str(path.relative_to(input_dir)): hashlib.sha256(
                            path.read_bytes()
                        ).hexdigest()
                        for path in input_dir.rglob("*")
                        if path.is_file()
                    }

                before = source_manifest()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
                    io.StringIO()
                ):
                    return_code = cleaner.main(
                        [
                            "--input",
                            str(input_dir),
                            "--output",
                            str(requested_output),
                            "--work",
                            str(work_dir),
                        ]
                    )
                self.assertNotEqual(return_code, 0)
                self.assertEqual(
                    source_manifest(),
                    before,
                    "unsafe output path caused writes inside the source tree",
                )


class IndependentVerifierNegativeTests(RegressionTestCase):
    def test_22_verifier_rejects_wrong_dimensional_result_despite_logged_factor(self):
        case = {"case_id": "negative-unit", "data_dictionary": [
            {"name": "id", "type": "string", "key": True},
            {"name": "value", "type": "float", "unit": "g/m3", "target_unit": "mg/L"},
        ]}
        result, input_dir, output_dir, work_dir = self.run_case(case, {"data.csv": "id,value\nA,1\n"})
        entry = result["cleaned_tables"][0]
        for name in [entry["output"]] + result["deliverables"]["cleaned_table_aliases"]:
            path = output_dir / name
            path.write_text("id,value\nA,0.001\n", encoding="utf-8")
        report = verifier.verify(input_dir, output_dir, work_dir)
        check = next(item for item in report["checks"] if item["id"] == "V13")
        self.assertFalse(check["passed"], check)
        self.assertFalse(report["all_passed"])

    def test_23_verifier_rejects_impossible_calendar_date(self):
        case = {"case_id": "negative-date", "data_dictionary": [
            {"name": "id", "type": "string", "key": True},
            {"name": "observed", "type": "date"},
        ]}
        result, input_dir, output_dir, work_dir = self.run_case(
            case, {"data.csv": "id,observed\nA,2024-02-31\n"})
        report = verifier.verify(input_dir, output_dir, work_dir)
        check = next(item for item in report["checks"] if item["id"] == "V14")
        self.assertFalse(check["passed"], check)
        self.assertEqual(result["status"], "partial")

    def test_24_verifier_rejects_contract_type_mismatch(self):
        case = {"case_id": "negative-contract",
                "output_contract": {"duplicate_count": {"type": "integer"}},
                "data_dictionary": [{"name": "id", "type": "string", "key": True}]}
        _, input_dir, output_dir, work_dir = self.run_case(case, {"data.csv": "id\nA\n"})
        result_path = output_dir / "result.json"
        result = self.load_json(output_dir, "result.json")
        result["duplicate_count"] = {"scripts": ["wrong.py"]}
        result_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        report = verifier.verify(input_dir, output_dir, work_dir)
        check = next(item for item in report["checks"] if item["id"] == "V15")
        self.assertFalse(check["passed"], check)

    def test_25_verifier_rejects_complete_status_after_lossy_decode(self):
        case = {"case_id": "negative-lossy", "data_dictionary": [
            {"name": "id", "type": "string", "key": True},
            {"name": "note", "type": "string"},
        ]}
        _, input_dir, output_dir, work_dir = self.run_case(
            case, {"data.csv": b"\xef\xbb\xbfid,note\nA,bad:\xff\n"})
        result_path = output_dir / "result.json"
        result = self.load_json(output_dir, "result.json")
        result["status"] = "complete"
        result_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        report = verifier.verify(input_dir, output_dir, work_dir)
        check = next(item for item in report["checks"] if item["id"] == "V16")
        self.assertFalse(check["passed"], check)

    def test_26_verifier_rejects_duplicate_output_paths(self):
        case = {"case_id": "negative-collision", "data_dictionary": [
            {"name": "id", "type": "string"}, {"name": "value", "type": "float"},
        ]}
        _, input_dir, output_dir, work_dir = self.run_case(
            case, {"a/data.csv": "id,value\nA,1\n", "b/data.csv": "id,value\nB,2\n"})
        result_path = output_dir / "result.json"
        result = self.load_json(output_dir, "result.json")
        result["cleaned_tables"][1]["output"] = result["cleaned_tables"][0]["output"]
        result_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        report = verifier.verify(input_dir, output_dir, work_dir)
        check = next(item for item in report["checks"] if item["id"] == "V06")
        self.assertFalse(check["passed"], check)


class PackagedExampleRegression(RegressionTestCase):
    def test_21_packaged_example_runs_and_independently_verifies(self):
        input_dir, output_dir, work_dir = self.make_case(
            {"case_id": "placeholder"}
        )
        # Replace the helper's minimal case with the packaged example verbatim.
        shutil.copyfile(EXAMPLES_DIR / "case.example.json", input_dir / "case.json")
        shutil.copyfile(EXAMPLES_DIR / "task.example.md", input_dir / "task.md")
        shutil.copyfile(
            EXAMPLES_DIR / "measurements.example.csv",
            input_dir / "measurements.example.csv",
        )
        result = self.run_pipeline(input_dir, output_dir, work_dir)
        self.assertEqual(result["case_id"], "example-2024-001")
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["summary"]["rows_in"], 4)
        self.assertEqual(result["summary"]["rows_out"], 3)
        self.assertEqual(result["summary"]["duplicates_removed"], 1)
        rows = self.only_rows(result, output_dir)
        by_id = {row["sample_id"]: row for row in rows}
        self.assertEqual(set(by_id), {"S001", "S002", "S003"})
        self.assertEqual(by_id["S001"]["Cd_mg_kg"], "1.25")
        self.assertEqual(by_id["S002"]["Cd_mg_kg"], "")
        self.assertEqual(by_id["S002"]["NO3_mg_L"], "ND")

        independent = verifier.verify(input_dir, output_dir, work_dir)
        self.assertTrue(
            independent["all_passed"],
            [
                check
                for check in independent["checks"]
                if not check["passed"]
            ],
        )
        self.assertEqual(independent["summary"]["checks"], 20)
        written = self.load_json(output_dir, "verification.json")
        self.assertTrue(written["all_passed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
