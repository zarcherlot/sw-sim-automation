# 独立评分

`grade.py` 使用 Python 3.11+ 标准库，读两种输入封存格式，即首轮手工封存件、原生 `static_run_seal` 版本 1。评分方在求解前冻结用例及其字节摘要。用例包含外部输入的路径及指纹、工况期望和回归判据。收到独立交付的封存 SHA-256 后再评分。安装技能子目录即可执行盲测，评分资料保存在本目录。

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
