# 实体平面总力研究与节点结果

单一实体、小位移、各向同性线弹性、一处平面固定、另一处平面承受均布向内法向总力时，用 `prepare-face-force` 建立研究，再用 `rerun` 复算。STEP 先用 `import-step` 导入，并用 `inspect` 读取配置和几何。

## 准备工作副本

输入为 UTF-8 JSON。模型使用 SLDPRT 绝对路径和批准的 SHA-256。配置和研究名填写原名。每处面给出面积（mm²）、全局面积质心（mm）和单位外法向。执行器从裁剪后的平面生成临时面体，按均匀面密度取面积质心，并以原面的面积校核面体。匹配结果须唯一。`centroid_tol_mm`、`area_tol_mm2` 可选，缺省均为 0.001，适用于三个小数位左右的输入。按面定义的精度选择容差。外法向按单位向量差的模匹配。[面体质量属性接口](https://help.solidworks.com/2026/English/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.IBody2~GetMassProperties.html)

```json
{
  "model": "C:/job/input/block.sldprt",
  "model_sha256": "<approved SHA-256>",
  "configuration": "Default",
  "study": "Compression",
  "material": {"name": "Linear elastic alloy", "young_pa": 69000000000, "poisson": 0.33},
  "fixed_face": {"area_mm2": 300, "centroid_mm": [-20, 0, 0], "outward_normal": [-1, 0, 0]},
  "loaded_face": {"area_mm2": 300, "centroid_mm": [20, 0, 0], "outward_normal": [1, 0, 0]},
  "force_N": [-500, 0, 0],
  "mesh": {"order": 2, "max_mm": 3.5, "min_mm": 0.8}
}
```

`force_N` 是全局合力矢量。程序按实际加载面的外法向校对向内方向，回读原生选面、法向轴、正的压入总力、单位和均匀分布。`GetDirection` 可能返回法向轴的任一朝向，以外法向乘以负的压入总力得到全局载荷。用节点反力与外载总和复核符号。材料使用 `young_pa` 和 `poisson`。`density_kg_m3` 可在来源明确时给出，此研究为无重力工况。省略时材料卡可显示原生默认密度值，线弹性计算使用给定的弹性常数。

`mesh.order` 取 1 或 2，对应 SOLIDWORKS 的四节点或十节点四面体。上、下限是曲率网格器的名义控制值。曲率模式下，`CreateMesh` 的两个长度参数是最大、最小值。适配器统一用 m 提交，读取网格设置后换算为 mm 并核对。

```powershell
pwsh -File $tool -Action prepare-face-force -InputFile $request -OutputDirectory $preparedDir
```

`face-matches.json` 记录匹配面的实测几何和持久引用。`definition.json` 记录材料、夹具、载荷及小位移选项。`prepared.json` 记录已保存副本和网格设置。用其中的 `model`、`model_sha256`、`study` 和 `configuration` 建立 `rerun` 请求，在新的目录中求解和验封。[复算及验封](runtime.md#复算保存的研究)

## 重开实体节点结果

`read-solid-fields` 的请求包含 `model`、`model_sha256`、`cwr`、`cwr_sha256`、`study` 和 `configuration`。模型与 CWR 用绝对路径，摘要可取自已验封的工件清单。执行器重开小位移实体静力研究，核对结果目录和对应 CWR 的路径。

```powershell
pwsh -File $tool -Action read-solid-fields -InputFile $readbackRequest -OutputDirectory $readbackDir
```

`fields.json` 给出全模型第 1 步的 URES（mm）、节点 von Mises、最大主应力和节点最大剪应力（MPa），附控制节点和模型全局坐标（m）。节点最大剪应力取原生应力强度 INT 的一半，`INT = P1 − P3`，两主应力来自同一节点。把原生的节点应力恢复约定同用途要求或参考输出配对。用位移分量另行重算模量时，为两个 API 返回通道的单精度舍入留出相称的比较窗口。

`fixed_face_node_reactions` 以网格节点号合并固定面选区，按全局坐标求反力（N）和关于全局原点的反力矩（N·m）。读取缺少的节点会记录失败原因。将该选区与实际支承集核对。有其他支承类型时，把对应反力一同计入力和力矩平衡。另用固定面节点位移核查约束参与性。

## 网格协议取证

验封后，从生成参考值的工程或网格文件核对实际单元。对于 UNV 文件或包含 UNV 的工程归档，可检查节点数据集 2411 和单元数据集 2412。选择与求解或结果对应的网格成员。输出包括实际连接数的单元分布，以及按四节点／十节点区分的四面体阶次。坐标范围按文件所存数值输出，比较几何时按来源约定核对单位。

```powershell
python "$skill/scripts/unv_mesh_inventory.py" $meshFile
python "$skill/scripts/unv_mesh_inventory.py" $projectArchive --member $meshMember
```

当参考值依赖具体网格协议时，把任务文本、保存的选项和实际单元作为配对证据。对枚举属性先解析名称，再用单元连接数核实。比较应力时同时记录控制位置，必要时对照参考与原生的节点应力恢复方式。[参考配对门禁](gates.md)
