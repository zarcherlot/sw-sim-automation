# 批次台账与交接约定

在 Windows 上用 Python 3.11 或更新版本。将技能的 `scripts/batch_state.py` 和批次的 `batch.json` 绝对路径分别设为 `$batchTool`、`$ledger`。

```powershell
python -B $batchTool --batch $ledger next
```

`schema_version: 1` 的批次记录按计划顺序保存 `cases`。准备新件时填 `task_id`、`attempt`、`title`、`stage: prepared`、`input_directory`、`input_manifest_sha256`、`attempt_directory` 和冻结工况。输入清单给出 `task_id` 及各输入的相对 `path`、`bytes`、`sha256`。

## 按下一步推进

| `action` | 协调会话执行 |
|---|---|
| `dispatch` | 主 session 写入派发记录，随后为该件新建仿真 session。 |
| `reconcile_dispatch` / `await_session` | 按记录查找已启动或待建立的会话，补记 ID 后接续。 |
| `wait_or_verify` | 等待该件的盲算回合。完成后核验原生封存并记下回合 ID。 |
| `dispatch_review` | 登记评测派发，将独立参考比对、找差距和沉淀指令发到该件仿真 session。 |
| `reconcile_review` | 在该件 session 中按 `review_key` 找到已经下发的评测回合，再补记回合 ID。 |
| `wait_review` | 用游标等待台账指定的评测回合。确认完成后收取两份交付。 |
| `record_review_results` | 核对两份交付并同时落账，随后启动下一件或汇总。 |
| `consolidate` | 为已评分的旧批次或确定受阻的算例补齐代码和技能结论。 |
| `complete` | 汇总批次。 |

```powershell
python -B $batchTool --batch $ledger begin-dispatch $taskId
python -B $batchTool --batch $ledger record-thread $taskId --thread-id $threadId --host-id $hostId
# 收到待建立标识时使用 --client-thread-id。
python -B $batchTool --batch $ledger check-handoff $taskId $resultJson $reportedSha256
python -B $batchTool --batch $ledger record-verification $taskId $verificationJson
python -B $batchTool --batch $ledger begin-review $taskId --thread-id $threadId --blind-turn-id $blindTurnId
# 将返回的 review.key 放在发送给该件 session 的首行，确认新回合后落账。
python -B $batchTool --batch $ledger record-review $taskId --thread-id $threadId --turn-id $reviewTurnId
# 等待记录中的评测回合完成并核对交付。
python -B $batchTool --batch $ledger finish-review $taskId --thread-id $threadId --turn-id $reviewTurnId
python -B $batchTool --batch $ledger record-review-results $taskId $comparisonJson $assessmentJson
```

评测回合结束后若交付需要补做，用 `retry-review <taskId> --thread-id <id> --turn-id <terminal-turn-id> --reason <reason>` 返回待派发。确认发送失败且从未产生回合时可省略 `--turn-id`。新评测回合沿用该件 session，使用新的 `review_key`。确定受阻的算例可执行 `record-blocked`，随后用 `record-consolidation` 记录实际可完成的沉淀。用户限定只评分时，在评测回合完成后用 `record-score`。中断恢复及重复调用前先用 `next` 复查当前行动。

盲算回合内部恢复暂时性错误时，保留已有日志，并在本次尝试的新子目录交付可验封结果。该回合结束后，主 session 用 `record-retry-result <taskId> <resultJson> <reportedSha256> --thread-id <id> --reason <reason>` 核验候选输入、封存及附件并登记重试目录，然后按该目录独立验封。

盲算回合结束且需要跨会话重做时，先从应用确认该回合已终止，再执行 `retry-blind <taskId> --thread-id <id> --turn-id <terminal-turn-id> --reason <reason>`。如果恢复需要独立记录的适配器，可用 `--adapter <manifest>` 登记其摘要。该命令保留原会话、目录与日志，分配新的尝试编号并把本件退回待派发。主 session 按下一步新建仿真 session，再核验新尝试。

## 验封凭证

- 算例会话将 `case-result.json` 写入尝试目录，字段包括 `schema_version: 1`、`task_id`、`status: sealed`、`input_manifest_sha256`。各档原生清单、请求、字段结果与核验资料用 `{"path": "相对路径", "sha256": "摘要"}` 登记。会话交付该 JSON 路径和独立报出的 SHA-256。已有无版本字段的首版交接按版本 1 核验。
- 封存引用默认为相对尝试目录。引用批准输入时添加 `"root": "approved_input"`，按批准清单或清单自身的已登记 SHA-256 核验。若交付包含 `toolchain.frozen_skill`，使用冻结运行时清单中各文件的原记录。`toolchain.frozen_manifest` 和 `toolchain.approved_inspector` 按批次登记的实际清单和只读检查器核验。
- `root: frozen_skill` 的直接依赖引用按批次冻结清单和磁盘摘要核对。可单独登记某件已批准的辅助工具。该件的 `approved_dependency_roots` 为每个工具根记录数据集内目录和指定文件的 SHA-256，验封仅接受已登记文件。
- 已有交付的 `input_snapshot_files` 按批准输入清单校验。顶层 `input_manifest` 的旧式相对引用须精确解析到该件批准的 `input-manifest.json`。
- `check-handoff` 核对输入和交接文件完整性。主会话按工况选择冻结运行时的验封入口。静力原生重放可用 `sw-static.ps1 -Action verify`。批次采用原生网格和独立模态求解时，使用该批次的模态验封入口核对 CWR、重开节点和连接、转译输入重放及独立模态证据，并查验材料和支承的读回记录。用 `native_result_scope` 和 `method` 记录各自来源。独立验封 JSON 至少登记 `task_id`、`case_thread_id`、`inputs_verified: true`、`native_reopen_verified: true`、`case_result`、`case_result_sha256`，以及本次工况的实际核验结论。
- 评测回合将评分 JSON 写在封存工件之外，包含 `task_id`、`review_key`、`numerical_status`（`met`、`unmet` 或 `indeterminate`）、`independent_verification` 和 `independent_verification_sha256`。按现有独立评分入口及数据集源档生成实际参考、取值口径与偏差。主 session 传入已验封记录及其 SHA-256。
- 频率评测从独立验封的 `metrics` 取值，按工况、模态编号、振型和单位核对发布表格的行。发布表同时给出理论值和软件结果时，沿用任务指定的比较列并保留另一列。发布未给验收容差时，数值达标结论填 `indeterminate`，网格和约束门槛单独报告。

