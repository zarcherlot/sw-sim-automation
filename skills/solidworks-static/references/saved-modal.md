# 保存研究的模态复算

此入口使用本机 SOLIDWORKS Simulation 保存研究的网格。若本机频率求解返回错误 22，可保留授权证据并用独立求解器在重开的原生网格上计算线弹性模态。记录原生 CWR 的范围为 `mesh only`，频率来源写入 `method`。

## 模态阶跃与保存步

在线性时程研究中先按配置、完整研究名和网格绑定 CWR，分别读回支承、质量、载荷方向、阻尼律、初值、时间积分和结果步设置。某研究出现授权错误时，同模型的静力研究仍可单独试算并重开取场。对动态 CWR 逐项登记可读网格与实际场。每次换网格都重算特征方程、质量正交、荷载投影和测点响应。

当位移与速度初值为零、载荷从零时刻起保持全幅、响应由解耦正频率线性模态给出时，可将经核对的投影导入 `modal_benchmark.py`。以下命令从输入目录读卡，把有符号的全程 CSV 和每个测量通道的峰值 JSON 写入新的输出目录。

~~~powershell
python -X utf8 -B $modalBenchmark $inputDirectory $newOutput step-response projection.json
~~~

卡片示例使用一个有符号位移读数。模态按角频率递增排列，`static_contribution` 依次对应各个 `channels`。对第 i 阶和线性读数 L，该项为 `L(φᵢ) × (φᵢᵀf) / (mᵢ ωᵢ²)`，其中 f 含压力方向和幅值，mᵢ 为该振型的广义质量。提供静态贡献时须沿用振型的坐标系、物理侧及通道单位。

~~~json
{
  "study_id": "Step load",
  "initial_state": "at_rest",
  "channels": [{"key": "tip_UY", "unit": "mm"}],
  "modes": [{"omega_rad_s": 12, "static_contribution": [-0.75]}],
  "retained_modes": 1,
  "time_step_s": 0.005,
  "duration_s": 1,
  "load_multiplier": [[0, 1], [2, 1]],
  "damping": {"modal_ratio": 0.03},
  "saved_steps": {"first": 1, "last": 200, "increment": 5, "step_one_at": "unknown"}
}
~~~

载荷表按分段线性插值核对整个积分窗，包括横跨终点的线段。初始加速度取全载下的动力平衡。积分使用平均加速度 Newmark（γ=0.5、β=0.25）。Rayleigh 阻尼用 `{"mass_per_s": α, "stiffness_s": β}` 代替示例中的 `damping` 内容，逐阶取 ζᵢ=(α/ωᵢ+βωᵢ)/2，ω 取 rad/s。输出同时列出 Hz。恒载下的模态静态贡献之和可作为平衡检查，有持续自由振动时仍须单列瞬态末值。

`saved_steps` 可省略。原生第一保存步映射已知时，`step_one_at` 填 `zero`（步 1 在 0 s）或 `dt`（步 1 在第一个增量末）。映射缺证时用 `unknown`，分别保留两个候选的单通道绝对峰值、原符号、积分序号和时刻。保存范围按实际积分终点裁剪。从绘图光标读取的值另记坐标和图例。比较指定时刻时检查两条记录的实际采样时刻，保留原生传感器记录与场保存步各自的证据。

如保存的模态数落在重根附近，再给出至少一个被舍弃模态的角频率，用振型重叠或子空间证据核对跨截断的同族成员，并在相关条目填写同一 `group`。程序同时报告频率间隙和分组依据。对被截断的简并组，可用保留整组和不同组内取向复查方向读数，冻结原来选定的 SX 或 SY。壳面读数同时记录有符号分量、幅值、全局位置、壳法向和原生 Top/Bottom 到实际外纤维的映射。发布未指明分量、壳面或应力峰时的行保留描述性差值。发布容差须有独立出处。

## 矩形厚壳的压力模态投影

当保存研究为单一居中、等厚、各向同性线弹性矩形板，且中面平行于全局 XY、边平行于 X/Y 时，可以用 `plate-projection` 生成阶跃或给定曲线的广义载荷。程序沿用重开直边 Tri6 节点与连接表。适用工况的 UX、UY、RZ 在整个中面受限，UZ 在周边受限，两条恒 X 边约束 RX，两条恒 Y 边约束 RY。均布的全局 Z 向压力覆盖全板。用 `read-plate-boundaries` 从保存的静力参考或模态时程研究读回物理定义。JSON 请求包含 `model`、`model_sha256`、`cwr`、`cwr_sha256`、`study`、`configuration` 和 `analysis`（`static` 或 `modal_transient`）。输出 `plate-binding.json`、`mesh-receipt.json`、`selections.json`、节点及连接 CSV。时程载荷乘数仍按保存的数据核对。

~~~powershell
python -B -X utf8 $modalBenchmark $inputDirectory $projectionDirectory plate-projection plate.json
python -B -X utf8 $modalBenchmark $projectionDirectory $newHistory step-response projection.json
~~~

输入 `plate.json` 使用下列字段。文件引用均含 `path` 和 `sha256`，相对路径以卡片目录为基准。

