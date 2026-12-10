# 圆柱面的切向位移均值

用重开研究的全局位移表、Tet10 实体连通表和已绑定到 CAD 的圆柱面节点集测量局部切向位移。重合坐标的装配实例按组件和节点 ID 区分。用两个有序轴点定义正轴，参考点与位移取同一装配或零件坐标系。每个样点从未变形坐标构造径向单位矢量，再用轴向单位矢量与径向单位矢量的叉乘取得正切向。调换轴点会翻转带符号结果。

## 重开研究和导出

1. 核对原始模型、活动子装配与零件摘要。对已保存的小位移静力实体装配可用 `read-assembly-static`。请求给出绝对 SLDASM 路径和 `model_sha256`、`study`、`configuration`、`component_sha256`。读场另传 `cwr`、`cwr_sha256` 和批准的 `component_instances`。嵌套实例使用原生完整实例名，选面和节点核对均按实例归属。[装配依赖与实例](runtime.md#装配依赖与实例)
2. 逐档保留网格设置和求解状态、保存模型及结果数据库。求解器写出 CWR 之后若应用退出，另存原作业日志。先保存网格，再从干净副本重跑。分别重开取场和取网格，匹配研究名、配置、步号和 CWR 摘要。重新取得的位移、反力和几何节点集随结果封存。
3. 两臂靠销传力时，从保存研究读回两个圆柱面、轴向留置与转动定义、滑移或自由接触、载荷方向及力臂。在同一参考点核算力与力矩，记录固定端运动。圆柱面节点集应来自组件上下文中的 CAD 面。

在新目录输出 `assembly-static.json`。`geometry_identity` 记录绑定到 CAD 摘要的实例实体总体积和边界面积，实体按出现次数计入。`geometry_readback` 报告量测范围或接口故障。这两项量测能证明数值不同的几何，无法区分总体积与边界面积均相同的装配。用 `"include_boundary_inventory": true` 查看原生边界名称、状态、已报告的槽位与可读面 ID。槽位读回缺失时，结合批准定义核对对应选区。

读场时，`results` 给出原生研究实际使用的 CWR 路径及摘要，并归档带摘要的 `nodes.csv`、`tet10.csv`、`displacements.csv`。`face_groups` 用 `item`、零基 `selection_index` 和 `component` 定位已启用的研究选面。附加 `face_id` 时，该 ID 必须解析为同一实例上的同一个保存选面。独立几何测区可用 `"selection_source": "cad_face"` 和该实例的 `face_id`，此时条目名和槽号用于标记测区。用独立名称与 `face_id` 提交的旧请求也沿用此方式。`face-node-groups.json` 记录选区来源、实体归属和已与全局网格核对的节点。

用 `rerun-assembly-static` 生成本次 CWR 时，重开的输入表和面节点集位于运行目录的 `reopened/`。用该档的验封清单取得四张表的摘要。[装配复算与验封](saved-assembly-static.md)

## 离线取值

用 `cylindrical_displacement.py` 读取四个带 SHA-256 的文件。坐标表为 `id,x_mm,y_mm,z_mm`，位移表为 `id,ux_mm,uy_mm,uz_mm`，连通表为 `id,n1,...,n10`。节点集文件包含网格的 `nodes`、`elements` 计数及 `selection_node_sets` 数组。数组每项含 `item`、`selection_index`、`component` 和 `ids`。请求用前三项唯一定位一个面。相对路径以请求目录为基准。

```json
{
  "schema_version": 1,
  "nodes": {"path": "nodes.csv", "sha256": "<digest>"},
  "elements": {"path": "elements.csv", "sha256": "<digest>"},
  "displacements": {"path": "displacements.csv", "sha256": "<digest>"},
  "selection_sets": {"path": "entity-nodes.json", "sha256": "<digest>"},
  "axis_points_mm": [[0, 0, 0], [0, 0, 10]],
  "faces": [{
    "item": "Connector",
    "selection_index": 0,
    "component": "moving",
    "radius_mm": 12.7,
    "radius_tolerance_mm": 0.001,
    "cad_area_mm2": 797.9645,
    "area_relative_tolerance": 0.001
  }]
}
```

```powershell
python -B scripts/cylindrical_displacement.py <request.json> --output <new-output.json>
```

面积校核可随 CAD 面积和适用几何误差一起提交。程序用外露面三角形覆盖核对选集。节点均值对每个唯一节点投影后做算术平均。面积均值在曲边 Tri6 上插值全局位移，再按各积分点的局部切向和面雅可比积分。分别保存两种均值、全局分量和各面的面积加权刚体转动拟合。拟合残差可用于判断整张面上刚体近似的程度。

## 参考配对

移动体圆柱面的带符号绝对位移适用于软件列的同面切向位移。刚臂扭簧理论用半径乘以两臂转角之差核对相对切向位移。固定体孔口的弹性转角应单列。若参考只说“平均”，用与输出软件及选面定义最接近的均值作描述性配对，并注明发布加权规则缺失。面积均值可作为取样敏感性证据。以幅值配对时对完成投影和聚合的结果取绝对值，同时保留带符号的读数。正式判定需要适用的发布容差。[参考配对门禁](gates.md#独立参考配对)
