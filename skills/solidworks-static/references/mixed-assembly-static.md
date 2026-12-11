# 混合装配静力复算和重开

`read-mixed-assembly-static` 读取小位移混合网格的现有静力 CWR。当前支持高质量 Tet10 实体配梁或 Tri6 壳，结果取第 1 步。批准模型的装配引用须解析至同一批准目录内的原生文件。先关闭同名装配和组件文档。

请求包括绝对路径 `model` 和 `cwr`、对应的 `model_sha256` 和 `cwr_sha256`，以及 `configuration`、`study`、`component_sha256` 和 `component_instances`。组件文件与实例变换格式沿用[装配静力请求](saved-assembly-static.md#准备请求并运行)。在网格及求解回执中保留网格时和求解后的数据库指纹，再将求解后指纹作为本入口的批准值。

```powershell
pwsh -NoProfile -File $tool -Action read-mixed-assembly-static -InputFile $approved -OutputDirectory $readback -NativeWaitSeconds 120
```

## 复算保存研究

`rerun-mixed-assembly-static` 接受同一模型、研究、配置和实例字段，另需正的 `mesh_scale`。给出原 CWR 时同时提交路径和摘要。原生执行器复制和重绑全部装配引用，按保存的网格器与设置重新划网，写入新 CWR，保存后关闭模型并由另一个适配器进程独立重开。各档使用全新目录。

```powershell
pwsh -NoProfile -File $tool -Action rerun-mixed-assembly-static -InputFile $approved -OutputDirectory $run -NativeWaitSeconds 120
```

有一个以全局 XY 面定义的 SI 重力载荷时，可用 `gravity_m_s2` 提交新的全局 XYZ 加速度并复算。核对 `gravity-change.json` 和重开后的实际加速度。没有提供加速度时，复算直接使用已保存载荷。

核对 `mesh.json`、`solver.json`、`save.json` 和 `mixed-static-solve.json`。结果摘要给出独立重开文件及其指纹。也可用 `-SolveOnly` 分开执行，将求解输出中已绑定的 `reopen-request.json` 传给 `read-mixed-assembly-static`，把重开结果写到新的目录。

## 结果记录

- `mixed-static.json` 保存实际实例、装配引用、全局和局部相互作用、梁端设置、材料、壳厚、厚度单位及偏置，以及整网格节点反力与关于全局原点的反力矩。
- `nodes.csv` 用 m 记录全局坐标。`displacements.csv` 用 mm 记录全局平移。各档在相同物理位置与相同带符号分量上比较。
- `elements-native.csv` 保留原生连接与填充值。当前实测格式的梁行含两个端节点和一个方向节点，壳行含六个节点，实体行含十个节点。比较梁位移前先识别实体端、梁端和方向节点。
- `stress-native.csv` 保存混合结果对象的节点应力数组，单位 MPa。实体节点按表中的带符号应力分量提取。梁截面力和壳的指定上下表面应力须使用各自的恢复口径。

逐项配对梁的有效截面、壳厚和偏置。全局粘结可由实际受力路径和两侧界面场证实。对轴向控制件，可用实测长度、截面、重力体载和线弹性模量重算截面轴力、位移和支承反力。复用到弯曲、壳偏置或焊缝细节时，使用各自的独立参考与测区。

对等宽等厚的横向重力控制件，可用含截面剪切变形的悬臂解比较带符号的端部与界面位移。以实际体积、密度和作用距离独立核对夹持端反力及全局原点力矩。变厚肩部应另作连续体网格和固定测区对照。按已批准的相同口径保留原门槛。

### 变厚肩部

同轴的 12/6/12 mm 板在两个厚度突变处存在局部三维传力。先在全实体对照中按距肩部的距离采样横向剪应力和端部有符号位移。复算已保存混合模型时，可分别改变壳公式、偏置、局部相互作用或网格控制，并检查每项变更重开后的实际定义。

肩部的剪应力仍显著时，将厚度转折及其邻域保留为连续实体，在截面与应力分布稳定的等厚段耦合居中壳。用原几何核对分区后的总受力体积、壳的物理中面、固定面和重力方向，并在同一全局坐标核对夹持端力与力矩。对端面最大 UX，读取同一端站的带符号最大值。末段由居中壳表示时，取该端站的壳边节点。位移通过且自动求解的反力残差超差时，可在工作副本保存直接稀疏求解器设置，再复算并核对 `solver.json` 中实际保存的求解器选项。

## 焊缝取证

`read-edge-weld-static` 接受已保存零件的 `model`、`model_sha256`、`configuration` 和 `study`。同时提供 `cwr` 和 `cwr_sha256` 时，从该静力 CWR 读取原生焊缝载荷。结果 `edge-weld-static.json` 记录两组面及相交边的持久引用、实际类型和状态。焊缝的尺寸、喉厚、各向力和弯矩，按原生 API 的最小值、最大值及均值口径登记。力和弯矩统计采用每单位焊长的口径。原生焊缝尺寸判定随工件一同保存。[原生焊缝结果](https://help.solidworks.com/2026/English/api/swsimulationapi/SolidWorks.Interop.cosworks~SolidWorks.Interop.cosworks.ICWResults~GetEdgeWeldResults.html) · [局部轴与量纲](https://help.solidworks.com/2024/English/SolidWorks/cworks/c_Edge_Weld_Definitions.htm)

```powershell
pwsh -NoProfile -File $tool -Action read-edge-weld-static -InputFile $approved -OutputDirectory $readback -NativeWaitSeconds 120
```

已保存的混合装配也可使用 `read-edge-weld-static`。按混合静力请求提交 `component_sha256` 和 `component_instances`。省略 CWR 字段可独立重开定义，读取面所属实例、持久引用、平面全局法向和交边端点。提交 CWR 及摘要可读取同一研究中的焊缝力与弯矩。

装配请求可用 `expected_welds` 固定整个活动焊缝集合。每条记录包含 `name`、`weld_type`、`face_1`、`face_2` 和 `edges`。两组面为包含 `instance` 与 `face_id` 的数组，交边为包含 `instance` 与 `edge_id` 的数组。用批准的原生选区及所属实例填入持久引用，并独立验证实际保存的定义。改交边、实例或焊缝类型时重新批准请求。

`rerun-mixed-assembly-static` 接受相同的 `expected_welds`，在划网前对照来源与工作副本，并将工作副本的读回记录为 `welds-work.json`。随后用独立进程重开 CWR，`read-mixed-assembly-static` 的活动焊缝条目保留相同口径的字段。按焊边长度、全局支反力和焊缝局部轴的带符号力矩做独立对照。沿焊线的原生最小值、最大值与均值可用于比例核验。做自由体对照时以共同参考点核对合力及合力矩。

在 SOLIDWORKS 2026 SP5.2 的双面角焊 T 形试件上，`AddEdgeWeldConnector` 对实际重合的选区返回 5。可在工作副本的 Simulation 连接树中打开原生边焊缝属性管理器，依次选择终止壳面及横跨焊线的完整实体面，确认自动生成的壳侧参考边后保存。实测原生列表中两个面使用标记 1 与 8，自动交边使用标记 16，类型为 `swSelREFEDGES`。用定义重开验证保存的结果，再提交新的原生求解。将实体面在焊线处分割后只选择一侧的试件曾在属性管理器中被拒绝。直接替换已有焊缝选区有原生退出记录。保留原生创建码、保存状态及独立重开结果。

在同一 20 mm 回归件上，原生 API 预选的 1、8、16 标记和实际面、参考边全部匹配，创建仍返回 5。工作站可按经验证的窗口布局自动回放属性管理器。回放从没有接头的研究开始，在提交前核对三个标记及各自的实例和持久选区，保存后用 `read-edge-weld-static` 独立核对。布局变化时先确认连接菜单、面组选框和保存按钮的位置。回放记录应与两个压力工况独立生成的 CWR 一起保存。[边焊缝属性管理器](https://help.solidworks.com/2026/English/SolidWorks/cworks/HIDD_EDGE_WELD_CONNECTOR.htm)
