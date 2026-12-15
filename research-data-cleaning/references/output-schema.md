# 输出结构与字段说明（output schema）

所有产物写入 `--output`（Harbor 环境下为 `/app/output`）。除 `result.json` 外，其余文件均为可选的“证据附件”，
但 `result.json#deliverables` 会逐一登记，`verification.json` 会逐一核对它们是否存在。

## 1. 文件清单

| 文件 | 必需 | 内容 |
|---|---|---|
| `result.json` | 是 | 主结果：契约字段 + 摘要 + 统计 + 异常 + 变更 + 验证结论 |
| `quality_report.json` | 是 | 机器可读质量报告：每表/每字段的计数、描述统计、单位、异常、一致性自查 |
| `quality_report.md` | 是 | 人读质量报告（总览表、字段表、文件与编码证据、不确定性与局限） |
| `cleaning_log.json` | 是 | 逐格改动 `changes`、标记 `flags`、删除行 `removed_rows`、重复组 `duplicate_groups`、文件级事件 `file_events` |
| `rules_applied.json` | 是 | 规则列表（含 `rule_id`、`code`、触发条件、动作、依据、命中次数）、`refused_actions`、优先级说明 |
| `rules_snapshot.json` | 否 | 与 `rules_applied.json` 同内容的快照副本 |
| `faults_detected.json` | 是 | 按故障类别聚合的定位信息（每类最多 5 个示例） |
| `verification.json` | 是 | 独立校验器 `verify_outputs.py` 的 20 项检查结果 |
| `provenance.json` | 是 | 运行环境、命令、脚本 SHA-256、输入/输出文件哈希、耗时；`output_hashes` 排除自身以避免不可复现的自哈希 |
| `original/…` | 是 | `/input` 全量原始字节快照（保留相对路径），用于逐格回溯与“源文件未被修改”证明 |
| `cleaned_<stem>.csv` | 是（每张表一个） | UTF-8、LF、带表头的清洗结果表 |
| `cleaned_table.csv` / `cleaned_data.csv` | 单表时的别名 | 与唯一的 `cleaned_<stem>.csv` 字节一致的副本 |
| `work/provenance.json`、`work/pipeline_state.json` | 否 | 写入 `--work`（`/app/work`）的阶段状态 |

