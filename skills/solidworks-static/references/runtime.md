# 本机原生执行器

入口为技能目录下的 `scripts/sw-static.ps1`。Windows x64 上，`inspect` 和 `solve` 连接已打开的 SOLIDWORKS 与已加载的 Simulation 插件，在输出目录旁用注册的官方 COM 程序集编译执行器。`plan / check / seal / verify` 用 .NET Framework 在临时目录编译离线执行器。`inspect`、`plan`、`solve` 各使用全新输出目录。通过独立 PowerShell 进程调用可以保留退出码。

```powershell
pwsh -NoProfile -File "<技能目录>/scripts/sw-static.ps1" -Action inspect -InputFile "<零件绝对路径>" -OutputDirectory "<运行根>/inspection"
pwsh -NoProfile -File "<技能目录>/scripts/sw-static.ps1" -Action solve -InputFile "<运行根>/plan.json" -OutputDirectory "<运行根>/attempt-1"
```

`inspect` 读取零件的 SHA-256、当前配置、配置与研究名称、实体体积、面法向、面积与包围盒。识别来源文档和取值区域后，由模型把工况写为 UTF-8 JSON 对象。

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
