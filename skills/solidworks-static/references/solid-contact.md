# 双实体接触的原生复开

`read-contact-pair` 读取已保存的双实体静力研究第 1 步。适用工况为一个无摩擦、面到面的单边接触对，源面与目标面各属于一个实体，保留初始间隙。载荷为一个沿全局 XY 基准方向定义的均布矢量总力，作用在单个面、边或顶点。夹具可以组合全固面与仅锁法向的平面滚柱。模型采用小位移，关闭软弹簧、惯性释放、热载荷及面内刚化。

## 重开与取点

从保存的研究及其独立封存清单取得模型和 CWR 的绝对路径与 SHA-256。若有同名 OUT，可一并传入路径和摘要。原生研究内保存的结果目录须指向该 CWR。关闭该工作件后，工具会以只读方式从磁盘重新打开它，在内存中建立压力图，并在读完后关模、核对输入摘要。使用原生记录中的研究名、配置名和 CAD 实体名。

以下命令中的 `$request` 为 UTF-8 JSON，`$freshDir` 为新输出目录，`$tool` 为技能的 `scripts/sw-static.ps1`。

```powershell
pwsh -NoProfile -File $tool -Action read-contact-pair -InputFile $request -OutputDirectory $freshDir -NativeWaitSeconds 120
```

| 请求字段 | 取值 |
| --- | --- |
| `model`, `model_sha256`, `cwr`, `cwr_sha256` | 已校验的 SLDPRT 和 CWR，逐件配对 |
| `listing`, `listing_sha256` | 可选的同名 OUT 及其摘要 |
| `study`, `configuration` | 已保存的研究和配置 |
| `probe_side`, `probe_body`, `probe_xyz_mm` | `source` 或 `target`，该侧 CAD 实体名，以及原始全局毫米坐标的三元数组 |
| `node_tolerance_mm` | 按 CAD 坐标、原生单精度读回误差与局部节点间距确定的匹配半径。所选面的候选节点须唯一 |
| `balance_relative_tolerance` | 工况约定的力残差分率。以实际施加的总力模值归一化 |
| `gap_probes` | 可选数组。每项含 `name`、`source_xyz_mm`、`target_xyz_mm`。两点须各自命中本侧唯一节点，沿目标平面外法向投影到同一点 |

先按保存的接触集解析两个 CAD 面及其实体，再用 `GetNodeDataFromEntity` 在指定侧取节点号。按该节点号索引 `GetTranslationalDisplacement` 的全场读数。输出 `probe` 保留实际全局三向位移、坐标、归属和坐标匹配误差。两体初始相切时可以有坐标相同、编号不同的节点。

## 传力、受压状态与间隙

对源面和目标面分别调用 `GetContactForcesAndFriction` 读取法向接触力的三个全局分量。每体的夹具面节点按节点号去重，在 CWR 的节点反力数组中分别累加。输出 `sides` 保留带符号的接触力、外力、支承力、全固面反力和每体残差。用两侧接触力的矢量和检查作用反作用，用每个实体的接触力、支承力与施加载荷之和检查该体平衡，再独立检查全模型外力平衡。四个残差模值中的最大值用于力门槛。从半模型换回全模型时，按实际对称方向处理力的各个分量。

节点接触压力用 `CreatePlot(swsResultStress, swsStressComponentCP, MPa, false)` 建图，激活后用 `GetMinMaxResultValues` 读取极值和节点。常规应力查询有些版本对 CP 返回 5，仍可从压力图读取。工具用正的压应力、两侧接触力和力平衡确认活动接触。有可解析 OUT 时再核对活动接触表与网格计数，支持活动单元数为零。没有可用 OUT 时，报告原生压力和力，零接触判定还需要有效的分离探针。缺少足够证据或原生值与 OUT 冲突时，保留 `undetermined` 并返回 2。间隙见证的范围仅限所选探针。

对指定的节点对，计算源节点与目标节点的初始位置差，把两节点的位移差加到该矢量上，再向目标面外法向投影。一阶间隙为正表示分离。活动单元总数与局部间隙各有独立的取样范围。研究存在非匹配网格且需要整面互补性证据时，可用两侧面连接和位移把目标场插值到源面，注明实际压力的节点、面平均或积分点口径。

当两件均为沿厚度不变的短挤出体，几何、材料、载荷和面内约束均须满足厚度方向的一致性，才适合与二维平面应变解配对。在实体两外端面只锁法向后，核对体内厚度向位移和同一测点沿厚度的面内位移差，并分别标明二维结果与实体对照的来源。

