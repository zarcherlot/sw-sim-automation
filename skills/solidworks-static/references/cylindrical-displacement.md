# 圆柱面的切向位移均值

用重开研究的全局位移表、Tet10 实体连通表和已绑定到 CAD 的圆柱面节点集测量局部切向位移。重合坐标的装配实例按组件和节点 ID 区分。用两个有序轴点定义正轴，参考点与位移取同一装配或零件坐标系。每个样点从未变形坐标构造径向单位矢量，再用轴向单位矢量与径向单位矢量的叉乘取得正切向。调换轴点会翻转带符号结果。

## 重开研究和导出

1. 核对原始模型和引用零件摘要。对已保存的小位移静力实体装配可用 `read-assembly-static`。请求给出绝对 SLDASM 路径和 `model_sha256`、`study`、`configuration`、`component_sha256`。读场另传 `cwr`、`cwr_sha256` 和批准的 `component_instances`。组件须为同目录、已完全解析的直接零件。
2. 逐档保留网格设置和求解状态、保存模型及结果数据库。求解器写出 CWR 之后若应用退出，另存原作业日志。先保存网格，再从干净副本重跑。分别重开取场和取网格，匹配研究名、配置、步号和 CWR 摘要。重新取得的位移、反力和几何节点集随结果封存。
3. 两臂靠销传力时，从保存研究读回两个圆柱面、轴向留置与转动定义、滑移或自由接触、载荷方向及力臂。在同一参考点核算力与力矩，记录固定端运动。圆柱面节点集应来自组件上下文中的 CAD 面。

在新目录输出 `assembly-static.json` 和带摘要的 `nodes.csv`、`tet10.csv`、`displacements.csv`。请求的 `face_groups` 可用 `item`、零基 `selection_index` 与 `component` 定位研究选面，或再传 `face_id` 指定该实例中的原生面 ID。选区通过组件上下文核对后归档到 `face-node-groups.json`。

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
