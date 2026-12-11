# 实体 Tet10 的稳态导热、端面均温与辐射功率

对单个面连通实体，使用同一份重开网格和常数各向同性导热率。逐面指定不同的恒温、绝热、定系数对流或表面对环境辐射。各区用完整的原生节点号绑定，定温区的共享节点须同温。以定温或正对流换热锚定温场。内热源、接触热阻、材料温度曲线和时间步需要相应热模型。

## 几何与热边界

记录模型、配置、研究、CWR 的摘要及网格读取阶段。核实热研究的稳态选项、材料导热率、固定温度、对流系数与环境温标，比较建网和求解后的 CWR 与重开可用步数。返回授权错误时分别登记可重新取得的网格和原生场。[热研究的重开证据](transient-thermal.md)

从同一重开网格取得节点、Tet10 连通表和各 CAD 面的完整节点集，按真实边界和测区登记面积与节点。材料和换热系数用同一单位制转换。若用等截面解析解，按所选 CAD 量取截面积、周长与长度。

在热研究中用 `ICWMesh.GetNodes`、`GetElements` 取表，用 `GetEntityAt` 读取温度和对流对象的选面，再用 `GetNodeDataFromEntity` 取得这些面及测量端的节点号。用持久引用将热边界与同次枚举的 CAD 面配对。旧研究若在遍历网格后读取热选项时出现 RPC 异常，可先缓存选项与结果目录，再分次只读重开同一对已验摘要的模型与 CWR，核对两次读出的表。

## 独立求解

[实体热求解器](../scripts/steady_solid_thermal.py) 接受带标题的 CSV 与 JSON 请求。节点标题为 `id,x_m,y_m,z_m` 或对应的 `id,x_mm,y_mm,z_mm`。单元支持 `id,n1,...,n10` 和完整的 `id,raw_1,...,raw_15` 原生导出，后者的前十项是节点。角节点顺序保留，中边节点根据坐标配回物理边。所有外三角须恰好归属一个面组，公共边的节点可以属于相邻 CAD 面。

以下请求片段使用从实际研究读回的量。单面或面组的 `native_node_ids` 填并集，`cad_area_m2` 填相同区域的面积。

~~~python
faces = [
    dict(id="base", type="temperature", native_node_ids=base_ids, temperature_K=wall_K, cad_area_m2=base_area),
    dict(id="tip", type="insulated", native_node_ids=tip_ids, cad_area_m2=tip_area),
]
for name, node_ids, area in side_faces:
    faces.append(dict(id=name, type="convection", native_node_ids=node_ids, cad_area_m2=area,
                      h_W_m2K=film_coefficient, ambient_K=air_K))
request = dict(conductivity_W_mK=conductivity, faces=faces, average_face="tip",
               cad_volume_m3=volume, nodes_sha256=node_digest, elements_sha256=element_digest)
~~~

~~~powershell
python -B scripts/steady_solid_thermal.py nodes.csv elements.csv request.json --output result.json --fields temperature.csv --weights tip-weights.csv
~~~

程序用原生中边坐标计算体积与表面的等参 Jacobian。对流矩阵积分 \(hN_iN_j\)，环境项积分 \(hT_\infty N_i\)。`cad_relative_tolerance` 控制可选 CAD 面积与体积的几何核对，默认 \(10^{-6}\)。

`base_reaction_in_W` 沿用既有字段，表示所有定温区域输入实体的总功率。多区时另核对每区的独占节点热反力及共享行热反力，避免把同一节点重复计量。与各边界流出功率合计和自由节点残差交叉核对。一个节点同时在定温面和对流面时，`film_on_fixed_rows_W` 包含该定温行的对流贡献。对照其他软件的热反力表时先核实该贡献的口径。

## 温度场移交热应力

在 `read-thermal` 的批准请求提供 `solid_mesh_cwr` 和 `solid_mesh_cwr_sha256`。工具独立重开高质量单实体热网格，将 CAD 面的持久引用、面积及网格节点写入 `thermal-solid-mesh.json`，并输出 `nodes.csv` 和 `tet10.csv`。原生求解授权失败时，保留求解返回码、建网时和求解后的 CWR 指纹。原生网格可与独立计算的温度场一起使用，分别标明来源。

用同一网格运行上节的独立稳态求解并开启 `--fields`。热弹性移交使用 [thermoelastic_ccx.py](../scripts/thermoelastic_ccx.py)，请求字段如下。

| 字段 | 取值约定 |
| --- | --- |
| `mesh_manifest_sha256` | 原生热网格清单摘要。 |
| `temperature_receipt_sha256` 和 `temperature_sha256` | 稳态导热回执和实际输出的节点温度表摘要。两者通过回执的 `output_sha256.temperature` 配对。 |
| `thermal_request_sha256` | 批准的稳态导热请求文件摘要。须与导热回执的 `input_sha256.request` 一致。 |
| `young_Pa`、`poisson`、`expansion_per_K`、`zero_strain_temperature_K` | 线性各向同性材料和零应变温度。 |
| `fixtures` | 每条夹具给出清单中零基 `face_index`，及全局平移 `directions` 的子集，例如 `["X"]`。所有夹具均为零位移。 |

