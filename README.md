# sw-sim-automation

用于 Windows 桌面 SOLIDWORKS Simulation 的静力学技能。可安装的目录为 [skills/solidworks-static](skills/solidworks-static/SKILL.md)。首版原生执行器支持从无研究的单实体零件新建静力研究，应用各向同性材料、固定平面和均匀重力，独立求解多档网格并校核位移及支反力。离线命令可生成带出处的请求、重放数值门禁、封存工件和验封。[执行器与输入约定](skills/solidworks-static/references/runtime.md)

维护者的对照数据和回归向量存放在 [evaluation](evaluation/verification.md)。独立测评只安装技能子目录，并只向被测会话提供新生成的几何件和工况文档。评测方收到封存摘要后，用独立评分器按预先冻结的用例复算。[评分输入与调用](evaluation/grading.md)
