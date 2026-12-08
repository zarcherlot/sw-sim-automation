# 单曲面薄壳的边总力静力研究

已通过 STEP 几何与原生拓扑核对，且实际工况可表示为等厚单一连通中面、各向同性线弹性、显式自由边支承及单条直自由边均布总力时，使用 `shell-bending`。指定无既有研究的批准 SLDPRT 及配置。每档在工作副本所选配置创建 `StaticShellBending`，全部载荷同时施加并读取静力第 1 步。[建模前的登记与核对](thin-wall-step.md)

## 请求和绑定

支承、加载和测量范围可使用 `kind: "cad_edges"`。从批准 CAD 与配置的 `inspect` 结果选择 `sheets[].edges[].edge_id`，把 ID 列入 `edge_ids`，同时登记 `expected_edge_count`、`expected_length_mm` 及 `length_tol_mm`。执行器重开核对每个 ID 对应自由边，直接用原生边节点取值。单个均布总力使用一条明确的直边，与边在全局坐标中的朝向无关。

| 字段 | 约定 |
| --- | --- |
| `model`、`model_sha256`、`configuration` | 原生零件绝对路径、版本指纹和经 `inspect` 确认的配置原名 |
| `midsurface_source`、`thickness_mm`、`thickness_source`、`material` | 中面及统一厚度的可追溯来源，厚度用 mm，材料给出名称、弹性模量 Pa、泊松比、密度 kg/m³ |
| `restraints` | 每项给出 `kind` 和 `region`。用 `fixed` 固定 UX、UY、UZ、RX、RY、RZ。用 `immovable` 固定 UX、UY、UZ 并释放 RX、RY、RZ。提交前确认组合能约束刚体运动。 |
| `load` | 单条直自由边上的 `edge_total_force`。分布为 `uniform`，`force_N` 为带符号的全局 X、Y、Z 总力。单位 N。 |
| 三类 `region` | 用 `free_edge_band`、全局轴、站坐标和窄带选出只有一个相邻面的自由边。给定预期边数、总弧长和长度容差。支承和载荷使用不同的边，测区可与受载边相同。 |
| `metric` | 在指定自由边的壳中面读取带符号的节点位移 `min` 或 `max`，分量为全局 X、Y 或 Z，单位 mm。 |
| `mesh_mm`、`mesh_rel_tol`、`balance_rel_tol` | 至少两档严格递减的单元目标长度。后两者为相邻档位移变化和反力残差的分率标准。 |

示例中的站位、长度、方向和网格均对应一块具体的板，使用时填入本次批准输入的实际值。[请求 JSON Schema](../native/contracts/shell-bending-request.schema.json)

```json
{
  "kind": "shell_bending", "schema_version": 1,
  "model": "D:/job/import/imported.SLDPRT", "model_sha256": "<批准零件摘要>", "configuration": "默认",
  "analysis_type": "linear_static", "load_step": 1, "result_step": 1, "connections": [],
  "midsurface_source": "输入 STEP 的单一中面", "thickness_mm": 4, "thickness_source": "算例的名义板厚",
  "material": {"name": "等向线弹性算例材料", "young_pa": 210000000000, "poisson": 0, "density_kg_m3": 7850},
  "restraints": [{
    "kind": "fixed",
    "region": {"kind": "free_edge_band", "axis": "X", "coordinate_mm": 0, "band_mm": 0.001,
               "expected_edge_count": 1, "expected_length_mm": 40, "length_tol_mm": 0.001}
  }],
  "load": {
    "kind": "edge_total_force", "frame": "model_global", "distribution": "uniform", "force_N": [0, 0, -8],
    "region": {"kind": "free_edge_band", "axis": "X", "coordinate_mm": 240, "band_mm": 0.001,
               "expected_edge_count": 1, "expected_length_mm": 40, "length_tol_mm": 0.001}
  },
  "metric": {
    "quantity": "displacement", "component": "Z", "aggregation": "min", "value_mode": "signed",
    "sampling": "nodal", "frame": "model_global", "surface": "midsurface", "unit": "mm",
    "region": {"kind": "free_edge_band", "axis": "X", "coordinate_mm": 240, "band_mm": 0.001,
               "expected_edge_count": 1, "expected_length_mm": 40, "length_tol_mm": 0.001}
  },
  "mesh_mm": [12, 6, 3], "mesh_rel_tol": 0.003, "balance_rel_tol": 0.005
}
```

