# research-data-cleaning 2.0.0

面向“已发表科研汇总表转录 + 存储/编码故障 + 数据字典/QC 规则 + 明确清洗工单”的确定性清洗 Skill。使用 Python 标准库；不联网、不插补缺失/无效源值，异常默认只标记。

## 快速运行

```bash
python3 /skills/weekly-skill/scripts/clean_research_data.py \
  --input /input --output /app/output --work /app/work
python3 /skills/weekly-skill/scripts/verify_outputs.py \
  --input /input --output /app/output --work /app/work --sync-result
```

本地可直接使用包内 `scripts/`。`--overrides overrides.json` 可提供人工确认规则。input/output、input/work 不得相同或嵌套；路径违规在写入前拒绝。

## 能力

- 输入：CSV/TSV/TXT、XLSX（ZIP/XML 标准库读取）、JSON、SQLite、Markdown 表和 `case.json` 内明确的 records/data 列表。
- 编码：BOM 优先的 UTF-8/UTF-16/UTF-32 与 GB18030/Big5/CP125x 候选评分；保留有损解码证据并降级。
- 结构：说明行、重复表头、单位行、明确页码、ragged rows、XLSX 多 sheet、SQLite 多表全量读取；同名嵌套输入不会互相覆盖。
- 字段：字典/QC/工单优先级、缺失哨兵、ND、`<`/`≤` 删失值、近似值、数值格式、真实日期时间。
- 单位：Decimal 同量纲换算，内嵌单位或 `%` 提示优先；温度仿射公式；跨质量浓度/物质的量浓度需摩尔质量。
- 行级 QC：真实主键去重、部分复合键保护、范围/IQR/MAD 标记、显式 cap/drop。
- 证据：原始快照、逐格 change、flag、removed row、规则、来源/输出哈希、动态合同覆盖和 V01–V20 独立复核。

## 输出

`result.json` 是入口；其余核心产物为：

```text
cleaned_*.csv
quality_report.json / quality_report.md
cleaning_log.json
rules_applied.json / rules_snapshot.json
faults_detected.json
provenance.json
verification.json
original/
```

单表还生成字节一致的 `cleaned_table.csv` 与 `cleaned_data.csv`。字段定义见 [references/output-schema.md](references/output-schema.md)。

状态为 `complete`、`partial` 或 `failed`。有损解码、额外列保留、合同未决或校验失败不会静默报告 complete。运行开始先保存 in-progress 的部分结果，结束再覆盖为最终结果。

## 本地示例与测试

`examples/` 是合成接口示例，不是官方案例或研究结论。测试使用包内独立临时目录，运行结束清理，不修改 examples。

```bash
python -m unittest discover -s tests -p test_regressions.py -v
```

当前套件共 26 项：21 项语义/边界回归和 5 项负向校验。后者故意破坏实际 CSV、日期、合同类型、状态或输出路径，要求独立校验器失败。

## 已知边界

- 不自动做统计建模、假设检验、插补、图表或超出明确工单的异常删除。
- 非 BOM 编码依靠候选评分，始终保留解码证据；歧义输入应提供正确编码后重跑。
- 冲突主键的“最完整再首次”是可审计保留策略，不是科学真实性证明。
- 20/20 是所声明产物一致性规则的通过结果，不证明科学规则本身合理，也不代表官方固定案例成绩或基础 Agent 增益。
- 复用非空输出目录时须人工检查旧文件；建议每次使用新目录。

完整操作约定见 [SKILL.md](SKILL.md)，规则与单位表见 [references/](references/)，复现与环境声明见 [SUBMISSION.md](SUBMISSION.md)。
