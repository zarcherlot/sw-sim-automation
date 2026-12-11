# GeoFEM-Bench 0.2.1 Windows 全量基线

北京时间 2026 年 12 月 11 日 14:52:23 至 16:01:45，在 Windows 上运行全部 54 题，聊天耗时 69 分 22 秒。冻结提交为 7b0f1a3fcf6a5ee9e20fe37042e93509fb15002b。54 题均有有限元作答并在时限内封存。官方数值评分为 **0.859（46.37 / 54）**，43 题满分、7 题部分分、4 题零分。独立复评的官方评分表与首次评分逐字节相同。 [基线登记](baseline.json) · [官方评分表](grade-all.md) · [冻结版本](https://github.com/Sompote/GeoFEM-Bench/tree/7b0f1a3fcf6a5ee9e20fe37042e93509fb15002b)

使用 CalculiX 2.23、Python 3.11.3、NumPy、SciPy、scikit-fem 及 Gmsh。六题复用已有模型源码在本轮重算。协调者在封存后调用冻结版的 fembench，关闭报告 judge。执行采用同一 Windows 用户、许可输入与独立评测目录的工作约定。此记录用于本工程的性能回归，官方排名由维护者依据盲跑协议审核。 [提交规则](https://github.com/Sompote/GeoFEM-Bench/blob/7b0f1a3fcf6a5ee9e20fe37042e93509fb15002b/CONTRIBUTING.md#submitting-a-result)

## 结果

| 运行分组 | 题数 | 数值均分 |
| --- | ---: | ---: |
| 复用源码重算 | 6 | 1.0000 |
| 其余线弹性 | 6 | 1.0000 |
| 梁及场地动力 | 7 | 0.9926 |
| 渗流及固结 | 11 | 0.9091 |
| 本构及极限荷载 | 21 | 0.7621 |
| 现场分阶段 | 3 | 0.4729 |

按参考等级的均分为 A 0.9300、B 0.5168、C 0.4729。未满分值如下。

| 算例 | 题级分 |
| --- | ---: |
| gvda-site-response | 0.9480 |
| tunnel-inflow | 0.0000 |
| prandtl-strip-footing | 0.7723 |
| circular-footing-undrained | 0.0000 |
| strip-footing-ngamma-rough | 0.0000 |
| strip-footing-ngamma-smooth | 0.1527 |
| infinite-slope-dry | 0.0782 |
| infinite-slope-seepage | 0.0000 |
| excavation-sukhumvit | 0.6667 |
| embankment-muar | 0.2355 |
| vacuum-pvd-sbia | 0.5166 |

## 影响复用的观察

- 两层渗流在最终报告替换时遇到 Windows 句柄冲突。冻结的答案与较早报告仍可复评，题级得 1.000。后续使用写入完成后立即记录快照的做法，合成超时试验复验通过。
- 隧道涌水未选中排水边界，圆形基础的反力接近零。两份原始有限元输出按零分保留，凸显空边界、通量和荷载量级检查的重要性。
- 三道现场题采用各自报告声明的等效本构与分阶段假设。本次成绩保存这些输出的实际误差。

仓库记录评分表、运行范围及摘要。可重放模型、原始轨迹、评分资料与第三方数据保存在评测工作区。