```powershell
python -B $thermalTransfer $nativeArchive $temperatureCsv $thermalReport $request $newRun $ccx --ccx-sha256 $approvedSolverSha
```

稳态导热回执固定实际生成的温度表、两份原生网格表和热工况请求。缺少输出摘要的旧回执需从批准的热工况重新生成。移交报告绑定原始 CWR、稳态温度、实际结构求解器、C3D10 输入和 FRD，核对输出温度与传入温度。用指定位置的带符号应力与位移检查膨胀，并对全身反力和原点力矩核对平衡。均匀升温控制件可用端面限轴向和两个横向对称面的解析解。非均匀场以及接触、温变或不可逆材料的等价性按相应工况单独验证。

同一 `face_index` 的多条夹具合并方向。`supporting_faces` 每个面只列一次，`force_N` 汇总该面独占的节点与方向，`exclusive_DOFs` 和 `shared_DOFs` 标明数量。相邻面共同约束的节点与方向计入 `shared_support_reactions`，每组列出涉及的 `face_indices`、去重后的 `DOFs` 和反力向量。将独占和共享的反力相加可得到所有约束自由度的反力。`net_reaction_N` 和 `net_reaction_moment_Nm` 仍按 FRD 全部节点的力和关于模型原点的力矩汇总。

## 装配热接触

