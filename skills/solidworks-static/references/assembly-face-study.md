# 装配静力的整面场量比较

用于检查同一实体、同一平面的节点等效应力分布和三分量位移分布随网格的变化。先按[局部网格收敛检查](assembly-convergence.md)准备至少三档已验封的装配静力结果和批准计划。每个接触侧、加载面或支承面单独运行，保留原有峰值、热点位置和输入一致性要求。

## 计划与运行

要求 `peak_plan` 为完整的 `assembly-convergence-v1` 计划。`region` 只能包含单个 `face_group`，不得使用局部框、逐档重选或合并两侧。下例由原计划生成一个新计划，阈值是开发诊断示例。运行环境与原收敛检查相同。

```powershell
$peak = Get-Content -Raw -LiteralPath $peakPlan | ConvertFrom-Json -AsHashtable
$peak.region = @{
    face_group = @{
        item = 'Interface A'
        selection_index = 0
        component = 'TwinEccentricBase-1'
    }
}
@{
    schema = 'assembly-face-study-v1'
    peak_plan = $peak
    limits = @{
        relative_area_error = 0.005
        unmapped_fraction = 0.005
        stress_relative_l2 = 0.02
        displacement_relative_l2 = 0.02
    }
} | ConvertTo-Json -Depth 40 | Out-File -LiteralPath $plan -Encoding utf8 -NoClobber
```

预先核定计划、各档摘要、目标实例、限值和 SHA-256，再从技能根目录运行。指定新的结果文件。

```powershell
python -B scripts/assembly_face_study.py $plan --sha256 $approvedPlanSha256 --output $newReport
if ($LASTEXITCODE -ne 0) { throw '整面比较未通过' }
```

## 如何判读

双螺栓工况还可从同一档位执行[承压环传力复核](bolt-transfer.md)，比较实体位移恢复的力、力矩和连接件读数。这一结果与峰值及整面场量的网格检查分别记录。

- `peak_result` 记录[原检查](assembly-convergence.md)的全部结果。档位、定义、证据或网格不可比时终止。单个量峰值超限时仍保留整面诊断。严禁用面均值代替峰值条件。
- 用原生节点 ID 拼接节点、位移、等效应力和 Tet10 表。只认完整的六节点外表面三角形。检查面节点覆盖、共边一致性、退化和折叠、边界闭合及平面性。将每个二次三角形按三个边中点拆为四个子三角形，在子三角形内线性插值。没有在孔洞或不同实例之间补面。
- `levels` 包括 CAD 面积、网格面积、两者相对差、面积加权等效应力均值和均方根、合位移均方根，以及并列应力峰值到最近网格边界的距离范围。边界包括孔缘。距离为零时核查载荷、约束、耦合和边缘效应。仅凭位置无法认定奇异性。
- `transitions` 在前后两档分别按子三角形三点积分。每次在另一档同面内插值，找不到所属三角形的积分点按面积权重记入 `unmapped_fraction`。只在共有区域计算差异。两次均以粗档场量为分母，计算面积积分下差值的 L² 范数除以粗档的 L² 范数。位移先按向量作差，保留方向变化。分母为零时该项不通过。
- 两种采样方向都要通过。每档面积差与每次未覆盖面积占比也须分别满足限值。`field_reasons` 记录整面未通过原因，`converged` 要求原检查和整面条件全部通过。通过返回 0，超限或输入错误返回 2。严重错误可能无结果文件。
- 该诊断针对原生节点等效应力和位移，不能提供接触压强、切向牵引、螺纹应力、局部滑移或疲劳寿命。`design_acceptance` 保留为空。
