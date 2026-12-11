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

盲算回合内部恢复暂时性错误时，保留已有日志，并在本次尝试的新子目录交付可验封结果。先在子目录保存草稿，草稿和 `artifacts` 的相对路径均从该子目录解析。`--retry-directory` 从当前尝试目录解析。封存命令返回的 `path` 和 `sha256` 可直接提交给 `record-retry-result`。该回合结束后，主 session 登记重试目录，再按该目录独立验封。

```powershell
python -B $batchTool --batch $ledger seal-handoff $taskId handoff-draft.json --retry-directory retry-01
python -B $batchTool --batch $ledger record-retry-result $taskId $resultJson $reportedSha256 --thread-id $threadId --reason $reason
```

盲算回合结束且需要跨会话重做时，先从应用确认该回合已终止，再执行 `retry-blind <taskId> --thread-id <id> --turn-id <terminal-turn-id> --reason <reason>`。如果恢复需要独立记录的适配器，可用 `--adapter <manifest>` 登记其摘要。输入和当前尝试的相对路径均从 `batch.json` 所在目录解析，尝试须在本件目录内。该命令保留原会话、目录与日志，分配新的尝试编号并把本件退回待派发。主 session 按下一步新建仿真 session，再核验新尝试。

## 许可输入与限时答卷

### 输入快照验收

在协调侧从冻结的原始发布中确定许可路径和文件摘要。按清单复制题面和声明的数据，将相对 `path`、`bytes` 和 SHA-256 登记到 `input-manifest.json`，并在台账固定清单摘要。设置本件的 `allowed_input_paths` 为批准路径数组。使用以 `/` 分隔的规范相对路径。

```powershell
python -B $batchTool --batch $ledger check-inputs $taskId
```

设置许可清单后，工具要求快照的完整目录树与清单一致，只额外容纳根目录的 `input-manifest.json`。缺项、清单外文件或目录、符号链接及 Windows 重解析点都会阻塞。派发与验封时重复核对。已有未设置许可清单的台账沿用逐文件摘要检查。

正式盲测要用实际代理、求解器子进程和已启用工具另验隔离。先用合成哨兵验证题面只读、写入限于本次输出、评分侧和邻题不可读，再用可达的阳性对照验证网络及回环限制。确认超时能回收整棵进程树，并实测评分材料仅在封存和停机后对独立评测进程可见。许可清单与分目录只约束交付内容。同账号目录分置的结果按工程基线记录。

### 由写入方发布答卷

在台账为本件设置正的 `answer_timeout_s`。可用 `answer_units` 对象登记许可数量键及单位。派发后，在启动计时的求解工作前由协调侧建立时钟。时钟固定本件、尝试编号、输入摘要和单调截止时间。重复启动读取同一时钟。协调侧保持台账和时钟可核验，写入方只需本次尝试及其批准输入。开始、发布与关停使用同一台机器、同一次开机的单调时钟。截止证据依赖受信的发布器和监督进程。正式盲测还应验证候选进程无权改写可信时钟、快照回执和终止确认。

```powershell
python -B $batchTool --batch $ledger start-answer-clock $taskId
$publisher = Join-Path (Split-Path -Parent $batchTool) 'answer_checkpoint.py'
python -B $publisher $attemptDir --answer $draftAnswer --report $draftReport
```

每版 JSON 包含本件 `task`、求解软件 `software` 和非空的带符号有限数值 `quantities`。报告可省略。补写报告时连同对应答案一起发布。调用者也可在单一写入进程中直接调用 `publish_checkpoint(attempt, answer_bytes, report_bytes)`。发布会关闭临时文件并在同目录原子替换预览文件，再把同版字节写入 `observed/` 下的专属快照。只有答案及其可选报告写完、关闭且单调时间严格早于截止时才提交快照回执。中途退出缺回执的版本会被忽略，截止发布失败返回 124。运行期监控进程状态、时钟和日志，等写入进程树退出后再读取答卷文件，避免占用 Windows 替换所需的文件句柄。

### 停机后验封并移交评测

