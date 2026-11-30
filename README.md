# sw-sim-automation

用于 Windows 桌面 SOLIDWORKS Simulation 的静力学技能。可安装的目录为 [skills/solidworks-static](skills/solidworks-static/SKILL.md)。原生执行器可以复算零件里保存的实体静力研究，读回合位移、节点 von Mises 应力及面组支反力。对于无研究的单实体零件，可以建立固定平面与均匀重力工况，独立求解多档网格并校核区域位移及支反力。离线命令可生成带出处的请求、重放数值门禁、封存工件和验封。[执行器与输入约定](skills/solidworks-static/references/runtime.md)

维护者的对照数据和回归向量存放在 `evaluation`。独立测评只安装技能子目录，并只向被测会话提供批准的几何件和工况资料。评测方验封后再对照独立参考，按同工况、测区与容差评分。[评分输入与调用](evaluation/grading.md) · [截面配对与自由边检查](skills/solidworks-static/references/step-sections.md)
