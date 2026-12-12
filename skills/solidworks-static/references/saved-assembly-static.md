# 复算已保存的装配静力研究

`rerun-assembly-static` 从批准的 SLDASM 与组件文件生成一档 SOLIDWORKS Simulation 静力结果。一个请求锁定一项研究、一个 CAD 配置和一个网格倍率。多档使用各自的请求与全新目录。

## 确认适用域

现有研究须使用小位移、高质量 Tet10 和线弹性各向同性材料。当前平衡读回覆盖固定面夹具、粘结或自由相互作用、单选区的均布面力或直边力、点力，以及全装配重力。分量力使用装配全局 XY 参考平面，法向面力使用平面。全装配重力使用相同的全局 XY 基准、SI 单位和每实例一个有明确研究密度的实体。销连接覆盖跨两个实例圆柱面的两端销，包括其转动弹簧。关闭大位移、惯性释放、软弹簧、面内效应、自动自适应与外场移交。带新增质量或强度检查的销、其他连接件、摩擦或无穿透接触、组件级相互作用覆盖以及其他夹具、载荷和材料类型需用对应的专项流程。

所有参与组件须为装配目录内独立保存的 SLDPRT 或 SLDASM。可用子目录和多层装配，同一文件可出现多次，各实例独立核对。参与文件的基本文件名须唯一。磁盘依赖树须与所批准配置的已解析实例相符。重新运行前关闭同名装配与组件文档。先对批准 CAD 用 `read-assembly-static` 获取 `component_instances`，加 `"include_boundary_inventory": true` 可同时确定原生条目、槽位和所属实例。以各文件实际字节的 SHA-256 固定批准输入，保留已核对的原生实例清单。

## 准备请求并运行

```json
{
  "model": "D:/approved/bracket.SLDASM",
  "model_sha256": "<SHA-256>",
  "study": "Static 1",
  "configuration": "Default",
  "component_sha256": {"parts/Arm.SLDPRT": "<SHA-256>"},
  "component_instances": {
    "Arm-1": {
      "file": "parts/Arm.SLDPRT",
      "configuration": "Default",
      "transform": [1,0,0,0,1,0,0,0,1,0,0,0,1,0,0,0]
    }
  },
  "mesh_scale": 0.75,
  "face_groups": [
    {"item": "Force-1", "selection_index": 0, "component": "Arm-1", "selection_source": "saved_study"}
  ],
  "balance": {"force_tolerance_N": 0.01, "moment_tolerance_Nm": 0.001}
}
```

`component_instances` 的键沿用原生实例名。嵌套组件用完整名称，例如 `Housing-1/Arm-1`。变换沿用 SOLIDWORKS `Transform2.ArrayData`，平移单位为 m。至少指定一个面组。已保存选面按条目、零基槽位和实例绑定。独立选面使用 `"selection_source": "cad_face"` 和从批准装配取到的 `face_id`。对已保存选面也可附带 `face_id` 核对同一实体。平衡门限用本案的工程依据给出，采用反力和反力矩残差的绝对向量模。上面的数值用于示例。

```powershell
pwsh -NoProfile -File $tool -Action rerun-assembly-static -InputFile $approved -OutputDirectory $run -NativeWaitSeconds 120
```

