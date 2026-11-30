# 独立评分

`grade.py` 使用 Python 3.11+ 标准库，支持首轮手工封存件、原生 `static_run_seal` 版本 1 和薄壳边力 `static_shell_bending_seal` 版本 1。评分方在求解前冻结物理用例和参考资料的字节摘要，收到独立交付的封存 SHA-256 后评分。盲算环境只安装技能子目录。评分资料由评测方保管。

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
