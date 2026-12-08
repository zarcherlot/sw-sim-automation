# 双对称薄壳屈曲复算

适用于保存的线弹性屈曲研究。平面支路使用平行全局 XY 的单一等厚、无偏置薄壳及直边 Tri3 或 Tri6 网格。整面约束 UZ、RX、RY。两条直切边分别垂直全局 X、Y，约束各自法向平移和另外两个转动分量。一个远离切边的顶点承受朝一个对称面施加的面内单轴力。核对实际选中的有符号力分量、作用点和两条切边的节点。曲面支路见[圆柱壳径向屈曲](#圆柱壳径向屈曲)。两种支路均使用温度无关的线弹性各向同性材料。

## 导出与重开

以关闭的、已核对摘要的零件为输入。导出在新的工作副本上沿用保存研究的壳质量，按 `mesh_scale` 缩放长度。导出请求写入 `model`、`model_sha256`、`study`、`configuration`、`mesh_scale`，可按有出处的基线给出 `nominal_mesh_mm`。记录模型、CWR、原生网格、壳材料与实际边界选区。`shell-buckling-export.json` 保存 CAD、CWR、定义和两个网格表的摘要。导出入口仅划网格。已有原生授权诊断时，保存实际 `RunAnalysis` 返回码和求解前后的 CWR 摘要。

```powershell
pwsh -NoProfile -File $tool -Action export-shell-buckling-mesh -InputFile $request -OutputDirectory $exportDir
pwsh -NoProfile -File $tool -Action reopen-shell-buckling-mesh -InputFile $reopenRequest -OutputDirectory $reopenDir
```

导出把模型和网格保存后生成 `reopen-request.json`，记录工作件、CWR、研究与连接表的摘要。用它在单独的命令进程里重开，同一时刻只打开一个工作副本。先核对文件、已激活研究、CWR 绑定及结果对象，再批量取节点和连接。原始连接行的第 4 至 6 个节点槽应同时有值或同时为空。实际 Tri6 对应 High 质量代码 1，实际 Tri3 对应 Draft 质量代码 0。保存研究名称可能与质量名称相反。质量诊断列可在重开时重算，摘要对比使用坐标和纯连接表。

出现 `0x80010105`、`0x80010108` 或 `0x800706BA` 时，保留原命令输出、`interop-failure.json` 和 `close.json`，并核查 SOLIDWORKS 可连接且 Simulation 已加载。已有保存文件及完整 `reopen-request.json` 时，在新进程和新目录重开原配对，核对模型、CWR 及连接表摘要。只有部分表时重新分阶段导出，或与此前独立核验的同一网格证据匹配。读取曲面壳时先在划网格前取 CAD 定义，按真实边界和连接表绑定网格节点。批量读取后只调用文档关闭所需的原生接口。

## 求解与物理核验

```powershell
python -X utf8 -B $solver solve $exportReceipt $reopenReceipt $resultDir --export-sha256 $exportSha --reopen-sha256 $reopenSha
python -X utf8 -B $solver compare $coarseResult $fineResult $sharedPoints $comparison
```

`$solver` 为 `scripts/shell_buckling.py`，需要 NumPy 和 SciPy。先用平面应力材料矩阵解小位移预载，再从有符号膜应力积分初应力刚度。求解 `(K + λ K_g) φ = 0` 并保存正、负分支的因子和残差。验封以正载荷方向的首个面内对称振型为测量对象。检查支承反力、合力、力矩和位移方向，实际将参考力加倍并重算几何刚度和因子。临界单点载荷为首因子乘原档有效力幅值。整面面外约束限定了独立模型的自由度。

振型对照文件为 `x_m,y_m` 两列，使用两档都覆盖的一组共同物理坐标。程序按各自三角形的形函数插值两个面内分量，核对材料、力、几何与镜像位置，再计算对振型符号不敏感的 MAC。前后网格采用相同的测量族及载荷口径，用细档作相邻差的分母。High 和 Draft 各自细化并保留。对有刚接角点的等截面框架，可用实测中心线和截面惯性矩另建刚架梁检查量级。

发布配对使用保存研究、正确的插值列和明确的力口径。四分之一模型重构全框时，按每个载荷的实际镜像区分单点力、同向一侧合力、相向两端的单端力和全框矢量和。分别保留模型的网格尺度与发布网格证据。发布未规定验收容差时，以 `indeterminate` 记录发布比较结论。

## 圆柱壳径向屈曲

适用于轴线平行全局 Z、整体受均布法向总力的四分之一圆柱中面。壳须等厚、居中，两条切边须有全局正交的镜像支承，另有一个顶点消除刚体轴向平移。以导出的圆柱轴线、两条同半径圆弧和两条轴向切边核对范围。宽度沿轴向，厚度沿径向。用活动壳材料、实际面选区及镜像的平移和转动分量核对输入。

```powershell
python -X utf8 -B $cylinderSolver $exportReceipt $reopenReceipt $ccx $resultDir --export-sha256 $exportSha --reopen-sha256 $reopenSha --ccx-sha256 $ccxSha --inward-direction-source $directionEvidence
```

`$cylinderSolver` 为 `scripts/cylindrical_shell_buckling.py`。在重开的原生 Tri3 或 Tri6 网格上以圆柱的弧长和轴向坐标积分形函数，沿初始内向径向施加一致的全局结点力。以原生静力 CWR 的带符号环向应力、径向位移和支承合力核实受压与参考力，`$directionEvidence` 记录相应出处。面牵引幅值为参考径向总力除以受载面积。临界线载荷为最低正因子乘参考径向总力，再除以实际受载中面弧长。全局矢量合力及其力矩用于平衡核验。结果使用 N、m、Pa。

用 CalculiX 2.23 的静力与屈曲步核对预载、反力和初应力刚度，保留 FRD 振型与 DAT 因子。投影到周向阶次及轴向宽度奇偶性，检查面内与轴向分支。加密时跟踪同一首模；用 `--force-multiplier 2` 可核对参考应力加倍、因子减半和临界线载荷一致。各网格档的原生 CWR 和独立结果分别登记。

固定初始径向采用零外载切线。对狭窄不可伸长圆环，双对称的首个椭圆化模态为 `n=2`。截面惯性矩为 `I=b t^3/12`，固定初始方向的线载荷为 `4EI/R^3`。若采用单位变形弧长上的恒定内法向压力，理想环计入压力的面积变分，极限为 `3EI/R^3`。原生预载验证初始方向与量级。原生屈曲外载切线须有额外的求解证据。有限轴宽、径向厚度、单元公式和发布网格尺度分别纳入差异分析。



## 圆柱层合壳端压

适用于保存的线弹性屈曲研究，单个居中圆柱壳面由高质量 Tri6 离散。一个开口圆弧端承受沿初始轴向的均布压缩总力。审核另一端、两侧和孔边的实际支承状态。复验覆盖各层采用同一温度无关的正交材料、壳厚沿面内恒定及无偏置的模型，在 CalculiX 2.23 逐层使用 S6 COMPOSITE。原生授权返回 22 时按[导出与重开](#导出与重开)的入口保留网格库、错误码和求解前后的摘要。

先冻结配置、研究、圆柱轴线和两端圆弧。分别读取加载使用的全局力方向与铺层使用的 CAD 零度切向。以轴上点、轴向、半径及一个带符号的面上切向样点识别环向或轴向参考。记录曲面 U/V、旋转零度、逐面旋转或镜像、壳法向及正角约定。逐面选项不可读时保存 API 返回，记录采用的默认与适用假设，并用 90° 切向对照量化参考轴的影响。确认壳的面序与层表自底向顶的顺序。

逐层记录角度和厚度，保留层的顺序及共同材料来源。原生壳的面外弹性常数缺项时，记录 CCX 三维正交律中每个补全参数的明确来源和敏感性。A/B/D 在平面应力下计算，用层界面位置积分，保留弯扭耦合项。对称堆叠的 B 应在数值精度内为零。转译输入使用已验证的层表。若以同件专用取证弥补原生 API，保留批准文件指纹、容器成员校验、已证实的布局版本及行宽范围，并用层数、总厚、材料和实际归档工作件交叉复验。布局未确认时停止自动解码。

使用重开节点表和六节点连接表。按实际边界拓扑绑定圆弧及支承，确认切出孔环完整、自由。`scripts/composite_s6.py prepare` 验证表摘要、圆柱半径、外向面序及两端圆弧长度。在各元自然坐标中心将已确认的带符号零度方向投影到曲面切平面，并在这个右手基底中为每层生成材料轴。沿原生二次边积分形函数和实际弧长，分配已测轴向总力。两端节点集写为 `LOADED` 与 `OPPOSITE`，其余节点集可由已审计的选区提供。程序输出 `model.inc`、`load.inc` 和 `transfer.json`。网格表用 m，输出 deck 用 mm、N、MPa、tonne。

请求 JSON 的字段如下。

| 字段 | 含义 |
| --- | --- |
| `mesh` | 重开收据的 `nodes`、`elements`、`nodes_sha256`、`elements_sha256`，以及 `element_slots: 6`。 |
| `cylinder` | `axis_point_m`、`axis_direction`、`radius_m`、`zero_reference_point_m`、`zero_reference_tangent`、`orientation_source`。 |
| `plies_bottom_to_top`、`ply_angle_sense`、`shell_offset` | 有序行内逐层给 `thickness_mm`、`angle_deg`。角度按已核实的外向法向取 +1 或 −1，此路由的偏置为 0。 |
| `engineering_constants` | `E1_Pa`、`E2_Pa`、`E3_Pa`，`nu12`、`nu13`、`nu23`，`G12_Pa`、`G13_Pa`、`G23_Pa`。 |
| `ply_source`、`material_source`、`through_thickness_source` | 各来源的可追溯说明。`density_kg_per_m3` 可选。 |
| `axial_load` | 以轴上点为原点给 `loaded_station_m`、`opposite_station_m`，以及 CAD `loaded_arc_length_m`、`opposite_arc_length_m`、带符号 `global_force_N` 和 `source`。 |
| `node_sets` | 可选，已审计的具名节点集，使用重开节点号。 |

```powershell
python -X utf8 -B $transfer prepare $reopenedMesh $caseSpec $resultDir
python -X utf8 -B $transfer check-scale $runA $runB $comparison --positive-modes $count --relative-tolerance $forceScaleTol
```

用已核对的平移和转动自由度写 `*BOUNDARY`。同一输入分别建立线性静力预载 deck 和比例屈曲 deck。后者用单个未启用 PERTURBATION 的 `*BUCKLE` 步，以同一参考力形成初应力刚度。屈曲 deck 在步外包含 `model.inc`，步内包含 `load.inc`。用 `*NODE PRINT` 取原网格中面位移和振型。DAT 的静力力表用于核对合力时，先分离施加载荷和支承反力。力矩闭合计入节点力臂和受限转动的偶矩。可用预载位移梯度的膜力重构复查模态几何刚度的符号。

`check-scale` 核对两个目录内的 `buckling.inp`、`buckling.dat`、`buckling.stdout` 及转译收据。它检查网格、截面、步定义与带符号结点力的比例，再将正因子按升序换成临界力，报告各阶 $\lambda P$ 相对差。空间细化时，把径向分量插值到共同圆柱弧长与轴向坐标，用 MAC 或近重根子空间匹配后报告每阶变化。达到批准的网格门槛后可将更细的原生网格仅作归档。发布只有阶次和数值时，按阶次比较相同物理量，形态对应须有发布振型证据。软件发布列与论文或试验列分别登记，工程裁决采用发布适用容差，容差缺项记为 `indeterminate`。
