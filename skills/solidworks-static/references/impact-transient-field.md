# 冲击与跌落的瞬时全场

## 跌落定义与物理时钟

从保存研究读回实际生效的速度或落高、重力、刚壁类型、摩擦及材料模型和曲线。将重力、速度及靶面选区的独立读回证据与批准 CAD 固定。靶面按全局法向和面上一点定义，沿法向找出在首碰位姿间隙为零的物理接触区域。区分几何首碰、罚接触首个非零反力和求解器保存时刻。已知几何首碰在原生求解时钟上的实际秒值时，按该事件平移到目标碰后时刻。保存输出设置中的微秒与求解场中的时间单位各自核对。

保存每档真实求解返回码、工作件、CWR 及重开的节点和连通。授权失败时，如能复开网格，保留网格来源并登记原生场的可用范围。独立求解应另外核对材料换算、正法向接触力、冲量与动量、能量及实际空间和时间离散。保存的材料曲线与题面分支有差异时，在同一采样口径上分开登记。根据轨迹确认目标时刻是否仍在接触。虚拟卸载外形使用单独的场文件及准静态假设，和瞬时场、物理试验外形分别配对。

## 原生读回与副本复算

`read-drop-study` 的 JSON 请求包含绝对路径 `model`、`model_sha256`、`study`、`configuration`。提供同一保存研究的 `cwr` 和 `cwr_sha256` 时，工具从重开的实体网格和原生保存步导出所有全局节点位移。每一步需具备物理秒和完整节点覆盖。只查定义时省略 CWR 字段。若仅需核验已保存网格，可加 `mesh_only: true`。原生位移接口未提供时钟时，可用 `saved_step_times` 引用实际保存步时钟的绝对路径与摘要。该版本 1 文件含 `cwr_sha256` 与按原生步索引排列的 `step_times_s`，每个时间均须对应实际保存步。结果的物理时钟零点和首碰时刻另行核对。

`rerun-drop` 接受相同研究身份与可选的 `nominal_mesh_mm`，在新目录的工作副本上建网、求解与重开。求解器返回码与归档结果范围见 `solver.json` 和 `drop-study.json`。用后者的 SHA-256 将原生场打包为测量入口使用的 NPZ。

~~~powershell
pwsh -NoProfile -File $native -Action read-drop-study -InputFile $request -OutputDirectory $newRun
python -B $tool pack-native $dropReceipt --sha256 $receiptHash --output $archive
~~~

### 方向与靶面取证

本机 `ICWDropTestSetup` 可读落高或速度模式、靶面朝向类型和两项反向标志。方向和靶面选区只有设置接口。按保存研究的 Setup 属性管理器和批准 CAD 三轴，独立核对选区的未反向单位向量、反向标志以及实际靶面位置。平行参考平面时，按实际冲击靶面的位姿填写 `target`，参考平面提供朝向。`normal` 指向来件一侧。原生来源见 `impact.source` 和 `geometry_binding` 中的反向标志及靶面朝向类型来源。[SOLIDWORKS 跌落设置](https://help.solidworks.com/2026/English/SolidWorks/cworks/IDH_HELP_DROP_TEST_SETUP.htm)

两个原生命令都接受 `geometry_evidence` 文件引用，其 `path` 为绝对路径，`sha256` 由批准方提供。版本 1 文件示例采用落高模式。[独立几何证据契约](../native/contracts/drop-geometry-evidence.schema.json)

```json
{
  "schema_version": 1,
  "model_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "study": "Drop A",
  "configuration": "Base",
  "frame": "model_global",
  "source": "保存研究 Setup 记录和批准 CAD 的靶面量测出处",
  "gravity": {"reference_direction": [0, 0, 1], "reversed": true},
  "target": {"point_m": [0, 0, -0.001], "normal": [0, 0, 1]}
}
```

指定冲击速度时，另提供同一坐标系下的 `velocity.reference_direction` 和 `velocity.reversed`。指定落高时，运动方向由生效的重力方向导出。代码核对源 CAD 摘要、实际研究和配置、单位向量和保存的反向标志，再校验靶面与保存朝向及入射方向相容。省略证据时仍可归档标量或原生场，`geometry_binding.status` 为 `missing_independent_geometry_evidence`。通过时为 `bound`，归档 `drop-geometry-evidence.json` 及其摘要，并保留原生读回和独立量测的来源。`contact_event` 定义几何首碰事件，和原生保存步的时间零点各自取证。

## 从保存的瞬时场复读

对已核对拓扑和量纲的 NPZ，用 [measure_impact_frame.py](../scripts/measure_impact_frame.py) 从全节点物理时钟直接定位一帧。输入数组包括一维的全局物理秒 `time_s`、稳定节点号 `nodes_id`、基准坐标 `xyz0_mm`（节点 × 3），以及 `u_mm`（时刻 × 节点 × 3）。只有已保存的时刻可用于该入口。用输入时钟的数值精度匹配目标时刻，保留实际存储秒值。必要时重算并保存缺失的时刻，或另行登记有明确插值依据的范围。

```powershell
python -B $tool $archive --sha256 $archiveHash --event-time-s $firstContactSeconds --elapsed-ms $elapsedMs --probe-node $boundProbeNode --output $report
```

复读记录包括来源摘要和实际时间、带符号位移、变形前后坐标、全节点合位移极值与测点。节点号随网格变化，跨档比较先在 CAD 上重新绑定同一物理位置。另行保留坐标系、模型、网格、场类型和求解器来源。公开图的透视、正投影视角和变形倍率按图件证据核对。共同物理标记、尺度和碰撞基准齐备时再计算轮廓差。色标端点的图读区间和明确发布的验收容差分别登记。

## 轴向位移与长度

测量轴先绑定到批准 CAD 和保存的载荷方向。`--axis X Y Z` 按有向全局轴投影，给出全节点的带符号位移极值、最大幅值及其控制节点、变形后投影坐标范围和跨度。`--end-nodes FIRST SECOND` 另取两个已绑定的物理探针。按轴正向输入端点，保存参考间距、变形后间距及第二点减第一点的相对位移。跨网格按物理位置各自选择节点。端面均值还需端面拓扑和明示的积分权重。

逐项转录出版物的长度列法。正文用初始长度减去某个所报轴向位移幅值时，读回同范围的带符号分量和控制位置，再重放该算式。位移极值的控制节点可能位于端面之外。将这种算式所得长度与端点间距、端面均值间距、靶面到指定端的距离及全节点跨度分别登记。色标跨度只能说明显示范围时，用 `reference_reading_interval` 保存图读证据。正文并列的试验值、软件与试验的差值、图读精度及网格筛查各有用途，数值达标仍取决于发布是否给出适用的明确验收容差。
