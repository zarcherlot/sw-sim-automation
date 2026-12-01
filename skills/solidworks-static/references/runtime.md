# 本机原生执行器

入口为技能目录下的 `scripts/sw-static.ps1`。Windows x64 上，`inspect`、`rerun`、`solve`、`prepare-face-force`、`read-solid-fields`、`shell-gravity`、`shell-bending` 和 `read-level` 连接已打开的 SOLIDWORKS 与已加载的 Simulation 插件，在输出目录旁用注册的官方 COM 程序集编译执行器。`plan / check / seal / verify` 用 .NET Framework 在临时目录编译离线执行器。检查、规划和每次求解各使用全新输出目录。通过独立 PowerShell 进程调用可以保留退出码。[实体均布面力和场值读回](face-force.md)

```powershell
pwsh -NoProfile -File "<技能目录>/scripts/sw-static.ps1" -Action inspect -InputFile "<零件绝对路径>" -OutputDirectory "<运行根>/inspection"
pwsh -NoProfile -File "<技能目录>/scripts/sw-static.ps1" -Action solve -InputFile "<运行根>/plan.json" -OutputDirectory "<运行根>/attempt-1"
```

`inspect` 读取零件的 SHA-256、当前配置、各研究所属配置和分析类型、实体体积、面法向、面积与包围盒。

## 导入 STEP

```powershell
pwsh -File $tool -Action import-step -InputFile $step -OutputDirectory $newDirectory -NativeWaitSeconds 120
```

`import-step` 使用已打开的 SOLIDWORKS，导入 .step 或 .stp，另存 SLDPRT 并重新打开，核实实体、曲面体和线体的数量。原 STEP 的摘要、工作零件路径、摘要及状态码写入 `import.json`。保留原 STEP 以便 3D Interconnect 外部链接解析。导入为装配体时记录文档类型。启用原生实体静力学之前，另核对材料、工况和几何与原 STEP 的一致性。

原生命令共用 SOLIDWORKS 会话。已有算例占用时，可选 `-NativeWaitSeconds` 等待其释放，等待期间保留其他算例的求解。默认值为 0。结构化 `plan` 的模型来源是传入的 `inspection.json`，其工况描述中省略 `model`。直接传给 `solve` 的原生请求需要填写 `model`。

## 复算保存的研究

对小位移、实体网格的静力零件，`rerun` 接受一份 UTF-8 JSON 请求。`model` 为 SLDPRT 绝对路径。`study` 和 `configuration` 按原名精确匹配，只有一个适用研究时可省略。可用 `model_sha256` 固定批准的 CAD 版本。`mesh_scale` 默认为 1，沿用原研究网格参数。正比例因子作用于全局长度及曲率网格的尺寸界限，已存的局部网格控制保留原定义。每档使用独立副本。

```powershell
@{model=$part; study=$studyName; configuration=$config; model_sha256=(Get-FileHash -LiteralPath $part).Hash} |
    ConvertTo-Json | Set-Content -LiteralPath $request -Encoding utf8
pwsh -File $tool -Action rerun -InputFile $request -OutputDirectory $newRun
pwsh -File $tool -Action verify -InputFile "$newRun/rerun-manifest.json" -RunDirectory $newRun -InputsFile $request -ExpectedSha256 $recordedDigest
```

执行器在副本上保留研究材料、载荷、夹具和求解选项。`definition.json` 记录配置、研究、实体材料、边界类型与原生状态码、所选面和可读取的方向。面力记录类型、单位、数值与分布标记，弹性支承记录法向、剪切刚度及总刚度或分布刚度类型。标为 `native_definition_not_expanded` 的边界需要另行读回才能判断其物理含义。抑制状态有版本歧义时，用当次载荷和支承反力确认参与性。

