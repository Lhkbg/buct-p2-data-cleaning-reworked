# 规则目录（rules catalog）

本文件由 `scripts/clean_research_data.py` 的 `RULE_DEFS` 生成，列出每条规则的代码、触发条件、动作与依据。
每条规则在 `rules_applied.json` 中带 `rule_id`（`R01`…）、`code`、`table`、`column`、`count`；
`cleaning_log.json` 的 `changes[*].rule_ids`、`flags[*].rule_id`、`removed_rows[*].rule_id`、`file_events[*].rule_ids`
均引用这些 `rule_id`，可逐格回溯到 `output/original/` 中的原始快照。

| code | 类别 | 触发条件 | 动作 | 依据 |
|---|---|---|---|---|
| `ENCODING_DECODE` | 编码/乱码 | file bytes are not plain UTF-8/ASCII or carry a BOM/UTF-16 | decode with selected encoding; strip BOM | byte-level decode scoring across candidate encodings |
| `MOJIBAKE_REPAIR` | 编码/乱码 | text contains UTF-8 mojibake (e.g. Âµ, â€“) | reverse-mojibake re-encode/decode; marker score must decrease | mojibake marker score |
| `DELIMITER_SNIFF` | 表结构 | delimiter is not declared | sniff delimiter by modal consistent column width | per-candidate CSV width distribution |
| `PREAMBLE_DROPPED` | 表结构 | title/preamble lines precede the table header | keep out of data grid; record full text in file events | header detection |
| `FOOTER_DROPPED` | 表结构 | footnote/source lines follow the data | keep out of data grid; record full text in file events | footer pattern + width mismatch |
| `REPEATED_HEADER_DROPPED` | 表结构 | header row repeated inside data (page continuation) | drop repeated header row; keep record | row equals cleaned header |
| `ARTIFACT_DROPPED` | 表结构 | 明确的 page N / N of M / continued 伪影 | 删除并记录；裸数字不自动当页码 | 明确 artifact regex |
| `EMPTY_ROW_DROPPED` | 表结构 | fully empty row | drop; record physical line | empty row |
| `UNIT_ROW_ABSORBED` | 表结构 | row below header lists units | capture as column unit metadata; remove from data | unit token check |
| `RAGGED_PAD` | 表结构 | data row has fewer cells than header | pad missing trailing cells as empty; record | row width < header width |
| `RAGGED_MERGE` | 表结构 | data row has extra cells from an unquoted thousands separator | merge split numeric fragment back; record before/after | numeric boundary rejoin |
| `RAGGED_TRUNCATE` | 表结构 | 旧版遗留事件 | v2 不再执行截断；出现即需复核并降级 | 历史兼容 |
| `RAGGED_EXTRA_COLUMN` | 表结构 | 多余单元格无法安全回并 | 保留为 extra_column_*，记录全部原值并降级 partial | 防止静默数据丢失 |
| `HEADER_CLEANED` | 表头 | header cell has stray whitespace/NBSP/full-width/mojibake | normalize header text; keep unit token | text hygiene |
| `HEADER_DEDUP` | 表头 | duplicate column names | suffix later duplicates _2.. | header uniqueness |
| `HEADER_EMPTY_NAMED` | 表头 | empty header cell | assign column_N name | header completeness |
| `TEXT_WHITESPACE` | 文本卫生 | cell has leading/trailing/NBSP/zero-width/control whitespace | trim and normalize whitespace | text hygiene |
| `FULLWIDTH_NORMALIZED` | 文本卫生 | cell contains full-width ASCII forms | convert to ASCII equivalents | Unicode width |
| `MISSING_TOKEN` | 缺失/检出限 | explicit missing token (NA/N/A/空/…) | write empty cell; classify as missing; no imputation | dictionary or generic missing token list |
| `SENTINEL_MISSING` | 缺失/检出限 | numeric missing sentinel (-999 family / dictionary sentinel) | write empty cell; classify as missing; no imputation | dictionary sentinel list or conventional sentinel |
| `NOT_DETECTED_KEEP` | 缺失/检出限 | not-detected token (ND, 未检出, …) | keep as explicit ND marker; never convert to 0 or impute | dictionary or generic not-detected tokens |
| `BELOW_LOD_KEEP` | 缺失/检出限 | 数值删失 `<0.5`、`≤0.5` 或带内嵌单位 | 保留原比较符与单位；显式单位换算同步转换界值；不取 0、不插补 | censoring pattern |
| `INVALID_NONNUMERIC` | 缺失/检出限 | non-numeric text in a numeric field | write empty cell and flag invalid; no imputation | field is numeric but token unparseable |
| `NUM_THOUSANDS` | 数值格式 | numeric text contains thousands separators | remove separators; preserve value | numeric format parse |
| `NUM_DECIMAL_COMMA` | 数值格式 | numeric text uses decimal comma | convert comma decimal to dot | column/cell comma pattern |
| `NUM_UNICODE_MINUS` | 数值格式 | numeric text uses Unicode minus/dash | convert to ASCII minus | Unicode minus |
| `NUM_SCI_NOTATION` | 数值格式 | numeric text written as a×10^b | rewrite as plain/E-notation number preserving value | scientific notation regex |
| `NUM_PERCENT_STRIPPED` | 数值格式 | percent sign stored inside numeric cell | 默认保留百分数数值；目标为无量纲 1 时按 50% = 0.5 换算并记录 | percent suffix |
| `APPROX_VALUE` | 数值语义 | `~12.5`、`≈2.5`、`∼2.5`、`约2.5` | 保留原近似标记，不作为精确值进入普通描述统计或离群计算 | 近似前缀 |
| `NUM_PAREN_NEGATIVE` | 数值格式 | parentheses used as negative sign | convert to leading minus | accounting negative |
| `NUM_FORMAT_CLEANED` | 数值格式 | 可解析的内部空格等格式故障 | 在不改变近似/删失语义的前提下规范数值文本 | numeric parse |
| `INLINE_UNIT_STRIPPED` | 其他 | unit written inside a numeric cell | separate unit and apply unit rule | numeric+unit regex |
| `UNIT_CONVERT` | 单位 | source unit differs from target/canonical unit | multiply by exact factor (or affine formula); log factor | dictionary/QC/workorder unit rule |
| `UNIT_SYMBOL_CANONICAL` | 单位 | unit symbol spelling variant (µg/mL, ug/ml, …) | rewrite to canonical symbol | unit alias table |
| `UNIT_LABEL_UPDATED` | 单位 | per-row unit column after conversion | set to target unit | unit conversion record |
| `UNIT_UNRESOLVED` | 单位 | unit missing, unknown or dimension-incompatible | leave value unconverted; record uncertainty | unit registry |
| `DATE_ISO` | 日期 | date/datetime not in ISO 8601 | parse unambiguous date and write ISO 8601 | date pattern / dictionary format |
| `DATE_AMBIGUOUS` | 日期 | day/month order ambiguous | keep original text; flag for confirmation | ambiguous date pattern |
| `DEDUP_EXACT` | 重复记录 | byte-identical cleaned row (no key declared) | keep first; remove later copies; record | full-row comparison |
| `DEDUP_KEY_EXACT` | 重复记录 | duplicate key with identical payload | keep first; remove later copies; record | declared/derived key |
| `DEDUP_KEY_CONFLICT` | 重复记录 | duplicate key with conflicting values | keep most complete (then first) row; record differences | key uniqueness rule + completeness |
| `DEDUP_KEY_MISSING` | 重复记录 | row has empty key | keep row; flag missing key (never collapse empty keys) | key completeness |
| `OUTLIER_IQR` | 异常/质控 | value outside Tukey fences on cleaned numeric values | flag only by default; cap/drop only if rule explicitly says so | Q1-1.5/3.0*IQR .. Q3+1.5/3.0*IQR |
| `OUTLIER_MAD` | 异常/质控 | modified z-score \|0.6745*(x-median)/MAD\| > 3.5 | flag only; never silent removal | robust MAD diagnostic |
| `RANGE_VIOLATION` | 异常/质控 | value outside physical/QC bound from dictionary/rules | flag only by default; cap/drop only if explicit rule | per-metric unit/QC rule |
| `RANGE_CAPPED` | 异常/质控 | value outside bound and explicit cap rule | cap to bound; log before->after | explicit QC action |
| `RANGE_DROPPED` | 异常/质控 | 显式 range/IQR drop 规则 | 删除对应行；保留原始整行、界限、policy 与空 keeper；不得混入重复删除计数 | explicit QC drop |
| `BELOW_LOD_RULE` | 缺失/检出限 | value below dictionary/workorder LOD threshold | flag; keep value | per-metric LOD rule |

## 默认策略（不可被静默覆盖）

- 缺失、未检出（ND）、删失值三者互不混同：缺失写成空单元格；ND 规范写为 `ND`；`<0.5` 与 `≤0.5` 保留各自比较符及数值界值。
- 任何缺失/无效源值都不插补、不补零；若字典或工单要求插补/补零，会在 `rules_applied.json#refused_actions` 记录拒绝原因。
- 异常值/越界值默认仅标记（flag），原值保留；仅当字典/工单显式写明 `cap`/`drop` 时才盖帽或剔除。
- 源文件只读：处理前把 `/input` 全量快照到 `output/original/` 并计算 SHA-256；`/input` 本身从不写入。
- 单位换算使用 Decimal 精确算术并记录系数/公式；量纲不同或单位未知时保留原值并记 `UNIT_UNRESOLVED`。
