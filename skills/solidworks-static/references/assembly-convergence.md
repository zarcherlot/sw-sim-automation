# 装配静力的局部网格收敛检查

先按[装配复算与验封](saved-assembly-static.md)逐档取得清单、调用方保存的清单摘要和批准请求。按项目依据在比较前冻结固定测区、粗至细的网格倍率、变化限值和控制点允许移动距离。每个测区运行一次。可用 Python 3.11、NumPy、SciPy、PowerShell 7 和本机离线验封环境。命令不启动 SOLIDWORKS。

```powershell
python -B scripts/assembly_convergence.py $plan --sha256 $approvedPlanSha256 --output $newReport
if ($LASTEXITCODE -ne 0) { throw '装配测区未通过收敛门禁' }
```

## 计划文件

以下数字为开发诊断示例。将路径和摘要替换为批准证据。每个档位指向独立目录。计划为 UTF-8 JSON，命令只写新文件。

```json
{
  "schema": "assembly-convergence-v1",
  "frame": "model_global",
  "region": {"min_mm": [0, -12, 12], "max_mm": [15, 5, 18]},
  "stress": {
    "measure": "nodal_von_mises_max", "unit": "MPa",
    "max_relative_change": 0.02, "max_drift_mm": 1
  },
  "displacement": {
    "measure": "nodal_resultant_max", "unit": "mm",
    "max_relative_change": 0.02, "max_drift_mm": 1
  },
  "mesh_scales": [1.2, 0.85, 0.65],
  "levels": [
    {"manifest": "D:/runs/coarse/assembly-static-manifest.json", "manifest_sha256": "<清单摘要1>",
     "approved_request": "D:/approved/coarse.json", "request_sha256": "<批准请求摘要1>"},
    {"manifest": "D:/runs/fine/assembly-static-manifest.json", "manifest_sha256": "<清单摘要2>",
     "approved_request": "D:/approved/fine.json", "request_sha256": "<批准请求摘要2>"},
    {"manifest": "D:/runs/finer/assembly-static-manifest.json", "manifest_sha256": "<清单摘要3>",
     "approved_request": "D:/approved/finer.json", "request_sha256": "<批准请求摘要3>"}
  ]
}
```

`region` 可用装配模型全局系的闭合坐标框、单个批准面组或二者交集。例如仅取一个实例的面组时填写 `{"face_group":{"item":"Support","selection_index":0,"component":"Base-1"}}`。坐标框包含所有落在其中的实例节点。重合接触面若需区分两侧，必须绑定对应的面组。全局检查可用涵盖全部几何的固定框。不能逐档追随热点移动测区。

## 取值和判定

- 逐档调用 `sw-static.ps1 -Action verify`，再按清单固定字节读取节点、位移、应力和适用的面节点组。禁止改动输入后沿用批准的计划摘要。输出保留两级输入摘要及各档的 CWR 摘要。
- 保存研究只许改变网格倍率。新建研究还可改变研究名以标识档位。其余批准请求、原生研究定义、网格基准、网格器、质量、软件与插件版本须一致。定义逐字段严格比较，历史导出结构不同也会阻断。遇到差异时查清原因，并在同一环境和原生设置下重算。
- 至少三档。缺失档位可在 `levels` 对应处写 `null` 以报告已有读数，门禁仍拒绝。实测全局网格长度和网格倍率须逐档递减，全局节点数、单元数和测区节点数须递增。每档测区至少三个节点。重复 CWR 或无细化证据不通过。
- 只取第 1 步的节点等效应力最大值和三分量合位移最大值。按节点 ID 连接各表。相邻变化为两值差的绝对值除以前一档绝对值，所有连续变化都须在本量的限值内。零响应不据此放行。各档的全部并列控制位置以 mm 记录。档位间用两组控制点之间的双向最大最近距离检查漂移，每一档都与之前各档比较。
- `stress.converged` 与 `displacement.converged` 分开给出，`transitions` 列出变化及最大漂移。公共阻断原因见顶层 `reasons`。只有全部通过才返回 0。缺证、摘要错误、定义变化、漂移或变化超限返回 2。严重输入错误时只给出顶层失败及原因。
- 本工具只检查给定测区和取值口径的网格稳定性。节点峰值可能受接触边缘、刚性耦合或奇异点影响。仍需核对局部网格质量、接触状态、力分配、结构应力和独立设计阈值。通过本检查不能单独判定强度或寿命。
