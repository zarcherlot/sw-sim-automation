# 本机原生执行器

入口为技能目录下的 `scripts/sw-static.ps1`。Windows x64 上，`inspect`、`rerun`、`solve`、`prepare-face-force`、`read-solid-fields`、`shell-gravity`、`shell-bending`、`read-level`、`verify-nonlinear-block` 和 `export-solid-mesh` 使用注册的官方 COM 程序集，连接已打开的 SOLIDWORKS 与已加载的 Simulation 插件。在线和离线执行器均由 .NET Framework 在独立临时目录编译，执行器退出后清理。检查、规划和每次求解各使用全新输出目录。`inspect` 和 `export-solid-mesh` 从磁盘只读打开指定零件。执行前请先关闭该零件，若要使用当前编辑内容，请先保存。通过独立 PowerShell 进程调用可以保留退出码。[实体均布面力和场值读回](face-force.md) · [实体网格导出及独立屈曲求解](solid-buckling.md)

```powershell
pwsh -NoProfile -File "<技能目录>/scripts/sw-static.ps1" -Action inspect -InputFile "<零件绝对路径>" -OutputDirectory "<运行根>/inspection"
pwsh -NoProfile -File "<技能目录>/scripts/sw-static.ps1" -Action solve -InputFile "<运行根>/plan.json" -OutputDirectory "<运行根>/attempt-1"
```

`inspect` 读取零件的 SHA-256、当前配置、各研究所属配置和分析类型、实体体积、面法向、面积与包围盒。平面另报告裁剪后的面积质心 `trimmed_centroid_mm`，以均匀面密度积分并核对原面面积。不可读时该字段为 `null`。

新增原生几何分支时，用 `OpenCadPart` 激活指定零件并核对绝对路径。`shell-ends` 采用这一入口。需要访问研究、材料、网格或结果时，先初始化 `ICosmosWorks`，再用 `OpenPart` 确认活动 Simulation 文档。

