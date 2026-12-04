# 单曲面体的悬臂自重研究

当输入为一张连通的薄壁曲面、固支端和自由端可由同一全局轴的两个端站定位时，可以在 SOLIDWORKS Simulation 建立线弹性薄壳自重研究。先核实该面代表材料中面或明确登记这个假设，给出材料弹性常数、密度、厚度来源及实际重力方向。卷边层间的接触或黏结会改变响应。这里沿原有连通面传力，独立壁面沿用 CAD 的连接关系。壳厚未知时，可按任务需要登记参数化工况并将结果限于所选厚度。

从 `import-step` 交付的 `import.json` 取得单曲面体零件的路径和摘要。用截面与纵边明确梁轴、真实端站、腹板方向和将要固支的自由边。单曲面在导入前后都可能显示为一个曲面体，端边的连接关系仍可能变化。特别是彼此靠近、折回或重合的壁段，先核对 STEP 和重开 SLDPRT 的端边。以下命令核对两端的几何和拓扑，`--stations-mm` 顺序是固支端、自由端。

```powershell
python ./scripts/check_shell_ends.py source.step imported.sldprt new-check --model-sha256 <SLDPRT摘要> --axis Z --stations-mm <固支站> <自由站> --band-mm <端平面带宽> --length-tol-mm <总弧长容差> --point-tol-mm <端点容差> --wait-seconds 120
```

该程序使用截面工具所需的 OCCT Python 环境，在 SOLIDWORKS 中只读打开与获准零件摘要相同的独立副本。它分别统计两端的连通分量、分支、真实终点坐标、端部自由边数量及总弧长。总弧长或终点超差、连通或分支改变时，以退出码 3 写出逐端差异。曲线分段数量的变化单独记录。端部检查之外，还应核对纵向自由边、曲面面积和内站截面。若解析直线与圆弧的等截面发生错误缝合，可在工作副本按原始截线和真实跨度重建曲面，并以这些量复核后再施加端部支承。关于全局 XY 平面对称、沿 Z 等截面的单一开放曲面，若原横截面只含直线与圆弧，可用下列程序从 STEP 建立新工作零件。它先核对源面类型与真实跨度，在原生草图中按端点连通次序重绘截线并作中面对称曲面拉伸，再比较原生面积、回导 STEP 的五个截站和原生两端的自由边。使用 `verification.json` 的验收结论，并从 `native/import.json` 取模型摘要。对于截面沿程变化的曲面，保留各站实际几何。

```powershell
python ./scripts/rebuild_prism.py source.step new-copy --stations-mm <负端> <正端> --tol-mm <剖面对照容差> --join-mm <原截线连接容差> --band-mm <端带> --length-tol-mm <端边总长容差> --wait-seconds 120
```

曲线端轮廓的局部形状还可用源 STEP 和重开零件的修剪曲线双向抽样核对。遇到小圆角处距离超差时，保持几何容差和原模型，分别加密曲线采样再复查，并保留两档实测。端点、连通关系、总弧长和轮廓采样距离各自登记。截面沿程变化时，真实纵向切边可随梁轴发生横向偏移。

以下字段随网格请求保存。

| 字段 | 定义 |
|---|---|
| `model`、`model_sha256` | 已导入的单配置 SLDPRT 及其 SHA-256，零件没有已建研究 |
| `axis`、`fixed_mm`、`free_mm` | 全局 X、Y 或 Z 和该轴上固支端、自由端的毫米坐标 |
| `end_band_mm` | 端站轴向容差。根据端部翘曲与邻近特征选择，检查两端实际边数 |
| `thickness_mm`、`thickness_source` | 标量厚度和来源，区分实物定义与敏感性试算 |
| `material`、`gravity_m_s2` | 含 `name`、`young_pa`、`poisson`、`density_kg_m3` 的材料对象和全局三向加速度，重力垂直于梁轴 |
| `mesh_mm` | 本档壳网格的目标尺寸，毫米 |

```powershell
pwsh -File $tool -Action shell-gravity -InputFile $request -OutputDirectory $newLevel -NativeWaitSeconds 120
```

