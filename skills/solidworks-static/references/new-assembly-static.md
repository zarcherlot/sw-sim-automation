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

## 根据重开记录判定

按[装配验封](saved-assembly-static.md#取值与验封)核对运行输出的清单摘要。把同一批准请求和清单摘要绑定到独立的 `reopen-assembly-static` 请求。分别对支承、粘结两侧和加载面比较带符号位移、应力与反力。给定网格级别的力、力矩残差按批准请求判定。粘结界面的局部应力按相同测区及恢复口径检查网格敏感性。