适配器对支承和载荷调用 `AddRestraint` 和 `AddForce3`，从全局 XY 基准平面的原生变换核对力方向，回读实际选边及受力分量。经 STEP 导入的直线可以由样条参数化，适配器核对弧长与端点弦长。每档记录原生支承类型、约束和释放的自由度、边坐标和弧长、选中的载荷分量与参考平面。存模重开后再次回读。[支承类型](https://help.solidworks.com/2025/English/api/swsimulationapi/SolidWorks.Interop.cosworks~SolidWorks.Interop.cosworks.swsRestraintType_e.html) · [AddForce3 示例](https://help.solidworks.com/2021/English/api/swsimulationapi/Apply_Loads_to_Beam_Example_CSharp.htm) · [原生力模型](https://help.solidworks.com/2021/english/SolidWorks/cworks/IDC_HELP_LOAD_FORCE.htm)

## 求解、重开与封存

方向位移用全局 X、Y、Z，任意方向可在 `metric` 中填 `"component":"projection"` 和全局单位向量 `direction`。报告保留控制点的全局位移向量，可复算投影。参考包须登记相同方向。

```powershell
pwsh -NoProfile -File $tool -Action shell-bending -InputFile $request -OutputDirectory $run -NativeWaitSeconds 60
pwsh -NoProfile -File $tool -Action read-level -InputFile $levelJson -OutputDirectory $readback -CheckSolverListing
pwsh -NoProfile -File $tool -Action check -InputFile "$run/summary.json" -RunDirectory $run
pwsh -NoProfile -File $tool -Action seal -InputFile "$run/summary.json" -RunDirectory $run -InputsFile $approved -OutputFile $seal
pwsh -NoProfile -File $tool -Action verify -InputFile $seal -RunDirectory $run -InputsFile $approved -ExpectedSha256 $submittedHash
```

`$tool` 为技能的 `scripts/sw-static.ps1`，`$levelJson` 为本次某一档的 `level-N/level.json`。`$approved` 为 `{"inputs":{"model":{"path":"…","sha256":"…"},"request":{"path":"…","sha256":"…"}},"value_mode":"signed"}`，可加 `step` 和 `topology` 等批准依据。务必包含冻结的求解请求。向评测方独立交付封存摘要。验封可按文件摘要检查搬移的目录。原生 `read-level` 使用保存研究绑定的结果目录。

- 每档的 `definition.json` 记录实际绑定、材料、中面、厚度及步号，`mesh.json` 记录节点和单元计数，`level.json` 保存现场和重开读数。反力对完整支承的节点去重，求 `||R+F||/||F||`。同时记录全局原点的支反力矩，含节点反力的力臂项与节点反力矩。
- 用经过核实的端平面或原生边节点关系选点。记录端边有符号分量及控制节点，另记录全模型 URES 和上下壳面各自的节点 von Mises 峰值。应力来自 `GetStressForEntities3` 的分壳面节点读数，平均口径标为 `native_nodal_unspecified`。带 `-CheckSolverListing` 时复用 OUT/CWR 的网格和全局 URES 对照，OUT 的壳应力记为不可直接比较。
- `shell-bending` 和 `check` 以 0 表示网格与反力门禁通过，以 3 表示档位耗尽后的数值门禁超差，以 2 表示输入、绑定、求解或读回错误。`failure.json` 保留原生阶段和错误，已产生的定义、网格或日志可供诊断。相邻档要求节点数和单元数均增加，前后档反力均达标，位移相对变化以细档值的幅值为分母。

此入口覆盖单步、单一中面、等厚和一项均布边总力。面压力、任意局部或弹性支承、组合或历程载荷、显式层间连接或接触、复合或变厚壳和非线性需另行验证适配器。独立参考评分覆盖已记录的有符号节点位移单指标。当前的应力和力矩读数用于诊断或另行校核。