## 2. `result.json` 顶层字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `case_id` | string | **逐字复制**自 `/input/case.json` 的 `case_id`；若无 `case.json` 则从 `task.md` 的 `case_id:` 行解析，仍无则为 `"unknown"` |
| `task` | string | 固定 `"科研数据清洗与处理"` |
| `status` | `"complete"` \| `"partial"` \| `"failed"` | 见 §6 状态语义 |
| `status_reason` | string | 状态原因（契约字段未映射、工单条目待人工复核、验证失败等） |
| `generated_at` | ISO-8601 UTC | 生成时间 |
| `tool` | object | `{name, version, script}` |
| `summary` | object | `text`（一句话结论）、`tables`、`rows_in`、`rows_out`、`rows_removed`、`cells_changed`、`missing_cells`、`not_detected_cells`、`below_lod_cells`、`outliers_flagged`、`duplicates_removed`、`unit_conversions`、`dates_normalised`、`rules`、`verification_passed` |
| `sources` | array | 每个输入文件 `{path, relative_path, role, sha256}`，`role ∈ {case, task, doc, data}` |
| `source_files` | array[string] | 输入文件绝对路径列表 |
| `cleaned_tables` | array | 每表 `{table, source, output, rows_in, rows_out, rows_removed, columns, columns_count, sha256, key_columns, duplicates, units, outliers}` |
| `deliverables` | object | 产物相对路径清单（见 §1） |
| `quality_report` | object | `{path, totals, report_matches_output, fields}`（`fields` 为字段级质量摘要） |
| `cleaning_log` | object | `{path, changes, flags, removed_rows, file_events}` 计数 |
| `change_log` / `changes` | array | 前 300 条改动记录（与 `cleaning_log.json#changes` 前缀一致）；超出时 `change_log_truncated=true` |
| `rules` / `rules_applied` | array | 与 `rules_applied.json#rules` 相同 |
| `anomalies` / `faults_detected` | array | 按 `kind` 聚合的故障列表 `{kind, count, examples}` |
| `missing` | object | `{missing_cells, not_detected_cells, below_lod_cells, invalid_non_numeric, imputed_cells(=0), policy}` |
| `outliers` | object | `{flagged_cells, removed_rows(=0), policy, by_table_column}` |
| `duplicates` | object | `{removed_rows, groups, details}`（`details` 列出每组键值、保留行、被删行、差异） |
| `conversions` | object | `{unit_conversions, date_normalisations, by_table_column}` |
| `statistics` | object | `note` + `fields[]`：清洗后数值的描述统计（n、mean、sd、median、min、max；仅描述，不做总体推断） |
| `uncertainty` / `uncertainties` | array[string] | 不确定性、局限、需人工确认事项（两者内容一致，兼容不同命名习惯） |
| `limitations` | array[string] | 能力边界声明 |
| `workorder_completion` | array | 逐条工单条目 `{id, text, source, topics, status(covered/review), handled_by, evidence_counts}` |
| `contract_coverage` | object | 每个 `output_contract` 字段的覆盖状态 `{status: provided/unmapped/not_produced, source/spec}` |
| `contract_fields` | object | 字段名 → `provided/not_produced/unmapped` 简表 |
| `output_contract` | any | `case.json` 中 `output_contract` 的原始值 |
| `evidence` | object | 证据索引：`original_snapshots`、`source_hashes`、各附件路径、`reproduce_command`、`verify_command` |
| `answer` | string | 与 `summary.text` 相同（兼容把 result.json 当问答输出的消费方） |
| `verification` | object | 与 `verification.json` 相同的校验报告 |
| `notes` | array | 预留备注 |
| `<contract_field>` | any | 若 `output_contract` 声明的字段不在上述原生字段中，会在顶层补充映射值或 `{"_status": "not_produced", "note": ...}` |

## 3. `quality_report.json`

- `case_id`、`generated_at`、`tool`
- `inputs[]`：每表 `{table, source, output, rows_in, rows_out, rows_removed, columns, header, duplicates, units, outliers, totals}`
- `totals`：跨表汇总（`rows_in/rows_out/rows_removed/missing/not_detected/below_lod/approximate/numeric/other/changed_cells/outliers_flagged/unit_conversions/dates_normalised/cells_out/tables/rule_count/change_count/flag_count/duplicates_removed/quality_control_removed`）
- `fields[]`（**从写出的 CSV 重新读取后计算**，不是内存状态）：
  `table, output_file, column, dictionary_field, declared_type, unit, target_unit, rows, cells, numeric, missing, not_detected, below_lod, date, other, missing_rate, changed_cells, outliers_flagged, outlier_methods, unit_conversions, dates_normalised, descriptive{n_numeric, min, max, mean, sd, median}`
- `consistency`：`{checked: true, mismatches: [], report_matches_output: true}`——内存分类与重读文件计数的对账结果
- `file_evidence[]`：每文件 `{table, path, format, encoding, bom, mojibake_repaired, replacement_chars, delimiter, preamble_events, footer_events, notes, sha256, decode_notes}`

## 4. `cleaning_log.json`