由协调侧在确认盲算回合结束且所有后端子进程已退出后，在尝试目录写入 `terminal.json`。记录 `schema_version: 1`、`task_id`、`attempt`、`case_thread_id`、`blind_turn_id`、台账返回的 `clock_sha256`、`process_tree_stopped: true` 及 `status`（`complete`、`timed_out` 或 `blocked`）。工具核对回执归属和摘要。停止进程树由实际调度器完成，终止回执由协调侧出具。需要重跑时按新尝试登记时钟。

```powershell
python -B $batchTool --batch $ledger seal-handoff $taskId handoff-draft.json --terminal-receipt terminal.json
python -B $batchTool --batch $ledger check-handoff $taskId $resultJson $reportedSha256
```

限时封存草稿可用 `{"artifacts": []}`。封存选择最后一份完整且按时的快照，在 `case-result.json` 的 `timed_answer` 中登记答案、可选报告、快照回执、时钟和终止回执。协调侧验哈希后把 `timed_answer.answer` 指向的版本交给独立评测。无完整快照时保留诊断，并按实际阻塞落账。封存与求解器终止状态可分别核对。原生工具仍按独立重开证据推进台账的评测回合。

## 验封凭证

- 算例会话将 `case-result.json` 写入尝试目录，字段包括 `schema_version: 1`、`task_id`、`status: sealed`、`input_manifest_sha256`。各档原生清单、请求、字段结果与核验资料用 `{"path": "相对路径", "sha256": "摘要"}` 登记。会话交付该 JSON 路径和独立报出的 SHA-256。已有无版本字段的首版交接按版本 1 核验。
- 封存引用默认为相对尝试目录。引用批准输入时添加 `"root": "approved_input"`，按批准清单或清单自身的已登记 SHA-256 核验。`toolchain.frozen_skill` 使用冻结运行时清单中的文件记录。`toolchain.frozen_manifest` 和 `toolchain.approved_inspector` 依据 `--batch` 指定台账登记的清单与工具。清单路径以该台账目录解析。
- `root: frozen_skill` 的直接依赖引用按批次冻结清单和磁盘摘要核对。可单独登记某件已批准的辅助工具。该件的 `approved_dependency_roots` 为每个工具根记录数据集内目录和指定文件的 SHA-256，验封仅接受已登记文件。
- 新交接可在尝试目录保存一份草稿，执行 `python -B $batchTool --batch $ledger seal-handoff $taskId handoff-draft.json`。草稿的 `artifacts` 列出本次尝试文件路径，`frozen_skill` 列出冻结清单中的文件名，`approved_dependencies` 按台账中的批准根列出文件名。草稿可附上 `scope` 和 `primary_results`。

  ```json
  {
    "artifacts": ["REPORT.md", "run/solver.log"],
    "frozen_skill": ["SKILL.md", "references/saved-modal.md"],
    "approved_dependencies": {"calculix": ["ccx_static.exe"]}
  }
  ```

  工具从选定台账读取批准输入和冻结运行时，生成 `case-result.json` 中的规范路径、文件长度和摘要，并在落盘前执行同一套 `check-handoff` 核验。返回值包含结果路径和 SHA-256。重新验封使用该摘要。`frozen_manifest.path` 记录清单文件名，`frozen_skill.path` 采用清单中的路径，批准依赖采用其登记根下的路径。已有封存可继续用 `check-handoff` 读取。
