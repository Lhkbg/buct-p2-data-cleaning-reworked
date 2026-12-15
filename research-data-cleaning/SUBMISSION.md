# Submission — research-data-cleaning 2.0.0

## 好任务

本题处理已发表科研汇总表转录中的真实清洗问题：编码与表结构故障、缺失/ND/删失值混同、单位与日期格式、重复记录、异常值和质量报告对账。目标是让数据字典、字段语义和明确 QC 工单真正约束清洗结果，同时保留原始值、规则、逐格证据和可复核输出；禁止插补缺失/无效源值，异常默认只标记。

## 好作品

入口为 `scripts/clean_research_data.py`，独立校验为 `scripts/verify_outputs.py --sync-result`。仅使用 Python 标准库，不联网、不使用凭证。

```bash
python3 /skills/weekly-skill/scripts/clean_research_data.py --input /input --output /app/output --work /app/work
python3 /skills/weekly-skill/scripts/verify_outputs.py --input /input --output /app/output --work /app/work --sync-result
```

2.0.0 更正质量浓度与质量分数因子，统一处理内嵌单位、百分号、近似值和 `<`/`≤` 删失界值；执行真实日历检查、复合键完整性保护、显式 cap/drop、SQLite 全表全行读取、UTF-32 识别、同名输入隔离和额外列保留。动态 output_contract 按字段语义和 JSON 类型映射，失败或有损处理诚实降级。

产物包括 cleaned CSV、质量报告、逐格日志、规则、故障清单、来源/输出哈希、原始快照和 V01–V20 验证。V13 从实际 CSV 独立复算单位，V14/V15/V16/V20 分别复核真实日期、合同类型、状态及删除依据。

## 好效果

本地 26/26 测试通过，其中 21 项为语义/边界回归，5 项为故意破坏单位结果、日期、合同类型、状态和输出路径的负向校验。合成样例两次独立复跑均为 complete、20/20，通过重复运行哈希比较验证确定性；最终发布包解压后再次 26/26 通过。

这些结果覆盖所声明接口和一致性规则，不等同于官方固定案例成绩或相对基础 Agent 的增益。原始旧版 attempt 161407 的平台成绩为 71.6667/100，仅用于说明旧版本基线；2.0.0 的成绩必须以新的平台回执为准。

## 发布与状态

本副本不覆盖用户提供的原始目录。公开作品地址：
https://github.com/Lhkbg/buct-p2-data-cleaning-reworked/tree/main/research-data-cleaning

根目录 `GITHUB_URL.txt` 指向同一位置。竞赛提交编号、状态和成绩仅记录实际平台回执，不预写未经获得的结果。
