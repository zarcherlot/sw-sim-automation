# 带符号应力历程与疲劳

此入口覆盖有明确测区、方向和源证据的单轴应力历程。统一使用 MPa 和秒。验收过的原生或独立场可作为历程来源。比例线弹性工况按同一测区的正负载荷核对带符号应力，再按实际载荷比例和时间重建历程。固定源模型、结果及取点证明。多轴、非比例或含塑性应变历程时，需要相应的疲劳模型。

输入 CSV 的标题为 `time_s,stress_MPa`。时间严格递增，顺序保留载荷转折点。采用有限历程的雨流计数，未闭合部分按半循环计。若以块重复，在全程的同一最大值或最小值开始并结束。计数口径见 [ASTM E1049-85(2023)](https://store.astm.org/standards/e1049)。

请求包括以下字段。

| 字段 | 取值约定 |
| --- | --- |
| `mode` | `constant_amplitude` 或 `variable_amplitude`。 |
| `repeat_blocks` | 当前应力历程的重复块数。 |
| `history_source` | 已验应力来源的 `receipt`、`sha256` 和测区说明 `description`。 |
| `sn_curve` | 明确 `source`、`reference_stress_ratio: -1` 及 `amplitude_MPa_cycles`。表中每行为应力幅和材料失效循环数。 |
| `mean_stress` | `method: "fully_reversed"` 和给定的 `tolerance_MPa`。若工况依据批准的修正 Goodman 模型，使用 `method: "modified_goodman"` 和 `ultimate_tensile_MPa`，压缩均值按零均值上限计。 |
| `criterion` | 工程给定的 `damage_limit` 和判据来源 `source`。 |

```powershell
python -B $fatigueTool $history $request $newResult --history-sha256 $historySha --request-sha256 $requestSha
```

结果报告循环幅值、均值、计数、S–N 对数插值得到的寿命和 Palmgren–Miner 累积损伤。超出 S–N 表范围时停止计算。结果超出已批准损伤限值时写出判定并返回 3。以时间细化后保留同一批转折点的历程核查计数，使用已知循环数的参考工况核查损伤。真实项目采用相同材料、环境、表面和载荷口径的 S–N 数据与工程阈值。
