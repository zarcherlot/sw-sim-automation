# 工程机械载荷与独立复核

先记录机械连接、局部坐标系、真实支承与载荷方向、力臂、姿态、材料、运动阶段和数据来源。新建、重开、划网、求解、物理平衡及独立目标判定分别取证。下述 Python 工具只提供独立计算和反例检查。它们不会创建原生研究或写回台账。

## 箱梁臂架与油缸

```powershell
python -B scripts/machine_case.py $request --sha256 $approvedDigest --output $newReport
```

使用 Python 3.11 及仓库 requirements-test.txt 所列数值库。从技能目录执行。命令只接受新输出文件。输入为 UTF-8 JSON 对象。模型限定为均匀薄壁闭口矩形箱梁、固定根部、正局部 x 沿梁轴、y 为宽、z 为高，端面可偏心。弯曲采用 Euler–Bernoulli 梁，扭转采用 Bredt 单室薄壁近似。弯矩、扭转剪应力、弹性变形和反力平衡分别输出。梁根热点、局部屈曲、管路损失、摩擦、铰接多体约束和接触需另行建模。

| 字段 | 约定 |
| --- | --- |
| schema | `box-cantilever-v1` |
| section | length_mm、width_mm、height_mm、wall_mm、young_MPa、poisson、density_kg_m3 |
| gravity_m_s2 | 世界系三分量加速度。随姿态旋转的是构件 |
| poses | 非空列表。每个姿态有唯一 name、从局部到世界的 3×3 正交旋转 rotation、根部 translation_mm 及 forces |
| forces | 每项给出局部 point_mm、世界系 force_N 和局部 local_moment_Nmm。自由矩可明确填零向量 |
| cylinder | 可选。每姿态支持一个油缸，给出世界系 base_mm、局部 local_eye_mm、bore_mm、rod_mm、cap_MPa、rod_MPa、unsupported_length_mm、effective_length_factor 和 young_MPa |

液压推力按两个有效面积的压差求得。受压比限定为外露实心圆杆的 Euler 初筛。伸出长度、两端实际约束和缸筒导向应独立确定。模型不会由载荷反推液压回路压力或额定起重量。

## 其他可复用接口

- `machine_loads.py` 提供三维刚体姿态和力矩、圆柱分面选区、全周网格选区、加权远程载荷及径向间隙弹簧。CAD 输入需提供有向法线和真实修剪面积。矩形参数分片使用 `cylindrical_faces`，不规则修剪转外表面网格复核。径向弹簧仅作无摩擦对称接触对照。
- `solid_wrench.py` 在同一四面体网格上比较等节点和面积权重。一次或直边二次位移，长度 mm、力 N、密度 kg/mm³。检验支承、合力、力矩、自由度残差和正应变能。点载荷耦合对照仍需核实各软件的具体约束。
- `member_response.py` 使用变截面主轴惯性矩、压缩预载与 Hermite 梁，也支持一侧夹紧三侧简支的薄板。用 SI 单位。正向和倒数特征值对照、能量和归一残差限于所选模型。开放截面另查弯扭、畸变和局部模态。
- `plate_opening.py` 处理单圆孔矩形平面应力膜，校验局部坐标、孔位置与全边界。面积加权和一致质量投影只在同一材料的连续区内比较。不得跨材料、焊趾奇点或接触面平滑。
- `response_checks.py` 可检查载荷曲线、冲量与功、频响矩阵峰值、单斜率变幅损伤及多网格变化。疲劳输入采用应力范围和分档循环数。截尾试验、累积超越次数和非正应力范围须先核实。
- `ground_response.py` 检查排水覆盖、流量、残差和坡面有效应力。坡面假设均匀、周期性且零剪胀。 `footing.py` 用 Clarabel、交叉三角网格和弱平衡求条基或不排水圆基的离散承压。位移控制传入弹性模量、泊松比、K₀ 与递增压入深度。地基用 m 和 kPa。实际支腿还需垫板刚度、偏压、分层和现场监测。

## 原生运行

同一桌面上的在线流程使用互斥锁直至独立重开结束。焊缝操作要求批准的零件、实例、配置和面边持久引用。先只读加载壳件再激活装配，避免丢失壳厚。原生创建返回 5 时仅允许经识别的 SOLIDWORKS 34.5.2 和 Simulation 891107 的中英文界面备用路径。读回 CWR 必须同时核对摘要、当前网格和原选区。安装版评分使用登记的 `scripts/evaluator.json`，更新后核实依赖指纹。