## 沉淀记录

给每件保存 `task_id`、当前 `review_key` 和 `code`、`skill` 两项。每项包含 `decision`（`applied` 或 `no_change`）和有证据的 `reason`。已实施的项添加 `files` 列表，使用实际修改文件的绝对路径。顶层 `checks` 记录实际运行的 `command`、`exit_code` 和可选的结果说明。工具把结论、修改文件的摘要和验证结果写入台账，并按实际完成状态推进。没有通用改动时，分别写清判断依据。

## 实验 Excel

`benchmark-runs/experiment-tracker.json` 配置发布目录、工作簿位置和已核实的旧实验。`batch_state.py` 在提交阶段记录后刷新同一份 Excel。盲算验封后可查看已核验的实机值，`record-review-results` 成功后补齐参考结果、评测和沉淀。总览按发布算例统计并显示最近一次进度，实验结果保留各批次、各工况和指标的记录。

`excel_refresh.status` 为 `updated` 时返回工作簿路径。`pending` 表示工作簿读取、构建或替换失败，返回原因，已提交的台账记录仍然有效。文件解除占用后再执行 `next` 即会补刷。台账和工作簿已同步时，`next` 直接返回当前行动。需要单独重建时，将技能目录和批次根目录的绝对路径分别设为 `$skillDir` 和 `$runsDir`。

```powershell
python -X utf8 -B (Join-Path $skillDir 'scripts/refresh_workbook.py') --config (Join-Path $runsDir 'experiment-tracker.json') --force
```

新评测优先把各项报告数值写到 `comparison.json` 的 `metrics`，按候选输出键保存 `unit`、`value`、`reference_value`、`relative_tolerance` 或 `absolute_tolerance`。多工况另写 `study_id` 对应验封记录。旧评测的位移字段仍可汇入。历史记录时间取来源文件的保存时间，批次记录采用阶段落账时间，均在 Excel 中显示为北京时间。

逐项用 `value` 记录与发布参考同口径的比较值。发布采用幅值时，从已验封的带符号数值取幅值，在 `native_signed_value` 保留原值并注明取幅值的出处。发布表的符号约定无法确认时，记录实际载荷方向和原生分量，幅值差标为描述性差值。

NAFEMS 官方结果表同时列出 `Reference` 与 `SOLIDWORKS Simulation` 时，按同一行的工况、取样定义和单位读取两列。把独立参考写入 `reference_value`，把发布的软件结果写入 `published_solidworks_value`。发布资料缺少验收容差时，记录描述性偏差，并将该指标的 `numerical_status` 记为 `indeterminate`。

若 `case-result.json` 附带顶层 `input_files`，原样复制批次批准的 `input-manifest.json` 中 `files` 清单。已有交付采用 `approved_input_files` 时，同样逐项对照批准清单；两者并存时分别核验。验封读取批准输入目录，封存工件使用尝试目录内的相对路径。

需要给独立数据集保存工作簿时，将该数据集的 `experiment-tracker.json` 放在其各批次目录的上一级。发布文件可选用 `source_register` 登记，值为相对于此配置文件的 JSON 路径。其 `records` 数组每行写 `filename`、可打开的 `source`、`specimen`、`status`、`quantity`、`note`，按原始证据选填数值 `value`、上界 `upper` 及 `unit`。刷新时「发布证据」表保留图读值、测量单位、无对应几何的报告及配对缺项。算例总数按已登记的算例清单统计。

发布入口的补充复验完成后，可在原算例记录中写入 `supplemental_release`。其中 `path` 和 `sha256` 指向独立收据，`verified_utc` 保存实际复验时间。收据需要匹配 `task_id`、`case_result_sha256`，并以 `passed: true` 记录实测通过。台账新增一行发布复验，保留原工况和各指标的评分。

原生研究受阻时，可通过 `supplemental_review.comparison` 和 `comparison_sha256` 关联原会话已完成的开源复算评测。核对算例键后，实验结果显示 `metrics` 各项和 `open_source_numerical_status`，并注明原生阻塞。算例总览继续按原生阶段记录为受阻。

用 `numerical_status` 写逐指标结论。算例已有达标或超差结论时，也可用布尔字段 `within_tolerance` 写各项容差结果。实验结果显示逐指标结论，算例总览显示综合结论。

发布评分采用指定增量或其他基准值时，在该指标记录 `denominator_in_metric_units`。台账以此计算相对偏差，保留所报实验值、参考值和发布容差。