求解器单因素对照可在 `rerun` 请求中指定 `equation_solver`，取值为 `ffeplus` 或 `intel_direct_sparse`。工具在实际求解副本上应用选择，网格完成后再次确认，并从当次 CWR 对应的 OUT 核实实际使用的 `FISOL`。求解器未按请求运行或无法确认时返回 2，并保留已产生的诊断记录。原生枚举码与 OUT 中的编号须分别记录。自动模式可能随网格改变实际求解器。量化网格单因素时，核对相邻档的实际 `FISOL`，有差异时用共同求解器补跑受影响的档位。

执行器在空结果目录重新划网格。部分版本在建网时已写入 CWR，`mesh.json` 会保存这个阶段的摘要。成功求解后的 CWR 须有新的内容。求解器可能在关模时清理文本日志，执行器先将当前目录内的 OUT、LOG 和 GSZ 保存至 `solver-logs`。手工查找日志时先验证目标文件实际存在，再把绝对文件名交给检索命令。

`live.json` 和 `reopened.json` 记录静力步 1、全模型最大合位移 URES（mm）、最大节点 von Mises 应力（MPa）、控制节点与全局坐标（m）。固定或弹性支承面组另读全局反力（N），读取失败时在该组保留原因。相邻支承组共享节点时须对节点去重再求合力。原点力矩需要节点位置及对应反力。多载荷步、特殊分布或指定区域应补查相应设置和测量。

`rerun.json` 记录重开校验结果。单档成功退出码为 0，输入、求解或位移和应力重开校验失败返回 2。收敛、整体平衡及工程验收分别凭本工况所需的证据裁决。`rerun-manifest.json` 收录本次文件的长度和 SHA-256。验封需要原始请求、可核对的原始 CAD 及独立记录的清单摘要。

验封时，工具核对已选研究和配置在请求、定义读回与汇总中的身份。`support_reopen_matched` 由两份支承记录的组名和三个全局力分量重算。`true` 表示重复读数一致，`false` 表示不同，`null` 表示缺少可比读数。清单声称的状态与原始记录冲突时，验封返回 2。对与 CWR 同名的英文 SI 单载荷工况 `.OUT`，`solver_listing` 核对节点数、单元数、URES 和节点 VON 的单位及打印精度，列出控制节点和实际求解器标记。等值极值的控制节点不同会单列。没有收录文本或格式超出支持范围时分别记录 `not_recorded` 或 `unsupported_listing`。

## 新建固定面与重力研究

识别来源文档和取值区域后，由模型把工况写为 UTF-8 JSON 对象。

| JSON 字段 | 值与含义 |
| --- | --- |
| model | 原始 SLDPRT 的绝对路径 |
| configuration | 已选配置的准确名称。有多个配置时必须给出 |
| material | 对象，含 name、young_pa、poisson、density_kg_m3，依次为材料标签、杨氏模量 Pa、泊松比、密度 kg/m³ |
| fixed_face、response_face | 各为一个对象，含 axis 和 side。axis 取 X、Y、Z，side 取 min、max，在全局极限处要求一个外法向同向的平面 |
| gravity_m_s2 | 全局 X、Y、Z 三个带符号分量，单位 m/s² |
| component、extreme | 全局位移轴 X、Y、Z 之一，以及对测量端面取 min 或 max。结果保留分量符号，单位 mm |
| mesh_mm | 递减的正数数组。按几何和精度挑选至少两档，并可预留更细的档位 |
| mesh_rel_tol、balance_rel_tol | 来自本次约定的正数，小数分率。前者为相邻位移差除以细网格位移幅值，后者为力矢量残差模除以体力幅值 |

新建研究的执行范围为单实体、小位移、各向同性线弹性、一个固定平面和均匀重力。先从文档判断输入是否落在此范围。每档在独立零件副本上建研究，检查材料、选择、坐标系和加速度，生成二阶实体网格，运行原生求解器。端面网格节点与全场位移按当档节点号连接，反力从固定面节点求和，体重按 CAD 体积、实测材料密度和加速度计算。保存模型、CWR 并重开重读。取值位置是全局坐标 m。