| 字段 | 来源与含义 |
| --- | --- |
| `configuration`、`response` | 配置名及现有模态响应卡的研究名、保留阶数、阻尼、初值、载荷表、时长、积分步长和可选保存步。由程序填入 `modes` 与 `channels`。 |
| `mesh` | `nodes`、`elements` 为带表头的原生节点和 Tri6 连接 CSV。用 `receipt` 引用含 `nodes_sha256`、`elements_sha256`、`nodes`、`elements`、`element_slots` 的重开记录。用 `binding` 引用含 `study`、`ConfigurationName`、`saved_plate` 的模型及 CWR 绑定记录。核对实际居中壳、厚度、材料和接触数量。 |
| `mesh.selections`、`selection_names` | 前者引用已导出的活动节点选区。支持按 `Name` 和 `sel[].ids` 记录的列表，以及读回的 `boundaries[].Name`、`selected[].nodes`。后者将 `rx_on_x_edges`、`ry_on_y_edges`、`uz_perimeter`、`ux_uy_rz_full`、`pressure_full` 分别映射到实际名称。同时核对每条保存约束的类型、实际启用的自由度、零约束量、参考系和均压的符号及单位。程序对照整个中面及真实外边节点并核对压力积分面积。 |
| `plate` | `young_Pa`、`poisson`、`density_kg_m3`、`thickness_m` 为研究材料和厚度。`pressure_global_z_Pa` 为有符号的全幅均压，`shear_factor` 为独立计算采用的剪切修正系数，例如均质矩形截面的 5/6。 |
| `geometry_tolerance_m`、`probe_node_id` | 前者用于检查共面、边界、二次边中点和矩形覆盖。后者从测点物理坐标绑定到当档的节点号。 |
| 可选 `native_layers` | 引用同节点、同连接的静力 `mesh_receipt`、`rotations` 和四张 `top_sx`、`top_sy`、`bottom_sx`、`bottom_sy` 的 MPa 表。`rotation_unit` 从实际调用取 `rad` 或 `deg`。`match_atol_MPa`、`match_rtol` 是本次壳层恢复核验的内部误差界。 |

每个节点使用 w、Ry、−Rx 三个弯曲自由度。横向剪切使用截面转角与位移梯度之和，平动质量和转动惯量分别按 ρh 和 ρh³/12 积分。程序计算独立静力解、支承反力、质量正交性、特征残差和截断后的一个邻阶频率。测点在相邻单元按实际面积平均曲率，在中面以上和以下半个厚度的位置恢复有符号全局 SX 和 SY。结果见 `plate-checks.json` 和可直接接入原时程入口的 `projection.json`。

`plate-checks.json` 的 `navier_fundamental` 用实际矩形边长与卡片中的材料、板厚和剪切修正系数计算 (1,1) 弯曲波的连续体固有频率。先用横向位移的一致质量加权 MAC 核对第一阶振型，再读取有限元与解析频率的相对差。这个核查适用于本入口的简支矩形，其误差描述空间离散。谐波响应的峰频从各通道的复响应曲线求取。

若截断切入一对近重根，保存该次实际振型的投影，另用保留整对或旋转子空间的结果判断方向敏感性。发布表给出峰值及对应时刻时，分别比较全积分网格峰、印刷时刻的同点读数及最接近的实际候选保存时刻。表内时刻按原文保留。识别稳态读数时，分开记录同一模态基的阻尼极限、原生静力控制、计算末步及给定末窗的均值和范围。

## 时变模态载荷与周期稳态

对从静止起算、空间分布保持固定的载荷，在上述投影卡中填写实际的分段线性 `load_multiplier`。先用保存研究核对起始状态、阻尼律、保留阶数、积分步长、研究终点和结果选择表。各阶 `static_contribution` 按乘数为 1 的基准载荷计算。例如基准均压为 1 Pa，则表内乘数在数值上等于以 Pa 表示的压力。若振型由求解器做了质量归一，使用该特征方程的广义质量，独立质量积分可用于检查归一化误差。

~~~powershell
python -X utf8 -B $modalBenchmark $inputDirectory $newOutput curve-response projection.json
~~~

该命令在原表的相邻节点间线性插值，按研究的 `duration_s` 积分。表可延伸到研究终点之后。初始位移与速度均为零，首步加速度由零时刻的实际载荷确定，原生从初始平衡状态或给定初值开始的工况需另建初始状态。逐步有符号读数保存在 `history.csv`，`curve-response.json` 记录卡片和时程的摘要。

需要区分时间积分误差与输出采样影响时，可在同一张 `curve-response` 卡中加入 `"exact_curve_times_s": [0, 0.033, 0.10]`。填写研究时窗内的实际秒数。程序从静止状态沿原始乘数表逐段用矩阵指数推进，在 `exact_curve_samples.time_s` 和 `signed_values` 中按输入顺序返回各通道的带符号值。与 Newmark 时程在相同时刻相减可检查积分误差。比较周期峰时另行核实相位覆盖或极值时刻，仅有若干探针读数时将最大值标为采样峰。

时间细化时按原研究步长把选存步号换算成物理秒数，并在各档复用这些时刻。保存间隔为原步长乘步增量，其 Nyquist 频率为保存间隔倒数的一半。高于该频率的激励谐波在等间隔保存序列中会混叠。登记选存范围与末周期的交集，单独核实工作流传感器实际时标。

用 `windows_s` 指定研究内的闭区间。例如在 1 s 研究中填写 `{"late": [0.75, 1.0]}`，输出列明区间内实际采到的最小值、最大值、绝对峰值的原符号、时刻和积分步。每个区间分别统计全积分网格和与保存步的交集，无样本的交集计数为零。可用最后一周期与前一周期的正负峰或同相位响应量化尚存的启动振荡。全场结果选择表和工作流传感器可有各自的输出位置与采样节奏，应分别查证。

