# 本机原生执行器

Windows x64，使用已打开的 SOLIDWORKS 和已加载的 Simulation 插件。入口为技能目录下的 `scripts/sw-static.ps1`。它通过注册表定位当前版本的官方 COM 程序集，在调用者输出目录的父目录内编译配套执行器。每个输出目录必须全新。PowerShell 脚本在独立进程中运行，以便保留退出码。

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