扩展频率研究时，先按[频率研究的输入](analysis-plan.md#频率研究的输入)冻结工况。分别记录研究创建码、`RunAnalysis()` 返回码以及可重开读出的频率和振型。`22` 对应求解授权失败。工况允许独立模态复算时，应先重开验证原生网格、约束和材料，再把独立特征值及质量加权振型对应随网格证据交付。验封后使用[频率参考配对与超差诊断](gates.md#频率参考配对与超差诊断)。

稳态初场和瞬态热研究的曲线持久化、原生温度结果与探针取值见[瞬态热研究的证据核对](transient-thermal.md)。已保存的实体零件跌落设置、求解回执与物理保存帧走跌落专项入口。装配体的小位移静力结果可按实例树、配置和变换核对后导出。[跌落及撞击取值](impact-transient-field.md) · [静力装配字段](cylindrical-displacement.md)

## 装配依赖与实例

`read-assembly-static`、`modal-assembly` 和 `verify-nonlinear-block` 共用装配核验。先将根 `.SLDASM`、所用子装配和零件按原引用层级置于一个可解析的工作包中。请求用绝对 `model` 路径及 SHA-256 固定根装配。以根装配所在目录为基准，在 `component_sha256` 用相对文件路径登记目标配置的全部活动子装配和零件，例如 `modules/drive.sldasm` 和 `parts/shaft.sldprt`。同目录的旧请求可继续直接使用文件名。压缩、镜像或重命名文件后按实际加载路径重新核实。包内路径须为普通文件路径，链接、`..` 和包外引用会报错。

执行器按指定研究配置枚举活动实例。已抑制的分支不计入该配置的活动依赖。实体实例须能加载到同一包内已批准的外部文件。虚拟组件需先另存并核对引用。每个 `component_instances` 条目以原生完整实例名为键，例如 `Drive-1/Shaft-2`，记录相对 `file`、`configuration` 和 16 项 `transform`。同一文件可有多个实例，各自保留装配根坐标下的变换。改用另一配置时重新取得活动依赖和实例清单。[SOLIDWORKS 配置树](https://help.solidworks.com/2023/English/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.IComponent2~GetChildren.html) · [实例变换](https://help.solidworks.com/2019/english/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.IComponent2~Transform2.html)

先用只读定义收据核实实例树和绑定的相对路径。原生开模后逐个比对加载路径、文件摘要和已登记的实例配置及变换。模态建网在隔离目录复制该相对结构，重开时再次校验实际依赖和对应 CWR。

## 非线性研究子类型与授权记录

保留 `CreateNewStudy3` 的创建参数和返回码，保存、关闭模型后读回 `AnalysisType` 与 `NonlinearAnalysisSubType`。在 SOLIDWORKS 34.5.2、Simulation 891107 的实测中，分析类型 5 下，创建选项 1 保存为静力子类型 0，创建选项 0 保存为动力子类型 1。跨版本复验时以重开的枚举和目标工况配对。

若非线性求解返回授权错误，执行 `sw-static.ps1 -Action verify-nonlinear-block -InputFile <请求.json> -OutputDirectory <新目录>`。请求写入 `model`、`model_sha256`、`cwr`、`cwr_sha256`、`study`、`configuration`、`expected_subtype`（`static` 或 `dynamic`）以及 `mesh_record`、`solver_record`。后两项各含记录的绝对 `path` 和 `sha256`。在划分网格后和调用 `RunAnalysis()` 后分别记录原始 `code` 和 `cwr` 数组，每个数组项含绝对 `path`、字节数 `size` 和 `sha256`。网格记录另存 `nodes` 与 `elements`。

装配体使用已保存的 `.SLDASM` 工作副本。按目标研究配置提供 `component_sha256`，回执存档活动实例树、文件引用和变换，关模后再次核对组件文件摘要。[装配依赖与实例](#装配依赖与实例)

关闭目标零件再运行。核对通过时，`nonlinear-block.json` 记录重开的研究、子类型、配置、绑定的 CWR、正的网格计数和 `Results` 状态。标记 `authorization_blocked` 需要网格码 0、求解授权码 22、两个阶段的同一 CWR 与当前字节一致、重开网格计数一致且 `Results` 为空。记录不全、研究子类型不符或存在已有结果时，保留错误输出，另查原始求解历史。独立求解器产生的结果应单列来源。

纯壳研究需要把重开的网格交给独立求解器时，在同一请求中加 `"export_shell_mesh": true`。授权回验完成后，`nonlinear-shell-mesh.json` 绑定相同的研究、配置、工作 CAD 和 CWR，列出 `mesh-reopened/` 下的节点坐标（m）、完整三角形连接和原始单元表及其 SHA-256。工具交叉核对原生计数、节点 ID、网格质量代码和角点或中点连接。用节点与连接表匹配拓扑，原始单元表另保留质量栏。将加阶或细分后的网格保留为独立来源，记录父单元对应关系。

高质量实体网格可请求 `"export_solid_mesh": true`。`nonlinear-solid-mesh.json` 将重开得到的 `mesh-reopened/nodes.csv`（mm）与 `mesh-reopened/tet10.csv` 绑定到同一装配体或零件、CWR、研究与配置。连接表保留原生节点号和槽位顺序。用于独立求解时，按曲边坐标校核中点顺序及 Jacobian，并另核对选区与施加条件。各网格导出选项互斥。

2D 简化研究使用 `"export_2d_mesh": true`。SOLIDWORKS Simulation 2026 的此类研究在 COM 中以 `MeshType=5` 返回。`nonlinear-2d-mesh.json` 登记相同的授权、归属和三张网格表。已用重开的高质量 Tri6 网格核对 ID、单位、计数及角点和中点连接。一个请求选择一种导出模式。移交给独立平面求解器前，从保存研究核对平面应变或平面应力、截面深度、选边、材料和加载时序。半模型接触可用推进端反力与支承反力核对半模合力，按截面深度换算后再应用镜像倍率。比对发布曲线时核对横轴印刷倍率与同页表格的物理推进站。共同站位的峰值归一差与逐点相对差可分别复核离散变化。

## 复算已保存的装配静力研究

`rerun-assembly-static` 接受已批准的 SLDASM、组件文件和实例清单。单档用全新运行目录，固化磁盘引用后复算保存的高质量实体研究。先验封再用 `reopen-assembly-static` 独立回读。[装配请求、适用域和结果](saved-assembly-static.md)

## 导入 STEP

```powershell
pwsh -File $tool -Action import-step -InputFile $step -OutputDirectory $newDirectory -NativeWaitSeconds 120
```

`import-step` 使用已打开的 SOLIDWORKS，导入 .step 或 .stp，另存 SLDPRT 并重新打开，核实实体、曲面体和线体的数量。原 STEP 的摘要、工作零件路径、摘要及状态码写入 `import.json`。同名标题已在会话中打开时，执行器选用可用的 `imported-2.SLDPRT` 等名称。后续操作以 `model` 和 `model_sha256` 定位重开验证过的零件。保留原 STEP 以便 3D Interconnect 外部链接解析。导入为装配体时记录文档类型。启用原生实体静力学之前，另核对材料、工况和几何与原 STEP 的一致性。

交付要求为可单独迁移的零件时，重开后用 `IModelDocExtension.GetDependencies` 包含失效引用和导入路径，并读取 `ListExternalFileReferencesCount`。若唯一来源为已核实的 3D Interconnect 导入特征，在另一份同指纹副本对该特征执行 `IFeature.BreakLink`，记录操作状态及保存前后指纹。关闭重开这份副本，核实依赖为空、体数和关键几何读数，再登记为独立件。

源 STEP 被默认映射为装配体，且工况所需的实体应在同一个零件文档中时，可用 `-ImportAsMultibodyPart` 在新目录重试。执行器在原生会话锁内暂时采用多实体零件映射，成功或失败时恢复原设置，并将前值、有效值和恢复值写入 `import-options.json`。根据 `import.json` 和后续 `inspect` 核对重开后的实体数、范围、体积与受力和支承区域。

```powershell
pwsh -File $tool -Action import-step -InputFile $step -OutputDirectory $newDirectory -NativeWaitSeconds 120 -ImportAsMultibodyPart
```

发布工况把多个同材料区域定义为连续体，且界面是完全重合的整面时，可在副本中用原外表面缝合为一个实体。缝合前按面型、面积、质心、法向和边界唯一匹配外面，确认内部双面成对且法向相反。缝合后对照总材料体积、所有外表面以及载荷和约束边界。对需要独立施载的共面区域保留分界。圆弧、曲面或有间隙的区域按实际拓扑核对，矩形面的质心可用四角坐标均值。多实体粘结的 OUT 可能包含界面单元，记录它与 CAD 网格的单元计数差。

原生命令共用 SOLIDWORKS 会话。已有算例占用时，可选 `-NativeWaitSeconds` 等待其释放，等待期间保留其他算例的求解。默认值为 0。结构化 `plan` 的模型来源是传入的 `inspection.json`，其工况描述中省略 `model`。直接传给 `solve` 的原生请求需要填写 `model`。

### 修剪样条孔壁的绑定

批准 STEP 的孔壁为修剪样条时，先从源件独立记录文件摘要、单位、轴线、实测半径、轴向范围和修剪面积。按源面保存远离裁边和接缝的内部锚点及定向内凹法向。名义尺寸与实测值有差异时一并记录，后续选面依据是批准几何上的实测孔壁。

在原生工作件上按锚点到修剪面的距离、相对实测轴线的径向残差和有符号的径向法向判断归属。每个锚点须有唯一所有面。按组核对修剪面的轴向极值、覆盖区间及面积总和，记录窗口与实测残差。保存各面对应的源锚点和持久引用，确保固定与受载范围互斥。重开后用已绑定的实体和持久引用逐一核对保存的研究范围。定位、半径、法向及覆盖门槛按当前源件和建模核的精度选定并随件保存。

## 复算保存的研究

结构化 `inspect` 请求用绝对路径 `model`，可选 `model_sha256`、`configuration` 和 `study`。指定研究时按保存名称和显式配置匹配。仅有一个同名研究时会切到其所属配置，再核对研究和网格类型。未指定研究时，可用 `configuration` 指定几何清单的配置，省略则读取打开时的活动配置。实体及纯壳静力的 `study_definition` 记录实际材料和边界，其他类型返回 `requires_specialized_readback`。实体面和壳边的 `face_id` 和 `edge_id` 绑定本次 CAD 与配置。

对小位移、实体网格的静力零件，`rerun` 接受一份 UTF-8 JSON 请求。`model` 为 SLDPRT 绝对路径。`study` 和 `configuration` 按原名精确匹配，只有一个适用研究时可省略。可用 `model_sha256` 固定批准的 CAD 版本。`mesh_scale` 默认为 1，沿用原研究网格参数。正比例因子作用于全局长度及曲率网格的尺寸界限，已存的局部网格控制保留原定义。每档使用独立副本。

```powershell
@{model=$part; study=$studyName; configuration=$config; model_sha256=(Get-FileHash -LiteralPath $part).Hash} |
    ConvertTo-Json | Set-Content -LiteralPath $request -Encoding utf8
pwsh -File $tool -Action rerun -InputFile $request -OutputDirectory $newRun
pwsh -File $tool -Action verify -InputFile "$newRun/rerun-manifest.json" -RunDirectory $newRun -InputsFile $request -ExpectedSha256 $recordedDigest
```

执行器在副本上保留研究材料、载荷、夹具和求解选项。`definition.json` 记录配置、研究、实体材料、边界类型与原生状态码、所选面和可读取的方向。面力记录类型、单位、数值与分布标记，压力另记录反向标记。平面均布压力可用 Pa 设置并回读，按保存的单位、压力幅值和面积核算合力量级。弹性支承记录法向、剪切刚度及总刚度或分布刚度类型。标为 `native_definition_not_expanded` 的边界需要另行读回才能判断其物理含义。抑制状态有版本歧义时，用当次载荷和支承反力确认参与性。

保存的参考几何夹具可同时返回一个或多个受约束面、独立的参考平面和末尾类型为 `0` 的空槽。单面固定夹具也可有这种表示。定义和反力读回在核实有效面和独立参考平面后跳过该空槽，以全部受约束面查询反力。其他缺失选取仍需诊断。使用参考几何夹具时，按参考平面解释启用的平移分量，并以支承面节点核对受限与释放方向。

整实体重力可能同时具有有效的独立参考几何和一个通用空槽位。`definition.json` 记录加速度单位及参考系下的带符号分量。用实际参考几何核对全局方向，再按仿真材料密度、实体体积及质心计算自重的合力与关于同一原点的力矩。

### 已保存的温度载荷

对已保存的实体静力研究，`rerun` 在 `definition.json` 记录指定温度的原生类型、数值、单位、时间曲线标志及选区，同时读取研究的零应变温度和材料 SI 线膨胀系数 `ALPX`。标量温度没有方向，`direction_raw` 为空。用相同温标计算温差，并将膨胀系数换成对应逆温度单位。温度项的空选区只能说明接口未列出实体。结合对应 CWR 的 OUT 与全场位移确认有效施加范围。

对允许均匀自由膨胀的工况，按几何建立各方向的约束面坐标。检查面的法向位移、切向释放和各轴位移是否与膨胀应变相符。取指定截面上的全局带符号位移，保留节点坐标、样本数及范围，并在各档对齐物理位置。对理论合力、力矩或应力为零的工况，记录实际残差并注明特征量分母。例如可用 `EαΔT`、其与参考面积的乘积及再乘特征长度，对照热应力、力及力矩的量级。

同一参考几何夹具限制杆件两端的轴向热变形时，按几何端面归集夹具节点。分别核对两端轴向位移、反力符号和反力量级，再以节点并集算合力和同一原点的合力矩。沿题面指定的全局分量读取原生节点应力，记录带符号的极值与控制位置。端面反力除以该端面积可用来核对轴向名义应力的量级。

### 已保存的压力

重新枚举得到的 `ICWPressure` 可能返回空方程、默认坐标类型和方向。执行器先调用 `PressureBeginEdit()`，读完属性后在 `finally` 中调用 `PressureEndEdit()` 并核查返回码。这个读回过程不调用设置器。`definition.json` 中的 `unit_code`、`value` 是保存的压力单位与幅值。非均匀压力另存 `equation`、方程坐标类型、长度单位、适用时的角度单位，以及能读到的坐标系名称和原生变换。对参考几何方向还保存 `direction_type`。用实际坐标系将采样位置换算成方程单位，在载荷极值和区间内部计算“幅值 × 方程”。有方向分量时，同时核对参考几何的方向。

将压力的面积积分与求解器输入中的节点力、支承反力对照。实测中，正值法向压力即使保存了反向标记，求解器仍可能沿实体外法向的反方向施力。`export-solid-mesh` 遇到该标记会退出并说明原因。确认受载侧时，可对当前研究导出求解器载荷向量，再核对作用点、合力和对同一原点的合矩。

对于开口圆柱的纯径向内压，内壁与中面同角度、同轴向长度的面积比是 `r_i/r_m`。按径向虚功等效，中面压力取 `q_m=p_i r_i/r_m`，径向偏置与力共线，附加偶矩为零。若用全局分量表达，取 `q_m e_r` 在各轴的投影，并在多个方位核对符号。可用全周广义径向力 `∫p_i 2πr_i dz` 检查载荷量级。三维合力因环向对称而相消，无法单独检出反向压力。中面壳不提供厚向径向应力梯度。

对题定仅限轴向的圆周简支，在中面边圈单列轴向平移，核对径向平移和边转动仍自由。全周三维模型还需消除余下的两个横向平移和一个绕轴刚体转动，例如在不同方位的三个点各限一个切向平移，并验证三个约束对刚体模态独立。核查约束方向、环节点的径向位移和每个规范方向反力。无扭转的轴对称实体可在子午截面的中圈点仅限轴向位移。

求解器单因素对照可在 `rerun` 请求中指定 `equation_solver`，取值为 `ffeplus` 或 `intel_direct_sparse`。工具在实际求解副本上应用选择，网格完成后再次确认，并从当次 CWR 对应的 OUT 核实实际使用的 `FISOL`。求解器未按请求运行或无法确认时返回 2，并保留已产生的诊断记录。原生枚举码与 OUT 中的编号须分别记录。自动模式可能随网格改变实际求解器。量化网格单因素时，核对相邻档的实际 `FISOL`，有差异时用共同求解器补跑受影响的档位。

普通曲率实体研究显示未划网，且 COM 返回的全局尺寸、容差及尺寸上下限均为零时，可以用 `unmeshed_global_size_mm` 填写题面或发布资料明确给出的基线全局尺寸。该入口要求无局部网格控制，且“保存设置但不划网”处于关闭状态。最大尺寸取给定值，最小尺寸取 `GetDefaultMaxAndMinElementSize` 为源几何推荐的下限。两者乘以 `mesh_scale`，沿用网格器和质量。记录题面尺寸出处。`mesh-length-basis.json` 保留设定、原生推荐值和划网后的尺寸读回，`verify` 按请求和本档网格记录核对。用这种方式复算的 1.00 档对应出版的名义全局尺寸。能否确认原网格一致取决于原网格记录。

标准高质量实体 Tet10 研究可在 `rerun` 请求中用 `curvature_fallback_min_ratio` 启用一次曲率回退，比例在 0 和 1 之间。适用条件为本次标准 `CreateMesh` 返回 `8`，网格标记失败、节点数和单元数均为零、无局部网格控制，且本次结果目录尚无 CWR。回退使用普通曲率型 Tet10，沿用本档全局最大尺寸，最小尺寸按该比例计算。其他返回状态沿用原有处理。`mesh-recovery.json` 记录原始网格器、质量、失败状态、返回码、适用性以及回退的实际尺寸和计数。`mesh.json` 记录本档最终建网结果。每个请求按研究的网格状态选择适用的一个选项。

网格收敛比较使用同一网格器、阶次和尺寸比例。某档发生回退时，可用成功恢复并保存的研究作为后续各档的源模型，按该模型的实际网格尺寸计算 `mesh_scale`，补齐相同设置的比较档。依照工况核验选面、支承、载荷、结果重开、位移变化及合力和力矩闭合。网格比例按几何与网格读回确定。已实测的 101、108 两件分别采用 0.20 和 0.60。

执行器在空结果目录重新划网格。按出版全局尺寸重划时，记录保存研究和重划结果的节点与单元数。保存的网格计数可能仍可读，完整网格须用节点和单元连接读回确认。保留已存网格直接求解时，若 `RunAnalysis` 返回 `swsRunAnalysisErrorMeshNotFound`，记录原网格无法复用的证据，并以标称尺寸标记重划复算值。部分版本在建网时已写入 CWR，`mesh.json` 会保存这个阶段的摘要。成功求解后的 CWR 须有新的内容。求解器可能在关模时清理文本日志，执行器先将当前目录内的 OUT、LOG 和 GSZ 保存至 `solver-logs`。手工查找日志时先验证目标文件实际存在，再把绝对文件名交给检索命令。

`live.json` 和 `reopened.json` 记录静力步 1、全模型最大合位移 URES（mm）、最大节点 von Mises 应力（MPa）、控制节点与全局坐标（m）。固定或弹性支承面组另读全局反力（N），读取失败时在该组保留原因。相邻支承组共享节点时须对节点去重再求合力。原点力矩需要节点位置及对应反力。多载荷步、特殊分布或指定区域应补查相应设置和测量。

`rerun` 请求可指定 `displacement_component`，取值为 `UX`、`UY` 或 `UZ`。执行器按静力第 1 步读取全模型节点的带符号最小值和最大值，记录位移（mm）、节点号和全局位置（m）。`displacement-component-live.json` 在首次保存和关模前写出，`displacement-component-reopened.json` 从重开的同一 CWR 读取。`verify` 核对请求分量、静力步、CWR 摘要和两份极值。使用出版幅值时，先按题面确认分量、方向和测区，再换算单位及幅值。局部测区仍需用绑定到几何区域的节点取值。

需要固定端反力矢量或整体平衡时，将 `GetNodeDataFromEntity` 的支承节点号与 `GetReactionForcesAndMoments` 的全场节点记录配对。注明共边节点的归属，整体合力每个节点只计一次。分别检查固定端位移、滚柱面法向位移、受力方向和合力及力矩闭合。某一反力分量的网格差明显时，在同工况下针对敏感支承面细化并单列变化量。

`rerun.json` 记录重开校验结果。单档成功退出码为 0，输入、求解或位移和应力重开校验失败返回 2。收敛、整体平衡及工程验收分别凭本工况所需的证据裁决。`rerun-manifest.json` 收录本次文件的长度和 SHA-256。验封需要原始请求、可核对的原始 CAD 及独立记录的清单摘要。

验封时，工具核对已选研究和配置在请求、定义读回与汇总中的身份。`support_reopen_matched` 由两份支承记录的组名和三个全局力分量重算。`true` 表示重复读数一致，`false` 表示不同，`null` 表示缺少可比读数。清单声称的状态与原始记录冲突时，验封返回 2。对与 CWR 同名的英文 SI 单载荷工况 `.OUT`，`solver_listing` 核对节点数、单元数、URES 和节点 VON 的单位及打印精度，列出控制节点和实际求解器标记。等值极值的控制节点不同会单列。没有收录文本或格式超出支持范围时分别记录 `not_recorded` 或 `unsupported_listing`。

### 多体研究的分次只读复开

保存研究在遍历材料、面或交互对象后若出现 RPC 中断，记录最后成功的 API、HRESULT、进程退出及可取得的 Windows 错误报告。重新启动 SOLIDWORKS 并核实 Simulation 插件的加载返回码。可分两次只读重开同一组已验散列的模型与 CWR。一次在取得研究身份、配置、结果路径后立即读静力和网格设置，另一次先落盘节点、连通、各 CAD 面组节点号和位移等用于取值的场，再查询其余对象。按文件摘要或数组的节点编号与数值比较重复导出，并重算依赖这些场的取值和拟合窗口。分别注明实际复开的网格档位、缺少的字段与证据范围。

双实体部分脱开的共节点检查和韧带传力核对见[双实体局部脱开与共节点韧带](solid-contact.md#双实体局部脱开与共节点韧带)。

### 单一分布式远程载荷的验封

对已保存的小位移实体线性静力研究，重开后先将结果目录和适用静力选项读为独立值，再遍历面、材料及远程载荷对象。若读取阶段出现 RPC 断开或服务器故障，保留原日志及实际 HRESULT。可在新目录使用此读取顺序重试，按相同门槛复核原模型、CWR、作用点、夹具、载荷、位移和闭合，并记录重试构建的摘要。

独立回读远程点、坐标系、启用分量、带符号的力及力矩，核对固定与受载范围。`AllowDistributedCoupling2` 表示分布式耦合可用。`ConnectionType`、`WeightingFactor` 等只有写入接口时，记录设置值、创建和提交返回码及工况分量的写入模式，将这些字段标为设置证据。同时保存可重开读出的作用点、坐标系标志、范围、启用轴和载荷。单独核对参考求解器公开的参考点、独立和从属自由度、节点集与权重。比较两侧力矩时换算至同一点 \(M_Q=M_P+(P-Q)\times F\)。逐节点等效须有可配对的实际耦合算子或节点传力证据。

支承节点去重后，以作用点为矩心累加反力矩及力臂叉乘 \(M_R=\sum_i(M_i+(x_i-P)\times R_i)\)。固定节点位移、合力和合力矩独立检查。以下补充验封入口覆盖一个完全固定的面组、一个启用的原生直接远程力或力矩组、没有接触和附加载荷的单静力步研究。它通过已验散列绑定独立重开审计、原生清单内的模型和 CWR、网格、URES 峰值与支承重复读数。研究采用校核过的分布式耦合设置时，可据此解释远程耦合系统的报表计数。

```powershell
pwsh -File $tool -Action verify -InputFile $manifest -RunDirectory $level -InputsFile $request -ExpectedSha256 $manifestSha -RemoteLoadEvidenceFile $remoteEvidence -RemoteLoadEvidenceSha256 $remoteEvidenceSha
```

补充输入使用 `schema: static-remote-load-evidence/1`，`audit` 给出独立重开 JSON 的绝对 `path` 和审核时取得的 `sha256`。同时填写已批准的全局 `application_point_mm`、`force_N`、`moment_N_m` 三分量，以及 `balance_length_m` 和小数分率 `balance_relative_tolerance`。审计记录须提供模型及 CWR 哈希、静力步、网格与固定/受载节点数、固定节点最大位移、URES 峰值与节点、已回读的远程定义，以及关于该作用点的全局支承合力和力矩。工具交叉核对原始残差和门槛。审计格式采用 `model_sha256`、`cwr_sha256`、`step`、`nodes`、`elements`、`fixture_nodes`、`load_nodes`、`max_fixed_displacement_mm`、`max_displacement_mm` 和 `peak_node`。在 `definition` 保存 `support_name`、`remote_load_name`、`scope_readback`、`distributed_supported`、`load_type`、`point_mm`、`applied_force_N` 和 `applied_moment_N_m`。在审计顶层保存 `reaction_N`、`reaction_moment_at_remote_point_N_m`、两项绝对残差 `force_balance_residual_N`、`moment_balance_residual_N_m`、`relative_wrench_residual` 和 `force_moment_checks_passed`。按特征长度 \(L\) 将力和力矩分别归一化，尺度为 \(\max(\|F\|,\|M\|/L,1~\mathrm{N})\) 和 \(\max(\|M\|,\|F\|L,1~\mathrm{N\,m})\)。

英文 SI 单工况 OUT 中，实体网格和求解系统可能分别计数。工具仅在明确通过补充验封时接受额外一个节点与一个单元，并报告 `mesh_count_basis: single_remote_load_solver_system`、两项计数差和峰值打印精度核对。常规验封仍要求两套计数一致。读回权重有限或局部分配证据不足时，工程比较可报告可证实的整体闭合与标量容差，并将逐节点等效性单独注明。

### 已保存的轴向扭矩

已保存的 `swsForceTypeTorque` 可同时返回平面受载面、单独读取的圆柱轴向参考和末尾类型为 `0` 的空选取槽。只有两槽中第一槽是平面受载面，且轴向参考为另一圆柱面时，`rerun` 的定义读回才接受该空槽。核对 `definition.json` 中受载端、扭矩单位与幅值、参考圆柱和全局方向，再以自由端转动方向核对载荷符号。

对单实体固定端，在 `read-solid-fields` 请求中打开 `check_nodal_displacements` 并指定题面要求的 `stress_components`。从同一静力步读取带符号的节点应力极值及全局坐标，并确认圆柱外壁上的控制位置。`fields.json` 的 `fixed_face_node_reactions` 给出固定面独立节点的 `Σ(r×R + M)`。在同一全局坐标系核对该反力矩与施加扭矩的闭合。纯力偶的合力残差可用外半径处的等效切向力 `|T|/r_o` 归一化，力矩残差用 `|T|` 归一化。

用已存网格设置重划时，记录名义尺度、原研究可读的网格计数、本次计数及实际求解器。按同一节点恢复口径比较原尺度与细化档。出版表同时有软件值和理论值时，分别报告偏差。[参考配对与裁决](gates.md#独立参考配对)

### 环形端面的有符号弯矩

一个全固定面组支承单实体，完整平面圆环端面承受线性法向压力时，可在 `read-solid-fields` 的模型、CWR 和研究请求中加入下项。向量采用全局坐标，以圆环面积质心为矩心。例中目标为绕 +Z 的 1000 N·m，容差按本次复核约定选取。

```json
{"annular_end_moment":{"expected_moment_Nm":[0,0,1000],"relative_tolerance":0.001}}
```

执行器用保存的压力读取流程取得 Pa 幅值、笛卡尔方程、长度单位和坐标变换。它支持 `k*"x"`、`k*"y"` 或 `k*"z"` 的单项有符号系数，方程长度可用 mm 或 m。根据实际修剪环的圆弧、周长和面积核对内外半径，再计算截面二次矩 `I = π(ro⁴ − ri⁴)/4`。令 n 为外法向、C 为面积质心、g 为转换成全局 Pa/m 的压力梯度，则按正压力向内的方程积分得 `F = −A p(C) n` 和 `M_C = I g × (−n)`。外法向为 +X、原点在截面中心时，所需的轴向牵引为 `q_X = (M_y z − M_z y)/I`。

`annular-end-moment.json` 保存方程、几何积分、固定节点的 CWR 合力与关于 C 的支承矩。支承矩含力臂叉乘项。实体 OUT 的 Total React. 后三列给出节点固有反矩之和。若保存了反向标志，执行器把两种符号的合力和合矩分别与 CWR 核对，只有一种闭合时才确定实际方向。方向明确后，再独立检验零合力和题定弯矩。力、矩残差分别用 `|M目标|/ro` 和 `|M目标|` 归一化。方向无法确定或目标不符时保留结果并返回 2。创建载荷时也应核对重开的压力单位与幅值，单位写入未生效会改变实际力矩。

## 新建固定面与重力研究

识别来源文档和取值区域后，由模型把工况写为 UTF-8 JSON 对象。

| JSON 字段 | 值与含义 |
| --- | --- |
| model | 原始 SLDPRT 的绝对路径 |
| configuration | 已选配置的准确名称。有多个配置时必须给出 |
| material | 对象，含 name、young_pa、poisson、density_kg_m3，依次为材料标签、杨氏模量 Pa、泊松比、密度 kg/m³ |
| fixed_face、response_face | 各填 `face_ids` 数组或旧的 `axis` 与 `side`。CAD ID 从同一批准模型的 `inspect` 结果选择，可包含多个面，求解请求同时固定 `model_sha256` 和配置。轴向方式要求全局极限处唯一的平面 |
| gravity_m_s2 | 全局 X、Y、Z 三个带符号分量，单位 m/s² |
| component、extreme | 用 X、Y、Z 或 `projection` 指定分量，对批准测区取 min 或 max。投影需提供全局单位向量 `direction`。结果保留符号，单位 mm |
| mesh_mm | 递减的正数数组。按几何和精度挑选至少两档，并可预留更细的档位 |
| mesh_rel_tol、balance_rel_tol | 来自本次约定的正数，小数分率。前者为相邻位移差除以细网格位移幅值，后者为力矢量残差模除以体力幅值 |

新建研究覆盖单实体、小位移、各向同性线弹性、完整固定面组和均匀重力。批准模型的 CAD 面 ID 可标记斜置面、内侧面和分割的端面。每档在独立副本上核对绑定、材料和加速度，生成二阶实体网格。选区节点及支承反力按节点号去重。体力由 CAD 体积、材料密度和加速度核算。保存模型、CWR 并重开再核对同组面及结果。取值位置用全局坐标 m。

`summary.json` 记录输入哈希、逐档证据、门槛、收敛差和有效性。两档的平衡以及相邻网格位移差均达标时停止。细网格位移为零时，相对收敛无法裁决，需另有明确的绝对误差约定。退出码 0 表示完成，3 表示已计算但数值门禁仍缺证据，2 表示输入或原生执行失败。若达不到门槛，解释观察到的原因，在预算内以新的输出目录细化网格或修正绑定。可疑方向、量级、约束或剩余工况仍要根据物理与用户目标检查。独立参考值仅由评测方在封存输出后比较。

## 从单一中面建立壳研究

端边拓扑与原 STEP 核对后，等厚单中面的横向自重固定端用 `shell-gravity`。指定边支承与单条直自由边均布总力可用 `shell-bending`，该请求给出模型指纹、中面、厚度、支承类型、受力及测区，使用第 1 静力步。支持 `read-level` 重开两种壳档位。边总力系列的 `check / seal / verify` 使用其自身的版本 1 封存记录，并要求批准模型和冻结请求。[薄壁 STEP 流程](thin-wall-step.md) · [壳自重](shell-gravity.md) · [壳边总力](shell-bending.md)

## 从工况到封存

下面的 `$tool` 为启动脚本的绝对路径，`$run` 为本次运行目录。原有的直接 `solve -InputFile <请求>` 入口继续可用。

```powershell
pwsh -File $tool -Action inspect -InputFile $part -OutputDirectory "$run/inspection"
pwsh -File $tool -Action plan -InputFile $caseSpec -InspectionFile "$run/inspection/inspection.json" -OutputDirectory "$run/plan"
pwsh -File $tool -Action solve -InputFile "$run/plan/plan.json" -OutputDirectory "$run/solve"
pwsh -File $tool -Action check -InputFile "$run/solve/summary.json"
pwsh -File $tool -Action seal -InputFile "$run/solve/summary.json" -RunDirectory $run -InputsFile "$run/plan/provenance.json" -OutputFile $newSeal
pwsh -File $tool -Action verify -InputFile $newSeal -RunDirectory $run -InputsFile $approvedInputs -ExpectedSha256 $recordedDigest
```

若重力研究还需要全模型峰值，执行 `sw-static.ps1 -Action read-level -InputFile <本档/level.json> -OutputDirectory <新目录>`。它校核模型与 CWR 的 SHA-256、重开研究的结果目录及网格计数，从同一静力步读回 URES（mm）、节点 von Mises（MPa）、峰值节点和全局位置（m），保存在 `fields.json`。各档峰值用相同口径比较。固支边缘的局部应力收敛与自由端位移收敛分别判定。

### OUT 与 CWR 交叉核验

```powershell
pwsh -File $tool -Action read-level -InputFile $levelRecord -OutputDirectory $readback -CheckSolverListing
```

新增的 `solver-listing.json` 适用于 `level.json` 或 `shell-result.json`。程序读取 `solver-logs` 下与 CWR 同名的英文 SI `.OUT`，核对单静力载荷工况、网格计数、全模型 URES 及实体节点 von Mises。允许偏差为半个打印末位加上 API 单精度舍入量。报告保存 OUT、档位记录、模型与 CWR 指纹，以及双方极值、节点和打印容差。数值相符而节点不同会单列。对于壳，OUT 的节点 von Mises 峰值保留为 `not_comparable`，两侧应力取 `shell-result.json` 中分别读回的结果。[壳面取值](shell-gravity.md)

证实网格或可比数值不一致时返回 3。缺少同名文件、格式不支持或只能部分比较时，分别写入 `not_recorded`、`unsupported_listing` 或 `partial`。读回命令仍能交付有效场值。该诊断用于核对结果通道，独立参考验收还需另有工况、测区与容差。新单实体求解会归档当前产生的 OUT、LOG 和 GSZ，同名 OUT 可随 `static_run_seal` 记入文件清单。

**工况输入。** 从委托、模型和随附资料取得已明确的条件，`source_ref` 记录出处，可选 `documents` 将资料角色映射到绝对路径。请求的分量、正负号和测量区域由工况给出。以下为格式示意，参数应取自当次工况。[结构化工况 schema](../native/contracts/plan-spec.schema.json) · [兼容原生请求的 schema](../native/contracts/solve-request.schema.json)

```json
{
  "source_ref": "试件工况表 / 支承、材料及测量",
  "material": {"name":"试件材料","young_modulus":{"value":70,"unit":"GPa"},"poisson":0.3,"density":{"value":2.7,"unit":"g/cm3"}},
  "fixed_face":{"axis":"X","at_mm":0}, "response_face":{"axis":"X","side":"max"},
  "gravity_m_s2":[0,0,-9.8], "component":"Z", "extreme":"min", "value_mode":"negative_magnitude",
  "mesh_mm":[4,3,2], "mesh_rel_tol":0.01, "balance_rel_tol":0.002
}
```

`plan` 核验所检查配置中的单实体、零研究和批准选区。在 `fixed_face` 和 `response_face` 下优先用 `face_ids`。轴向方式用 `side` 或全局坐标 `at_mm` 指定唯一极面，两者同时给出时须相符。新版检查记录使用 CAD 精确极点和平面点，旧记录使用已存包围盒。弹性模量支持 Pa、MPa、GPa，密度支持 kg/m3、g/cm3。`plan.json` 存求解字段，`provenance.json` 存工况、选区、输入及检查记录摘要。原生执行冻结对应计划与来源记录并将摘要写入 `summary.json`。工程许用值可以缺省。

**重放。** `check` 基于冻结请求重算自重、反力残差和相邻网格差，核对摘要与每份 `level.json`、模型、CWR 和已记录的来源指纹。新版逐档记录含输入、请求、工作模型与 CWR 的 SHA-256。旧记录能校核已保存的指纹。控制节点、坐标、带符号位移、端面节点数与反力均须与重开读数相同。输出含观察量、门槛来源、证据定位和停止原因。返回 0 为通过，3 为完成了计划但证据不足，2 为数据或执行错误。

**封存。** `seal` 从运行目录内取工件，默认检查文件为 `inspection/inspection.json`。清单放在该运行根的其他位置时，用 `-InspectionFile` 指定。计划路线将事先批准的 `provenance.json` 作为 `-InputsFile`，封存和验封均对照冻结的工况、选区和请求。输入文件重定位时按内容摘要验证。封存收录逐档模型、CWR、记录和可用日志，输出相对路径、长度、摘要、数值门禁和最终测量。投影方向随测量保存。`signed` 保留符号，`negative_magnitude` 对 min 取 `max(0,−q)`，`positive_magnitude` 对 max 取 `max(0,q)`。证据不足的完整运行也可封存，门禁状态随件交付。向评测方另行交付封存摘要。[封存件 schema](../native/contracts/run-seal.schema.json)

**批准的输入。** 可使用求解前保存的 `provenance.json`。重放历史运行时可以提交下列公开字段，提供者从求解前的记录取得指纹。外部输入使用显式允许的路径。验封对照交付时独立记录的摘要，逐项验文件并重建测量。完整运行目录可整体迁移后验封。封存与验封均不需要基准答案。

```json
{"inputs":{"model":{"path":"C:/job/input/part.sldprt","sha256":"<模型的 SHA-256>"},"brief":{"path":"C:/job/input/工况.docx","sha256":"<文档的 SHA-256>"}},"value_mode":"negative_magnitude"}
```

单一连通薄壁曲面承受横向自重时，用 `shell-gravity` 建立单档研究，或用 `shell_series.py` 执行分档并读回模型、CWR、位移和反力。所需输入、单位、端边识别和网格门槛见[单曲面体的悬臂自重研究](shell-gravity.md)。
