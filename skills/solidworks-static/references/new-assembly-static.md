# 从批准 CAD 新建粘结装配静力研究

当前入口覆盖小位移、纯实体 Tet10 和同一线弹性各向同性材料。固定夹具约束所选面的三个平移自由度。可在多个面上分别施加均匀总力，方向为装配全局 XYZ。全局相互作用为自由，逐对指定参与的粘结面。各几何、网格级别和工程容差按请求登记。

## 取得原始装配选区

模型使用绝对 SLDASM 路径。组件字典以模型目录下的相对路径为键，值为各文件的 SHA-256。将 `model`、`model_sha256`、`configuration` 和 `component_sha256` 交给 `inspect-assembly-cad`。关闭同名装配及组件文档，再运行原生入口。

```powershell
pwsh -NoProfile -File $tool -Action inspect-assembly-cad -InputFile $inventoryRequest -OutputDirectory $inventory -NativeWaitSeconds 120
```

`assembly-cad.json` 保存原生研究清单、组件实例、配置、变换、依赖和各实例实体面的 ID。平面质心用 m，面积用 m²，坐标和法向取装配全局系。先核对支承、载荷和粘结两侧的几何与归属。

## 提交新研究

沿用[装配复算请求](saved-assembly-static.md#准备请求并运行)的 CAD、组件、网格和力矩平衡字段。新研究名称在批准装配中须可用。测区均指定 `selection_source: "cad_face"`，并填写实例及面 ID。增加 `create` 对象，形式如下。

```json
{
  "material": {"name": "Elastic qualification", "young_pa": 200000000000, "poisson": 0.3, "density_kg_m3": 7850},
  "fixed_faces": [{"component": "Base-1", "face_id": "<support ID>"}],
  "face_forces": [{"face": {"component": "Arm-1", "face_id": "<loaded ID>"}, "force_N": [2000, 0, 0]}],
  "bonded_pairs": [
    {"source": {"component": "Base-1", "face_id": "<base interface ID>"},
     "target": {"component": "Arm-1", "face_id": "<arm interface ID>"}}
  ]
}
```

```powershell
pwsh -NoProfile -File $tool -Action create-assembly-static -InputFile $approved -OutputDirectory $run -NativeWaitSeconds 120
```

执行器检查批准的 CAD 中目标研究名称、持久选区和组件实例，复制并重绑引用。保存新研究并关模后复读实际材料、选区、相互作用、单位、分量开关与合力。在同一复制包内独立加载研究进行划网和求解。每个网格倍率使用新的目录。检查 `mesh.json` 的实际长度和计数以及 `solver.json` 的原生返回码与 CWR 指纹。

## 扩展夹具与载荷

各项可与均布矢量面力组合。所有面字段沿用实例和持久面 ID。没有相应条目时，`fixed_faces`、`face_forces` 和 `bonded_pairs` 可使用空数组。提供可建立静力平衡的外部支承和至少一项载荷或非零强制位移。

| `create` 可选字段 | 输入约定 |
| --- | --- |
| `pressure_loads` | 每项包含 `face` 和 `pressure_Pa`。作用于一个平面。正值向内，负值向外。 |
| `gravity_m_s2` | 整装配重力 `[gx,gy,gz]`。每个实例须有一个实体并保存材料密度。 |
| `prescribed_displacements` | 每项包含 `face` 和 `translation_mm`。XYZ 分量使用有符号 mm。数值 0 约束该分量，`null` 释放该分量。 |
| `elastic_supports` | 每项包含一个平面 `face`，以及总法向与切向刚度 `normal_N_m`、`shear_N_m`。 |
| `remote_loads` | 每项包含一个 `face`、全局作用点 `location_m`、力 `force_N` 和力偶 `moment_Nm`，各向量依 XYZ 排列。使用直接远程载荷。 |

重开时用支承节点并集核算反力和反力矩。调取按夹具列出的带符号反力来检验强制位移和弹性支承。验证远程载荷时，把作用点产生的力臂矩和输入力偶都换算到装配原点。

## 单个无穿透接触对

用 `create.no_penetration_pair` 指定 `source`、`target` 以及 `friction_coefficient`。两侧各绑定不同实例上的一个平面。无摩擦验证使用系数 0。夹具和载荷须使各接触状态下的模型具有所需的静力约束。实际保存的面面接触设置、间隙字段和实例归属见 `reopened/definition-reopened.json`。

`contact-result.json` 读回第 1 步的接触合力，按装配全局 XYZ 记录两侧原生返回码并核对作用与反作用。对照本件的初始间隙、载荷方向和位移证明所需接触状态。此项实机资格由同轴受压、接触面初始贴合的双实体工况给出。

在有摩擦工况中，指定 0 到 1 的系数，重开同时读回两侧法向力和摩擦力。核对实际切向位移差、法向合力、切向力的符号及大小。双矩形实体的验证使用相同法向压力和两档网格，在进入整体滑移后与 `μ × 法向合力` 比较。进入整体滑移所需的位移随工况而变。

多个显式粘结对按请求顺序回读。三段轴向实体的两处串联粘结可用两个界面各自的两侧测区检查位移连续性及累积变形。

## 螺栓轴向预紧

`create.bolts` 接受一根或两根带螺母的刚性耦合螺栓。每根螺栓使用独立的两处孔缘。螺栓头和螺母分别选取不同实体实例上同轴孔的圆边。两端承压面须为朝外的平面圆环。杆径须容纳于孔内，承压直径落在各自圆环的孔边和外边之间。预紧力单位为 N，三项直径单位为 mm。通过明确的支承和面面接触约束装配自由度。

```json
{
  "bolts": [{
    "head": {"component": "Upper-1", "edge_id": "<approved hole rim>"},
    "nut": {"component": "Base-1", "edge_id": "<approved hole rim>"},
    "head_diameter_mm": 14,
    "nut_diameter_mm": 12,
    "shank_diameter_mm": 7.5,
    "preload_N": 1000
  }]
}
```

用 `assembly-cad.json` 中相应面的 `circular_edges` 核对实例、圆心、轴与半径。保存后复查实际螺母选区和原生由螺母指向螺栓头的方向。即使原生选择接口只返回一个端点，独立重开的 CWR 仍须在两个批准孔缘各自相邻的承压面上给出完整网格压印。证据保存两个实际圆环的位置、半径和节点号，且压印位于原 CAD 的内外圆边之间。验封绑定同一 CWR 的两端压印和连接件力。

用相同几何、螺栓参数和支承分别建立仅预紧和工作载荷工况。仅预紧工况保留预紧力并将外部载荷置空。工作载荷工况按批准请求施加外部载荷。静力 CWR 公开一个连接件结果步。用 `reopened/bolt-result.json` 读取对应工况的轴力和剪力，用原生支承并集复核整体力和力矩。在无摩擦平面界面和单一横向外载的控制件上，可用横向合力与受载件的轴向自由体平衡复核连接件结果。双栓结果在 `reopened/bolt-results.json` 中按批准请求的顺序列出。每项按原生选到的螺母孔缘找到连接定义，再绑定原生名称、方向和同一 CWR 的两端压印。仅预紧时两栓也可能出现相互平衡的剪力。把力向量换算到同一受载件后做带符号求和，并核对对称或偏心载荷下的分担。创建回执记录请求的刚性耦合。SOLIDWORKS 2026 的连接类型属性只支持写入，独立重开可复核材料、杆径、预紧力及承压压印。用各档的界面法向接触力、位移和求解器接触记录核对接触状态。[原生预紧](https://help.solidworks.com/2020/english/SolidWorks/cworks/r_Bolt_Connector_PreLoad.htm) · [连接件结果 API](https://help.solidworks.com/2023/english/api/swsimulationapi/SolidWorks.Interop.cosworks~SolidWorks.Interop.cosworks.ICWResults~GetConnectorForces2.html)

## 根据重开记录判定

按[装配验封](saved-assembly-static.md#取值与验封)核对运行输出的清单摘要。把同一批准请求和清单摘要绑定到独立的 `reopen-assembly-static` 请求。分别对支承、粘结两侧和加载面比较带符号位移、应力与反力。给定网格级别的力、力矩残差按批准请求判定。粘结界面的局部应力按相同测区及恢复口径检查网格敏感性。
