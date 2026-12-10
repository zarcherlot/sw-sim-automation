# 混合装配静力的独立重开

`read-mixed-assembly-static` 读取小位移混合网格的现有静力 CWR。当前支持高质量 Tet10 实体配梁或 Tri6 壳，结果取第 1 步。批准模型的装配引用须解析至同一批准目录内的原生文件。先关闭同名装配和组件文档。

请求包括绝对路径 `model` 和 `cwr`、对应的 `model_sha256` 和 `cwr_sha256`，以及 `configuration`、`study`、`component_sha256` 和 `component_instances`。组件文件与实例变换格式沿用[装配静力请求](saved-assembly-static.md#准备请求并运行)。在网格及求解回执中保留网格时和求解后的数据库指纹，再将求解后指纹作为本入口的批准值。

```powershell
pwsh -NoProfile -File $tool -Action read-mixed-assembly-static -InputFile $approved -OutputDirectory $readback -NativeWaitSeconds 120
```

## 结果记录

- `mixed-static.json` 保存实际实例、装配引用、全局和局部相互作用、梁端设置、材料、壳厚、厚度单位及偏置，以及整网格节点反力与关于全局原点的反力矩。
- `nodes.csv` 用 m 记录全局坐标。`displacements.csv` 用 mm 记录全局平移。各档在相同物理位置与相同带符号分量上比较。
- `elements-native.csv` 保留原生连接与填充值。当前实测格式的梁行含两个端节点和一个方向节点，壳行含六个节点，实体行含十个节点。比较梁位移前先识别实体端、梁端和方向节点。
- `stress-native.csv` 保存混合结果对象的节点应力数组，单位 MPa。实体节点按表中的带符号应力分量提取。梁截面力和壳的指定上下表面应力须使用各自的恢复口径。

逐项配对梁的有效截面、壳厚和偏置。全局粘结可由实际受力路径和两侧界面场证实。对轴向控制件，可用实测长度、截面、重力体载和线弹性模量重算截面轴力、位移和支承反力。复用到弯曲、壳偏置或焊缝细节时，使用各自的独立参考与测区。
