# 独立评分

`grade.py` 使用 Python 3.11+ 标准库，支持首轮手工封存件、原生 `static_run_seal` 版本 1、薄壳边力 `static_shell_bending_seal` 版本 1 和已保存研究的 `saved-static-study/1`。评分方在求解前冻结物理用例和参考资料的字节摘要，收到独立交付的封存 SHA-256 后评分。盲算环境只安装技能子目录。评分资料由评测方保管。

## 对照已独立验封的任意点指标

以 `compare-metrics` 消费协调方生成的版本 1 验封记录。记录含 `task_id`、`case_result` 的绝对路径与 `case_result_sha256`、`input_manifest_sha256`、`inputs_verified`、`native_reopen_verified`、`physical_checks_passed`，及按指标 ID 索引的 `observations`。每个观察值用下方的 `model`、`load_case`、`metric` 字段登记取值口径，并填 `value` 与 `numerically_valid`。例如频率指定模态阶次与振型族，温度探针指定位置、时刻与绝对温度或温差。保留验证记录和参考包各自独立公布的摘要。

```powershell
python -B evaluation/grade.py compare-metrics --verification $verify --verification-sha256 $verifyHash --reference $reference --reference-sha256 $referenceHash --output $newComparison --review-key $reviewKey
```

参考包含 `schema_version: 1`、`task_id` 和同指标 ID 的 `metrics`。每个指标登记相同的 `model`、`load_case`、`metric` 及独立 `value`、`source`、`tolerance`。物理检查或配对证据不足时，逐项登记 `indeterminate`。绝对温度的相对误差按开尔文分母计算，绝对容差视为温差。其他已知物理量按自身单位转换，新指标可声明相同单位直接配对。返回码 0、3、4、2 分别对应达标、超差、不可判定、输入或证据错误。参考包和比较报告位于封存尝试之外。

瞬态热、模态时程、冲击、跌落等时域点值须在双方 `load_case` 登记实际样本秒值 `time_s` 和物理零点的稳定标识 `time_origin`。例如 `solver_start` 与 `first_geometric_contact` 是两个事件。`ModalTimeHistory`、`modal_time_history` 等大小写和分隔符变体按同一时域标签处理。双方仍须登记各自正整数 `result_step`，时域允许不同步索引对应同一实际时刻。静力和频域沿用步号配对。

双方以同一物理事件为零点时，直接配对实际秒值。零点不同时，将已核实的事件时刻和来源随已固定摘要的回执或参考包登记在 `load_case.time_alignment`。例如本地时钟以求解起点为零，已核实几何首碰发生于该时钟的 0.005 s，可登记 `{"origin":"first_geometric_contact","origin_time_s":0.005,"source":"实际首碰量测及其出处"}`。评分从本地 `time_s` 减去 `origin_time_s`，再按共同事件及换算后的实时时刻配对。`time_pairing` 记录实际用于比较的零点及两侧秒值。事件时刻须来自该工况的核验证据。

AgentFEM 与 GeoPINONet 解析器用于各自的发布格式。前者按边连通性和批准平面核对支承与载荷；后者按 CAD 摘要、发布源标识、工况与实际面法向配对 CSV。GeoPINONet 同工况验收还需要已固定摘要的原始求解条件、离散覆盖与容差出处。

## 多工况裁决

`evaluate` 接收分别固定 SHA-256 的评价集合、合同与运行清单。PowerShell 入口使用同一评测实现。

~~~powershell
python -B evaluation/grade.py evaluate --evaluation-set $set --evaluation-set-sha256 $setHash --contract $contract --contract-sha256 $contractHash --runs $runs --runs-sha256 $runsHash --output $newVerdict
pwsh -NoProfile -File $native -Action evaluate -InputFile $set -ExpectedSha256 $setHash -ContractFile $contract -ContractSha256 $contractHash -InputsFile $runs -InputsSha256 $runsHash -OutputFile $newVerdict
~~~