若有独立给定的理想周期公式，可在同一卡中加 `periodic_reference`。例如以下参数定义从零时刻起的 4 Hz 正弦及其第三谐波。

~~~json
{"fundamental_Hz": 4, "harmonics": [{"order": 1, "sin": 1}, {"order": 3, "sin": -0.25}], "phase_samples": 4096}
~~~

`sin`、可选的 `cos` 和 `mean_multiplier` 均相对于同一基准载荷。先逐表节点核对公式与原表的最大乘数差。分段线性表的瞬态独立保留，节点差也未计入节点之间的插值误差。稳态使用各阶阻尼、以 Hz 指定的基频和以 rad/s 指定的固有角频率，在同一相位下合成各次响应。相位时刻以公式的时间零点为基准，单位为秒。每个通道同时给出相位网格峰值与连续极值的采样误差上界，该上界只覆盖理想谐波的相位离散。存在参与响应的无阻尼模态时需另证从初值出发能否收敛至周期解。

分别保留原生划网与 CWR 重开、独立特征方程求解、模态坐标时程积分的输入和日志。若整模型动力作业崩溃，可用另一积分器在同一组广义质量、刚度、阻尼和载荷上复核时程。该复核覆盖所选模态坐标的响应，网格、振型归一和压力投影另由原始单元场核查。

每档空间或时间离散均沿用相同的壳面、应力分量和时间窗。发布只给出峰值和时程示意图时，核对图上的标记与表内标量是否相连。取样时刻或峰值窗口缺证的行标 `pairable=false`，将候选窗口的差异列作描述。验收结论以有出处且适用的容差为依据。

## 谐波扫频与传感器频点

对空间分布固定、共用一个实幅值乘数的正弦载荷，沿用上文投影卡的 `study_id`、`channels`、`modes`、`retained_modes` 和 `damping`。`static_contribution` 已包含基准载荷、符号、物理壳面和通道单位。稳态频率卡用以下字段给出扫频区间、独立搜索网格间距上限和载荷倍率表。倍率在频率节点间线性插值。取证得到具体频点时，可额外提供带来源标签的 `frequency_samples_Hz`。

~~~json
{"band_Hz":[0,12],"max_step_Hz":0.01,"load_multiplier_Hz":[[0,1],[12,1]],
 "frequency_samples_Hz":{"sensor_export":[2.12,2.16,2.21]}}
~~~

~~~powershell
python -X utf8 -B $modalBenchmark $inputDirectory $newOutput harmonic-response projection.json
~~~

原生上限读取返回错误码时，保留错误码和原值，并用同一研究的标量属性、原始存档与载荷曲线端点交叉核对。登记频率单位、模态数、带宽、插值、额外频点、传感器和选存步组。仅有点数或保存步间隔时，实际频点仍待查证。动态 CWR 绑定使用动态研究的结果目录；关模重开后核对节点、连接及结果对象。

命令按 Hz 扫频，逐阶把角频率和阻尼换算到复柔度，保留带外模态的贡献。采用 `Im(H exp(iωt))` 的正弦约定，复数求和后再取幅。CSV 给出独立均匀网格上的带符号实部、虚部与幅值。JSON 另存各通道按括区细化的峰频及给定频点上的离散峰。峰值搜索包含频带端点、载荷折点和模态共振邻域；密集模态或尖峰可缩小网格间距复查。带内有参与响应的无阻尼极点时须单独处理其极限。

区分正文允许的应力分量与发布结果行实际标注的分量。简并模态被截断时，两个正交分量可有微小的幅值与峰频差异。物性以原件和发布题面分别登记；发布表的印刷频率可作为一次指定频率复算，显示精度不能确定原生采样表或验收容差。薄壳稳态结果异常时，可在同一面网格上以明确的实体厚度、支承和等效载荷复核。对只输出局部位移时异常的恢复应力，检查完整位移场、外表面层与面内应变再采用读数。

发布表同时给出幅值和频率时，把每个单元格中的频率绑定到本行通道及本列的阻尼工况。可用具名频点在位移行和应力行各自的印刷频率复取幅值，并与连续峰值分别报告。两行即使使用相同单位或来自同一传感器，也要保留各自的印刷频率。仅有保存点数或图例时，历史采样序列仍待查证。

## 完全相关随机压力的单边响应谱

在 `inventory-advanced` 请求的目标模型条目中加入 `"inspect_random_pressure": true`，以只读方式打开指纹已核实的工作零件。附加的 `<模型名>-random-pressure.json` 按配置和随机振动研究记录 `GetRandomVibrationCorrelationOption2` 的返回码、枚举、工作频带和点数设置，并列出载荷与夹具。核对目标研究名、返回码为 0、相关枚举为 `swsRandomVibrationCorrelationOption_FullyCorrelated`，以及实际受载面的范围、方向和全部活动激励。请求失败时由 `inventory-report.json` 保留每个模型的错误。每个活动压力的编辑读回包含基准压力单位、原值和 `GetTimeCurve` 原始表，首项是点数，其后为横坐标与倍率对。输入与响应频带不同或横轴单位证据有限时，登记能够匹配的实际频带。原生结果目录、CWR 绑定和可读响应另由重开记录核对。