- 已有交付的 `input_snapshot_files` 按批准输入清单校验。顶层 `input_manifest` 的旧式相对引用须精确解析到该件批准的 `input-manifest.json`。
- `check-handoff` 核对输入和交接文件完整性。主会话按工况选择冻结运行时的验封入口。静力原生重放可用 `sw-static.ps1 -Action verify`。批次采用原生网格和独立模态求解时，使用该批次的模态验封入口核对 CWR、重开节点和连接、转译输入重放及独立模态证据，并查验材料和支承的读回记录。用 `native_result_scope` 和 `method` 记录各自来源。独立验封 JSON 至少登记 `task_id`、`case_thread_id`、`inputs_verified: true`、`native_reopen_verified: true`、`case_result`、`case_result_sha256`，以及本次工况的实际核验结论。
- 评测回合将评分 JSON 写在封存工件之外，包含 `task_id`、`review_key`、`numerical_status`（`met`、`unmet` 或 `indeterminate`）、`independent_verification` 和 `independent_verification_sha256`。台账核对回合、独立验封和实际封存件，验证比较口径、容差、逐项与汇总结论。只有独立验封明确包含布尔值 `physical_checks_passed: true`，台账才接受 `met` 或 `unmet`。
- `compare-metrics` 的版本 1 回执包含 `reference_sha256` 和按指标 ID 索引的 `metrics`。台账用已验封观察值和回执内的参考定义重新配对、换算和计算容差。历史扁平比较可沿用具名指标对象、数组或单指标字段，以及原有发布来源或参考摘要。每个有结论的指标须有可配对的测量值、参考值、单位和适用容差。至少一个指标确认超差时总评为 `unmet`，所有指标达标时总评为 `met`，其余为 `indeterminate`。
- 频率评测从独立验封的 `metrics` 取值，按工况、模态编号、振型和单位核对发布表格的行。发布表同时给出理论值和软件结果时，沿用任务指定的比较列并保留另一列。发布未给验收容差时，数值达标结论填 `indeterminate`，网格和约束门槛单独报告。

## 沉淀记录

退出码成功的普通检查仅支撑本件或脚本测试。若 `assessment.json` 提供 `part_regressions`，每项用 `path` 和 `sha256` 指向独立回归报告。报告写入版本 1、实际 `task_id`、`approved_model`、`verification`、`comparison` 文件引用及执行时的 `implementation` 文件摘要。将验封、评分、报告和批准 CAD 归档到当前台账目录下。登记 `inputs_verified`、`native_reopen_verified` 和通过的 `numerical_status`。独立验封应固定 `approved_model_sha256` 并确认物理检查，评分要绑定同一验封摘要。

在 `geometry.reviewed` 列出本件全部批准 CAD 的几何收据，在 `geometry.regression` 引用回归件收据。用 STEP `--geometry-identity`、零件 `inspect` 或适用的 `read-assembly-static` 从获批文件独立量测。保留实际配置、量测范围以及各收据的路径和 SHA-256。台账比较体积、面积及双方可用的表面回转惯量特征，再核对验封、评分和实现版本。已有工件不足以区分几何时保留 `case_only`。

给每件保存 `task_id`、当前 `review_key` 和 `code`、`skill` 两项。每项包含 `decision`（`applied` 或 `no_change`）和有证据的 `reason`。已实施的项添加 `files` 列表，使用实际修改文件的绝对路径。顶层 `checks` 记录实际运行的 `command`、`exit_code` 和可选的结果说明。工具把结论、修改文件的摘要和验证结果写入台账，并按实际完成状态推进。没有通用改动时，分别写清判断依据。

## 实验 Excel

`experiment-tracker.json` 配置发布清单、工作簿和已核实的旧实验。可用 `source_root` 指定发布根目录，用 `batch_ledgers` 指定台账路径列表，路径相对于配置文件解析。省略发布根时采用 `candidate/tasks.jsonl` 上两级目录。为每个发布保留独立的发布根目录，使清单字节相同的发布仍可区分。台账的 `source_root` 相对于台账目录解析，须与工作簿配置的发布根一致。台账同时提供 `source_catalog_sha256` 时再核对清单摘要。

归档任意模型的独立比较时，可在 `historical` 中登记 `kind: "comparison"`、`task_id`、相对于配置的 `path` 和 `sha256`。工具用报告中的 `task_id` 与发布清单配对，并核对指标和总评。若原报告声明独立验封链接，请把验封与封存件一并保存在配置目录可核对的路径下。每项可带 `study_id`。CADWorld 和 FCVM 的旧归档读取沿用已有配置。

未登记发布根的历史台账可在工作簿配置中按原始发布与批准输入证据固定关联。用 `legacy_release_bindings` 以台账路径为键，记录同一发布的 `source_root`、`catalog_sha256` 和原始 `ledger_sha256`。台账和发布根路径相对于配置文件。关联缺失或摘要变化时，`unbound_ledgers` 保留原因。原台账可继续用其已有格式。

台账状态落盘后刷新已配置的工作簿。总览显示发布清单和最近进度，实验结果保留各批次、工况和指标。台账可用 `experiment_tracker` 指定相对台账目录或绝对路径的配置文件。