执行器在原生会话锁内打开批准配置，读回材料、选区、载荷、夹具和连接。在 `work/` 复制批准文件并改写装配引用，再核对磁盘依赖、实际加载路径、实例配置、变换及选区持久 ID。按保存的网格器与网格控制划网。无网格且无保存尺寸时采用原生几何默认长度。倍率只作用于全局尺寸和对应容差或下限，逐案核对实际网格计数与关心的结果量。[磁盘引用读回 API](https://help.solidworks.com/2023/english/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.ISldWorks~GetDocumentDependencies2.html)

`mesh.json`、`solver.json` 和 `save*.json` 保存各阶段的原生返回码。`solver-logs/` 留存本次生成的原生日志，实际方程求解器字段在可配对的 OUT 出现时填写。`assembly-static-solve.json` 在保存后的关闭操作前固定批准请求、工作 CAD、原生回执和新 CWR 的摘要。求解进程关模并退出后，启动另一个原生适配器进程从磁盘重开，按本次路径、摘要、研究和配置定向读取。两次原生操作沿用同一 SOLIDWORKS 会话锁。重开详情保留在同级独立运行目录。

## 取值与验封

`reopened/result.json` 记录模型全局坐标下的最大合位移、指定面节点的有符号 UX、UY、UZ 极值及最大节点 von Mises 应力。位移用 mm，应力用 MPa。原生节点、Tet10 连接、位移、节点等效应力、反力和面节点组分别归档。销孔切向位移和面平均沿用[圆柱面投影](cylindrical-displacement.md)，由轴向和测点定义决定符号。

固定面节点反力以 N 记录。力矩由节点位置叉乘反力加原生节点力偶，统一取装配全局原点，单位为 N·m。平衡用保存载荷和几何独立换算的合力与合矩加固定面节点并集的反力与反力矩。共享节点的各夹具值可能重叠，总平衡每节点只计一次。销传力记录原生剪力、轴力、弯矩、扭矩及原始数组。每组数组保留原生索引，选面实例按保存顺序登记。检查跨实例传力时应先核对本案轴和符号约定，整体平衡以外载和外部支承为准。[原生连接件载荷 API](https://help.solidworks.com/2026/English/api/swsimulationapi/SolidWorks.Interop.cosworks~SolidWorks.Interop.cosworks.ICWResults~GetConnectorForces2.html)

`assembly-static-manifest.json` 的新版本为 `saved-assembly-static/2`，验封及重开兼容版本 1。保留调用输出中的清单 SHA-256，独立传给普通 `verify` 入口。验封检查批准请求、持久化引用、成功网格及求解阶段、求解前后 CWR 摘要、另一原生进程取得的重开字段和力矩平衡。已封存的重开定义在 `reopened/definition-reopened.json`，进程和回执绑定在 `reopened/verification.json`。

螺栓验封从原生 16 项数组按保存的螺母到头部轴重算带符号轴力和剪力合量。每端用归档网格坐标查验节点平面、半径及环向覆盖。新运行在求解前留存批准 CAD 承压面的中心、法向及半径。批准工况有无穿透接触时，验封比对结果汇总和独立接触记录，核查两侧实例及保存选区、静力结果步、法向和适用时的摩擦返回码，以及两侧力的矢量和。新接触记录同时绑定批准面 ID 和 CWR 摘要。

在写入清单前和离线验封时，版本 1、2 都按表头和单位读入归档表。核查节点 ID 集合、有限数、行数、Tet10 连接及面组。坐标由 mm 换至 m 后与控制节点比较。用三分量重算全局最大合位移，按节点表重算全局与各测区最大等效应力，逐区核对带符号的 UX、UY、UZ 最小和最大值。允许报告任一并列极值节点，但该节点须属于相应测区且自身取值及坐标一致。等效应力取自已恢复的节点场。这里未从应变重建应力，也不能用离线表格代替 CAD 和 CWR 原生重开。

测区按批准顺序核查条目、槽位、实例和选区来源。新求解在 `cad.json` 的 `work_faces` 记录求解前的选区和面积，并由求解回执绑定。旧档案按保存条目或工作定义中的批准面映射核对。早期独立 CAD 面若只发生组件路径替换，须有同一实例上另一已绑定面的相同替换佐证，否则需重算。

接触两侧力逐分量相加，用两侧力和重算残差的最大绝对值乘以 4 × 2⁻⁵² 估计序列化舍入，限于 10⁻¹² 至 10⁻⁹ N。该限度只用于比较存储和重算分量。两组残差向量模均须独立满足批准的力平衡门限。重读不一致和物理失衡分别报错。

```powershell
pwsh -NoProfile -File $tool -Action verify -InputFile "$run/assembly-static-manifest.json" -RunDirectory $run -InputsFile $approved -ExpectedSha256 $manifestSha
```

再次用 SOLIDWORKS 独立重开时，使用 `reopen-assembly-static`，将结果写到封存目录以外的新目录。该入口先验封，然后以只读方式打开原运行位置保存的工作装配，读取已绑定的 CWR 并比较字段。准备重开请求时写入绝对路径。

```json
{
  "manifest": "D:/runs/level-075/assembly-static-manifest.json",
  "manifest_sha256": "<从原运行输出独立取得的 SHA-256>",
  "approved_request": "D:/runs/approved-075.json"
}
```

```powershell
pwsh -NoProfile -File $tool -Action reopen-assembly-static -InputFile $replayRequest -OutputDirectory $replay -NativeWaitSeconds 120
```

如需分开执行，给新建或复算命令传 `-SolveOnly`，保存标准输出中的求解回执摘要。已生成求解回执但关闭或重开中断时，保留原运行目录，继续使用 `reopen-assembly-static` 和新的输出目录。请求使用以下字段。重开通过后命令在原运行目录生成验封清单。

```json
{
  "solve_receipt": "D:/runs/level-075/assembly-static-solve.json",
  "solve_receipt_sha256": "<从原求解输出独立取得的 SHA-256>",
  "approved_request": "D:/runs/approved-075.json"
}
```

封存证明一个档位的同工况重开一致性。用[装配多档收敛检查](assembly-convergence.md)按固定测区分别检查位移和应力。发布参考另按明确的测区、分量、符号、聚合方式及适用容差判断。发布容差或测点不足时，保留描述性差值与待定原因。