`summary.json` 记录输入哈希、逐档证据、门槛、收敛差和有效性。两档的平衡以及相邻网格位移差均达标时停止。细网格位移为零时，相对收敛无法裁决，需另有明确的绝对误差约定。退出码 0 表示完成，3 表示已计算但数值门禁仍缺证据，2 表示输入或原生执行失败。若达不到门槛，解释观察到的原因，在预算内以新的输出目录细化网格或修正绑定。可疑方向、量级、约束或剩余工况仍要根据物理与用户目标检查。独立参考值仅由评测方在封存输出后比较。

## 从单一中面建立壳研究

端边拓扑与原 STEP 核对后，等厚单中面的横向自重固定端用 `shell-gravity`。指定边支承与单条直自由边均布总力可用 `shell-bending`，该请求给出模型指纹、中面、厚度、支承类型、受力及测区，使用第 1 静力步。支持 `read-level` 重开两种壳档位。边总力系列的 `check / seal / verify` 使用其自身的版本 1 封存记录，并要求批准模型和冻结请求。[薄壁 STEP 流程](thin-wall-step.md) · [壳自重](shell-gravity.md) · [壳边总力](shell-bending.md)

## 从工况到封存

下面的 `$tool` 为启动脚本的绝对路径，`$run` 为本次运行目录。原有的直接 `solve -InputFile <请求>` 入口继续可用。

```powershell
pwsh -File $tool -Action inspect -InputFile $part -OutputDirectory "$run/inspection"
pwsh -File $tool -Action plan -InputFile $caseSpec -InspectionFile "$run/inspection/inspection.json" -OutputDirectory "$run/plan"
pwsh -File $tool -Action solve -InputFile "$run/plan/plan.json" -OutputDirectory "$run/solve"
pwsh -File $tool -Action check -InputFile "$run/solve/summary.json"
pwsh -File $tool -Action seal -InputFile "$run/solve/summary.json" -RunDirectory $run -InputsFile "$run/plan/provenance.json" -OutputFile $newSeal
pwsh -File $tool -Action verify -InputFile $newSeal -RunDirectory $run -InputsFile $approvedInputs -ExpectedSha256 $recordedDigest
```

若重力研究还需要全模型峰值，执行 `sw-static.ps1 -Action read-level -InputFile <本档/level.json> -OutputDirectory <新目录>`。它校核模型与 CWR 的 SHA-256、重开研究的结果目录及网格计数，从同一静力步读回 URES（mm）、节点 von Mises（MPa）、峰值节点和全局位置（m），保存在 `fields.json`。各档峰值用相同口径比较。固支边缘的局部应力收敛与自由端位移收敛分别判定。

### OUT 与 CWR 交叉核验

```powershell
pwsh -File $tool -Action read-level -InputFile $levelRecord -OutputDirectory $readback -CheckSolverListing
```

新增的 `solver-listing.json` 适用于 `level.json` 或 `shell-result.json`。程序读取 `solver-logs` 下与 CWR 同名的英文 SI `.OUT`，核对单静力载荷工况、网格计数、全模型 URES 及实体节点 von Mises。允许偏差为半个打印末位加上 API 单精度舍入量。报告保存 OUT、档位记录、模型与 CWR 指纹，以及双方极值、节点和打印容差。数值相符而节点不同会单列。对于壳，OUT 的节点 von Mises 峰值保留为 `not_comparable`，两侧应力取 `shell-result.json` 中分别读回的结果。[壳面取值](shell-gravity.md)

证实网格或可比数值不一致时返回 3。缺少同名文件、格式不支持或只能部分比较时，分别写入 `not_recorded`、`unsupported_listing` 或 `partial`。读回命令仍能交付有效场值。该诊断用于核对结果通道，独立参考验收还需另有工况、测区与容差。新单实体求解会归档当前产生的 OUT、LOG 和 GSZ，同名 OUT 可随 `static_run_seal` 记入文件清单。

