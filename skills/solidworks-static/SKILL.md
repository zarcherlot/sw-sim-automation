---
name: solidworks-static
description: 在本机 SOLIDWORKS Simulation 中检查零件与装配体、建立适用的线性静力研究、复算保存的研究并核验原生结果。根据几何、载荷、网格和证据选择屈曲、模态、非线性或热分析的独立复算入口。
---

# SOLIDWORKS Simulation 静力分析

## 确认工况

先从用户要求、批准 CAD 和原生定义确定配置、研究、单位、材料、支承、连接、载荷、结果步及取值口径。需要判断设计裕量时，另外登记工程阈值及来源。仅影响当前计算或判断的歧义需要补证。[输入解析](references/input-intake.md) · [分析约定](references/analysis-plan.md)

用 `inspect` 的零件路径模式枚举配置、研究、实体面和壳自由边。读取指定研究时，用 JSON 写明 `model` 和 `study`。有多项匹配时补上 `configuration`。实体和纯壳静力的可读定义在 `study_definition`，其他分析类型使用专项读回。STEP 经 `import-step` 后核对单位、体数、尺寸和与工况相关的拓扑。薄壁截面或缝合存在歧义时，再用多站截线和端边对照。[原生入口](references/native-tools.md) · [STEP 截面](references/step-sections.md) · [薄壁 STEP](references/thin-wall-step.md)

