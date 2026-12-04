# sw-sim-automation

用于 Windows 桌面 SOLIDWORKS Simulation 的静力学技能。可安装的目录为 [skills/solidworks-static](skills/solidworks-static/SKILL.md)。原生执行器可以复算已有实体静力研究、创建固定面重力模型，也可以对等厚单一中面创建薄壳自重或均布边总力研究。离线命令可生成带出处的实体请求、重放数值门禁、封存工件和验封。[执行器与输入约定](skills/solidworks-static/references/runtime.md) · [壳边总力](skills/solidworks-static/references/shell-bending.md)

算例编排技能配合 `solidworks-static` 使用，由主会话逐件派发盲测、验封评分、接续批次并刷新 Excel 实验台账。[solidworks-sim-benchmark](skills/solidworks-sim-benchmark/SKILL.md) · [批次台账与交接约定](skills/solidworks-sim-benchmark/references/batch-records.md)

维护者的对照数据和回归向量存放在 `evaluation`。独立测评只安装技能子目录，并只向被测会话提供批准的几何件和工况资料。评测方验封后再对照独立参考，按同工况、测区与容差评分。[评分输入与调用](evaluation/grading.md) · [截面配对与自由边检查](skills/solidworks-static/references/step-sections.md)
