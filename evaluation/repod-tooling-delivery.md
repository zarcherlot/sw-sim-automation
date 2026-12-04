# RepOD 薄壁钢梁盲测后的工具交付

本阶段在 `sw-sim-automation` 接通了验封后独立评分、多站 STEP 截面配对、纵向自由边检查及可选的 OUT/CWR 核验。32 项自动回归全部通过。SOLIDWORKS 实机新算的 `Static_24` 通过封存、验封和独立评分，自由端向下位移的相对误差为 **0.02785%**。RepOD 七件原弯曲工况的真值精度仍为不可判定。[盲测简报](../../repod-thin-walled-beams/精度评估与工具架构简报.md) · [官方 Static_24](https://help.solidworks.com/2026/english/simtutorialonline/Deflection_of_a_Cantilever_Under_Gravity.htm)

## 工况与架构

- 技能先按任务选工况。扫描件依据可查的站位、标尺和可见材料边界做几何核对。单实体固定面与均匀重力走 `plan / solve`。单一连通中面、等厚、一端固支与横向重力走壳工况，假定厚度记入工况。复现原弯曲试验还需确认长度版本、材料、壁厚、支承自由度、载荷位置和历程、层间连接及输出步。[技能入口](../skills/solidworks-static/SKILL.md)
- Python 负责 STEP 几何及独立数值校核。C# 由 `sw-static.ps1` 调用，负责 SOLIDWORKS COM 导入、建模、划网格、求解和重开取场。JSON 记录输入摘要、工况、网格、测区、坐标和单位。端平面节点沿用已有实现，包含二阶壳圆角弦化后仍落在物理端平面内的节点。[截面量测](../skills/solidworks-static/references/step-sections.md) · [壳场读回](../skills/solidworks-static/references/shell-gravity.md)
- 评测方保存物理用例、独立参考和各自的 SHA-256。`grade.py` 从批准输入、封存档位及重开记录复核工况和数值门禁，再读取独立参考。先核对 CAD 摘要、配置、实体或壳表示、材料、支承、载荷及步号，再核对分量、带符号或幅值、聚合方式、测区、壳面、坐标系和单位。具备配对与容差依据后计算偏差。样件坐标、厚度、容差及参考答案留在评测侧。[评分格式](grading.md)

## 纳入仓库的实现

| 能力 | 代码与工作范围 |
| --- | --- |
| 独立参考评分 | `grade.py` 复用手工封存件和 `static_run_seal/1` 的校核，接入原有 `reference_comparison.py` 草稿。加入参考摘要、字段级配对、量纲换算、容差与裕量，以及达标、超差、不可判定。既有内嵌判据、`--criterion` 和 `not_requested` 调用继续可用。[评分入口](grade.py) · [配对算法](reference_comparison.py) |
| 截面配对 | `compare_step_sections.py` 复用 `step_sections.py` 的毫米制几何交截，测试端部、中心、跨长比例、同坐标及反向候选。双向统计曲线弦段端点及中点到对方线段的距离。全部相符的站位候选都写入 JSON。[多站截面脚本](../skills/solidworks-static/scripts/compare_step_sections.py) |
| 自由边 | `check_longitudinal_edges.py` 复用 `check_shell_ends.py` 的 STEP 自由边清点，按拓扑顶点核对从一端到另一端的边链、轴向覆盖、弧长和横向偏离。现有 `check_shell_ends.py`、`rebuild_prism.py` 与 C# 的端边和解析曲面重建继续用于导入前后检查。[纵向自由边脚本](../skills/solidworks-static/scripts/check_longitudinal_edges.py) · [端边检查](../skills/solidworks-static/scripts/check_shell_ends.py) |
| OUT/CWR | `ReadLevel.cs` 与 `ShellProfile.cs` 复用 `SavedListing.cs` 的英文 SI 列表解析和打印精度规则。新单实体求解归档日志，档位 CWR 对应的 OUT 可随本次运行封存。`profile.json` 和 `fields.json` 沿用原字段，可选核验另写 `solver-listing.json`，保留工件摘要、网格计数、极值和节点。[运行手册](../skills/solidworks-static/references/runtime.md#out-与-cwr-交叉核验) |

## 命令入口

在仓库根目录执行。几何脚本使用有 Open CASCADE 的 Python。多站配对另需 NumPy 和 SciPy。原生读回使用已加载 Simulation 的 SOLIDWORKS 会话。各命令使用新的输出路径。

```powershell
$skill = 'skills/solidworks-static'
$tool = "$skill/scripts/sw-static.ps1"

python -B "$skill/scripts/compare_step_sections.py" $longStep $shortStep $mapping --axis X --long-range $longLo $longHi --short-range $shortLo $shortHi --tolerance-mm $geoTol
python -B "$skill/scripts/check_longitudinal_edges.py" $step $rails --axis Z --stations-mm $lo $hi --band-mm $band --point-tol-mm $pointTol --length-tol-mm $lengthTol --expected-rails $railCount
pwsh -NoProfile -File $tool -Action read-level -InputFile $levelRecord -OutputDirectory $readback -CheckSolverListing

pwsh -NoProfile -File $tool -Action check -InputFile $summary -RunDirectory $run
pwsh -NoProfile -File $tool -Action seal -InputFile $summary -RunDirectory $run -InputsFile $approved -OutputFile $seal
pwsh -NoProfile -File $tool -Action verify -InputFile $seal -RunDirectory $run -InputsFile $approved -ExpectedSha256 $submittedHash
python -B evaluation/grade.py --case $physicalCase --case-sha256 $caseHash --seal $seal --seal-sha256 $submittedHash --run-dir $run --reference $reference --reference-sha256 $referenceHash --output $comparison

python -B -m unittest discover -s evaluation -v
```

`grade.py` 的新入口以 0、3、4 对应达标、超差、不可判定，以 2 报告验封或读取错误。几何配对中多个候选相符时输出 `ambiguous`。纵向自由边检查的分支、断开和几何超差均写入 JSON。OUT/CWR 的网格或可比峰值不一致时返回 3。缺失或只支持部分通道时保留字段级状态。[命令和输出细节](grading.md) · [原生选项](../skills/solidworks-static/references/runtime.md)

## 验证结果

| 检查 | 本阶段结果 |
| --- | --- |
| 现有与针对性自动回归 | 32 项通过，无跳过。覆盖旧调用、验封后的读取顺序、改动的参考摘要、单位与容差等号边界、工况和载荷步错配、数值门禁不足、唯一与多解站位，以及同坐标但拓扑断开的边。 |
| `Static_24` 实机全路径 | SOLIDWORKS Simulation 2026 SP5.2 在新副本上求解 6.35 和 4.2333 mm 两档，单元数 9,836 和 30,844。位移相邻差 0.02336%。`check → seal → verify → grade` 通过，两档 OUT 纳入验封。自由端向下幅值为 0.05646214 mm，独立参考为 0.0022223 in（0.05644642 mm）。差值 +0.00001572 mm，允许偏差 0.00028223 mm。旧手工封存的同一物理用例也通过新入口。 |
| SOLIDWORKS 实机 OUT/CWR | 新实体细档的 URES 和节点 von Mises 在 OUT 的打印精度内吻合，峰值节点分别为 127 和 7。复制该档并改动 OUT 的 URES 后，程序报告 `value_mismatch` 并返回 3。原有无开关的调用照常写出 `fields.json`。RepOD 实际短梁的既有 CWR 重开读取 58,406 个节点及 363 个自由端节点，其全模型 URES 约 0.05409486 mm，与 OUT 吻合。壳的 OUT von Mises 为 2.7598 MPa，输出为 `not_comparable`。 |
| RepOD 的长短件实际几何 | 比对阈值 0.01 mm，弦差请求 0.001 mm，分段上限 0.1 mm。实际长短件只有中央 500 mm 映射符合，双向最大抽样距离 0.002705 mm。理想长短件的八种站位映射均符合。理想短梁源 STEP 与既有重建回导 STEP 均有两条贯通自由边，每条 500 mm。 |
| 原盲测验封 | `verify_all.py` 重新通过七件原清单的 380 项、第四件补充的 29 项及批准 STEP 的摘要比对。源 STEP 和历史验封记录作为只读依据。[结果汇总](../../repod-thin-walled-beams/结果汇总.md) · [版本与顺序](../../repod-thin-walled-beams/run-record.json) |

本次实体回归封存摘要为 `41408d08baa170a6de11652c08b7e05c5445fe91bfe3afa275bd08c754d74e80`。独立参考口径取官方挠度，容差沿用评测方先前登记的 0.5% 相对容差及 0.000001 mm 绝对容差。[官方读数](https://help.solidworks.com/2026/english/simtutorialonline/Deflection_of_a_Cantilever_Under_Gravity.htm) · [冻结容差](../../blind-evaluation/frozen-criterion.json)

## 仍待验证的边界

- RepOD 原图中的步号、应力和挠度可作为待配对读数保留。原图的模型长短版本、加载与支承、壁厚、折返层连接、应力平均口径和精度容差仍有缺项。三件扫描几何与四件自重工况的历史结果各有其适用口径。理想全长梁导入误连造成 26.39% 位移差，说明核对模型拓扑是使用求解结果的前提。四件 1.0 mm 假定壳厚的自重位移网格与反力证据有效，热点应力和 0.5 mm 厚度仍需各自的收敛证据。全套七件在本次仓库版本上的统一重算尚待单独验证。[原工况对照及导入诊断](../../repod-thin-walled-beams/精度评估与工具架构简报.md)
- `grade.py --reference` 支持单实体固定面重力工况的位移测量，以及已保存实体静力研究的全模型最大合位移和最大节点 von Mises 应力。参考点值须与封存模型、工况和取值口径配对。其他载荷步、测区或应力口径需要绑定相应定义与数值门禁的封存记录。OUT/CWR 核验覆盖英文 SI 单静力工况，壳面应力采用 CWR 的分侧字段。截面几何配对限于已对齐的横向坐标和抽样站位。等截面曲面重建限定于关于全局 XY 平面对称、沿 Z 拉伸且截线仅含直线和圆弧的工件。[壳建模条件](../skills/solidworks-static/references/shell-gravity.md) · [几何适用范围](../skills/solidworks-static/references/step-sections.md)