以研究定义、实际几何和批准选区选择入口。对新算例从 CAD 读取持久选区、坐标方向与配置。装配先登记指定配置的已解析依赖和实例树。局部截面与支承方向以模型坐标中的实测向量或保存参考系确定。[装配依赖与实例](references/runtime.md#装配依赖与实例) · [梁模态支承](references/saved-modal.md#运行和验封)

## 选择已有入口

| 工况 | 入口和适用边界 |
| --- | --- |
| 已有实体或纯壳静力研究 | 用 `rerun` 或 `rerun-shell` 在副本上重划网格、求解并重开取场。用研究和配置锁定实际定义。壳场未生成时交付明确的网格证据。改厚度与压力的壳分支只覆盖约定的单一居中壳和均布压力。[运行手册](references/runtime.md) · [保存壳研究](references/saved-shell.md) |
| 已有小位移纯实体装配静力研究 | 用 `rerun-assembly-static` 固化批准的组件引用，按保存研究划网、求解及重开。核对指定面位移和应力、支承反力、力矩平衡及可读销载荷。[装配复算](references/saved-assembly-static.md) |
| 从纯实体装配新建静力研究 | 用 `inspect-assembly-cad` 取得批准配置的实例及面 ID，再用 `create-assembly-static` 新建固定面、均布矢量面总力和显式粘结。沿用装配独立重开及验封。[装配新建](references/new-assembly-static.md) |
| 螺栓轴向预紧 | 用 `inspect-assembly-cad` 绑定每根螺栓的两个环形承压面孔缘，再用 `create-assembly-static` 运行同几何的仅预紧和工作载荷工况。独立重开核对原生方向、两端压印、各栓受力、面面接触及外部平衡。[螺栓轴向预紧](references/new-assembly-static.md#螺栓轴向预紧) |
| 保存的梁—实体或壳—实体静力研究 | 用 `rerun-mixed-assembly-static` 在副本上划网和求解。用 `read-mixed-assembly-static` 独立重开批准配置和 CWR，核对混合单元连接、梁设置、壳厚及偏置、界面输入、节点结果和反力矩。[混合静力](references/mixed-assembly-static.md) |
| 保存的壳焊缝静力结果 | 用 `read-edge-weld-static` 重开批准零件或混合装配，核对两组面的所属实例和相交边。提交已绑定的 CWR 可读回带符号的焊缝力与弯矩。[焊缝取证](references/mixed-assembly-static.md#焊缝取证) |
| 创建壳—实体双面角焊缝 | 用 `inspect-assembly-cad` 取得批准面和壳侧参考边，从无焊缝的混合静力研究用 `create-edge-weld-static` 创建、保存及独立重开。复算后核对带符号焊缝力与弯矩、支承平衡和压力比例。[创建焊缝](references/mixed-assembly-static.md#创建壳实体焊缝) |
| 从单实体新建静力研究 | 固定选区和均匀重力用 `plan / solve`。优先从批准模型的 `inspect` 记录选择 CAD 面 ID，可选多个面和任意全局单位投影方向。坐标极值面选择器可沿用。固定与均布面总力用 `prepare-face-force / rerun`，按 CAD 面 ID 或受支持的修剪面几何绑定。[静力入口](references/runtime.md) · [有符号面力](references/face-force.md) |
| 从单片等厚中面新建静力研究 | `shell-gravity` 支持批准的自由边集合和重力向量。旧端带方案用于横向自重。 `shell-bending` 用批准自由边或端带约束支承，在一条直自由边施加均布总力。等截面开放曲面因误缝合需要重建时，再检查拉伸轴与截线条件。[壳自重](references/shell-gravity.md) · [壳边载](references/shell-bending.md) |
| 静力专项取证 | `read-solid-fields` 可读实体场、支承反力和符合条件的面力、环面弯矩或惯性释放工况。单个无摩擦接触对用 `read-contact-pair`。装配实体用 `read-assembly-static` 核对实例树和已存 CWR，研究选区可按保存条目和槽位绑定。按明确几何测区复核截面、圆柱坐标和带符号分量。[面力与截面](references/face-force.md) · [装配与圆柱位移](references/cylindrical-displacement.md) · [接触](references/solid-contact.md) · [自由体](references/free-body-static.md) |
| CalculiX 静力源档 | 对单步、小位移、各向同性四面体及显式节点力，可从同网格末步 FRD 读回带符号支承反力，并核对自由自由度、合力和力矩。[CalculiX 读回与平衡](references/face-force.md#calculix-静力源档) |
| 屈曲 | 按预载、单元类型、载荷缩放与振型选择实体、梁柱或壳专项解。核对几何域、支承和参考载荷。含弹塑性预载时先验证材料切线及历史。[实体](references/solid-buckling.md) · [梁柱](references/beam-buckling.md) · [壳及层合壳](references/shell-buckling.md) |
| 模态及线性响应 | 导出重开的原生网格，并核实材料、连接、夹具参考系与预载来源。原生装配入口归档实例与网格。独立移交使用有明确处理方式的相互作用。阶跃、曲线、扫频及 PSD 核对模态基、输入相关性、时间或频带和测点。[保存模态](references/saved-modal.md) · [梁与轴向桁架](references/saved-beam-static.md) |
| 非线性与断裂 | 授权失败由 `verify-nonlinear-block` 核对网格和过程证据。按已接受状态、几何对称、载荷类型和材料模型选择独立复算或历程取证。裂纹按物理前缘、唇面和带符号取值匹配。[非线性历程](references/nonlinear-solid-history.md) · [梁端载](references/nonlinear-beam-tip.md) · [平板](references/nonlinear-flat-plate.md) · [浅圆柱壳](references/nonlinear-cylindrical-pressure.md) · [圆板](references/axisymmetric-circular-plate.md) · [面内薄壳](references/nonlinear-inplane-shell.md) · [裂唇](references/mixed-mode-crack-opening.md) · [椭圆前缘](references/elliptical-front-j.md) · [轴对称热裂纹](references/axisymmetric-thermoelastic-j.md) |
| 矩形截面的纯弯曲蠕变 | 按已核对的实时时钟和带符号力矩，用 Norton 截面积分区分线弹性、有限时间与稳态。沿实际截面深度配对读数。[矩形截面控制](references/norton-bending.md) |
| 稳态热和瞬态热 | `read-thermal` 读实体或纯壳研究的设置、原生曲线和选区，并逐条报告曲线可用状态。温度和通量取自已核验场或适用的独立解。按单元类型、热源、表面换热、温变材料和时程选择程序。温度场移交、WLF 和黑体交换各核对模型假设。[壳稳态](references/steady-shell-thermal.md) · [实体稳态](references/steady-solid-thermal.md) · [瞬态、相变与 WLF](references/transient-thermal.md) |
| 单实体稳态温度场移交热应力 | 用 `read-thermal` 绑定批准的 Tet10 网格。适用时在同一节点和单元上求导热，并用 `thermoelastic_ccx.py` 移交逐节点温度。核对实际导入温度、位移、带符号应力和反力。[温度场移交](references/steady-solid-thermal.md#温度场移交热应力) |
| 装配稳态热接触 | `read-assembly-thermal-contact` 绑定独立面面分布热阻、实例和定温边界。用同一 Tet10 网格和 `assembly_thermal_contact.py` 核对温降、各支路热流和热量平衡。[装配热接触](references/steady-solid-thermal.md#装配热接触) |
| 冲击与跌落 | 用 `read-drop-study` 读保存设置和归档场，或用 `rerun-drop` 在副本上求解。用固定摘要的独立证据将方向和靶面绑定到批准 CAD、研究和配置。区分几何首碰、首次接触力和实际保存帧。从核验的瞬时场复读碰后时刻、带符号位移和全节点合位移。发布轮廓按物理基准与视角配对。[冲击时钟与全场](references/impact-transient-field.md) |
| 恒幅及变幅疲劳 | `fatigue_spectrum.py` 接受验收过的带符号单轴应力历程和材料 S–N 曲线。按 ASTM E1049-85(2023) 雨流计数约定及批准的累积损伤判据核对。[应力历程与疲劳](references/fatigue-spectrum.md) |

## 核验和交付

有实时时钟的探针曲线按几何点、带符号分量和各自时间窗配对局部极值。保留已接受步、报告采样步和插值读数，发布图注明确测点和适用容差后再判定。[探针时程配对](references/transient-probe-comparison.md)

先绑定 CAD 版本、选区和输入摘要，再在独立输出目录操作工作副本。对求解结果核对实际工况、非空几何边界、适用的通量或反力平衡、网格差与控制位置。预期传力的接触工况还需验证有效压缩荷载。分别记录原生求解、原生网格移交和独立计算的来源。存在超出当前适配器的条件时，在进入该分支前指出缺失的证据或求解能力。[规则和停止条件](references/gates.md)

交付单位、符号、坐标系、工况、档位和工件摘要。按实际使用的静力入口核验。

| 路线 | 重开与验封 |
| --- | --- |
| `plan / solve` 实体自重 | 用 `read-level` 重开 `level.json`。使用 `check / seal / verify` 核对系列摘要、批准输入和封存凭证。[运行手册](references/runtime.md#从工况到封存) |
| `shell-gravity` 壳自重 | 用 `read-level` 重开 `shell-result.json`，多档用 `shell_series.py` 求解并核对各档，交付摘要、模型、CWR、重开记录与门槛结论。[壳自重](references/shell-gravity.md) |
| `shell-bending` 壳边载 | 用 `read-level` 重开 `level-N/level.json`。对 `summary.json` 执行专用 `check / seal`，再用 `verify` 核对封存及批准请求。[壳边载](references/shell-bending.md) |
| `rerun / rerun-shell` 已保存研究 | 在副本复算和重开。用批准请求、运行目录和独立取得的清单摘要执行 `verify`，输入为 `rerun-manifest.json`。壳仅有网格时交付 `shell-mesh-only.json` 和对应网格证据。[实体](references/runtime.md#复算保存的研究) · [保存壳研究](references/saved-shell.md) |
| `create-assembly-static / rerun-assembly-static` 装配研究 | 对 `assembly-static-manifest.json` 使用 `verify`，用 `reopen-assembly-static` 独立重开原工作副本和 CWR。[装配验封](references/saved-assembly-static.md#取值与验封) |

对已有独立验封的其他指标，可在配套仓库用 `evaluation/grade.py compare-metrics` 对照独立参考包。多工况按冻结合同和各案批准证据运行 `evaluate`，逐项保留有效性、达标状态与后续所需证据。无可配对的完整工况或容差时记录描述性差及不可判定原因。[独立参考配对](references/gates.md#独立参考配对)

装配局部结果判定前，用 `assembly_convergence.py` 对固定测区的应力和位移分别执行[多档收敛检查](references/assembly-convergence.md)。单档验封只确认该档证据。缺档、定义变化、热点漂移或超限时保留未通过结论。

工程机械姿态、臂架、孔壁、杆件稳定性与地基的适用边界见[工程机械载荷与独立复核](references/construction-machinery.md)。`machine_case.py` 逐姿态列出载荷来源、根截面及沿程正应力控制位置。