该清单在编辑读回压力之前采集当前研究的 `damping` 和 `result_storage`。显式模态阻尼保留 `GetDampingRatios` 的原表，按表内的起止阶号与实际截断阶数取交集。Rayleigh 研究保留质量系数（s⁻¹）和刚度系数（s），用固有角频率计算各阶临界阻尼比。结果存储给出传感器选择及位移/速度选项。指定保存步时，`first_step_set` 是一基编号第 1 组的起止步和增量。选项读取失败时保留可用性和原生错误。实际响应频点仍须从结果或传感器导出。

对于固定空间分布、共用一个随机幅值且同相的压力，沿用谐波投影卡的通道、模态和阻尼。每阶 `static_contribution` 是施加 `reference_pressure_Pa` 时该阶对通道静态响应的有符号贡献。例如，质量归一振型的位移贡献可由测点振型乘基准压力的广义力，再除以固有角频率平方得到。投影采用的长度单位须与通道单位一致。`points` 的每行给出 Hz 和物理单边压力 PSD（Pa²/Hz），表间按密度线性插值。若原生倍率乘基准 PSD，先将两者相乘。幅谱密度的单位为 Pa/√Hz，平方一次可换成 PSD。多个独立或部分相关输入需要完整的互谱信息。

~~~json
{"study_id":"plate","channels":[{"key":"UZ","unit":"mm"}],
 "modes":[{"omega_rad_s":12.566370614359,"static_contribution":[-0.2]}],
 "retained_modes":1,"damping":{"modal_ratio":0.02},"band_Hz":[0,5],"max_step_Hz":0.01,
 "pressure_spectrum":{"reference_pressure_Pa":2,"sidedness":"one_sided",
 "spatial_correlation":"fully_correlated","unit":"Pa^2/Hz","points":[[0,100],[5,400]]}}
~~~

~~~powershell
python -X utf8 -B $modalBenchmark $inputDirectory $newOutput pressure-psd projection.json
~~~

程序对各阶复响应求和，除以基准压力得传递函数 `H(f)`，计算 `Suu(f) = |H(f)|² Spp(f)`。对指定正频带积分得到方差，开方即为带内 RMS。位移通道为 mm 时三者单位依次为 mm²/Hz、mm²、mm。JSON 分别保存均匀扫描峰、括区细化峰、具名频点的读数和积分误差估计，CSV 给出频率、输入谱和通道响应谱。用多档 `max_step_Hz` 复核尖峰，在频带端点、谱折点和阻尼峰两侧检查。实际导出的采样表可填入 `frequency_samples_Hz`。只有设置点数或发布的印刷峰频时，标明其来源；历史峰的取样规则和验收容差分别取证。

发布表将 PSD 和峰频列在同一格时，按该列的阻尼保留这对数值。把印刷频率标作具名频点，在原投影上重取该处 PSD，另报带内连续峰及频差。点数设置、场保存步组和传感器名各自保留，三者不足以重建实际频点。参考列共用一个数值时注明适用的阻尼证据。材料同时保存 E、ν 和 GXY 时，核对各向同性关系 G=E/[2(1+ν)]。两者有差异就登记独立解的取值，需要时分别核查改变横剪刚度与同时改变扭曲刚度对谱峰的影响。

## 准备

- 用 `inventory-advanced` 读取批准零件的频率研究、原生配置和网格类型。按原题与 CAD 确定仿真研究和模态编号。将原始零件及摘要、研究名、配置、独立求解器摘要、取值口径和网格门槛放入批准卡。
- `probe-advanced` 运行一次明确批准的授权或能力检查。试算记录保留 `RunAnalysis` 返回值、调用前后 CWR 摘要和程序版本。已经取得错误 22 后，网格出口使用 `export-modal-mesh`。
- `export-modal-mesh` 只在批准零件的副本上划分网格，保存并重开同一份 CWR。对照原生节点和连接表的摘要。材料、约束、选面和读回前后的研究身份都有记录。
- 求解前核对现场和重开的全局交互、局部接触集、部件覆盖设置和参与体数。通用线弹性移交接受无待转译交互的零件。对多体粘结、接触、耦合、软弹簧或热预载，应选用适配的专项入口并提供证据。旧归档仅在单材料区且网格内单连通的条件下可重放，`contact_scope` 记载证据等级。
- 选用 CalculiX 的研究需提供批准的 `solver_sha256`。可用 `solver_path` 指定可执行文件，缺省用运行时的 `solver/ccx_static.exe`。只含 `beam` 的求解或验封仅使用 NumPy、SciPy 和批准的原生网格。直梁的方截面轮廓从批准 CAD 或图纸确认。代码用源 CAD 的单位密度质量属性与线网格中线核对面积、等效周长、极惯量和两向弯曲主惯量。将质心惯量张量移到梁轴的正交基后，用两向差值消除共同的轴向长度项。单个方形或近方形圆角管可按卡片启用 `cad_section` 使用实测等效面积和惯量，两向弯曲仍须满足近等惯量门槛。扭转沿用相应方截面的近似公式。其他截面需使用有对应轮廓、主轴、惯量及扭转常数的模型。独立验封输出的 `observations` 按指标 ID 标记，可直接送入配套仓库的 `compare-metrics`。

## 装配实体频率研究

