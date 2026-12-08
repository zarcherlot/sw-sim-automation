# 平面薄壳的稳态导热复算

从已核对的原生壳网格独立求面内温度。适用于等厚平面 Tri3 或直边 Tri6、接缝节点连续的分割中面、常数各向同性或面内正交导热率、分面均匀体发热、顶点热功率，以及外直边定温、绝热、指定热流、对流或环境辐射。每个连通分量用定温或正对流系数锚定线性方程。各向同性温变导热率的定温或绝热边工况见下文。曲面、跨厚度传热、热接触、壳面换热、面间辐射和非单位辐射视角因子需要相应的独立模型。

## 证据和输入

1. 读回研究、配置、稳态选项、壳材料、壳厚和边界端点。正交材料用研究指定参考平面或坐标系的实际变换确定两个全局主轴。用原生选边和 CAD 端点核对系数、环境温度、单位和其余绝热边。辐射另核对发射率、单位视角因子和 Stefan–Boltzmann 常数。原生求解返回 22 时保留求解前后 CWR 摘要和重开步数。只有网格的 CWR 可提供几何离散证据。[热结果重开的证据口径](transient-thermal.md#保存研究与求解结果)
2. 导出重开网格的 id,x_m,y_m,z_m 节点表和 id,n1,... 连通表。用实际连接列核对插值阶次。保留导出文件、CWR、选边和研究定义的摘要。Tri6 中边节点按各自边中点配对。共享边应使用相同的中边节点号。
3. 用各外边的全局端点填写请求。一个定温条目选择多条边时，用同一组的 `segments` 保存每条 CAD 直边的端点。组级 `native_node_ids` 是重开后读取的整组选边节点并集，逐边节点可填在各段中。脚本检查每段连续覆盖与外边重叠，并核对提供的节点编号。`require_complete_boundary` 为真时要求覆盖全部外边。省略的外边按自然零流量处理。
4. 用原生定义或研究树核对热功率的施加模式。按条目模式对每个选面施加读回值，逐面用中面面积乘厚度得到等效体积。遇到总功率模式时，先核实逐面的分配，再填写各面的实际功率。API 的单一功率数值和选面个数无法独立确定施加模式。

示例中，省略的两条边为绝热边。未指定取样方式或边标识的探针使用唯一可定位的原生网格节点。

```json
{
  "thickness_m": 0.02,
  "conductivity_W_per_m_K": 20,
  "boundaries": [
    {"id": "warm", "ends_m": [[0, 0, 0], [0, 1, 0]], "temperature_C": 80},
    {"id": "cool", "ends_m": [[1, 0, 0], [1, 1, 0]], "temperature_C": 20}
  ],
  "probes": [{"id": "middle", "xyz_m": [0.5, 0.5, 0]}]
}
```

显式零热流边的 `temperature_C` 填 null。若相邻定温组在同一节点给出不同温度，每个 `corner_cases` 方案需用 `assignments_C` 明确赋值所有冲突节点，例如 `{"id":"warm_endpoint","assignments_C":{"64":80}}`。先核查原生节点覆盖和实际赋值。有可靠角点优先级时依其建模。优先级未知时用冷热端值和必要的中间值检查同一网格上测点的敏感性，并保存实际采用的端点值。连续题面规定的是各开边的温度，离散端点值影响邻近单元的插值。

一个定温条目下的边段统一使用条目温度。相交边段的共同节点在组内计一次，反力按定温条目归集。

~~~json
{
  "id": "cold_edges",
  "temperature_C": 0,
  "segments": [
    {"ends_m": [[0, 0, 0], [1, 0, 0]]},
    {"ends_m": [[1, 0, 0], [1, 1, 0]]}
  ]
}
~~~

有辐射边时可沿用摄氏定温输入，脚本在辐射方程中转换为 K。原生读数为 K 时，设置 temperature_unit 为 "K"，对应使用 temperature_K、assignments_K 和输出中的 K 字段。radiation_to_ambient 中的 ambient_temperature_K 始终用非负绝对温度。发射率范围为 [0, 1]，sigma_W_per_m2_K4 应取自经核对的工况。view_factor 可省略或设为 1。同一边不能同时施加定温和辐射，相邻边可以共用角点。

~~~json
{
  "temperature_unit": "K",
  "thickness_m": 0.02,
  "conductivity_W_per_m_K": 20,
  "boundaries": [
    {"id": "warm", "ends_m": [[0, 0, 0], [0, 1, 0]], "temperature_K": 500},
    {"id": "radiating", "ends_m": [[1, 0, 0], [1, 1, 0]],
     "radiation_to_ambient": {"ambient_temperature_K": 300, "emissivity": 0.8, "sigma_W_per_m2_K4": 5.67e-8}}
  ]
}
~~~

### 指定边热流与两种环境换热

在 `read-thermal-shell` 请求中设置 `"include_edge_nodes": true`，从已划网的研究读取每个选中 CAD 边的端点和 `native_node_ids`。一个载荷选中多条直边时，按 `segments` 分别传递端点和节点组。整组 `native_node_ids` 取各段的并集。每段长度及共用端点的形函数贡献仍逐段积分。重复选择同一网格边会报错。

在热流条目上核对 `Unit`、`HFValue`、`PerUnitLength2` 和 `ReverseDirection2`。已核实的 SI 面密度模式读回 `base_inward_heat_flux_W_per_m2`，反向标记已作用于其符号。确认曲线与恒温控制均未启用后，将该值填入选边的 `inward_heat_flux_W_per_m2`。正值表示输入。每个边段的功率等于热流密度乘实际段长和壳厚。单位长度模式需先依据原单位核实 W/m 的线强度，再按壳厚换算成面密度。

各自使用对流条目的 `BulkAmbientTemperature` 和 `Unit`、辐射条目的 `AmbientTemperature` 和 `Unit` 解读环境温度。`read-thermal-shell` 同时保留原读数和换算后的 `ambient_temperature_K`。例如对流读回 373.15 K、辐射读回 100 °C 时，两者均对应 373.15 K。对流请求的环境温度与全局 `temperature_unit` 同标，辐射请求固定使用 K，并单独核对发射率和视角系数。

对流边和辐射边相交时，各自在完整边上积分一次，共角节点通过各自的形函数进入两项边界残量。以 `edge_heat_flux` 的 `consistent_nodal_input_W` 核对输入分配。等厚直边 Tri6 两端各得该段输入的 1/6，中点得 2/3。含指定边热流时，以 `heat_balance.total_heat_imbalance_W` 核对输入、内部发热和定温反力之和减去两类环境散热的余量。

## 温度相关的各向同性导热率

对已保存的热壳研究，运行下列命令。请求给出闭合工作副本的绝对路径和摘要 `model`、`model_sha256`，以及 `study`、`configuration`。可用 `probe_points_m` 传入全局三维测点，读回它们在保存视图中的像素坐标。横坐标向屏幕右侧增大。

~~~powershell
pwsh -File scripts/sw-static.ps1 -Action read-thermal-shell -InputFile readback.json -OutputDirectory new-readback
~~~

读取 `thermal-shell.json` 中壳的材料模型、热导率温变标志和原始曲线。API 的 `GetTemperatureCurveForProperty` 返回点数以及依次排列的温度、属性值。保留标量系数及原始数组，再用同研究 SI 输入的 `ACTSET, TP`、`MPROP, KX` 和对应 `CURDEF,TEMP` 核对曲线的绑定、温标及实际导热率。摄氏值加 273.15 得到 K。基准系数为 1 时也应核对整条表。温度依赖系数或相对曲线须先换算成有单位的绝对导热率。

在稳态、单一各向同性材料、有定温锚定且给定边热流与分布热源均与温度无关时，向 `steady_shell_thermal.py` 的常规请求提供 `conductivity_table`。表的 `temperature_unit` 可为 `C` 或 `K`，`points` 每行为温度与 W/(m·K) 导热率。请求的外边温度仍按顶层 `temperature_unit` 读写。每个分段的两个端值均须为正，覆盖全部求得的温度。题面另给仿射公式时，可在它已核对的正导热区间取两端构造第二张表，用同一载荷和测点单列两次结果。

~~~json
{"conductivity_table":{"temperature_unit":"C","points":[[0,10],[50,18],[120,23]]}}
~~~

令 `U(T)=∫k(T)dT`。用壳厚组装 `−div(t grad U)=t q_v`，按曲线积分各个定温边界值。测点先按原生节点、边或单元形函数取 U，再逐段反演 T。定温反力和向外热流分别由势方程的残差和 `−t grad U` 得到。输出给出势的基准、连续单元上的势与温度范围，以及测点势差。常数、上升和下降的正导热段均可积分。表外的解需补证材料区间。

选中多个热源面时，用匹配已归档网格的原生 SI COSMOS FEM 输入积分每个面的热源。以下命令核对全局节点、单元连通与实际选面，再对每个面的 `HXEL` 强度乘单元面积。结合 CAD 面积和壳厚，核对每面总瓦数、体积热源和定温反力。当已重开网格的 FEM 导出返回 8 时，可在独立工作副本上按相同设置重划，立即导出 FEM，并核对导出网格与归档表的编号和坐标。

~~~powershell
python -B scripts/audit_shell_heat_input.py nodes.csv elements.csv thermal.geo request.json --output face-powers.json
~~~

发布表用“右端”或“左端”定位时，分别登记全局坐标、从定温端起算的距离、保存视图投影和各端的边界类型。缺少带坐标或边界标签的图时，把实际两端分别列出。数值接近程度可作为描述性差值，位置配对需要独立的几何依据。

## 正交材料、分面热源和探针

用 `orthotropic_conductivity` 提供 `principal_W_per_m_K` 的两个常数和顺序对应的 `axes_global` 方向，替代各向同性的 `conductivity_W_per_m_K`。两轴须在壳平面内且相互垂直。输出记录导热张量及它所用的平面基底。对流用 `convection_to_ambient`，其中 `h_W_per_m2_K` 为正值，环境温度键为 `ambient_temperature_C` 或 `ambient_temperature_K`，与请求的温标一致。

`heat_sources` 的每条记录使用从实际 CAD 选面绑定到本次重开网格的 `element_ids`。用 `area_m2` 和 `native_node_ids` 复核 CAD 面积与原生选面节点。单元在各热源选区间互不重叠，分割线可共享节点。用 `power_W` 给定整个选区的功率时，按网格体积均布并保持所给总量。用 `volumetric_power_W_per_m3` 给定强度时，按网格体积积分。已知 CAD 面积时一并记录 CAD 体积，面总功率工况回传相应的 CAD 等效体热源和实际组装所用的网格体热源。

将 `boundary_id` 写入探针可在指定直边按全局坐标定位。落在边段内的点用 Tri3 线性或 Tri6 二次边形函数插值，回传所在单元及边节点号。单元内测点填写 `"sampling": "element_shape"` 和 `xyz_m`。脚本在原网格平面内求重心坐标和温度，回传实际坐标、单元号、节点号和形函数权重。共边上使用相邻单元的连续温度，共边候选单元一并记录。评测坐标超出网格或壳平面时核对坐标系和 Z 位置。

题图以边上某端为原点时，先用实际 CAD 端点核对方向。在单条具名直边上可用 `{"id":"P","boundary_id":"outlet","distance_from_start_m":0.2}` 指定从 `ends_m[0]` 向 `ends_m[1]` 量取的米数。若题图从另一端起量，输入边长减去题图距离。输出保留 CAD 端点、请求全局坐标以及与网格取点的距离。默认优先读取几何容差内的唯一边节点。测点位于节点之间时，按所在边段的形函数取值。加上 `"sampling":"edge_shape"` 可在同一物理坐标单独重取边插值。用 `segment_node_ids` 顺序对应的 `shape_weights` 和节点温度复算该值。

~~~json
{
  "thickness_m": 0.02,
  "orthotropic_conductivity": {"principal_W_per_m_K": [10, 30], "axes_global": [[1, 0, 0], [0, 1, 0]]},
  "boundaries": [
    {"id": "outlet", "ends_m": [[1, 0, 0], [1, 1, 0]],
     "convection_to_ambient": {"h_W_per_m2_K": 12, "ambient_temperature_C": 20}},
    {"id": "bottom", "ends_m": [[0, 0, 0], [1, 0, 0]], "temperature_C": null}
  ],
  "heat_sources": [
    {"id": "face_a", "element_ids": [101, 102], "power_W": 2},
    {"id": "face_b", "element_ids": [103, 104], "volumetric_power_W_per_m3": 200}
  ],
  "probes": [
    {"id": "bottom_sample", "boundary_id": "bottom", "xyz_m": [0.37, 0, 0]},
    {"id": "interior_sample", "sampling": "element_shape", "xyz_m": [0.4, 0.3, 0]}
  ]
}
~~~

## 求解与校核

### 顶点热功率与分段对流

先确认热功率的实际选择类型。保存条目选择一个 CAD 顶点，重开选点也只返回一个三角形角节点时，将总功率一次加到该节点。用 `vertex_heat_sources` 保存 CAD 坐标、重开选中的节点号和带符号的瓦数。若读回有限面积或多个受载节点，按实际功率分摊建模。输出给出点源温度、邻接单元编号、邻域面积、最近节点距离和相邻角点边长。邻域面积描述网格尺度。

同一对流条目覆盖多条直边时，将系数和环境温度放在组上，逐个 `segments` 登记 CAD 端点及原生节点。共享端点在组级节点并集中计一次，每段按其实际长度乘厚度积分散热。逐段和顶边总量见场景的 `convection.boundaries`。核对 `vertex_source_net_W`、体热源、定温反力、对流和辐射的带符号总平衡。

~~~json
{
  "temperature_unit": "K",
  "vertex_heat_sources": [
    {"id":"cable","xyz_m":[1,0.75,0],"native_node_ids":[42],"power_W":12}
  ],
  "boundaries": [
    {"id":"top","convection_to_ambient":{"h_W_per_m2_K":6,"ambient_temperature_K":290},
     "segments":[{"ends_m":[[0,1,0],[1,1,0]]},{"ends_m":[[1,1,0],[2,1,0]]}]}
  ],
  "rectangular_point_reference": {"exclude_radius_m":0.2,"series_terms":40}
}
~~~

上述字段补入含材料、主轴和厚度的请求，坐标与节点号取自当前模型。可选的 `rectangular_point_reference` 适用于全局 XY 矩形、沿矩形边的导热主轴、单个内部点源、两侧及底边绝热、整条上边以相同系数向同一环境对流。脚本以余弦级数核对给定距离外的全部节点，解析求和对数奇异项，并报告级数倍增变化、最大与均方根温差、顶边均温。保留相同物理坐标的离缆探针；跨网格的节点统计应同时记节点数和排除半径。

在该二维模型中，给定正热功率的连续源点温度对数发散。比较缆点温度时登记壳厚、材料主轴、功率分摊、单元阶次、标称尺寸、邻域拓扑和实际节点间距。局部网格按相似比例细化时，温升增量的领先项是 \(Q\ln(h_1/h_2)/(2\pi t\sqrt{k_xk_y})\)。有限物理缆半径会改变源点口径。发布的理论列若未给出缆半径或离散约定，应注明该限制。

### 场值和热流输出

在技能目录运行。

```powershell
python -B scripts/steady_shell_thermal.py nodes.csv elements.csv request.json --output result.json --fields nodal-thermal.csv --source-weights source-weights.csv
```

脚本使用 NumPy 和 SciPy，以壳厚乘面内导热张量组装平面 Galerkin 刚度。厚度和坐标用 m，导热率用 W/(m·K)，温度默认用 °C。输出给出输入摘要、面积、选边覆盖、重合定温节点、逐方案温度和热反力。稳态方程无时间步和热容项。

`--source-weights` 可选，用于保存每个热源单元的节点号、\(\int N_i\,dV\) 和对应功率。匀强体热源在直边 Tri6 上的三个角节点积分为零，三个边中点各占单元体积的三分之一。Tri3 的三个角节点各占三分之一。逐单元和逐节点合计后核对总发热及定温反力。

定温节点热反力以进入板为正，跨边共享节点单列。核对送入和排出热量、全体自由节点及零热流边自由节点的残差。输出还给出单侧温度梯度计算的傅里叶边通量，以流出为正。该通量受局部插值和网格影响。整体守恒用节点反力与方程残差核对。

边对流按边段长度乘壳厚积分 \(h(T-T_\infty)\)，环境辐射在同一换热面积上积分 \(\varepsilon\sigma(T_K^4-T_{\infty,K}^4)\)。三点对流积分和六点辐射积分分别覆盖直边 Tri6 的 Robin 矩阵和辐射一致切线阶次。换热功率以流出为正，环境加热时可为负。单用辐射时读 `prescribed_minus_radiation_W`，有对流或体源时读 `generation_plus_prescribed_minus_ambient_W`。用各边积分面积、长度加权均温和自由节点残差复查。保留两档网格的同坐标探针和功率。对截面恒定、侧边绝热的单向导热条，可联立传导与端边换热方程做独立核验。

定温边与对流边共用节点时，每条对流边完整积分一次。各边的 `prescribed_node_rows` 单列共同节点号、形函数面积权重和一致 Robin 行。按 `coupled_node_ids` 将 `robin_row_W_per_K` 与节点温度相乘求和，减去同一温标的 `ambient_load_W`，即可复取该边在固定节点的对流贡献。二次边按“本端、远端、中点”排列时，端点行系数是 \(htL[4,-1,2]/30\)，其中 \(L\) 为当前网格边段长。完整定温反力已含该项，共享节点没有附加换热面积。用全部定温反力、体热源和各边完整换热功率核对总平衡。`convection_on_prescribed_nodes_W` 汇总定温行内的对流项，`prescribed_reaction_excluding_convection_W` 给出其余贡献。

平面各向同性导热中，两条完整直边在内角 \(\alpha\) 处有固定温差跳变时，各相邻边靠近角点的热量随截断尺度呈对数变化，系数为 \(k t \lvert\Delta T\rvert/\alpha\)。输出的 `corner_heat_flow` 标明受影响的定温组，离散反力和梯度通量应结合网格尺度及端点赋值说明。在连续模型上比较热量时，对冷、热边使用共同截断并计入截弧通量。对矩形，可用独立 Laplace 或 Poisson 傅里叶级数复核指定点和全边热量收支。

记录原生 CWR 温度场、重开网格独立温度场和题面解析解各自的来源。发布容差缺失时按不可判定记录，并报告可配对标量的描述性偏差。[独立参考配对](gates.md#独立参考配对)

发布表的末位用于对齐显示精度。按原列分别记录模拟值、理论值及适用口径。只有几何示意图时，在场比较中登记缺少温度图或温度表；计算场仍可用固定坐标和独立解复核。

发布图采用参数距离时，用 CAD 边端点、实际长度和方向换算到全局坐标。只有图像时保留曲线识别依据、刻度标定和像素精度。出版文字的边系数含糊时保留保存工况为主结果，另做反置等有证据的诊断并各自记录偏差和热平衡。
