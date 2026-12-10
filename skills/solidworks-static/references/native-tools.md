# 原生 SOLIDWORKS 工具

使用 Windows x64 上的本机 SOLIDWORKS 与 Simulation 插件。PowerShell 入口是 `scripts/sw-static.ps1 -Action <动作> -InputFile <路径>`。为每次原生操作提供全新 `-OutputDirectory`，以本机编译器和注册的 Interop 程序集执行。操作在同一 SOLIDWORKS 实例上串行化。实际工件、参数和回验要求见[运行手册](runtime.md)。

| 动作 | 何时调用 |
| --- | --- |
| `inspect`、`import-step` | 枚举并绑定 CAD、配置、研究、实体面与壳边。零件路径只做清单检查。JSON 请求可指定保存的静力研究以读回其定义。STEP 结果须为原生零件。 |
| `plan`、`solve`、`prepare-face-force` | 离线整理批准的重力静力输入，在原生副本求解，或建立固定选区与均布面力研究。CAD ID 依赖同一模型摘要与配置。 |
| `rerun`、`rerun-shell` | 从已有实体或纯壳静力研究建工作副本并复算。保存原生结果和重开证据。 |
| `rerun-assembly-static`、`reopen-assembly-static` | 按已批准的组件实例复算保存的装配静力研究，归档并独立重开本次 CWR。[请求及证据](saved-assembly-static.md) |
| `rerun-mixed-assembly-static`、`read-mixed-assembly-static` | 复算保存的梁或壳与实体混合研究，并独立重开新的原生结果。[混合静力](mixed-assembly-static.md) |
| `read-edge-weld-static` | 从保存的零件静力研究读回两组焊面、焊边和 CWR 中的原生焊缝统计。[焊缝取证](mixed-assembly-static.md#焊缝取证) |
| `shell-gravity`、`shell-bending`、`shell-ends`、`rebuild-prism` | 根据原生片体与已核对边界建立或核验相应壳工况。曲面重建按实际等截面域验证。 |
| `read-level`、`read-solid-fields`、`read-contact-pair`、`export-solid-mesh` | 按动作的适用域读回归档场、面力、接触或实体节点与连通。 |
| `probe-advanced`、`inventory-advanced`、`verify-nonlinear-block` | 核实研究类型、设置、执行和授权证据。`probe-advanced` 仅接受频率与热研究，按类型、名称和配置唯一绑定。 |
| `export-modal-mesh`、`modal-assembly`、`read-plate-boundaries`、`export-shell-buckling-mesh`、`reopen-shell-buckling-mesh` | 归档或重开核对模态、矩形板和壳屈曲网格与设置。 |
| `read-assembly-static` | 从批准的装配依赖树读取小位移静力研究身份、实例变换、可量测的实体几何和已保存 Tet10 位移场。可读回边界选区清单。 |
| `read-thermal`、`read-thermal-shell` | 分别读回实体或纯壳热研究，或只读纯壳的兼容入口。 |
| `read-drop-study`、`rerun-drop` | 读保存跌落研究，或重算实体零件副本。与实际保存的物理时间一同导出全节点位移。 |
| `check`、`seal`、`verify` | 离线重放支持的门槛和工件验封。适用于对应的已实现工件契约。 |

用配置、研究和物理几何绑定。同一 CAD 摘要下可携带实体持久引用。版本变化后先重开并重新核对几何；节点号只在当前网格有效。原生研究选项、求解代码、CWR 与重开结果分别绑定。已登记的冻结请求和工件用 SHA-256 核对。

多工况先完成各适用适配器的求解及验封，再用 `sw-static.ps1 -Action evaluate` 汇总。配套仓库内可直接运行 `evaluation/grade.py evaluate`。现场安装的技能可用 `-EvaluatorFile` 指向仓库中的同一入口。对已验封的命名指标，可用 `compare-metrics` 按量纲、工况、测区和容差比较。[指标与裁决约定](../native/contracts/gate-contract.schema.json) · [多工况数据形状](../native/contracts/evaluation-set.schema.json)

检查失败时以实际原生错误、工件和读回字段为依据。区分检查到的缺失、接口读取失败和暂未覆盖的分析类型。顺利打开 CAD 只能确认文档访问情况，求解能力取决于研究与插件许可。
