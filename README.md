# SOLIDWORKS Simulation Automation

`sw-sim-automation` 为 Windows 桌面上的 SOLIDWORKS Simulation 提供线性静力分析自动化工具。工具覆盖已验证的实体、薄壳与装配工况，用于准备工程输入、执行研究、重开结果及核对验收证据。

[快速开始](#快速开始) · [文档与目录](#文档与目录) · [工程验收与回归](#工程验收与回归) · [MIT 许可证](LICENSE)

## 主要功能

- **原生静力分析**。导入 STEP 并检查零件配置、几何和研究定义。复算已有实体静力研究，或为符合条件的模型建立固定面重力、实体均布面力、等厚薄壳自重或边总力研究。[原生执行器手册](skills/solidworks-static/references/runtime.md) · [薄壳边总力](skills/solidworks-static/references/shell-bending.md)
- **结果复核与验封**。从重开的模型和 CWR 结果文件读取位移、应力和反力，核对网格变化和载荷平衡，并以 SHA-256 将求解工件与批准输入绑定。对符合条件的 Tet10 实体网格，还可独立复算线弹性屈曲因子。[数值核验与参考配对](skills/solidworks-static/references/gates.md) · [实体弹性屈曲复算](skills/solidworks-static/references/solid-buckling.md)
- **工程验收**。按批准的 CAD 版本和工况固定输入摘要，以原生重开记录和独立参考核对指标、取值口径与容差。通过 `evaluate` 汇总多工况的有效性、达标状态和待补证据。[工程验收入口](evaluation/grading.md#多工况裁决) · [验收门槛](skills/solidworks-static/references/gates.md)

## 运行环境

| 用途 | 依赖 |
| --- | --- |
| 原生执行器与离线验封 | Windows x64、PowerShell 7（`pwsh`）和带 64 位 C# 编译器的 .NET Framework。 |
| 原生建模、求解与读回 | 已启动的 SOLIDWORKS 桌面程序、已加载的 Simulation 插件及对应研究所需的授权。仓库有 SOLIDWORKS Simulation 2026 SP05.2 的实机记录。[实机验证记录](evaluation/verification.md) |
| Python 评测与几何工具 | Python 3.11 或更新版本。按工具需要安装额外依赖，例如 STEP 截面检查所需的 `cadquery-ocp-novtk` 或 `cadquery-ocp`。截面、端边和重建适配层兼容 OCP 7 与 8。[STEP 几何检查](skills/solidworks-static/references/step-sections.md) |

## 快速开始

在 PowerShell 中克隆仓库并进入项目目录。

```powershell
git clone https://github.com/zarcherlot/sw-sim-automation.git
Set-Location sw-sim-automation
```

### 用 PowerShell 检查模型

启动 SOLIDWORKS 并加载 Simulation 插件。在仓库根目录执行以下命令，将仓库附带的矩形中面 STEP 导入为原生零件，再只读检查导入结果。每次运行都会使用新的临时目录。

```powershell
$tool = './skills/solidworks-static/scripts/sw-static.ps1'
$step = './evaluation/cases/shell-bending/rectangular-midsurface.step'
$run = Join-Path ([IO.Path]::GetTempPath()) ('sw-sim-' + [guid]::NewGuid().ToString('N'))

pwsh -NoProfile -File $tool -Action import-step -InputFile $step `
    -OutputDirectory "$run/import" -NativeWaitSeconds 60
if ($LASTEXITCODE -ne 0) { throw 'STEP 导入失败。' }

$import = Get-Content -LiteralPath "$run/import/import.json" -Raw | ConvertFrom-Json
pwsh -NoProfile -File $tool -Action inspect -InputFile $import.model `
    -OutputDirectory "$run/inspection" -NativeWaitSeconds 60
if ($LASTEXITCODE -ne 0) { throw '零件检查失败。' }

Get-Content -LiteralPath "$run/inspection/inspection.json" -Raw
```

`import.json` 记录 STEP 和原生零件的路径与 SHA-256。对这个示例，`inspection.json` 应报告单一配置和空的研究列表。自己的零件可直接作为 `inspect` 的 `-InputFile`，执行前请保存并关闭该零件。[静力复算与请求格式](skills/solidworks-static/references/runtime.md#复算保存的研究)

### 在 Codex 中使用

从仓库根目录执行以下命令，将工程分析技能安装到项目的 `.agents/skills`。[Codex 技能目录约定](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills)

```powershell
New-Item -ItemType Directory -Path '.agents/skills' -Force | Out-Null
Copy-Item -LiteralPath 'skills/solidworks-static' -Destination '.agents/skills' -Recurse
```

在 Codex 中打开仓库目录，用 `$solidworks-static` 发起工程分析，附上批准的零件或装配体、配置或研究名称、工况及待查指标。需要判定达标时，同时提供判据和来源。[静力分析入口](skills/solidworks-static/SKILL.md)

## 文档与目录

| 目录 | 内容 |
| --- | --- |
| [`skills/solidworks-static/`](skills/solidworks-static/) | 单件分析技能、PowerShell 入口、C# 执行器和输入文件规范。[技能说明](skills/solidworks-static/SKILL.md) · [JSON Schema](skills/solidworks-static/native/contracts/) |
| [`skills/solidworks-sim-benchmark/`](skills/solidworks-sim-benchmark/) | 开发回归批次、验封台账与 Excel 汇总工具。[技能说明](skills/solidworks-sim-benchmark/SKILL.md) |
| [`evaluation/`](evaluation/) | 工程验收入口、示例、离线回归与参考判据。[验收协议](evaluation/grading.md) · [验证记录](evaluation/verification.md) |

## 工程验收与回归

保存批准的模型与分析请求，按适用入口保存求解工件和独立重开证据。用 `verify` 核对工件及摘要，用 `compare-metrics` 在同一工况、测区、分量和单位下对照独立参考。多工况判据可由 `evaluate` 统一核验。[验收输入与调用](evaluation/grading.md) · [原生运行与验封](skills/solidworks-static/references/runtime.md)

仓库附带从 STEP 导入、分档求解到验封与判据核对的薄壳示例。验证工具版本时，可将 `skills/solidworks-sim-benchmark` 复制到项目的 `.agents/skills`，再用 `$solidworks-sim-benchmark` 组织开发回归。[薄壳示例复现](evaluation/cases/shell-bending/replay.ps1) · [回归批次](skills/solidworks-sim-benchmark/SKILL.md)

完整离线回归使用 Windows x64、Python 3.11 x64、PowerShell 7（`pwsh`）和 64 位 .NET Framework C# 编译器。编译器应位于 `%SystemRoot%\Microsoft.NET\Framework64\v4.0.30319\csc.exe`。Windows 上的离线验封会用它编译 C# 检查程序。安装依赖后，回归在本机读取测试夹具，无需启动 SOLIDWORKS 或加载 Simulation 插件。

从仓库根目录在 PowerShell 7 中执行以下命令。`requirements-test.txt` 固定 NumPy、SciPy、scikit-fem 和 meshio。`requirements-test-geometry.txt` 同时安装 OCP，开启 STEP 截面、薄壳端边和重建测试。只需运行基础回归时可改用 `requirements-test.txt`，缺少 OCP 的几何测试会跳过。将虚拟环境的 `Scripts` 加入 `PATH`，使 PowerShell 子进程也使用同一解释器。[基础依赖](requirements-test.txt) · [完整几何依赖](requirements-test-geometry.txt)

```powershell
$testEnv = Join-Path ([IO.Path]::GetTempPath()) 'sw-sim-offline-tests'
python -m venv $testEnv
$env:PATH = "$(Join-Path $testEnv 'Scripts');$env:PATH"
$env:PYTHONUTF8 = '1'
python -m pip install -r requirements-test-geometry.txt
if ($LASTEXITCODE -ne 0) { throw '测试依赖安装失败。' }

foreach ($suite in 'evaluation', 'skills/solidworks-static/tests', 'skills/solidworks-sim-benchmark/scripts') {
    python -B -m unittest discover -s $suite -p 'test_*.py'
    if ($LASTEXITCODE -ne 0) { throw "回归失败：$suite" }
}
```

在断网机器上安装时，可在同为 Windows x64 和 Python 3.11 的联网机器上用 `python -m pip download -r requirements-test-geometry.txt -d wheelhouse` 预备安装包，再用 `python -m pip install --no-index --find-links wheelhouse -r requirements-test-geometry.txt` 安装。GitHub Actions 在 Windows 上使用完整依赖并运行上述三套发现式回归。[离线回归工作流](.github/workflows/offline-regression.yml)

## 贡献

欢迎提交 Issue 或 Pull Request。报告问题时，请附 SOLIDWORKS 与 Simulation 版本、复现命令、预期与实际结果，以及可共享的最小输入和日志。修改求解、读回或验收逻辑时，请附相应的回归结果。

## 许可证

本项目的代码和文档采用 MIT 许可证。SOLIDWORKS、Simulation 及外部算例数据适用各自的许可条款。[许可证全文](LICENSE)
