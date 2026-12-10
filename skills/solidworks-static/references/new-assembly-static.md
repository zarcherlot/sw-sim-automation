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

## 根据重开记录判定

按[装配验封](saved-assembly-static.md#取值与验封)核对运行输出的清单摘要。把同一批准请求和清单摘要绑定到独立的 `reopen-assembly-static` 请求。分别对支承、粘结两侧和加载面比较带符号位移、应力与反力。给定网格级别的力、力矩残差按批准请求判定。粘结界面的局部应力按相同测区及恢复口径检查网格敏感性。
