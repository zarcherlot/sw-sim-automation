# 从轴对称温度和位移场核验热弹性 G

适用于均匀各向同性小应变线弹性体、平面圆盘裂纹、沿整圈一致的径向扩展和关于裂纹面的镜像对称。下述域积分要求支撑域内无体力、裂面无外加载荷、热膨胀系数为常数。先从模型确认这些条件、上裂唇自由以及盘外韧带法向连续。接触、外加载荷、非均匀材料或温度相关材料需要相应的额外虚功项。

## 热场传递和能量

保存稳态步、材料、无应力温度和与位移网格相配的节点温度。以 $\Delta T=T-T_\mathrm{ref}$ 定义本征应变 $\alpha\Delta T I$。弹性势能密度为 $W=\frac12\sigma:(\varepsilon-\alpha\Delta T I)$。定温边界的供热功率取自稳态导热方程的约束行，按流入材料为正逐组求和，再与热源和给定通量检查闭合。对称模型应注明功率对应的物理范围及反射倍数。

令 $r$ 为到旋转轴的距离，$a$ 为裂纹半径，$q\,e_r$ 为单位径向扩展场。$q$ 在裂尖取 1、在外圈之外取 0。上半域体积元 $dV=2\pi r\,dr\,dz$，整圈投影裂纹面积增长率 $dA/da=2\pi a$。上下半域的能量需乘 2。固定空间温度场、向外扩展时的能量释放率为

\[
G=\frac{2}{2\pi a}\int_{\Omega^+}\left[
(\sigma_{rr}u_{r,r}+\sigma_{rz}u_{z,r}-W)q_{,r}
+(\sigma_{rz}u_{r,r}+\sigma_{zz}u_{z,r})q_{,z}
+(\sigma_{\theta\theta}u_r/r-W)q/r
+\alpha\,\mathrm{tr}(\sigma)\,T_{,r}q
\right]dV .
\]

环向项来自环向应变与体积元的一阶变化。最后一项来自空间中固定的温度场在移动积分点处的变化。取 mm、MPa 时结果为 N/mm，1 N/mm 等于 1000 J/m²。对照发布值时，分别核实构成公式的单位、表头和评分键。

## 重取分项积分

[axisymmetric_thermal_j.py](../scripts/axisymmetric_thermal_j.py) 读取原始 NPZ 节点场。依赖为 NumPy 和 scikit-fem。使用半域子午面等参 Quad9，Gmsh 节点顺序为四角、四个边中点和中心。整型数组 `node_ids` 标识节点行，`quad9_node_ids` 存实际标签。`coordinates_mm` 取笛卡尔 $(r,0,z)$，`temperature_C` 存节点温度，`displacement_rz_mm` 和 `displacement_fixed_mask` 分别为两列位移与约束标记。可用 `--prefix` 选择同一文件内保存的另一档字段。

请求 JSON 包含 `front_radius_mm`、`plane_z_mm`、`young_MPa`、`poisson`、`alpha_per_K`、`stress_free_temperature_C` 和 `crowns_mm`。每个积分域用一对物理内、外半径定义。五次光滑过渡的 $q$ 在节点上取值后经同一 Quad9 插值。可用 `quadrature_order` 核查积分精度，默认 9，对应 5×5 点。`coordinate_tolerance_mm` 用于判定前缘和镜面节点，应与几何导出精度相配。

```text
python axisymmetric_thermal_j.py fields.npz request.json fresh-report.json
```

报告保留每个域的五个带符号分量。前三项先用 $\tfrac12\sigma:\varepsilon$ 计算径向、剪切和环向贡献，再加本征应变对能量密度的修正，最后加显式温度梯度项。比较各档时使用固定物理内外半径，同时检查同一网格上各域的差异。用独立裂纹面积导数校验时，将原热场插值到扰动后的物理积分点，在 $a+h$ 与 $a-h$ 分别重求弹性平衡，再计算 $-(U_+-U_-)/(A_+-A_-)$。

## 裂唇取值与原生证据

用张开位移复核时，固定物理测距、拟合基底和符号。记录首个采样距离与首单元长度之比。比较包含首圈与剔除首圈的结果时，分别固定点集和拟合基底做交叉对照。首节点随网格向裂尖移动，其 $u_z/\sqrt{s}$ 相对误差可能持续存在。固定物理测距和多个积分域可独立核查这种敏感性。[二阶裂唇的物理测距与拟合](mode-i-crack-opening.md)

SOLIDWORKS 原生热研究应记录绝对温度的单位、数值、求解码和重开温度场。对应结构研究核查温度来源、步号及无应力参考。若热研究返回授权码 22，保存建网及求解阶段的 CWR、返回码和结构侧实际运行记录。失败调用也可能改变 CWR 内容，须结合网格、求解日志、重开 Results 和所需场判断可用性。将独立开源温度和位移的来源分别写入其结果记录。
