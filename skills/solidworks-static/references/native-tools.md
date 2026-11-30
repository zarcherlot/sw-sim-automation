# 原生 SOLIDWORKS 工具设计

## 运行边界

`sw-static.exe` 设计为 Windows x64 本地进程，使用与本机 SOLIDWORKS 配套的 C# Interop、STA 线程及官方 COM 接口。模型提交结构化请求。适配器按文档、配置、研究和进程身份定位目标，调用原生 Simulation 建模器和求解器。门禁计算是工具包中可脱离 CAD 重放的纯计算模块。下文描述完整架构。当前 `inspect`、`rerun` 和 `solve` 执行 CAD 原生步骤，`plan`、`check`、`seal`、`verify` 可离线运行。调用方式和实际覆盖范围见[原生运行手册](runtime.md)。

| 命令 | 主要输入 | 输出与副作用 |
| --- | --- | --- |
| `inspect` | 已定位的会话或文件，可选配置、研究、当前选择或几何查询 | 只读枚举配置与研究，按适配器能力回读材料、夹具、载荷、连接及几何候选。注明字段是否已读到、未定义、读取失败或能力未覆盖。探测区分安装、插件加载和该研究可求解三个层级。 |
| `prepare` | `analysis_contract`、来源模型、候选绑定、工作目录，可选父运行与单次改动 | 在独立副本创建或复用研究，保存实际设置快照、绑定核对及 G0/G1 证据，返回 `prepared_id`。不合格时返回冲突或缺项。 |
| `run` | `prepared_id`、提交键 | 分配 `run_id` 后由本机会话工作进程负责建网格、求解及保存。立即返回作业标识，重复提交同一键得到同一作业。 |
| `status` | `run_id` | 返回排队、建网格、求解、保存、成功、失败或中断状态，以及阶段、原生返回码和日志位置。重连继续查询原作业。 |
| `measure` | `run_id`、约定中的指标 ID、导出选项 | 读取有单位的数值、坐标系、作用域、控制位置、网格和求解诊断。输出测量记录及证据索引，可导出云图并检验重开回读。 |
| `evaluate` | `contract_id, design_revision, case_runs[]`。每个工况指定主运行及支撑精度核验的运行 | 逐项计算有效性、偏差、裕量、缺口和建议动作，按约定里的全部必需工况汇总覆盖、结论及下一步。可以离线重放。 |

本地 CLI 使用 `sw-static <命令> --request <JSON文件>`，标准输出为一条版本化 JSON 响应，日志另存。成功响应含 `ok, data, evidence_refs`。失败响应含 `ok=false, error.code, stage, retryable, evidence_refs`。完整节点数组写入工件，模型通常只需控制位置、摘要和相关证据。模型不能通过提交 `valid=true` 或修改一次评估请求中的阈值来覆盖裁决。

## 三种数据

1. **分析约定**。`contract_id` 标识不可变版本。输入包含 `intent, model, configuration, study, load_cases, physical_spec, requirements, validation_profile, allowed_changes, budget`。技能从结构化资料和原文提取本次要求，工具从模型或研究读取现状。两者按对象和工况对齐，字段出处随约定保留。`prepare` 只落实该工况已明确的设置及改动。诊断性试算标记为独立工况。每个可验收指标的字段有正式契约。[指标与裁决 JSON Schema](../native/contracts/gate-contract.schema.json)
2. **本次证据**。`run_id` 绑定 `contract_id, design_revision, configuration, study, case_id, prepared_id`。记录来源模型指纹、物理设置指纹、网格参数、前后时间、求解返回码、警告及工件清单。原生文件保留实际文件名，路径相对该运行目录。实体持久引用与节点号分别存放，节点号只在当前网格有意义。
3. **工程裁决**。每条 `verdict` 含指标有效性、需求状态、名义裕量及缺口、采用的区间、原因代码和证据定位。任务汇总列出全部必需工况、未覆盖项、选中的下一步或停止原因。每个判定都能反查到哪个输入、什么数值和哪项规则决定了它。