对全部活动引用均已批准的装配工作包，使用 `sw-static.ps1 -Action modal-assembly -InputFile $request -OutputDirectory $fresh`。请求含 `operation`、绝对路径 `model`、`model_sha256`、`study`、`configuration` 及 `component_sha256`。依赖可分目录并包含子装配，同一零件的不同实例按完整实例名记录。[装配依赖与实例](runtime.md#装配依赖与实例)

- `inspect` 从隔离副本读回实例、保存材料、选面、参考几何和全局接触信息。按批准装配或独立只读核查确认 `definition.json` 的实例清单。
- `mesh` 需要确认后的 `component_instances` 和 `mesh_scale`。入口从源文件另建副本，保存后重开同一 CWR，逐档登记原生的实时与重开网格。CWR 范围为 `mesh only`。
- `reopen` 使用工作副本的新摘要及 `cwr`、`cwr_sha256` 读回同一研究。逐个核对实例文件、配置和变换，再对照 `assembly-modal-run.json` 的节点及连接表摘要。

装配选面保留面归属与 API 原始坐标。先用实例变换确认选面是否已在装配坐标系，再用重开网格核对节点集和交集。允许用已归档的原生求解预处理约束记录交叉核对。转译粘结界面前先核实共节点与配对面。把已验证的约束节点、实际平移自由度和保存材料整理成独立求解器输入。

已启用的弹性支承有时报告零个通用选区。检查装配定义中 `indexed_selection_probe` 记录的索引 0 回读，按实例、持久引用和选面面积核实该面。该查询只证实读回的选面，选区完整性仍需批准定义或独立几何证据。查阅保存弹簧的端面、刚度类型、单位、剪切和预载；按实际选面面积积分分布刚度，总刚度直接移交。确认两端面属于同一连接器，多个物理连接器并联时再合计其刚度。

比较弯曲与轴向频率时，先用位移分量和沿轴向的形状确认模态族，再用同一批物理采样点的振型相关性核对跨网格顺序。保留特征值顺序、发布表行号和理论、软件两列的描述性差值。图示和正文的坐标标注不同时，按原生选面核对平移和实际受限方向。

### 实体作为远程质量

保存研究含 [Treat as Remote Mass](https://help.solidworks.com/2026/English/SolidWorks/Cworks/t_Treat_as_Remote_Mass.htm) 时，核对 Simulation 树中的质量实体、属性页中的接收选区和重开网格中的实体归属。通用载荷枚举可能省略这类实体质量。此时可在同一配置的只读副本上读回远程质量详情和带组件归属的选区。质心和惯量以保存值为准，并按研究密度、CAD 体积及实际坐标系复核。确认质心力和力矩及其预载作用后再移交。

该特征的选区按刚体运动。独立复算只在已核对的接收面、边或点上施加刚体运动关系，在质心施加质量和质心惯量，同时满足选区与已保存夹具的重叠自由度。可变形分布耦合用于单独检查敏感性。以变形、应变能和惯性能量复核低阶模态，记录实际能读回的原生连接数据及独立重建的范围。

## 运行和验封

```powershell
python -X utf8 -B $modalBenchmark $approvedInputs $attempt solve
python -X utf8 -B $modalBenchmark $approvedInputs $attempt solve --study $studyId --scale 0.5
python -X utf8 -B $modalBenchmark $approvedInputs $attempt seal
python -X utf8 -B $modalBenchmark $approvedInputs $attempt verify $reportedSha $threadId $verification
```

接续时按 `runs.json` 和归档原生请求核对批准 CAD、研究、配置、网格、独立计算设置及 CalculiX 摘要。工况变更或旧未封存记录缺少计算设置摘要时，使用新的尝试目录。历史封存可继续用 `verify`，其中包含独立梁模型或 CalculiX 求解卡复核。

梁截面校核从原生质心惯量和线单元验证纵向中线，交叉处按候选方向的惯量区分。轻微偏心的端部切口只有在平行轴项落在惯量容差内时才可沿用直梁模型。候选中线在空间上仍有歧义时，先提供可区分的原生线网格。`spectrum.json` 的 `cad_section_binding` 记录各体的轴向、质心偏移及截面量测。直梁的弯曲族按已核对的纵向投影识别。

梁支承优先用批准的 `points_m` 绑定实际节点。多杆交汇处同时登记 `joint_valence`。单一直梁的 `at` 支持 `start`、`end` 和 `ends`，用线单元连通关系和量测中线确定两端。可用 `axis_direction` 给出与中线平行的全局单位向量，小投影端为 `start`。省略时以绝对分量最大的全局轴正向确定端点顺序。历史 `square_xy_corners` 卡仍可重放。

参考平面夹具的 `supports` 项在 `dofs` 登记保存的局部平移和转角分量。全谱和弯曲族按已读回的正交参考平面移交这些约束。`spectrum.json` 的 `constraints` 记录全局轴自由度，`oblique_constraints_global` 记录斜向约束在全局六自由度上的系数。特征方程在支承允许的位移与转角空间中求解，回算振型的约束残差。按全局 XY 分离的专项振型族仍要求分块可验证的全局参考轴。

默认尺度为 1.00 和 0.75。需要加密时选用同一工况的 `--study`，保留此前各档。独立验封检查输入和各工件摘要、重开后的网格、可重建的 CalculiX 输入、频率和节点振型，同时按同一取值口径比较最细两个网格。梁工况重复组装刚度和质量矩阵并检查频谱。对称的重根用已批准的模态组核对；刚体模态与弹性模态分别记录。

CalculiX 模态求解与验封从 FRD 的几何块核对移交的节点编号和坐标。ASCII 核对采用显示精度，二进制核对采用几何块自身的坐标格式。自编输入出现雅可比异常时，可先核对回写坐标，尤其是接近零的负指数项。Windows 版过长的输入坐标字段可能截断指数。保留失败输入和回写值，在新目录采用字段宽度内的科学记数法后重新求解和验封。

若高刚度部件的变形很小，而模态核验需要由位移差重积分应变能，可在研究的 `calculation` 配置中设置 `"field_encoding": "binary"`。CalculiX 用 `*NODE OUTPUT,OUTPUT=2D` 写出二进制 FRD 位移。验封按该档的特征频率表和移交节点核对模态编号、频率、节点覆盖与位移分量，默认入口仍可重放 ASCII FRD。若文本场与能量复核有差异，保留同一输入的两种场输出和差值，分别检查频谱重复性和场精度。

壳的独立三角单元公式与 SOLIDWORKS 可不同。对很薄的草稿网格，S3 可能偏硬。记录实际变化及网格门槛。面内薄板须在批准卡中确认 XY 中面并验证面外约束。使用 CPS3/CPS6 时只移交面内自由度。实体网格要求单一材料。均布端面总力可走下述[预载实体模态](#预载实体模态)。接触、温度依赖、非零约束及非默认梁端释放各按实际工况验证。带发布表的算例按明确的资料工况和参考列对照。发布未给验收容差时，记录偏差并保留 `indeterminate`。

端部集中质量的悬臂分别核对固支面到粘合界面及质量质心的距离、保存梁密度和块质心转动惯量。梁模型用一致质量矩阵，将端块的质心偏移与转动惯量分别纳入，题面无梁质量工况采用零梁质量。同名研究若保存微小正密度，记录它与题面零值的差异，软件列的差值按可证实的配对范围说明。发布表的小数位用于记录显示精度，工程验收采用发布明确给出的适用容差。

用读回的正交平面变换或圆柱轴端点转译斜向支承。圆柱每个节点各自建立径向、切向和轴向，轴上节点仅在只约束轴向时可使用。通用 CalculiX 入口保留等效的全局约束分量或线性方程，合并重叠的自由度约束，参考系证据缺失时停在转译。逐模态核对所移交的平移方程残差，并按输入自由度核对转角。专项预载程序需要其文档列出的支承范围。

面内转译保留原生 X、Y 坐标，将通过平面核对的 XY 中面移到 CalculiX 要求的 z=0，并在 transfer.json 记录原中面高度。若活动壳只读回默认材料，在批准卡的研究 calculation 中用 approved_shell_material 提供 young_Pa、poisson、density_kg_m3 和 provenance。核对题面或其他批准来源，能用同件已分配材料读回交叉核对时保存该证据。原生材料读回和独立转译材料来源均归档。

当批准卡在研究的 `calculation` 中启用 `shell_regions: true` 时，用重开网格的外边界和 CAD 直线、圆弧重建支承节点，并核对各边长度。用平面壳面的范围与面积验证单元唯一归属，逐面读取已启用壳区的保存材料和厚度。查验 `transfer.json` 的 `regions` 和 `fixture_coverage`，记录 API 节点集与几何匹配的偏差及实际移交依据。

## 预载薄壳模态

此入口覆盖平行于全局 XY 的单一均质、各向同性居中薄壳。使用直边 Tri6、已保存的齐次笛卡尔平移夹具，以及参考平面 Direction 1 的均布面内边压。按 CAD 边端点恢复整条外边的二次线段和节点，并逐项对照 API 选边。保存夹具需要消除全部刚体自由度。壳面法向、壳顶底面枚举和三角形连接绕序分别核对。

在 `export-modal-mesh` 的请求中添加 `"archive_shell_prestress": true`。从副本保存并重开 CWR，收据固定两份完整定义、原生节点和连通表、壳面方向及频率选项。参考几何与实际受载边分别读回。保存的参考对象可能对应最后一个空槽，检查其类型并核实剩余实际选边。已绑定 CWR 可只有网格。

方向卡中的 `signed_directions` 按保存边压名给出实际受力方向的全局单位向量，并在 `provenance` 写明箭头图、参考平面和保存符号的核对依据。无载研究使用空方向映射。参考平面压力在某些研究中读回零方向矢量，此时仍需核对受力符号。先用单位一致的应力乘实际壳厚，再按直边二次形函数积分核对各边合力与力矩。

```powershell
python -X utf8 -B $shellPrestress $nativeArchive $directionCard $freshRun --receipt-sha256 $receiptSha256 --ccx $ccx --ccx-sha256 $ccxSha256
python -X utf8 -B $shellPrestress $nativeArchive $directionCard $controlRun --receipt-sha256 $receiptSha256 --ccx $ccx --ccx-sha256 $ccxSha256 --without-geometric-stiffness
```

将 `$shellPrestress` 指向 [modal_shell_prestress.py](../scripts/modal_shell_prestress.py)。旧版重开网格需要用 `--definition-sha256` 固定独立验封的完整定义。工具在 CalculiX 2.23 S6 上求非线性静力基态及其扰动模态，保存力和力矩闭合、膜应力合量、移交节点的位移及频谱。无几何刚度对照保留同一静力步。独立无载研究从自己的 CWR 重开单独计算。按节点覆盖、位移分量和面外振型配对，必要时在同一平衡膜应力上另做薄板能量校核。

分别记录题面提示和保存研究的求解器、软弹簧选项。此入口使用实际保存的关软弹簧工况。自定弱弹簧只能形成明示刚度的稳定性敏感性。理想简支的均匀预应力 Navier 解适合核对量级。保存夹具限制面内平移时，切线取自实际非均匀膜应力。发布软件列、理论列和网格变化各自登记，工程验收采用发布明确给出的适用容差。

此路线会在同一 ASCII FRD 中得到静力位移、力、应力、单分量 `ERROR` 和后续模态。用 `read_ascii_frd_fields` 按字段的分量数读取。静力增量与特征振型分别按步骤配对，再核对节点编号和 CAD 坐标。

## 双螺栓装配的静力基态

用 `reopen-assembly-static` 固定批准的配置、实例树、夹具、承压孔缘与压印、Tet10 节点和单元表，以及仅预紧和工作载荷各自的 CWR。保存实际接触力、活动接触记录、间隙与每根螺栓的带符号载荷。先用 `probe-advanced` 核对原生频率许可。SOLIDWORKS 2026 将原生螺栓连接器用于静力和非线性研究。双栓无穿透基态需要保留原连接与接触的切线贡献。 [原生连接器适用范围](https://help.solidworks.com/2026/english/SolidWorks/cworks/c_Summary_Connectors.htm)

出现授权码 22 时，保存划网 CWR 摘要、返回码和两个静力基态。独立频率复算须先核对基态位移、应力和接触状态，并证明连接耦合、接触切线、质量和支承自由度等价。使用相同物理节点和自由度对照无预紧与预紧的频率和振型。相近或重复频率采用振型组比较子空间，并记录模态分组依据。

在双栓预紧及工作载荷对照中，分别绑定各自的批准请求、静力 CWR 和实际结果步。对照原生节点及连通表的完整摘要，并分别记录两步的终态活动接触单元。用工作载荷副本试验 `ConvertStudy2` 时保留请求的网格复制标志、原始返回码和转换前后的网格指纹。SOLIDWORKS 2026 SP5.2 的已核验频率许可返回 22，原双栓研究的保网格转换返回 1。连接件力和接触力可验证静力状态，接触及连接切线与质量算子的等价性仍需独立证据。

## 预载实体模态

此入口覆盖单个均质各向同性实体的直边 Tet10、全局坐标轴对齐的有限平面和直边支承，以及一个或多个均布笛卡尔总力。每项力选择一个平面并提供研究保存的方向和 N 或 lbf 值。夹具使用齐次平移。面载荷按恒定方向的外载力处理。几何、材料、力矢量或支承有其他物理影响时，按对应工况确认求解策略。

在 `export-modal-mesh` 的请求中添加 `"archive_solid_prestress": true`。按研究单独建档，保留保存前及重新打开的材料、载荷和夹具节点。收据固定 CAD、CWR、重开的节点和连接表，以及两份完整元素表与定义。CWR 结果字段是否存在单列登记。重开的定义解析直边端点和有限平面区域。独立移交从 Tet10 外表面恢复节点集，要求和原生节点一致，同时核对选边长度、受载面积及刚体自由度约束秩。均布牵引通过二次三角形的一致积分分配至边中节点，并核对合力与合矩。

~~~powershell
pwsh -NoProfile -File $nativeTool -Action export-modal-mesh -InputFile $request -OutputDirectory $nativeArchive
python -X utf8 -B $prestressTool $nativeArchive $independentRun --receipt-sha256 $receiptSha256 --modes 16
python -X utf8 -B $prestressTool $nativeArchive $ccxRun --receipt-sha256 $receiptSha256 --modes 16 --ccx $ccx --ccx-sha256 $ccxSha256
~~~

将 `$prestressTool` 指向 [modal_prestress.py](../scripts/modal_prestress.py)，并使用新的输出目录。收据的 SHA-256 从独立核对获得。已有完整的旧版重开定义时，可用 `--definition-sha256` 固定该定义。几何容差以 m 给出，默认 `3e-7`，可按原生坐标的有效精度调整。早期档案仅有研究名和网格类型时，重新导出完整定义。

默认复算在小位移预载下求 `K+Kg`，按直边 Tet10 独立积分一致质量。加 CalculiX 2.23 时另以收敛的几何非线性静力基态求 `*STEP,PERTURBATION` 和频率，并输出同一静力历程上的切线、质量和自由度表。用双精度模态、FRD 和另一组装输出复核特征残差、质量正交及切线正定。两条路线各保存反力、力矩、平均应力、Hz 和全谱振型。有独立无载研究时重开其自身 CWR 并单独求基频。检查模态配对时核对两档的物理节点对应、位移方向与振型族。

截面质心与支承线有偏心时，核对横向反力偶、应力沿截面的变化和基态弯曲。整侧面导向可改变横向振型族。将发布的理论值和软件值分别与相应物理量配对。记录发布说明能证实的求解器、网格和设置范围，同时登记保存研究与独立解的实际方法。没有适用的发布验收容差时，保留 `indeterminate`，并另外登记网格收敛和切线敏感性。

## XY 平面梁架的全谱顺位

对等截面直梁组成的 XY 梁架，先核对物理端节点、共用接头和支承方向。根据梁单元两端的连接号确认共节点，区分截面定向节点。对连接三条或更多物理线段的受限节点，在对应的 `supports` 条目中填写 `points_m` 和各点的 `joint_valence`。同一条目中的点应有相同连接数。原生选区有条目时，按节点号或可唯一映射的选中顶点几何核对完整集合。任何未解析、缺少或额外的接头均须核实后重跑。通用选区读回完全为空时，可在只读工作副本上逐个隔离保存的夹具，通过原生符号的位置核实端点或中心归属，随后恢复夹具状态，再按批准卡上的位置移交。保存的夹具分量和几何位置分别取证。XY 分族要求参考平面的局部轴与同名全局轴平行。

在研究的 `calculation` 中设置 `"engine": "beam"` 和 `"mode_family": "xy"`。核对刚度和质量的面内与面外耦合后，按 `UX/UY/RZ` 和 `UZ/RX/RY` 分别求解并合并特征值。`mode_count` 是需保存的全谱阶数。使用发布全谱编号填写 `metrics[].modes`，输出保留全谱和 XY 子序号。允许用独立平面框架检查 XY 子序号，轴向平移采用一致质量。

简并组使用同一组 `metrics[].modes` 登记各支。用 `shape_points_m` 给出各档可定位的共用梁中线采样点。平移取自节点或线性轴向与 Hermite 弯曲插值。`xy-shapes.json` 保留各支位移，跨网格计算组的子空间 MAC、主角度及频率范围。填写 `xy_subspace_mac_min` 时，研究须有采样点和至少一个批准的指标组。每组须在两档及以上原生网格保存所需振型，由验封回执的 `modal_xy_subspaces` 汇总。分别说明理论列和软件列的差异。保存材料字段与题面冲突时，对受影响模态做敏感性复算并保留两处来源。

## 自由圆梁

对均质实心圆截面的完整圆环，从 CAD 确认中心、法向、中心线半径、孔口半径和截面直径。用端面面积、CAD 体积和密度复核截面常数及整环质量。用保存研究核对夹具、载荷、软弹簧、预载和梁端释放。半径或直径标注冲突时，记录表述和图上的尺寸起止点，保留各自几何的独立解。保存材料的 `E`、`G`、密度和泊松比字段均随定义归档。显式 `E`、`G` 与泊松比不一致时，可用前两者组装梁矩阵，用其推得的泊松比计算圆截面剪切修正，再用题面材料复算敏感性。

从 `export-modal-mesh` 归档同一 CWR 的完整 `elements-native.csv`。对核实为两端点加定向点的梁记录，以前两列节点号建图，以第三列核对定向偏移。确认物理节点和边形成唯一单闭环，每个顶点连接两条边。坐标重合的闭合端号保留映射。重复边经几何、定向和构件归属确认只对应一根物理梁后，才启用 `merge_repeated_segments`。证据保留全部原生行、重复行号及实际入模的边。对重复边影响有疑义时，补查保留重复刚度和质量的敏感性，或加密到可核验的唯一连线。

用 [modal_ring.py](../scripts/modal_ring.py) 在重开梁网格上运行独立 Timoshenko 求解。卡片提供 `center_m`、`ring_normal`、`centerline_radius_m`、`section_diameter_m`、`mode_count` 和 `mode_groups`。长度用 m。可按几何精度指定 `geometry_tolerance_m`。原生档读取已归档的梁材料。均匀环用 `material` 中的 `young_Pa`、`density_kg_m3`，以及 `shear_Pa` 或 `poisson`。用新的输出路径保存频率、物理端点顺序、振型和傅里叶系数。

~~~powershell
python -X utf8 -B $modalRing $card $output --native $nativeArchive
python -X utf8 -B $modalRing $card $fineOutput --native $fineArchive --compare-to $output
python -X utf8 -B $modalRing $uniformCard $uniformOutput --segments $segmentCount
~~~

先用三个平动和三个绕环心转动的刚体基检查刚度残差、质量与求得的零模态空间。弹性组用极坐标平移和转角的周向波数区分面内与面外弯扭。跨网格以完整物理子空间的主角余弦平方核对重根，比较组频率范围或均值。若发布只列出重根的一阶，取该阶频率并保留完整的二维子空间和另一阶证据。发布表只有刚体说明时，按模态数比较。发布频率的描述性偏差、工程验收容差与空间离散筛查各自登记。

## 串联集中质量系统

当两个或更多物体各保留平行于同一轴的一个平动自由度，且线性弹簧只耦合相邻位置时，可用 [modal_lumped.py](../scripts/modal_lumped.py) 从质量和刚度计算各阶。按物理顺序给出 `coordinate_ids`、`masses` 和 `ground_stiffnesses`。第 i 项 `coupling_stiffnesses` 连接第 i 和第 i+1 个坐标，零值表示断开的连接。已有双质量卡可继续使用单项 `coupling_stiffness`。`unit_system` 取 `SI`（kg、N/m）或 `IPS`（lbf·s²/in、lbf/in）。

```powershell
python -X utf8 -B $modalLumped $inputCard $newModalEvidence
```

用题面质量，或以每个实例保存的研究密度乘以自身 CAD 体积。多个实例共用零件文件时，按各实例的变换、材料和物理位置归属质量。核对夹具留下的平动自由度以及预载和接触影响。输出保留 M、K、rad/s、Hz、振型相位、刚体模态计数、质量正交和力平衡残差。集中参数模型无需空间网格。采用原生实体网格独立复算时，将实际网格层级和连接转译随解归档。

多张题图与保存研究的质量或密度标注有差异时，保留原值，各自用可核实的刚度计算。验封后，按题图条件对照理论列，按同一模态族对照软件列，并保留发布原单位。比较保存研究的集中参数解和原生网格独立解时，先核对实体质量及刚体位移下的投影刚度。有限弹性导致的频率变化与网格细化变化分别计算。求解器输入导出未包含连接器离散时，记录所采用的连接转译、模态能量核验和同工况配对范围。工程验收采用发布明确给出的适用容差。
