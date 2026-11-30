[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$OutputDirectory,
    [Parameter(Mandatory)][string]$GeometryPython,
    [ValidateRange(0,2147483)][int]$NativeWaitSeconds = 60
)

$ErrorActionPreference = 'Stop'
$root = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory)
if (Test-Path -LiteralPath $root) { throw "Choose a new output directory: $root" }
$repo = (Resolve-Path -LiteralPath "$PSScriptRoot/../../..").ProviderPath
$scripts = "$repo/skills/solidworks-static/scripts"
$tool = "$scripts/sw-static.ps1"
$step = "$PSScriptRoot/rectangular-midsurface.step"
$run = "$root/run"
$approvedDirectory = "$root/approved"
$evaluator = "$root/evaluator"
New-Item -ItemType Directory -Path $approvedDirectory,$evaluator -Force | Out-Null

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
function Invoke-Native([string]$Action, [string]$InputPath, [string]$OutputPath, [string[]]$Options = @()) {
    Invoke-Checked 'pwsh' (@('-NoProfile','-File',$tool,'-Action',$Action,'-InputFile',$InputPath,
        '-OutputDirectory',$OutputPath,'-NativeWaitSeconds',$NativeWaitSeconds) + $Options)
}
function Read-Json([string]$PathValue) {
    Get-Content -LiteralPath $PathValue -Raw -Encoding utf8 | ConvertFrom-Json -AsHashtable
}
function Write-Json([string]$PathValue, $Value) {
    $Value | ConvertTo-Json -Depth 20 | Set-Content -LiteralPath $PathValue -Encoding utf8
}
function Get-Digest([string]$PathValue) {
    (Get-FileHash -LiteralPath $PathValue -Algorithm SHA256).Hash.ToLowerInvariant()
}

Invoke-Checked $GeometryPython @('-B',"$scripts/step_sections.py",$step,"$root/sections.json",
    '--axis','X','--stations-mm','60','120','180')
Invoke-Checked $GeometryPython @('-B',"$scripts/check_longitudinal_edges.py",$step,"$root/free-edges.json",
    '--axis','X','--stations-mm','0','240','--band-mm','0.001','--point-tol-mm','0.001','--length-tol-mm','0.001','--expected-rails','2')
Invoke-Native 'import-step' $step "$root/import"
$part = Read-Json "$root/import/import.json"
Invoke-Checked $GeometryPython @('-B',"$scripts/check_shell_ends.py",$step,$part.model,"$root/topology",
    '--model-sha256',$part.model_sha256,'--axis','X','--stations-mm','0','240','--band-mm','0.001',
    '--length-tol-mm','0.001','--point-tol-mm','0.001','--wait-seconds',$NativeWaitSeconds)
Invoke-Native 'inspect' $part.model "$root/inspection"
$inspection = Read-Json "$root/inspection/inspection.json"
if ($inspection.configurations.Count -ne 1 -or $inspection.studies.Count -ne 0) {
    throw 'The benchmark expects one configuration and no saved study.'
}

$request = Read-Json "$PSScriptRoot/request.template.json"
$request.model = $part.model
$request.model_sha256 = $part.model_sha256
$request.configuration = $inspection.configuration
$requestPath = "$approvedDirectory/shell-bending.json"
Write-Json $requestPath $request
$inputs = [ordered]@{}
$paths = [ordered]@{ model=$part.model; request=$requestPath; step=$step; topology="$root/topology/comparison.json" }
foreach ($item in $paths.GetEnumerator()) {
    $inputs[$item.Key] = @{ path=$item.Value; sha256=(Get-Digest $item.Value) }
}
$approvalPath = "$approvedDirectory/inputs.json"
Write-Json $approvalPath @{ inputs=$inputs; value_mode='signed' }
$casePath = "$evaluator/case.json"
Write-Json $casePath @{
    kind='shell_bending'; schema_version=1; inputs=$inputs
    expected=@{ mesh_rel_tol=$request.mesh_rel_tol; balance_rel_tol=$request.balance_rel_tol }
}

# Prepare the evaluator's independent target before handing the approved request to the solver.
$reference = Read-Json "$PSScriptRoot/reference.template.json"
$reference.model.sha256 = $part.model_sha256
$reference.model.configuration = $inspection.configuration
$referencePath = "$evaluator/reference.json"
Write-Json $referencePath $reference
$caseHash = Get-Digest $casePath
$refHash = Get-Digest $referencePath
Write-Json "$evaluator/frozen-digests.json" @{ case_sha256=$caseHash; reference_sha256=$refHash }

Invoke-Native 'shell-bending' $requestPath $run
$summary = Read-Json "$run/summary.json"
Invoke-Native 'read-level' "$run/level-$($summary.level_count)/level.json" "$root/readback" @('-CheckSolverListing')
Invoke-Checked 'pwsh' @('-NoProfile','-File',$tool,'-Action','check','-InputFile',"$run/summary.json",'-RunDirectory',$run)
$seal = "$root/submission.json"
Invoke-Checked 'pwsh' @('-NoProfile','-File',$tool,'-Action','seal','-InputFile',"$run/summary.json",'-RunDirectory',$run,
    '-InputsFile',$approvalPath,'-OutputFile',$seal)
$sealHash = Get-Digest $seal
$sealHash | Set-Content -LiteralPath "$root/submission.sha256" -Encoding utf8
Invoke-Checked 'pwsh' @('-NoProfile','-File',$tool,'-Action','verify','-InputFile',$seal,'-RunDirectory',$run,
    '-InputsFile',$approvalPath,'-ExpectedSha256',$sealHash)
Invoke-Checked $GeometryPython @('-B',"$repo/evaluation/grade.py",'--case',$casePath,'--case-sha256',$caseHash,
    '--seal',$seal,'--seal-sha256',$sealHash,'--run-dir',$run,'--reference',$referencePath,'--reference-sha256',$refHash,
    '--output',"$evaluator/comparison.json")