**工况输入。** 从委托、模型和随附资料取得已明确的条件，`source_ref` 记录出处，可选 `documents` 将资料角色映射到绝对路径。请求的分量、正负号和测量区域由工况给出。以下为格式示意，参数应取自当次工况。[结构化工况 schema](../native/contracts/plan-spec.schema.json) · [兼容原生请求的 schema](../native/contracts/solve-request.schema.json)

```json
{
  "source_ref": "试件工况表 / 支承、材料及测量",
  "material": {"name":"试件材料","young_modulus":{"value":70,"unit":"GPa"},"poisson":0.3,"density":{"value":2.7,"unit":"g/cm3"}},
  "fixed_face":{"axis":"X","at_mm":0}, "response_face":{"axis":"X","side":"max"},
  "gravity_m_s2":[0,0,-9.8], "component":"Z", "extreme":"min", "value_mode":"negative_magnitude",
  "mesh_mm":[4,3,2], "mesh_rel_tol":0.01, "balance_rel_tol":0.002
}
```

`plan` 核验所检查配置中的单实体、零研究、正反极面与唯一候选。面可用 `side` 或全局坐标 `at_mm` 指定，同时给出时必须相符。新版检查记录使用 CAD 精确极点和平面点，旧检查记录使用已存的包围盒。求解时在工作副本再次做精确绑定。弹性模量支持 Pa、MPa、GPa，密度支持 kg/m3、g/cm3。`plan.json` 遵循既有求解字段，`provenance.json` 另存原工况、面匹配、输入指纹及检查和请求的摘要。两文件在新的目录一并发布。求解生成的计划时，求解器验证输入指纹，冻结来源记录，并把其摘要写入 `summary.json`。工程许用值可以缺省。

**重放。** `check` 基于冻结请求重算自重、反力残差和相邻网格差，核对摘要与每份 `level.json`、模型、CWR 和已记录的来源指纹。新版逐档记录含输入、请求、工作模型与 CWR 的 SHA-256。旧记录能校核已保存的指纹。控制节点、坐标、带符号位移、端面节点数与反力均须与重开读数相同。输出含观察量、门槛来源、证据定位和停止原因。返回 0 为通过，3 为完成了计划但证据不足，2 为数据或执行错误。

**封存。** `seal` 从运行目录内取工件，默认检查文件为 `inspection/inspection.json`，可用 `-InspectionFile` 指定本次目录内的其他位置。它收录逐档模型、CWR 和记录，解析已有原生求解器日志，也纳入已有的性能日志、GSZ、启动日志和退出码。版本 1 封存件保留相对工件路径、文件长度、SHA-256、逐档归属、门禁及最终测量。`signed` 保留分量值，`negative_magnitude` 对 min 取 `max(0,−q)`，`positive_magnitude` 对 max 取 `max(0,q)`。坐标分别以 m、mm 表示，网格差与力残差分别保存分率和百分数。返回独立交付的摘要与文件总数，已有封存文件无法覆盖。证据不足的完整运行也可封存，其门禁状态随件交付。[封存件 schema](../native/contracts/run-seal.schema.json)

**批准的输入。** 可使用求解前保存的 `provenance.json`。重放历史运行时可以提交下列公开字段，提供者从求解前的记录取得指纹。外部输入使用显式允许的路径。验封对照交付时独立记录的摘要，逐项验文件并重建测量。完整运行目录可整体迁移后验封。封存与验封均不需要基准答案。

```json
{"inputs":{"model":{"path":"C:/job/input/part.sldprt","sha256":"<模型的 SHA-256>"},"brief":{"path":"C:/job/input/工况.docx","sha256":"<文档的 SHA-256>"}},"value_mode":"negative_magnitude"}
```

单一连通薄壁曲面承受横向自重时，用 `shell-gravity` 建立单档研究，或用 `shell_series.py` 执行分档并读回模型、CWR、位移和反力。所需输入、单位、端边识别和网格门槛见[单曲面体的悬臂自重研究](shell-gravity.md)。