需要确认承载时，从实际选面、法向、接触力和活动面积核对指定方向的压缩荷载下限，再以两体的平衡记录验证力的传递。[有效接触荷载门槛](gates.md#怎样判定数值可信)

## 非匹配 Tet10 接触面的变形后间隙

两个独立实体的接触面起初平行、目标面沿其初始外法向投影可单值表示时，用同一接受步的全局位移重构两侧二次面。[间隙审计脚本](../scripts/audit_contact_gap.py) 从重开单元和已核对的 CAD 面节点组恢复外表面，校验归属、投影方向和原始面积。脚本在源面节点和面内积分点沿固定法向投影到变形后的目标 Tri6，正值为分离，负值为重叠。复核需使用变形比例 1.0。

节点表采用 `id,x_mm,y_mm,z_mm` 或显式米制列，连通表采用原生十节点格式，位移表采用 `id,ux_mm,uy_mm,uz_mm`。请求 JSON 登记 `schema_version=1` 和来源已核对的 `state`，例如实际步号和伪时间。`source`、`target` 各提供 `id`、`native_node_ids`、`cad_area_mm2`。使用全局 `target_outward_normal`，并按 CAD 读回精度和本次间隙审计确定 `reference_plane_tolerance_mm`、`relative_area_tolerance`、`projection_tolerance_mm` 和 `gap_band_mm`。`subdivisions` 控制每条参考边的积分细分，可比较两个阶次对局部极值及面积估计的影响。

```powershell
python -B "$skill/scripts/audit_contact_gap.py" --nodes nodes.csv --tet10 tet10.csv --displacements displacements.csv --request face-gap.json --output sampled-gap.json
```

结果保存初始面间隙、节点与面内样点的极值、原生面节点和插值位置。按当前源面面积分别积分负间隙、间隙带内、正间隙和投影未覆盖区。间隙带由数值审计目的指定，面积是取样估计。接触算法若使用光滑主面、罚刚度或乘子，保留该算法的间隙和承载面积口径，并与直接面取样、两侧接触合力和支座反力一并核对。合力闭合只检验平衡。存在局部负间隙或未覆盖区时，按实测范围限定接触相容性和发布算法的配对。

## 双实体局部脱开与共节点韧带

同材料双实体以相邻 CAD 面构造零厚度裂纹、预期韧带使用相容 Tet10 网格时，从同一保存研究导出全局节点、单元连接，以及两体各自的裂唇面和每一对完整韧带面的节点编号。用 CAD 实体身份、面积、法向和前缘位置核对面组覆盖。分别保留全局交互、组件级 `ContactComponent.Option`、各局部交互的作用面和读回原码。求解器返回成功的工况仍可形成两套重合的独立表面网格。

用 [audit_crack_interface.py](../scripts/audit_crack_interface.py) 核对同一套全局编号。两裂唇应仅在前缘共用节点，每个完整裂唇 Tri6 面应有一个相邻 Tet10。每对韧带面应有相同的节点集，每个完整 Tri6 面应有两个相邻 Tet10。程序按每条角点边核对中点归属，并报告未覆盖节点与异常面。可用独立导出的 CAD 前缘边组 `--front` 交叉验证从裂唇与韧带交集推得的前缘。

以下示例的面组表含 `side,surface,node`，可附 `x_mm,y_mm,z_mm` 校对同一节点的坐标。表头及连通顺序见脚本的 `--help` 和原生 Tet10 导出格式。每个韧带面组单列一个 `--ligament`，结果写到新文件。

```powershell
python -B "$skill/scripts/audit_crack_interface.py" --nodes nodes.csv --tet10 elements.csv --faces interface.csv --sides lower upper --lip crack-face --ligament intact-face --output new-audit.json
```

退出码 0 表示满足上述共节点拓扑，3 表示读入了有效数据但拓扑不符，2 表示输入、调用或输出错误。相邻单元的实体归属可用每体的单元清单或单元在界面两侧的位置核对。配合两侧独立的应力牵引积分、反力、合力与矩残差评价实际传力。采用非匹配绑定或多点约束的研究须按其耦合方程、位移相容性及已传递的力独立取证。

对曲面裂唇，在未变形几何上按相同子午线或局部法截线弧长取两侧位移，再投影到同一前缘点的裂纹法向。跨网格比较时记录每侧原生面节点、形函数权重、位置误差及开源侧对应的插值或节点值。可将已配准的弧长与表观强度因子传给 [crack_opening.py](../scripts/crack_opening.py) 的 `fit_apparent` 取截距。在常规二阶单元和四分点单元之间同时比较各自已解析的窗口及同点等权窗口，保留采用的投影法向、弧长单位和原始跳量。