`case_runs` 是显式证据集。主运行提供最新选择的响应值，支撑运行可提供同一物理版本的粗、细网格证据。同一 case 只允许一个主运行。工具校验约定、设计、工况、指标定义及物理设置，在必需清单里补出请求中漏掉的工况。其它设计的结果只用于比较候选设计。任务回复把 `overall`（全部达标、已证实有超限、尚不能判定、未设要求）、各项覆盖和 `task_state`（继续、完成、需外部输入、预算耗尽、停滞）分别返回。[多工况接口契约](../native/contracts/evaluation-set.schema.json)

JSON Schema 校验形状。原生语义校验还要检查区间顺序及是否覆盖实测值、单位量纲和换算、分量与聚合方式的组合、规则 ID 是否存在、证据归属以及每个必需项仅出现一次。工具按冻结约定中的必需项重算覆盖计数。评估任务中，达标和可信超限均计为已决，临界、无效与缺证据均计为待决。表征任务按有效且已测量的响应计完成数。极值位置使用几何作用域和当次网格的节点标识共同定位。

工具保存约定、验证规则及运行清单的内容摘要。变更要求生成新的 `contract_id`。每次准备设计改动都由工具检查变量白名单、上下界、模型版本和剩余预算。汇总时验证清单及所引用证据的归属与摘要，同一要求与同一批证据可以重算裁决。

## 原生适配与读回

| 能力 | SOLIDWORKS 接口或工件 | 实现时需验证的细节 |
| --- | --- | --- |
| 连接与研究管理 | `ISldWorks.GetAddInObject`、`LoadAddIn`、`OpenDoc6`，`ICWStudyManager.GetStudy / CreateNewStudy3` | 绑定明确的 SW 实例与工作副本。实际文档、配置、研究类型及名称与请求一致。 |
| 选择几何、设置材料与边界 | `IModelDocExtension.GetPersistReference3 / GetObjectByPersistReference3`、`ICWStudy.SolidManager / LoadsAndRestraintsManager` | 记录实体类型、几何特征和引用所属文档。重建或复制后重绑定并复核面积、位置及朝向。面被删除、抑制或有多个候选时返回 `BINDING_UNRESOLVED`。 |
| 网格与求解 | `ICWStudy.CreateMesh / RunAnalysis`、`ICWStaticStudyOptions.ResultFolder` | 每个带单位的 API 参数在边界转换，核对元素尺寸量级、节点数、单元数与求解器报告。区分显示单位、API 的单位约定以及所请求的输出单位。 |
| 数值与结果图 | `ICWResults.GetMinMaxDisplacement / GetMinMaxStress / GetStressForEntities3 / GetReactionForcesAndMomentsWithSelections` | 按区域选相应 API。全局极值方法只用于全局量。反力按完整支承集和坐标系汇总。应力注明分量和平均方式。云图需与同一分量的数值极值交叉核对。 |
| 保存和恢复 | `IModelDoc2.Save3`、CWR、求解器 OUT/LOG | 写入该作业独立目录，检查文件与作业关联。交付时重开工作副本并读回关键数值。重开的文档、配置和研究也需匹配。 |

持久引用与文档相关。几何版本变化后需要解析并检查返回状态。配置名、语言本地化的图解名及“第几个面”都无法单独充当绑定依据。[SOLIDWORKS 实体持久引用](https://help.solidworks.com/2026/english/api/sldworksapiprogguide/Overview/Persistent_Reference_IDs.htm)

## 调用顺序与故障恢复

以已有研究为例，`inspect` 找到候选研究和配置，`prepare` 返回 `p1`，`run(p1, key1)` 返回 `r1`。在 `status(r1)` 成功后调用 `measure(r1)`，再把该工况与 `r1` 交给 `evaluate`。若判为 `refine_mesh`，下一次 `prepare` 带 `parent_run_id=r1` 和网格变更。若判为 `revise_design`，下一次 `prepare` 还要验证设计变量边界，建立新设计版本并生成该版的证据集。

工作进程串行驱动同一 SW 会话中的会改变文档状态的操作。提交键和运行清单落盘。原子写入终态，中断后先恢复作业身份和输出完整性。仅有文件时间戳不足以认定成功。典型故障代码包括 `CAPABILITY_UNAVAILABLE`、`BINDING_UNRESOLVED`、`MODEL_MISMATCH`、`MESH_FAILED`、`SOLVER_FAILED`、`STALE_RESULT` 和 `EVIDENCE_MISSING`。诊断要保留 SW 的原始错误码和日志摘录。加载功能、软件授权与工程门禁分别报告。
