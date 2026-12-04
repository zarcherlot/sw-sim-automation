---
name: solidworks-sim-benchmark
description: 编排本机 SOLIDWORKS Simulation 的算例盲测批次和 Codex 会话接续。负责筛选原始输入、逐件派发、验封评分、自动沉淀通用代码和技能、恢复批次和刷新实验 Excel。单件建模、求解和取场使用 solidworks-static。
---

# SOLIDWORKS 算例会话编排

主 session 负责准备输入、逐件新建仿真 session、等待交付、验封和汇总。每件在独立的本机 session 中先使用 `solidworks-static` 盲算，再在主 session 下发指令后做该件的参考比对、差异分析和共性沉淀。一次只运行一个算例。

## 启动和接续

- 启动示例「用 $solidworks-sim-benchmark 从 CADFEM-Bench v1.9 自选 3 件算例。由主 session 逐件新建仿真 session，验封后给该件 session 下发标准答案比对、找差距和代码与技能沉淀任务。等该件整体完成再新建下一件，最后汇总。」
- 接续示例「用 $solidworks-sim-benchmark 继续批次 <批次 ID>。由主 session 追踪当前件并下发同件评测，需要启动下一件时另开仿真 session。」只有一个明确相关的未完批次时，可由数据集或当前上下文定位。
- 遵循用户指定的数据集、算例、数量和停止条件。用户委托选件且只要求试跑时默认选一件。固定版本的批次沿用同一份技能。只有用户要求逐件迭代时才在完成回归后将新版本用于下一件，并逐件记录版本。
- 按用户的批次启动或接续授权，由主 session 创建每件的仿真 session。对已验封算例的评测与沉淀指令发给同一件的 session。需要用户完成的工具批准交给用户。
- 新建台账后及恢复时，读取[批次台账与交接约定](references/batch-records.md)，用本技能的 `scripts/batch_state.py` 执行 `next` 和阶段落账。每一步按命令返回的下一步继续。完整批次以 `next` 返回 `complete` 作为结束条件。用户明确限定只盲算或只评分时，按该阶段交付。

## 准备原始输入

1. 根据用户给的列表或数量确定顺序，在 `D:/automation-sw-simulation/benchmark-runs/<批次 ID>/` 保存 `batch.json`。记录数据来源和版本、选择依据、算例顺序、冻结的工况与验收口径、实际技能版本或文件摘要。逐件记录尝试编号、阶段、会话标识、工件路径与摘要、评分和阻塞原因。
2. CADFEM-Bench v1.9 的本机发布根目录为 `D:/sw-sim-automation-data/10-CADFEM-Bench/cadfem-bench-v1.9`。从 `candidate/tasks.jsonl` 按 ID 读取原始任务。用户委托选件时，以题面、已验证技能能力和批次记录筛选。其他数据集沿用用户提供的根目录及其原始任务清单。
3. 根据原始任务列出的文件准备独立的 `input/` 快照，保存任务条目和输入清单。核对解析后的路径归属、文件长度及发布摘要。输入包含原始几何、面定义、材料、约束、载荷、步号和结果定义。评分资料和其他算例的工件留在协调侧。

## 启动算例会话

1. 用 `list_projects` 确定目标本机项目。用 `begin-dispatch` 写入派发记录，标题包含批次 ID、算例 ID 和尝试编号。调用 `create_thread`，收到响应后立即用 `record-thread` 保存正式会话 ID 和主机 ID，或保存待建立标识并等待正式 ID。
2. 给算例 session 一条完整的盲算指令，包含算例 ID、`input/` 和本次尝试输出目录的绝对路径、`$solidworks-static` 调用、待测指标、单位、取值口径及网格和物理核验条件。本回合只读本件输入快照和运行依赖，输出仅写入本次尝试目录。要求按几何核对选面，在工作副本里求解和重开核验。交付原生记录、封存清单及其 SHA-256，或明确报告阻塞和已有证据。封存交付即结束盲算回合，随后由主 session 下发评测。
   - CADFEM-Bench 的开源候选按发布的 `candidate/README.md` 对接运行器。候选从 `CADFEM_INPUT_DIR` 取所需输入，`main.py` 无额外参数启动时用 `CADFEM_OUTPUT_DIR` 写出工件。交付前用全新输入和输出目录实测这一入口，核对所需产物都写入声明的输出目录。在 `fields.npz` 保存节点 ID，并在 `environment.json` 说明字段和单位、与网格节点及物理组的映射、各输出的提取方法。
3. 主 session 在当前任务内用 `wait_threads` 和游标保持待唤醒，等待同一算例的回合完成或需要处理。到期使用更新的游标继续等。必要时用 `read_thread` 核对回合及交付。用户要求以文件权限强制隔离盲测时，派发前核实仿真 session 对评分目录的读权限边界。

## 验封、评分和沉淀

1. 盲算回合完成后，主 session 用 `check-handoff` 校验输入及工件，再做原生独立验封并用 `record-verification` 落账。此后运行 `begin-review`，将带唯一 `review_key` 的评测指令通过 `send_message_to_thread` 发给该件仿真 session。核实新回合并用 `record-review` 记下回合 ID，主 session 再进入等待。
2. 评测回合按给定的验封记录查该件标准答案，核对模型、工况、指标与发布容差，交付达标、超差或不可判定及差距依据。定位误差时保留原盲算工件，在独立目录做具备依据的诊断。根据证据分别审计代码和技能，实施适用于其他算例的改动并跑回归，或写明无需改动的依据。交付 `comparison.json`、`assessment.json` 和验证证据。按用户的明确发布指令推送远端。
3. 主 session 等评测回合结束，核对回合身份和两份交付，用 `finish-review` 与 `record-review-results` 落账。只有该件评分及代码与技能结论均已落账，才由主 session 新建下一件的仿真 session。末件同样完成评测回合后再汇总。已评分的旧批次按 `consolidate` 补齐结论。确定受阻的算例记录实际故障与可用证据，再完成本件可执行的沉淀。环境故障影响整批时保留续跑点。
4. 本机已配置的 [实验 Excel](references/batch-records.md#实验-excel) 在阶段落账后自动刷新。主 session 根据返回的 `excel_refresh` 确认刷新状态，必要时按返回原因重试。盲算回合沿用该件的独立输入快照。

## 恢复批次

恢复时运行 `next`，按已有 session 和回合 ID 继续等待或收取交付。盲算派发缺正式 ID 时先按待建立标识或唯一标题找回。评测派发缺回合 ID 时在同一件的 session 中按 `review_key` 找回。确知评测回合已结束且需补做，或确认第一次发送失败后，再用 `retry-review` 登记重试。同件重做盲算时保留原尝试，由主 session 用新尝试编号新建仿真 session。下一件始终由主 session 新建。