`excel_refresh.status` 为 `updated` 时返回工作簿路径。`unbound_ledgers` 中的 `catalog_digest_mismatch` 表示发布根匹配，当前清单与已登记摘要不同。找到原清单并核对版本后再关联。`pending` 返回读取、构建或替换失败的原因。工具更新后，令 `runtime.spreadsheet_tools` 指向已安装且包含 `set_default_font.py` 的 `container_tools`。普通刷新会重查台账登记的凭证。凭证不全、内容未能复核或汇总冲突时，工作簿将评分显示为不可判定，并保留可读的测量值和原始台账。恢复正确的已登记凭证后运行 `next` 或普通刷新即可更新。台账和工作簿已同步时，`next` 直接返回当前行动。需要单独刷新时，将技能目录和批次根目录的绝对路径分别设为 `$skillDir` 和 `$runsDir`。

```powershell
python -X utf8 -B (Join-Path $skillDir 'scripts/refresh_workbook.py') --config (Join-Path $runsDir 'experiment-tracker.json')
```

新评测优先把各项报告数值写到 `comparison.json` 的 `metrics`，按候选输出键保存 `unit`、`value`、`reference_value` 和已声明的 `relative_tolerance`、`absolute_tolerance`。`compare-metrics` 报告中的两列容差直接取自 `reference.tolerance`，相对容差按百分比显示，绝对容差使用指标单位。按参考值算得的综合允许误差保存在比较凭证的 `allowed_difference`。多工况另写 `study_id` 对应验封记录。旧评测的位移字段仍可汇入。历史记录时间取来源文件的保存时间，批次记录采用阶段落账时间，均在 Excel 中显示为北京时间。

逐项用 `value` 记录与发布参考同口径的比较值。发布采用幅值时，从已验封的带符号数值取幅值，在 `native_signed_value` 保留原值并注明取幅值的出处。发布表的符号约定无法确认时，记录实际载荷方向和原生分量，幅值差标为描述性差值。

NAFEMS 官方结果表同时列出 `Reference` 与 `SOLIDWORKS Simulation` 时，按同一行的工况、取样定义和单位读取两列。把独立参考写入 `reference_value`，把发布的软件结果写入 `published_solidworks_value`。发布资料缺少验收容差时，记录描述性偏差，并将该指标的 `numerical_status` 记为 `indeterminate`。

若 `case-result.json` 附带顶层 `input_files`，原样复制批次批准的 `input-manifest.json` 中 `files` 清单。已有交付采用 `approved_input_files` 时，同样逐项对照批准清单；两者并存时分别核验。验封读取批准输入目录，封存工件使用尝试目录内的相对路径。

台账省略 `experiment_tracker` 时，工具在批次目录的上一级查找 `experiment-tracker.json`。发布文件可用 `source_register` 登记，值为相对于配置文件的 JSON 路径。其 `records` 数组每行写 `filename`、可打开的 `source`、`specimen`、`status`、`quantity`、`note`，按原始证据选填 `value`、上界 `upper` 及 `unit`。刷新时「发布证据」表保留图读值、单位、无对应几何的报告及配对缺项。算例总数按已登记的算例清单统计。

发布入口的补充复验完成后，可在原算例记录中写入 `supplemental_release`。其中 `path` 和 `sha256` 指向独立收据，`verified_utc` 保存实际复验时间。收据需要匹配 `task_id`、`case_result_sha256`，并以 `passed: true` 记录实测通过。台账新增一行发布复验，保留原工况和各指标的评分。

原生研究受阻时，可通过 `supplemental_review.comparison` 和 `comparison_sha256` 关联原会话已完成的开源复算评测。核对算例键后，实验结果显示 `metrics` 各项和 `open_source_numerical_status`，并注明原生阻塞。算例总览继续按原生阶段记录为受阻。

用 `numerical_status` 写逐指标结论。算例已有达标或超差结论时，也可用布尔字段 `within_tolerance` 写各项容差结果。实验结果显示逐指标结论，算例总览显示综合结论。

发布评分采用指定增量或其他基准值时，在该指标记录 `denominator_in_metric_units`。台账以此计算相对偏差，保留所报实验值、参考值和发布容差。
