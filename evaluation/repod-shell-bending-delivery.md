# RepOD 薄壁梁技能与原生壳弯曲交付

已补齐简报第二节提出的薄壁 STEP 工作流与原生边载荷能力。完整工况和独立容差齐备的板条算例，在 SOLIDWORKS Simulation 2026 SP5.2 上通过正常 CLI 的求解、网格和反力校核、CWR 重开、验封及独立评分。细档自由端有符号挠度为 **−0.822859108 mm**，相对解析参考误差 **0.000239%**。RepOD 七份 STEP 的原弯曲工况真值精度仍为**不可判定**。[阶段依据](../../repod-thin-walled-beams/精度评估与工具架构简报.md) · [独立评分记录](../../shell-bending-benchmark/validation/evaluator/comparison.json)

## 完成的两类改动

| 缺口 | 本轮交付 |
| --- | --- |
| 技能描述 | 技能按几何核对、独立表征及同工况复算路由。求解前登记模型指纹与长短版本、中面和厚度来源、坐标与边面、材料和层间连接、约束与释放的自由度、受力位置及量值、加载步和输出步。验收登记带符号分量、测区、壳面、应力和平均方式、单位及容差。输入缺项、能力未覆盖、数值门禁超差和参考超差各有相应结论及证据。沿用多站截面、纵向自由边和源 STEP 与原生端边核对，并在验封后独立读取真值。[技能入口](../skills/solidworks-static/SKILL.md) · [薄壁 STEP 工作流](../skills/solidworks-static/references/thin-wall-step.md) |
| 原生工具能力 | 新增 `sw-static.ps1 -Action shell-bending`。从批准的单中面零件建立等厚薄壳，在几何自由边上显式设置全固定或仅限制平移的支承，并在单条经核实的直自由边上施加全局三分量均布总力。COM 读回选边、类型、力分量与基准平面，存模后重开再次核对。同一 CLI 支持读场、OUT/CWR 对照、门禁重放、封存与验封，独立评分器复算门槛后读取参考。实体和 `shell-gravity` 入口继续使用各自原请求。[原生手册](../skills/solidworks-static/references/shell-bending.md) · [请求契约](../skills/solidworks-static/native/contracts/shell-bending-request.schema.json) · [独立评分](grading.md) |

## 复现办法

在仓库根目录，用装有 OCP 的 Python 和已打开且加载 Simulation 的 SOLIDWORKS 会话运行。输出目录使用一个新路径。

```powershell
$geomPython = 'C:/Users/Administrator/AppData/Local/Codex/solidworks-static/step-env/Scripts/python.exe'
pwsh -NoProfile -File evaluation/cases/shell-bending/replay.ps1 `
  -OutputDirectory 'D:/automation-sw-simulation/shell-bending-replay' -GeometryPython $geomPython