- 评价集合按 `evaluation-set.schema.json` 提供 `kind: evaluation_set`、`schema_version: 1`、同一 `contract_id` 和 `design_revision`，以及 `case_runs`。每项写 `case_id`、`primary_run_id` 和 `supporting_run_ids`。
- 合同包含相同的版本和身份，另有 `case_models`（工况 ID 到批准模型 SHA-256）和 `criteria`（版本化判据数组）。每条判据按约定包含指标口径、取样、限值及依据、`decision_basis` 与 `required_checks`。默认以判据 ID 查找观察值，可用 `observation_id` 指定。位移的有向投影写 `quantity: displacement`、`component: projection`、`direction`、`value_mode` 以及 `aggregation`。同样可声明明确的 X、Y 或 Z 分量。历史的 `UY/max_downward` 仍按向下幅值处理。
- 版本 1 运行清单的 `runs` 按运行 ID 索引。可引用独立 `verification`，或提供 `case`、`seal` 和绝对 `run_directory` 重放支持的实体与壳静力封存件。文件引用同时提供绝对 `path` 和 `sha256`。独立回执和其封存件携带相同的 `task_id`、`design_revision`、`run_id`。静力重放以批准用例的 `evaluation_identity` 记录 `case_id`、`design_revision` 和 `run_id`，并用 `observation_id` 命名结果。
- 编制合同时，在 `case_inputs` 按工况 ID 固定批准输入。独立回执使用 `case_inputs[case_id].input_manifest_sha256`，取计算前批准的输入清单文件摘要。该清单应覆盖模型配置、材料、载荷、支承、步号及其他定义该工况的输入。回执与封存件中的输入清单摘要均须匹配。直接重验使用 `case_inputs[case_id].replay_case_sha256[run_id]`，取对应批准 `case` 文件的摘要，重验会继续核对该文件列出的输入及封存工件。
- 主运行和已提供的支撑运行均按各自入口核对合同绑定。一个工况可同时登记两种入口。已有版本 1 评价集合、运行清单和回执可沿用。迁移旧合同时，依据独立保管的批准输入补填对应摘要，再重新计算合同 SHA-256。待评运行清单的摘要只校验提交本身。缺少批准绑定时，逐项保留 `insufficient` 和 `APPROVED_INPUT_BINDING_MISSING`，摘要冲突时该项证据无效。
- 回执的每个观察值可用 `checks` 按检查 ID 标记 `pass`、`fail` 或 `unknown`。支持运行需与主运行的模型、物理工况和指标绑定一致。区间由主运行的独立回执提供 `band.lower`、`band.upper`、`band.method` 和 `band.evidence_run_ids`，且包含名义值及其运行 ID。单次点值或相邻网格差不会自动生成区间。
- `planning` 可记录任务意图 `intent`、`design_allowed`、`remaining_solves`、`minimum_additional_solves`、`dominant_uncertainty` 和 `stalled`。汇总器从这些已登记的状态给出后续动作和预算状态。合格界限等号计入允许范围，任何可信超限都保留，其他工况的待判状态仍逐项可见。

输出 `task_verdict`。返回码 0 表示全部已达标或已完成表征，3 表示有可信超限，4 表示仍待判，2 表示评价包或执行错误。[多工况契约](../skills/solidworks-static/native/contracts/evaluation-set.schema.json) · [单项判据契约](../skills/solidworks-static/native/contracts/gate-contract.schema.json)

## 验封后配对独立参考

用例沿用下面的 `schema_version: 1`、`inputs` 和 `expected`。其中 `criterion` 可省略或置空。独立参考保存在运行目录之外，记录完整口径和容差。`grade.py` 先验封并独立重放数值门禁，从经核对的请求、模型、档位和工况生成观察值，再读取和校验 `--reference` 的摘要。

```powershell
python -B evaluation/grade.py --case $physicalCase --case-sha256 $caseHash --seal $seal --seal-sha256 $submittedHash --run-dir $run --reference $reference --reference-sha256 $referenceHash --output $newComparison
```

