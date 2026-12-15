#!/usr/bin/env bash
# 端到端最小调用示例：把 examples/ 里的合成输入跑一遍（输出写到临时目录）
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SKILL="$(cd "$HERE/.." && pwd)"
TMP="${TMPDIR:-/tmp}/rdc-example"
rm -rf "$TMP" && mkdir -p "$TMP/input" "$TMP/output" "$TMP/work"
cp "$HERE/case.example.json" "$TMP/input/case.json"
cp "$HERE/task.example.md" "$TMP/input/task.md"
cp "$HERE/measurements.example.csv" "$TMP/input/measurements.example.csv"

python3 "$SKILL/scripts/clean_research_data.py" --input "$TMP/input" --output "$TMP/output" --work "$TMP/work"
python3 "$SKILL/scripts/verify_outputs.py" --input "$TMP/input" --output "$TMP/output" --work "$TMP/work"
echo "outputs are in: $TMP/output"