`read-assembly-thermal-contact` 独立重开采用面面分布热阻和恒定定温边界的保存稳态研究。分布热阻以 m²·K/W 录入。请求给出绝对路径 `model` 和 `cwr`、对应的 `model_sha256`、`cwr_sha256` 以及 `study`、`configuration`、`component_sha256` 和 `component_instances`。组件与实例格式沿用[装配静力](saved-assembly-static.md#准备请求并运行)。

多界面请求增加 `interfaces` 数组。每条指定唯一 `name`、`source`、`target` 和 `resistance_m2_K_W`，两侧分别以 `component` 和 `face_id` 指定实例及批准持久面 ID。使用全局自由交互，各界面采用各自的面选区。执行器逐对核对原生选区、方向及热阻。旧单对请求可省略该数组。

```json
{
  "interfaces": [
    {
      "name": "upstream",
      "source": {"component": "Bar-1", "face_id": "<批准面 ID>"},
      "target": {"component": "Bar-2", "face_id": "<批准面 ID>"},
      "resistance_m2_K_W": 0.001
    }
  ]
}
```

```powershell
pwsh -NoProfile -File $native -Action read-assembly-thermal-contact -InputFile $approved -OutputDirectory $newRun -NativeWaitSeconds 120
```

用 `assembly-thermal-contact.json` 核对两侧持久选区、实际实例、面面积、全局坐标和法向、各自的网格节点编号、热物性及定温边界。用 `nodes.csv` 和 `tet10.csv` 复核网格，节点坐标以 mm 记录。求解许可与温度场可用性由求解回执、求解前后 CWR 摘要和实际场覆盖另行确认。授权码为 22 时，核对网格 CWR 与求解后 CWR 摘要相同，并核查保存研究重开的结果对象状态。

适用的独立复算使用同一网格、一实例一实体、常数各向同性导热率、绝热外表面及批准定温边界。两侧分别网格化，平面界面完整重合且法向相对。独立程序在相交的 Tri6 子区间上积分温差除以面热阻，并核对每一侧的面积和单元归属。

```powershell
python -X utf8 -B $thermalTool "$newRun/assembly-thermal-contact.json" $independentRun --archive-sha256 $verifiedArchiveSha
```

将 `$thermalTool` 指向 [assembly_thermal_contact.py](../scripts/assembly_thermal_contact.py)。结果归档同一原生 CAD、CWR 及网格摘要和独立温度场。界面功率按各自一侧流向对侧取正，定温功率以流入模型取正。复验每体和整个装配的热量收支，同时记录两档或多档网格差异。

对于共轴等截面、整端定温且侧壁绝热的串联控制，总热阻为各段的 \(L/(kA)\) 与各界面 \(R''/A\) 之和。共用热端和冷端定温条件的分流控制分别计算各支路功率及总和。每个界面检查温降 \(Q R''/A\)。变化的截面、铺展热流和其他换热条件需用适用的空间模型。

## 尖端取值与发布比对

### 表面对环境辐射与端部热流

从保存的辐射载荷读回作用面、辐射类型、环境温度及其单位、发射率与视角因子，核实它们为常数。对环境辐射使用 `type="radiation_to_ambient"`，并提交该面的 `ambient_K`、`emissivity` 和 `view_factor`。两系数各在 [0,1] 内。规定温度和环境温度以 K 输入，摄氏读数加 273.15。请求可用 `sigma_W_m2_K4` 登记有来源的 Stefan–Boltzmann 常数，默认值取自 `scipy.constants.Stefan_Boltzmann`。同一面组使用一种边界类型。封闭腔体的面间辐射需要相应的辐射交换模型。

在每个辐射 Tri6 面的 6×6 个 Duffy 高斯点插值绝对温度，积分 εFσ(T⁴−T∞⁴) 和一致切线 4εFσT³。输出按面区分射向该环境的功率、从该环境吸收的功率及两者之差 `radiation_net_out_W`。环境较热时净流出为负。`radiation_solver` 记录常数、Newton 迭代次数及自由节点残差限值。用基座热反力减去各面的带符号对流和净辐射功率检查全局收支。辐射面与定温面共享节点时，基座热反力包含 `radiation_on_fixed_rows_W`。

对每个面组，`area_mean_flux_global_W_m2` 为从相邻实体温度梯度算得的全局向量面积均值，`fourier_out_W` 为按外法向积分的带符号功率。核对出版物的空间轴、CAD 端点和两端外法向，再将热端流入取为负外流、冷端流出取为正外流。该单侧梯度读数可与定温反力和净辐射独立比对。在等截面、四侧绝热、整端定温且另一端均匀辐射的杆上，可由 kA(T热−T端)/L = εFσA(T端⁴−T环境⁴) 独立求端温和轴向场。若发布只注明“平均温度”，同时报告端面温度范围与面积均值，以判定权重对比较的影响。

### 端面温度权重

`--weights` 对整个选定外表面积分每个节点的二次形函数，输出 \(w_i=\int_A N_i\,dA\) 和 \(w_i/A\)。核对权重和等于网格面积，用同一节点号联接 `--fields`，计算 \(\sum_i w_iT_i/\sum_i w_i\)。保留全部节点和带符号权重。`node_mean_K`、节点范围以及 `area_standard_deviation_K` 有助于区分面积均温、节点算术均值和单点温度。

对等截面、绝热尖端翅片，可用 \(m^2=hP/(kA)\) 与 \(T_L=T_\infty+(T_b-T_\infty)/\cosh(mL)\) 核对一维近似，并记录横向 Biot 数 \(hA/(kP)\)。比较网格档位时用同一截面和取值方法。出版物只写“平均值”时记录权重与节点集合的证据范围，分别保留软件列和理论列。未给适用容差时报告描述性差值及不可判定的验收状态。

## 黑体面间功率复核

两分离实体外壁按漫射黑体交换时，先核实两个选面均在各自凸外表面，所有相互朝向的点对之间均无遮挡。另行核对研究是否还计入环境、反射或其他辐射面。下面的后处理只积分这两个面组之间的直接换热。若选面是凹腔，需另行处理遮挡与自视。

先用研究的选面接口确定辐射、定温和局部网格控制的各自面组。若旧研究只返回部分实体，可在已识别的同一研究存储流中按对象读取持久引用，逐条用模型扩展的 `GetObjectByPersistReference3` 解析。记录配置、部件实例、引用摘要、返回类型和错误码。将每个成功解析的面与 CAD 面积、几何参数及重开网格的完整节点集合对应。球面可用球心和半径区分内外壁。记录未解析的引用，并说明它对工况配对的影响。流布局、字节偏移和实例名随模型及版本核实。

在 [实体热求解器](../scripts/steady_solid_thermal.py) 的 `--black-pair-field` 模式传入同一网格的全节点温度 CSV，标题为 `id,T_K` 或 `id,temperature_K`。登记温度来自原生结果还是独立解，并保存节点、单元和温度表摘要。程序用各四面体的对角节点确定朝外法向，在原始 Tri6 几何上插值位置、法向和绝对温度。请求示例如下。

~~~python
request = dict(
    visibility="unoccluded_convex_exteriors",
    points_per_face=integration_points,
    surfaces=[
        dict(id="first", native_node_ids=first_face_ids, cad_area_m2=first_area),
        dict(id="second", native_node_ids=second_face_ids, cad_area_m2=second_area),
    ],
    nodes_sha256=node_digest,
    elements_sha256=element_digest,
    temperature_sha256=field_digest,
)
~~~

~~~powershell
python -B scripts/steady_solid_thermal.py nodes.csv elements.csv request.json --black-pair-field temperature.csv --output exchange.json
~~~

显式选择每个面 1、3 或 6 个积分点。在相同节点、选面和温度场上逐档记录 `net_out_W`、积分面积和方向视角因子的变化。提供 `cad_area_m2` 时，还可对照用 CAD 面积作分母的视角因子。功率以流出该实体为正，正反向发射功率之差给出净值。配对积分共用同一交换面积，两面的净值因此等量异号，两个面积与相应视角因子的乘积相等。可用独立的投影几何复核交换面积，用独立的定温反力复核实体热平衡。对照发布值时按该表格的取值工具、冷热对象和正负号确认方向，并把固定场积分变化与重新求解温度后的网格变化分别记录。