执行器在独立工作副本上选取邻接单面的自由边，核对修剪曲线上端点及内部站点均位于端站容差带，并读回固定边集。建立均质薄壳、中面偏置、二阶壳网格和线性静力学研究。重开时核对壳厚、偏置、材料、网格计数、自由端位移和反力。 `shell-result.json` 给出自由端全体节点沿重力方向的最大位移、控制节点坐标、去重后的支承节点合反力及固支节点最大合位移，以及按曲面面积、厚度、密度和加速度求得的理论体力。对平行平面和轴向圆柱面构成的等截面，程序先确认端站为整体极值且端平面内无双邻面边，再将全网格端平面节点与可读的端边节点核对。这样能保留弦化圆角上的网格节点。其他截面继续按完整原生端边节点表取值。上下壳面分别读节点 von Mises 值及控制位置。上下侧采用单元局部面约定，热点落在折边或固支端时核对方向和网格趋势。[SOLIDWORKS 壳面节点应力 API](https://help.solidworks.com/2025/English/api/swsimulationapi/SOLIDWORKS.Interop.cosworks~SOLIDWORKS.Interop.cosworks.ICWResults~GetStressForEntities3.html)

当参考量是全模型合位移、某个截面测点或方向位移时，可在原生档位完成后调用 `sw-static.ps1 -Action read-level -InputFile <本档/shell-result.json> -OutputDirectory <新目录>`。程序只读重开获准的模型及同一 CWR，按网格节点核对全模型合位移峰值、全模型沿重力的有符号双侧极值、自由端沿重力的有符号最小值与最大值、位置和该端逐节点三分量，写入 `profile.json`。对照实测挠度时，以测点坐标和测量轴选取读数，并记录点到网格节点的距离。同一自由端上边缘与腹板的位移差异有助于辨认截面的转动与变形。比较坐标姿态不同的两件模型时，`direction_basis_global` 按固支端指向自由端、重力方向、前两轴的叉乘顺序给出单位向量。节点同时保留全局及该组轴上的三个位移分量；先确认第三轴与实际槽口的关系，再比较两件的翼缘位移。

用 `-CheckSolverListing` 可同时核对该 CWR 与求解器 OUT 的全模型 URES。壳的 OUT 峰值随文记录，壳面与平均口径缺证据时，各侧热点以 CWR 的独立重开记录为准。[OUT 与 CWR 交叉核验](runtime.md#out-与-cwr-交叉核验)

批量比较时，使用同一字段结构，把 `mesh_mm` 改为递减数组、`thickness_mm` 改为按计划排序的厚度数组，另给 `mesh_rel_tol` 和 `balance_rel_tol`。门槛均以小数分率表示。若本次需要按热点应力控制加密，可另设 `stress_rel_tol`。程序要求首个厚度的上下壳面均已重开读回，且两侧各自的相邻峰值变化达标，并同时满足位移、反力门槛。若给定网格档位已用尽，仍按各指标分别保存达标状态。结果记录两侧热点坐标；峰值跳到另一位置时，应对照物理区域。原生 OUT 含实际求解器字段时，各档也记录 FISOL 及其说明，以便识别网格和求解器同时变化的情况。

```powershell
python ./scripts/shell_series.py series-request.json new-series --wait-seconds 120
```

厚度敏感性采用相同的目标网格尺寸时，控制节点仍可能从折回处移至材料切边。序列摘要保留各档自由端最大沿重力位移的节点号和未变形全局坐标 `tip_xyz_m`（m）。附加厚度档的 `tip_peak_shift_from_primary_mm` 是其控制点到主厚度末档控制点的空间距离（mm）。若有并列极值，该距离只对应各档返回的节点。要比较同一物理测点的响应，可在两份 `profile.json` 内分别按同一个 CAD 坐标取值并登记选点距离。

首个厚度在连续两档网格数增长、位移差达标、两档反力平衡且满足所选应力门槛时停止。其余厚度采用首个厚度的末档尺寸，保留各自的反力与单档标记。应力变化在各壳面单列，位移门禁只对位移有效。若需分别验证每个厚度的收敛性，为每个厚度独立运行网格序列。对照外部弯曲云图时，分别核对模型长度、固定或加载端、力或位移历程、结果步、壳面和节点平均方式。图上有峰值标注时记录该值与单位；步号本身不能确定分析类型或载荷水平。 `summary.json` 和各档请求、日志、模型、CWR 可用于追溯中途失败和已完成的档位。