& $geomPython -B -m unittest discover -s evaluation -v
```

脚本从源 STEP 取三个内站，核查两条贯通自由边，导入并在原生零件中配对两端边。它生成冻结请求和评测资料，依次调用 `shell-bending → read-level → check → seal → verify → grade.py --reference`。用于新工况时，从[请求模板](cases/shell-bending/request.template.json)填入本次文件、配置及物理设置。盲算只向执行方提供批准输入，评测方保管独立用例和参考。[复现脚本](cases/shell-bending/replay.ps1) · [参考模板](cases/shell-bending/reference.template.json) · [源 STEP](cases/shell-bending/rectangular-midsurface.step)

## 实机证据

板条中面在全局 XY 平面，长 240 mm、宽 40 mm、厚 4 mm。材料为各向同性线弹性，弹性模量 210 GPa，泊松比 0，密度 7850 kg/m³。两个端站的源 STEP 和原生零件各匹配一条 40 mm 自由边，端点与弧长容差均为 0.001 mm。X = 0 mm 边约束 UX、UY、UZ、RX、RY、RZ。X = 240 mm 边施加 `[0,0,−8]` N 均布总力，无重力或独立层间界面。加载和输出均为第 1 步，指标为 X = 240 mm 壳中面边节点的全局 `min(UZ)`。[端边对照](../../shell-bending-benchmark/validation/topology/comparison.json) · [原生定义](../../shell-bending-benchmark/validation/run/level-2/definition.json)

泊松比为零时，仅随 X 变化的 Kirchhoff–Love 圆柱弯曲解满足长边的自由条件。取截面惯性矩 `I = b t³ / 12 = 213.333333 mm⁴`，由 `UZ = FZ L³ / (3 E I)` 得 **−0.822857143 mm**。求解前冻结绝对容差 0.001 mm、相对容差 1%，取较大者作为允许偏差，即 0.008228571 mm。[解析参照与容差](../../shell-bending-benchmark/validation/evaluator/reference.json) · [冻结摘要](../../shell-bending-benchmark/validation/evaluator/frozen-digests.json)

| 目标单元尺寸 | 节点 / 单元 | 重开端边 `min(UZ)` | 支承合力 Z | 反力残差分率 |
| --- | ---: | ---: | ---: | ---: |
| 12 mm | 293 / 122 | −0.822875619 mm | +8.000000149 N | 1.86 × 10⁻⁸ |
| 6 mm | 1,215 / 560 | −0.822859108 mm | +7.999999523 N | 5.96 × 10⁻⁸ |

相邻网格位移变化为 0.00201%，门槛 0.3%。两档反力门槛均为 0.5%。细档全局原点支反力矩 Y 分量为 −1.920000002 N·m，与外力矩 +1.92 N·m 平衡，支承节点平移为零。细档控制节点 1204 位于约 `[240, 5.714, 0]` mm。独立重开所得全模型 URES 在 OUT 打印精度内吻合，节点同为 1204。上下壳面节点 von Mises 峰值各为 18.0023 MPa，随 CWR 保留，应力平均定义未用于真值评分。[求解档位](../../shell-bending-benchmark/validation/run/summary.json) · [CWR 取场](../../shell-bending-benchmark/validation/readback/fields.json) · [OUT/CWR 核验](../../shell-bending-benchmark/validation/readback/solver-listing.json)

验封核对 16 个运行工件和四份批准输入。独立评分为 `met`，有符号偏差 −0.000001966 mm，允许偏差 0.008228571 mm。封存 SHA-256 为 `e128b6aaa0ca85efd220da870dcb166f96909f802d16deacbb75dd5871b2bd81`。泊松比 0.30 的先导算例按各自预先冻结的梁公式和 1% 容差评分，实测 −0.808786035 mm，偏差 1.71003%，结论为 `unmet`。[验收封存](../../shell-bending-benchmark/validation/submission.json) · [验收评分](../../shell-bending-benchmark/validation/evaluator/comparison.json) · [先导评分](../../shell-bending-benchmark/evaluator/comparison-6.json)

## 回归与适用边界

- 37 项自动回归全部通过，包括已有 32 项、壳验封与有符号评分、反力超限、壳面错配、证据改动时先拒绝以及不支持输入。原生 CLI 的缺厚度来源、输出步 21、显式接触、压力、弹性支承与边长错配六项均在划网格前返回 2，并保留失败原因。[自动回归日志](../../shell-bending-benchmark/regressions.log) · [几何绑定拒绝示例](../../shell-bending-benchmark/rejections/edge-length/failure.json)
- 仓库技能已同步到本机安装目录，41 个文件的内容一致。安装副本通过技能结构校验，并再次完成本算例验封和原生 CWR 重开。[安装副本读回](../../shell-bending-benchmark/validation/installed-skill-readback/fields.json)
- 两端 `immovable` 算例在两处读回 UX、UY、UZ 固定和三个转动自由度释放，在侧边施加 `[1,−2,8]` N，重开支承合力为 `[−0.999999894,1.999999940,−7.999999925]` N。旧 `shell-gravity` 完成实机求解与重开。单实体 `Static_24` 复跑 9,836 和 30,844 单元两档，重开端面 Y 分量为 −0.056462143 mm，OUT/CWR 核对通过。[仅限平移的实机输入](../../shell-bending-benchmark/immovable-request.json) · [仅限平移的读回](../../shell-bending-benchmark/immovable-readback/fields.json) · [旧壳自重](../../shell-bending-benchmark/legacy-gravity/shell-result.json) · [单实体门禁](../../shell-bending-benchmark/legacy-solid/summary.json)
- 新入口实测覆盖小位移线弹性、等厚单中面、固定或仅禁三向平移、一条直自由边均布总力及第 1 步中面节点位移。面压力、其他方向性或弹性夹具、分步加载、接触、变厚、非线性及独立应力精度需相应证据与经验证适配器。[原生范围](../skills/solidworks-static/references/shell-bending.md)
- RepOD 原始 STEP 及历史证据按只读复验通过。七件原清单共 380 项，补充清单 29 项。公开图件仍缺长短件与原工况的完整配对、壁厚、支承、加载及层间连接定义、应力口径和容差。[历史验封复核](../../shell-bending-benchmark/repod-historical-verification.json) · [RepOD 原结果汇总](../../repod-thin-walled-beams/结果汇总.md)