| 数组 | 记录字段 | 说明 |
|---|---|---|
| `changes[]` | `change_id, table, source_file, source_row(1-based 数据行), source_line(物理行), output_row(0-based), column, column_index, raw_value, cleaned_value, kinds[], rule_ids[], detail{}` | **只要单元格被改动或其格式被规范化就会有一条**；`raw_value` 为原始文本，`cleaned_value` 为写出文本；`output_row=null` 表示该行随后被显式删除 |
| `flags[]` | `flag_id, table, source_row, source_line, output_row, column, column_index, kind, value, rule_id, detail{}` | 只标记不改值的信号：`NOT_DETECTED_KEEP`、`BELOW_LOD_KEEP`、`APPROX_VALUE`、`OUTLIER_IQR`、`OUTLIER_MAD`、`RANGE_VIOLATION`、`RANGE_CAPPED`、`INVALID_NONNUMERIC`、`DATE_AMBIGUOUS`、`UNIT_UNRESOLVED`、`DEDUP_KEY_MISSING`、`BELOW_LOD_RULE` |
| `removed_rows[]` | `removed_id, table, source_row, source_line, reason, kept_source_row, raw_row[], key_columns[], key_values[], rule_id, detail{}` | 去重删除保留原行与 keeper；`RANGE_DROPPED` 的 keeper 为 null，并记录原始整行、界限和 explicit policy |
| `duplicate_groups[]` | `table, key_columns, key_values, kept_source_row, removed_source_rows[], reason, differences[]` | 重复组及冲突字段差异；部分复合键缺失的行不进入折叠 |
| `file_events[]` | `event_id, table, kind, detail{}, rule_ids[]` | 文件/表结构级事件，包括编码、说明行、伪影、结构修复、`RAGGED_EXTRA_COLUMN` 等；历史 `RAGGED_TRUNCATE` 不再由 v2 执行 |

`UNIT_CONVERT` 的 `detail` 含 `from`/`to`/`dimension`/`factor`（或温度 `formula`；跨量纲含 `molar_mass`），并按需含 `inline_unit`/`unit_hint`/`censored`。
V13 读取实际 CSV 的对应单元格，优先用独立量纲参考或仿射公式复算；乘法和温度不能都简化成 `raw_value × factor`。

## 5. `verification.json`

```json
{
  "all_passed": true,
  "checked_at": "2026-01-01T00:00:00Z",
  "verifier": {"name": "research-data-cleaning-verifier", "version": "2.0.0"},
  "summary": {"checks": 20, "passed": 20, "failed": 0},
  "checks": [{"id": "V01", "name": "...", "passed": true, "detail": "..."}]
}
```

20 项检查：`V01` result.json 合法完整；`V02` case_id 逐字一致；`V03` 源文件快照且未被修改；`V04` 交付物存在；
`V05` 清洗表可解析且矩形；`V06` 行数对账与输出路径唯一；`V07` 字段质量计数与重读 CSV 一致；`V08` 描述统计可由文件复算；
`V09` 改动/标记/删除均引用已知规则；`V10` 规则命中次数可由日志复算；`V11` result 摘要与报告/日志一致；
`V12` 无插补且 ND/删失/缺失区分；`V13` 对实际 CSV 单元格做独立单位换算复算；`V14` 日期为真实 ISO 日期时间或带歧义标记；`V15` 契约字段覆盖、JSON 类型与映射诚实；
`V16` 状态诚实自洽，包括有损解码/结构事件不得 complete；`V17` 来源/不确定性/局限齐备；`V18` JSON 严格（无 NaN/Infinity）；`V19` 单表别名一致；`V20` 去重与显式 QC 删除可审计。

## 6. 状态语义

- `complete`：所有阶段完成、契约字段及声明类型全部覆盖、独立校验 20/20 通过，且没有未决人工复核、有损解码或结构保留事件。
- `partial`：清洗与报告已产出，但存在以下任一情况：`output_contract` 字段无法自动映射、某工单条目需人工复核、独立校验有未通过项、源文件解码出现替换字符 `\ufffd`。`status_reason` 与 `uncertainty` 会逐条说明。
- `failed`：输入目录中没有任何可解析的数据表，或流水线抛出未捕获异常。仍会写出 `result.json` 与 `verification.json`，计数全为 0，绝不伪造清洗表。

部分结果必须伴随 `uncertainty` 说明；不存在“悄悄降级仍报 complete”的路径（`V16` 会拦截）。