下例延用 `Static_24` 悬臂自重工况。`model.sha256` 填与参考条件绑定的批准输入 CAD 版本。测量是自由端面全局 Y 向节点最小值的向下幅值。载荷、端面和密度的字段名标明 SI 单位，读数示例采用发布值的英寸单位。[官方算例](https://help.solidworks.com/2026/english/simtutorialonline/Deflection_of_a_Cantilever_Under_Gravity.htm)

```json
{
  "schema_version": 1,
  "model": {"sha256":"<批准 CAD 文件的 SHA-256>", "configuration":"默认", "representation":"solid"},
  "load_case": {
    "analysis_type":"linear_static", "result_step":1,
    "material":{"young_pa":206842718795,"poisson":0.28,"density_kg_m3":7700.54818},
    "restraints":[{"kind":"fixed_face","axis":"Z","side":"max","coordinate_m":0}],
    "loads":[{"kind":"gravity","frame":"model_global","vector_m_s2":[0,-9.81,0]}],
    "connections":[]
  },
  "metric": {
    "quantity":"displacement", "component":"Y", "aggregation":"min", "value_mode":"negative_magnitude",
    "sampling":"nodal", "frame":"model_global", "surface":"not_applicable", "unit":"in",
    "region":{"kind":"planar_face","axis":"Z","side":"min","coordinate_m":-0.508}
  },
  "value":0.0022223,
  "source":"SOLIDWORKS Verification Static_24",
  "tolerance":{"unit":"in","absolute":0.00000003937007874,"relative":0.005,"source":"评测方冻结的 Static_24 回归容差"}
}
```

双侧偏差上限取 `max(绝对容差, 相对容差 × |参考值|)`，等号达标。位移支持 m、mm 与 in 换算。容差的绝对值使用参考单位，相对值用分率。证据齐全时记录偏差、允许偏差和裕量，输出 `met`（达标，退出 0）或 `unmet`（超差，退出 3）。工况缺项、字段不匹配、缺少明确的容差和数值证据不足均输出 `indeterminate`（不可判定，退出 4），列出缺项与冲突，`comparison` 为空。封存、摘要或文件读取错误返回 2。

参考点值可用 `value_kind: "point"` 标明，既有点值文件可以省略此字段。图中只有显示范围时填 `value_kind: "display_range"`、`value: null`，并在显示证据中保留上下界、单位和来源。评分记录保留参考条目，返回 `indeterminate`，`comparison` 为 `null`。

### 已保存的实体静力研究

`--seal` 传入原生 `rerun` 生成的 `rerun-manifest.json`。评测用例通过 `inputs` 冻结发布的源零件及提交前批准的原始请求。评分入口调用技能的 `verify`，需要可运行该命令的 Windows、PowerShell 和 .NET Framework 环境。验封为离线操作。

```json
{
  "schema_version": 1,
  "inputs": {
    "model": {"path":"C:/job/input/part.sldprt", "sha256":"<源零件的 SHA-256>"},
    "request": {"path":"C:/job/input/rerun-request.json", "sha256":"<原始请求的 SHA-256>"}
  },
  "expected": {"metric":"ures_max_mm"}
}
```

用例选择 `ures_max_mm` 或 `von_nodal_max_MPa`。观测以 CWR 重开记录的全模型节点最大值为准，结果步骤及坐标系取自封存汇总，附控制节点和全局坐标 m。指标格式为 `aggregation: "max"`、`sampling: "nodal"`、`region: {"kind":"whole_model"}`、`surface: "not_applicable"` 和 `value_mode: "magnitude"`。应力引用还需匹配 `extraction: "ICWResults.GetMinMaxStress"` 所指定的取值口径。

参考按对应口径登记 `model.study` 和其他模型身份。`load_case` 中的实体材料含体名、材料模型、杨氏模量、泊松比及密度。载荷与支承按原生读回顺序记录类型、状态码、参数与选面及方向。材料使用 SI，边界保留 API 单位和刚度类型。参照文件由评测方独立取得。评分结果中的 `observation` 提供可核对的字段形状，`evidence_refs` 给出封存记录和 CWR 指纹。未获取的定义字段为 `null`。

通过验封后输出 `native_replay: "passed"` 和 `numerical_scope: "native_replay"`，适用范围为已批准的单档软件复算。提供独立参考时，按上述门槛给出配对分数。仅验封时可以省略 `--reference` 和 `--reference-sha256`，结果为 `compliance: "not_requested"`。

### 薄壳边总力

用例增加 `kind: "shell_bending"`，`inputs` 包含批准的 `model`、字节完全相同的 `request`，以及已纳入封存的其他依据。`expected` 冻结用例允许的 `mesh_rel_tol` 和 `balance_rel_tol`。工具核验每档的模型与 CWR、原生定义及重开读数，独立复算网格与反力门槛。分量、符号、测区、壳中面及步号使用验封后核实的定义。

独立参考沿用 `model`、`load_case`、`metric`、`value`、`source` 和 `tolerance`。薄壳增加中面、统一厚度和来源，支承匹配实际自由度，载荷匹配带符号全局分量、分布和边选区。边区域的站位、边数及总弧长需逐项可配对。当前可评分的量是同工况单个带符号的中面节点位移分量。[薄壳参考模板](cases/shell-bending/reference.template.json) · [封存和评分复现脚本](cases/shell-bending/replay.ps1) · [壳原生手册](../skills/solidworks-static/references/shell-bending.md)

## 既有调用

旧用例可以继续提供 `criterion`，也可以单独使用 `--criterion` 与配对的摘要。保存的调用、返回码及无目标时的 `not_requested` 照常适用。

```powershell
python evaluation/grade.py --case $frozenCase --case-sha256 $recordedCaseHash --seal $seal --seal-sha256 $submittedHash --run-dir $run --output $newComparison
```

以下为用例形状示例。材料和测量面的坐标来自出题依据，独立于被测会话生成的计划。用数值为零的 `coordinate_m` 指定平面时，仍有全局坐标含义。`response_sign` 为可选的方向校验，取 `negative`、`positive` 或 `zero`。

```json
{
  "schema_version": 1,
  "inputs": {
    "model": {"path":"C:/job/input/part.sldprt","sha256":"<冻结指纹>"},
    "brief": {"path":"C:/job/input/工况.docx","sha256":"<冻结指纹>"}
  },
  "expected": {
    "configuration":"默认", "component":"Y", "extreme":"min", "unit":"mm",
    "value_mode":"negative_magnitude", "response_sign":"negative", "region_ref":"free_end_face",
    "fixed_face":{"axis":"Z","side":"max","coordinate_m":0},
    "response_face":{"axis":"Z","side":"min","coordinate_m":-0.508},
    "gravity_m_s2":[0,-9.81,0],
    "material":{"young_pa":206842718795,"poisson":0.28,"density_kg_m3":7700.54818},
    "mesh_rel_tol":0.005, "balance_rel_tol":0.005
  },
  "criterion":{"op":"target","target":0.05644642,"absolute_tolerance":0.000001,"relative_tolerance":0.005},
  "source":"Static_24 官方软件回归"
}
```

工程表征可给 `criterion: null`，输出 `compliance=not_requested`。回归允许偏差取绝对容差与相对容差乘参考幅值中的较大值。评分按实际请求的数值门槛逐项复算，并检查其至少与用例要求同样严格。

判据也可单独冻结。省略用例中的 `criterion`，同时传入 `--criterion <文件> --criterion-sha256 <预先记录的摘要>`。可读取首轮的 `frozen-criterion.json`，或本仓库的点值指标合同。两处都给出判据时会校验一致性。点值指标合同还会核验分量、端面引用、采样和单位。[回归指标合同](criteria/static-24-criterion.json)

返回码 0 表示评分通过或完成无目标的表征，3 表示数值有效但超出回归容差，2 表示证据、判据或执行存在错误。成功及失败均输出 JSON 到新路径，失败包含原因。查询历史手工封存件时使用原生运行子目录作为 `--run-dir`。可用 `python -B evaluation/test_workflow.py` 在 Windows 上运行离线回归，测试使用临时合成工件和公开 CLI。

## CADFEM-Bench AgentFEM 支架

完成独立验封后，用 Python 3.11 及 NumPy、meshio 运行家族评测入口。

```powershell
python -X utf8 -B evaluation/review_agentfem.py $batchLedger $taskId $reviewKey --output $comparisonJson
```

评测键取自台账中该件当前的派发记录。输出使用该评测目录内的绝对新路径。入口核对验封和发布档案指纹，从 Gmsh 及原始 NPZ 重算发布的承载面节点均值和全体已导出实体节点的峰值，再对照独立验封读数。保留面积均值、角点采样及网格差异作为诊断。数值结论写在 `numerical_status`。发布配对不足时仍输出有依据的数值对照，并记录具体缺口。成功写入评测记录时退出 0，验封或评测入口失败时退出 2。
