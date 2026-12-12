# 受信输入与旧格式迁移

新评分沿用台账中的独立验封回执及其 SHA-256。协调方在交给评测方比较前，将独立参考包路径和摘要写在该任务的台账项。参考包保存在台账根内、密封尝试目录外。不要从提交的比较表提取摘要作为登记值。跨任务回归的获准包由协调方在 `regression_references` 中按目标任务登记。台账和批准目录的写权限属于协调方，摘要无法防止能同时改写台账和参考包的人调换两者。

```json
{
  "reference_package": {
    "path": "coordinator/references/approved.json",
    "sha256": "<独立批准的文件 SHA-256>"
  }
}
```

参考包使用 `schema_version=1`、`task_id`、`metrics`，格式与 `grade.py compare-metrics` 相同。每个指标包含模型、工况、测区、数值、来源和带来源的绝对及相对容差。核验程序从锁定的验封回执读取 `observations`，逐键与锁定的独立包重算。三组键必须完全一致。改变测量、容差、参考、键名、单位，混合格式或删除观测都会阻止新评分。

- 时域结果声明物理时刻、时间原点和配对方式。材料不可空，未知分析类型留待复核。无连接的单体可明确填写空连接列表。
- 谐响应提供 `frequency_Hz` 与 `response_convention`，可选 `complex`、`amplitude_phase_deg` 或 `amplitude_phase_rad`。随机响应提供 `frequency_band_Hz` 和 `spectrum`，可选 `one_sided_PSD` 或 `two_sided_PSD`。
- 旧式扁平行只允许与两份受信原值、单位和容差完全相符的无损导入。缺少受信记录时，原工作簿可用归档阅读路径复查历史显示。归档阅读不授予新成绩。旧批次迁移工具位于仓库 `evaluation/archive_replay.py`，必须指定发布目录、摘要和全新输出目录。
- 已装静力技能的 `evaluate` 从同目录 `evaluator.json` 读取评分器及依赖指纹。更新前检查并备份本机差异。外部显式评分器必须同时提供批准摘要。
