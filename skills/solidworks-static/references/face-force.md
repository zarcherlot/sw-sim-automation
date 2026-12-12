# 实体均布面力研究与节点结果

单一实体、小位移、各向同性线弹性工况可用 `prepare-face-force` 固定一组面并在其余选定面施加逐面均布的全局总力，再用 `rerun` 复算。使用 `fixed_faces` 和 `loads[].face` 时，可从获准零件与配置的 `inspect` 清单传入 `{"face_id":"..."}`。通过几何匹配时沿用平面或圆柱面的筛选参数。STEP 经 `import-step` 后读取原生配置和几何。

## 准备工作副本

输入为 UTF-8 JSON。模型使用 SLDPRT 绝对路径和批准的 SHA-256。配置和研究名填写原名。每处面给出面积（mm²）和全局面积质心（mm）。执行器从裁剪后的面生成临时面体，按均匀面密度积分取得质心，并以原面的面积校核面体。每个面应唯一匹配，且各目标应绑定到不同的原生面。[面体质量属性接口](https://help.solidworks.com/2026/English/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.IBody2~GetMassProperties.html)

```json
{
  "model": "C:/job/input/block.sldprt",
  "model_sha256": "<approved SHA-256>",
  "configuration": "Default",
  "study": "Compression",
  "material": {"name": "Linear elastic alloy", "young_pa": 69000000000, "poisson": 0.33},
  "fixed_face": {"area_mm2": 300, "centroid_mm": [-20, 0, 0], "outward_normal": [-1, 0, 0]},
  "loaded_face": {"area_mm2": 300, "centroid_mm": [20, 0, 0], "outward_normal": [1, 0, 0]},
  "force_N": [-500, 0, 0],
  "mesh": {"order": 2, "max_mm": 3.5, "min_mm": 0.8}
}
```

`fixed_face` 接受单平面定义。`fixed_faces` 接受一个或多个带 `surface` 的目标，两字段互斥。平面目标取 `surface: "plane"`，其余字段和示例中的 `loaded_face` 相同。圆柱目标取 `surface: "cylinder"`，另给 `radius_mm`、单位 `axis_direction`、轴线上任一点 `axis_point_mm` 和布尔值 `concave`。轴向可取任一朝向。孔壁的外法向从材料指向孔轴，外圆柱的外法向背离轴。工具在裁剪面上取样确认凹凸。多个固定面写入同一个固定支承，反力按固定面节点并集汇总。

`centroid_tol_mm`、`area_tol_mm2`、`radius_tol_mm` 和 `axis_offset_tol_mm` 缺省均为 0.001。轴线位置比较取源轴线点到原生轴线的垂距。`direction_tol` 是单位向量差的容差，缺省为 `1e-6`。按源面定义的精度提供这些可选容差。导入若合并了边界区域，先依据源分界修复工作副本并核对几何体积、范围和恢复后的面。需要分别约束的相邻区域应能单独选取。

单平面法向加载用 `loaded_face` 与顶层 `force_N`。全局合力须与加载平面的单位外法向共线。原生法向面力以压入为正，拉出为负。提交后回读带符号数值、单位、分布和选面，用该数值乘以负的外法向恢复全局载荷。

保存零件研究的 `definition.json` 中，`normal_face_base_force_N_global` 给出单个已启用平面上的均布法向基值，单位 N。回读同时保留 `direction_raw`、原生带符号标量和选面。`direction_raw` 只用于确认法向轴共线，正负号由原生标量和实体外法向确定。时变载荷以该基值乘保存的曲线乘数。空字段表示当前选区、量纲或法向轴证据不足以使用这项复取。

核对装配体的法向力时，先确定选面法向和原生方向数组各自所属坐标系。将组件局部法向按实测的组件到装配变换转为装配全局方向。质心位置还需计入平移。再将带符号基值和外法向组合，并用相同选面、单位及带符号标量的线弹性对照核查全局支反力。此对照用于确认方向和基值。

任意全局方向或多面加载使用 `loads`，与 `loaded_face` 和顶层 `force_N` 互斥。每项的 `face` 使用与 `fixed_faces` 相同的带类型面定义。每项的 `force_N` 为该面承受的 `[Fx, Fy, Fz]` 总力，单位 N。下例给出一个平面载荷条目，可在数组内并列其他独立面。

```json
{
  "loads": [
    {"face": {"surface": "plane", "area_mm2": 300, "centroid_mm": [20, 0, 0], "outward_normal": [1, 0, 0]},
     "force_N": [-500, 120, 0]}
  ]
}
```

执行器核对原生全局 XY 基准面的变换，以每面一个方向力特征写入带符号的全局分量，回读选面、基准、单位、分布和力矩开关。等效面牵引是 `F/A`，在曲面上也保持全局方向。若发布的逐面力与摘要合力仅有输入精度内的舍入差，保留两组数值和分量差，逐面施加给定值，并按实际施加值核算平衡。超出输入精度时先查明哪个条件具有约束力。

材料使用 `young_pa` 和 `poisson`。`density_kg_m3` 可在来源明确时给出，此研究为无重力工况。省略时材料卡可显示原生默认密度值。

`mesh.order` 取 1 或 2，对应 SOLIDWORKS 的四节点或十节点四面体。上、下限是曲率网格器的名义控制值。曲率模式下，`CreateMesh` 的两个长度参数是最大、最小值。适配器统一用 m 提交，读取网格设置后换算为 mm 并核对。

```powershell
pwsh -File $tool -Action prepare-face-force -InputFile $request -OutputDirectory $preparedDir
```

`face-matches.json` 记录匹配面的实测几何和持久引用，圆柱面另记录法向抽样点。`loads` 方式的匹配记录包含逐面的 `loaded_faces`。`definition.json` 记录材料、夹具、载荷及小位移选项。`prepared.json` 记录已保存副本和网格设置。用其中的 `model`、`model_sha256`、`study` 和 `configuration` 建立 `rerun` 请求，在新的目录中求解并核对保存的工况。[复算及验封](runtime.md#复算保存的研究)

## 重开实体节点结果

`read-solid-fields` 的请求包含 `model`、`model_sha256`、`cwr`、`cwr_sha256`、`study` 和 `configuration`。模型与 CWR 用绝对路径，摘要可取自已验封的工件清单。执行器重开小位移实体静力研究，核对结果目录和对应 CWR 的路径。

```powershell
pwsh -File $tool -Action read-solid-fields -InputFile $readbackRequest -OutputDirectory $readbackDir
```

`fields.json` 给出全模型第 1 步的 URES（mm）、节点 von Mises、最大主应力和节点最大剪应力（MPa），附控制节点和模型全局坐标（m）。节点最大剪应力取原生应力强度 INT 的一半，`INT = P1 − P3`，两主应力来自同一节点。把原生的节点应力恢复约定同用途要求或参考输出配对。用位移分量另行重算模量时，为两个 API 返回通道的单精度舍入留出相称的比较窗口。

`fixed_face_node_reactions` 以网格节点号合并固定面选区，按全局坐标求反力（N）和关于全局原点的反力矩（N·m）。读取缺少的节点会记录失败原因。将该选区与实际支承集核对。有其他支承类型时，把对应反力一同计入力和力矩平衡。另用固定面节点位移核查约束参与性。

需要核验全场模量和固定面位移时，在请求中指定 `check_nodal_displacements: true`。`displacement-audit.json` 给出按 XYZ 分量重算的最大模量、原生峰值节点的分量及固定面节点上的最大模量，单位为 mm。执行器核对完整节点数，以 API 单精度舍入窗口比较两种峰值读数。固定面的数值容差由本次分析约定给出。

## 截面带符号应力

在 `read-solid-fields` 请求中加入 `"stress_components": ["SX"]`。支持全局分量 `SX`、`SY`、`SZ`、`TXY`、`TXZ`、`TYZ`。执行器从已核对指纹的 CWR 读取静力第 1 步的原生节点应力。它按节点号匹配网格坐标，并以原生极值接口复核各分量的最小值、最大值及对应节点读数。`stress-components.json` 记录 CWR 指纹、分量极值和表格指纹，`stress-components.csv` 给出节点号、全局坐标（m）和带符号应力（MPa）。

按 CAD 和工况定位截面、受拉侧、受压侧及宽度位置。取同一几何截面上的两侧读数。需要插值时，在同一条经几何确认的取样线上使用夹住目标位置的节点，记录节点号、坐标、应力与权重。若节点覆盖不足，保留缺证原因，或用可验证连通关系的插值补证。宽度位置未明确时，记录选用位置，并用两侧边缘或整条截线复核取样敏感性。

比较截面最大弯曲应力时，按参考的取样范围取规定分量的最大绝对值，并记录控制侧。若还需对照理论的反对称弯曲幅值，保留同截面对应拉压两点的应力半差 `(σ拉 − σ压)/2`。两点应力半和可量化截面取样值相对该幅值的偏移。由发布资料和实测记录核对参考统计方式和容差。[配对和裁决](gates.md#独立参考配对)

## 圆柱坐标的节点应力

按 CAD 参考轴和目标层面的几何交点定位节点。优先用同一研究和配置里的轴上两点。坐标轴只给出参考方向时，另核对轴的位置。若发布只给径向距离和近似全局坐标，记录选定层面，保留其他合理层面的读数，注明出版层面和平均设置的证据范围。细化前后在相同轴向位置与半径上比较。必要时用核实过的边或面连通和节点权重恢复目标位置，同时保留原节点值。

从全局节点张量读取六个带符号分量。离线工具 [cylindrical_stress_probes.py](../scripts/cylindrical_stress_probes.py) 接收同一张带指纹的原生 CSV，用轴上两点和节点的实测坐标构成外向径向和右手切向。分别计算 \(\boldsymbol e_r^\mathsf{T}\sigma\boldsymbol e_r\) 与 \(\boldsymbol e_\theta^\mathsf{T}\sigma\boldsymbol e_\theta\)。轴上的径向和切向基底未定义。报告保留目标和实际三维坐标、节点号、半径、沿轴坐标、位置偏差及调用方提供的节点平均口径。

请求示例

~~~json
{
  "stress_csv": {
    "path": "stress-components.csv",
    "sha256": "<记录的 CSV SHA-256>",
    "recovery": {"step": 1, "value_location": "nodal", "midside_averaging": false}
  },
  "axis_points_m": [[0, 0, 0], [0, 0, 0.1]],
  "axis_tolerance_m": 1e-8,
  "unit": "psi",
  "probes": [
    {"key": "upper", "target_xyz_m": [0.03, 0.04, 0.02], "max_distance_m": 1e-6}
  ]
}
~~~

~~~powershell
python -B "<技能目录>/scripts/cylindrical_stress_probes.py" "<运行目录>/probe-request.json" --output "<运行目录>/probe-results.json"
~~~

坐标和位置容差以 m 表示。CSV 使用 `node,x_m,y_m,z_m,SX_MPa,SY_MPa,SZ_MPa,TXY_MPa,TXZ_MPa,TYZ_MPa` 列。输出单位可选 MPa 或 psi。每个取样在三维位置容差内须有唯一节点。若有重合节点，可填写按实体归属核实的 `node_id`，工具仍检查该节点到目标的三维距离。`recovery` 保存实际已知的节点平均信息。缺失设置时记录未知。

对保存为混合类型的研究，核对实体、壳、梁的定义和实际建网单元。即使几何上留有中面，也要以选区、厚度、材料和实际网格判断壳是否参与。若为复算在副本中隔离附带曲面，复查实体、载荷和约束。分开记录活动会话导出的 CWR 节点场、关模后的 CWR 与网格绑定、以及重开时的结果对象状态。独立求解结果附其网格和边界来源。锚点和层面配对不完整或发布无适用容差时，报告描述性偏差和取值边界。[配对和裁决](gates.md#独立参考配对)

## 坐标平面的位移均值

在 `read-solid-fields` 请求中设置 `"export_displacement_mesh": true`，对已保存的十节点四面体小位移实体研究只读导出第 1 步。此选项启用全场位移核对。`displacement-mesh.json` 记录步号、网格计数和 `nodes.csv`、`tet10.csv`、`displacements.csv` 的 SHA-256。节点坐标和全局位移分量均以 mm 表示，网格和场值按节点号关联。

对完整的外表面坐标平面，指定平面轴、坐标和几何容差，再选 `ux`、`uy`、`uz` 或对应的负分量。例中取 `z = 189 mm` 平面上的 `-uz`，并用独立 CAD 面积核对网格选区。

```powershell
python -B "$skill/scripts/planar_displacement.py" $readbackDir --plane-axis z --at-mm 189 --component=-uz --tolerance-mm 0.0002 --cad-area-mm2 5032 --output $newAverageJson
```

脚本从 Tet10 连通表识别外表面的六节点三角形，并核对平面节点覆盖。面积均值对二次位移插值与面积雅可比做六点积分。节点均值对平面上唯一节点等权平均，包含边中节点。两种读数可随网格变化，报告选区面积、节点数、取值分量及重开导出清单的指纹。配对参考时，核对其节点采样范围或积分口径。共面的多个外表面区域会合并取值。若要求单独选区，需有与该区域对应的面或边界标识。

### 平面端截面的小转角

完整平面端截面由直边 Tet10 覆盖时，可在同一次调用中加 `--fit-rotation`。先核对选区面积、节点覆盖、边中点及其坐标容差。脚本以面积质心为原点，对截面法向位移作面积加权线性拟合，同时保留 `--component` 指定的位移均值。

```powershell
python -B "$skill/scripts/planar_displacement.py" $readbackDir --plane-axis z --at-mm $tipZ --component=ux --tolerance-mm $coordTol --cad-area-mm2 $endArea --fit-rotation --output $newRotationJson
```

在全局 Z 截面上，拟合 `u_z = c + theta_x Δy - theta_y Δx`，按全局右手系报告有符号转角（rad）、形心位置和法向拟合残差（mm）。法向轴的转角记为 `null`。用同一选区与符号核对各档网格。中心线斜率须另按沿轴的横向位移变化取得。配对实体发布值前，核对发布是否给出该项以及同一转角定义。

## 从重开研究核算平衡

在 `read-solid-fields` 请求中设置 `"check_face_force_equilibrium": true`。适用于单一实体的小位移静力研究，全部支承为固定面，外载为逐面均布的平面法向力，或以全局 XY 基准定义在平面、圆柱面上的全局矢量力。执行器遇到抑制特征、额外载荷、其他支承或接触时返回诊断。此时应按完整边界账目核算平衡。

`face-force-equilibrium.json` 从保存的研究读回逐面力和裁剪面的面积质心。以全局原点为力矩参考点，分别汇总各面 `r × F` 和固定节点反力矩。文件保存逐面记录、作用合力与力矩、固定面节点并集的反力，以及力与力矩的闭合残差向量和模量。按分析约定比较残差，合力接近零时采用有量纲阈值或预先约定的载荷尺度。可以同时启用 `check_nodal_displacements` 检查全模型 URES 和固定节点位移。[有效性门禁](gates.md#怎样判定数值可信)

## 同一位移场的节点应力取值

已取得单一均质、各向同性线弹性体的 Tet10 位移时，可固定网格、材料和位移，对比先平均应力张量再求 von Mises、先求 von Mises 再平均、未平均单元节点峰值和只取角点的全域峰值。工具读入毫米制 NPZ 的 `points`、`cells` 和 `displacement`。连通表依 meshio 的 Tet10 顺序使用零基点行号，位移三列依全局 XYZ 排列。

```powershell
python -B "$skill/scripts/tet10_stress_sampling.py" $fieldNpz --young-mpa $youngMPa --poisson $poisson --output $newAuditJson
```

工具在每个实际二次单元的十个节点用等参映射求位移梯度，并在这十点和重心检查 Jacobian 方向。报告保存源场摘要、每种峰值及坐标。结果可量化该离散场对平均先后和取点范围的敏感性。跨软件归因还需核对原生场恢复、网格和位置配对。[独立参考配对](gates.md#独立参考配对)

### 原生 Tet10 的 Jacobian 复核

当独立应力恢复因 Jacobian 停止时，对 `read-solid-fields` 导出的原始 `nodes.csv` 和 `tet10.csv` 执行下列命令。工具以弦中点的几何关系和全局边的唯一中节点映射核对连通顺序，再按角点自身的方向计算十个节点、重心和四点积分规则处的 Jacobian。坐标与以 m 表示的单精度网格一致时，报告半 ULP 记录误差对负值符号的上界。

```powershell
python -B "$skill/scripts/audit_tet10_jacobians.py" $readbackDir --output $newJacobianJson
```

退出码 3 表示至少一个所测点的 Jacobian 非正。按报告中的原生单元 ID 与质心坐标定位，核对采样点和该单元到控制点的距离。采样结果描述导出坐标的等参映射，SOLIDWORKS 求解时的积分与网格质量判据须从原生证据另行确认。

### Gmsh 曲边实体网格复核

用实际求解的毫米制 Tet10 MSH 复查应力峰相邻单元。工具从已写出的网格重读 Gmsh 的 `minSJ` 和 `minSICN`，并保存最差单元、指定节点的邻接单元、弦中点偏移和等参积分体积。用原始网格节点标签传入 `--node-tag`。网格正 Jacobian 和低形状质量可同时出现，先定位热点邻接单元，再结合峰值位置和细化结果判断。

```powershell
python -B "$skill/scripts/audit_gmsh_tet10.py" $meshMsh --step-mm $sourceStep --pair-surface load_bore=12,20 --node-tag $peakNode --output $newAuditJson
```

按已有几何配对提供同一坐标系的 STEP、物理表面名及其 OpenCASCADE 面标签。工具对照曲边 Tri6 积分面积与 CAD 裁剪面积，并给出单实体体积差。若工况已有 Gmsh scaled Jacobian 下限，可用 `--min-sj` 指定，违反时保留报告并返回 3。面积、体积与 Jacobian 诊断各用对应证据和工况限值裁决，峰值收敛仍按实测网格序列判断。

## 网格协议取证

验封后，从生成参考值的工程或网格文件核对实际单元。对于 UNV 文件或包含 UNV 的工程归档，可检查节点数据集 2411 和单元数据集 2412。选择与求解或结果对应的网格成员。输出包括实际连接数的单元分布，以及按四节点／十节点区分的四面体阶次。坐标范围按文件所存数值输出，比较几何时按来源约定核对单位。

```powershell
python "$skill/scripts/unv_mesh_inventory.py" $meshFile
python "$skill/scripts/unv_mesh_inventory.py" $projectArchive --member $meshMember
```

当参考值依赖具体网格协议时，把任务文本、保存的选项和实际单元作为配对证据。对枚举属性先解析名称，再用单元连接数核实。比较应力时同时记录控制位置，必要时对照参考与原生的节点应力恢复方式。[参考配对门禁](gates.md)

### CalculiX 静力源档

先确认参与生成发布值的 INP 和 FRD。对单步小位移、各向同性四面体、零位移约束和显式全局节点力，以下脚本读取源单元连接、实际角点边长、约束自由度、各组节点力的合力及关于原点的力矩。提供长格式 ASCII FRD 时，脚本核对节点坐标和完整度，从唯一保存的 `DISP` 的三个分量重算全模型峰值，另读控制节点和约束分量。长度、力单位来自源档的工况说明。FreeCAD 的选区注释可用来分组，随后按可核对的几何确认选区归属。保存档案及脚本输出的指纹。[源档读取工具](../scripts/ccx_static_evidence.py)

```powershell
python "$skill/scripts/ccx_static_evidence.py" $inp --frd $frd --length-unit $lengthUnit --force-unit $forceUnit --output $newAudit
```

若要核对平衡，在 `*NODE FILE` 请求 `U,RF`，使用长格式 ASCII FRD。给 `--check-equilibrium` 两个按工况约定的绝对容差，依次为 N 和 N·m。工具核对执行 INP 与 FRD 的节点、四面体连接及步末同一增量的 `DISP` 和 `FORC`。在受约束自由度从 `FORC` 扣除同处的 `CLOAD` 得到带符号反力。在自由自由度核对 `FORC` 与施加的节点力一致。报告包含总力、关于模型原点的总力矩及二者的平衡残差。退出码 2 表示证据缺失、不一致，或请求的平衡或选面门槛失败。能形成数值残差时仍保存报告。

```powershell
python -B "$skill/scripts/ccx_static_evidence.py" $inp --frd $frd `
    --length-unit $lengthUnit --force-unit $forceUnit --check-equilibrium 0.01 0.0002 --output $newAudit
```

此入口覆盖 C3D4 和 C3D10 的静力节点力工况。体力、非零位移边界、接触传力、材料非线性及岩土耦合需使用适用的物理模型和独立取证入口。[边界、平衡与接触门槛](gates.md#怎样判定数值可信)

相邻受力面可能在同一节点、同一自由度各写一条 `*CLOAD`。单步全局节点力按条目叠加，总账按节点和自由度汇总，逐面账保留各组原始贡献。源档的组名是归属线索，几何与外表面连接用于确认归属。[CalculiX `*CLOAD` 手册](https://web.mit.edu/calculix_v2.7/CalculiX/ccx_2.7/doc/ccx/node172.html)

对 C3D10 单平面均布牵引，角点的等效节点力可能为零，源档也可能省略这些零值。遇到仅凭非零角点判定载荷区不匹配时，核对外边界六节点面片的完整连接、全部受力边中点和固定面节点。以下选项用候选 `faces.json` 的平面和范围定位面片，并以每个二次面片四个线性子三角形的总面积重算三处边中点的权重。

```powershell
python "$skill/scripts/ccx_static_evidence.py" $inp --frd $frd --length-unit $lengthUnit --force-unit $forceUnit --face-table $faceTable --loaded-plane $loadFace --fixed-plane $supportFaceA --fixed-plane $supportFaceB --output $newAudit
```

按实际固定面数量提供 `--fixed-plane`。结合 `planar_traction_pairing` 核对节点覆盖、权重误差、网格面积和裁剪面是否唯一，另按批准工况核对合力及力矩。该权重适用于相应的平面载荷生成方式。载荷区归属或载荷分布仍不明确时，保留不可判定并记录缺项。

对带选区注释的 FreeCAD C3D10 源档，可用 `--fixed-face` 和 `--loaded-face` 重复指定平面或圆柱面。脚本用六节点外表面片、裁剪范围、固定节点并集和逐组边中点权重验证一对一归属。允许选区共边，重叠面片或未唯一匹配的载荷组需要进一步取证。核对 `grouped_traction_pairing` 中的网格面积、逐组权重、合力和力矩，再与批准工况比较。

```powershell
python "$skill/scripts/ccx_static_evidence.py" $inp --frd $frd --length-unit $lengthUnit --force-unit $forceUnit --face-table $faceTable --fixed-face $supportFace --loaded-face $loadFaceA --loaded-face $loadFaceB --output $newAudit
```

要量化峰值节点换位的影响，用另一求解器峰值的模型全局坐标（mm）调用 `--sample-point-mm=X,Y,Z`，用 `--sample-tolerance-mm` 给出与坐标精度相称的距离容差。可重复指定采样点。报告记录最近节点和距离，并在容差内只有一个节点时给出位移分量与合位移。用同坐标位移差、全场峰值差和各自网格序列分别判断峰值选点的影响和离散化敏感性。

要估计节点力分布对峰值的影响，在验封后的诊断目录中，先按源网格、材料、约束和节点力重放，核对保存的位移场。再固定这套刚度矩阵和网格，逐个载荷区保持原合力，把均布矢量牵引积分成等效节点力并复算。对比两个峰值、节点位置和外力矩。若需要检查发布逐面力的舍入，再单独替换各面的力值。源网格上的对照量化了载荷表示的影响，各网格序列另提供离散化敏感性。不同网格器的标称尺寸、实际单元和节点采样需分别记录。

## Tet10 面力判据

对每个支承和受载区域，在经批准的网格版本中固定 CAD 修剪区所属的完整外表面列表 `trim_facets`，每片依次给出三个角点与三条边上的中点 `[a,b,c,ab,bc,ca]`。必须来自独立的面归属记录，不能从待验算的节点载荷反推。指定面积相对预算 `area_relative_tolerance`。受载区域还须指定 `force_N`、`moment_about_model_origin_Nm` 两个三维向量及 `force_tolerance_N`、`moment_tolerance_Nm` 两个非负绝对预算。按全局模型原点计算力矩，记录权重、几何、合力与力矩四类检查。缺失预算或修剪面归属时，权重可单独复核，物理匹配不得判为通过。
