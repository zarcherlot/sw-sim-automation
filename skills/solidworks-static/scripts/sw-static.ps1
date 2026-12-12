[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('inspect','solve','rerun','rerun-shell','prepare-face-force','read-solid-fields','read-contact-pair','export-solid-mesh','import-step','read-level','verify-nonlinear-block','probe-advanced','inventory-advanced','export-modal-mesh','modal-assembly','read-assembly-static','read-mixed-assembly-static','rerun-mixed-assembly-static','read-edge-weld-static','create-edge-weld-static','inspect-assembly-cad','create-assembly-static','rerun-assembly-static','reopen-assembly-static','shell-gravity','shell-bending','shell-ends','rebuild-prism','plan','check','seal','verify','export-shell-buckling-mesh','reopen-shell-buckling-mesh','read-thermal-shell','read-thermal','read-assembly-thermal-contact','read-drop-study','rerun-drop','read-plate-boundaries','evaluate')][string]$Action,
    [Parameter(Mandatory)][string]$InputFile,
    [string]$OutputDirectory,
    [string]$OutputFile,
    [string]$RunDirectory,
    [string]$InspectionFile,
    [string]$InputsFile,
    [string]$ExpectedSha256,
    [string]$ContractFile,
    [string]$ContractSha256,
    [string]$InputsSha256,
    [string]$EvaluatorFile,
    [string]$EvaluatorSha256,
    [string]$RemoteLoadEvidenceFile,
    [string]$RemoteLoadEvidenceSha256,
    [ValidateRange(0,2147483)][int]$NativeWaitSeconds = 0,
    [switch]$CheckSolverListing,
    [switch]$ImportAsMultibodyPart,
    [switch]$SolveOnly
)
$ErrorActionPreference = 'Stop'
if (([bool]$RemoteLoadEvidenceFile -ne [bool]$RemoteLoadEvidenceSha256) -or ($RemoteLoadEvidenceFile -and $Action -ne 'verify')) {
    throw 'Remote-load evidence requires -Action verify and both -RemoteLoadEvidenceFile and -RemoteLoadEvidenceSha256'
}
if ($CheckSolverListing -and $Action -ne 'read-level') { throw '-CheckSolverListing requires read-level' }
if ($ImportAsMultibodyPart -and $Action -ne 'import-step') { throw '-ImportAsMultibodyPart requires import-step' }
$assemblySolve = $Action -in 'create-assembly-static','rerun-assembly-static'
$mixedSolve = $Action -eq 'rerun-mixed-assembly-static'
if ($SolveOnly -and !$assemblySolve -and !$mixedSolve) { throw '-SolveOnly requires an assembly static solve action' }
function FullPath([string]$PathValue) {
    $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($PathValue)
}
$inputPath = (Resolve-Path -LiteralPath $InputFile).ProviderPath
if ($Action -eq 'evaluate') {
    if (!$ExpectedSha256 -or !$ContractFile -or !$ContractSha256 -or !$InputsFile -or !$InputsSha256 -or !$OutputFile) {
        throw 'evaluate requires -ExpectedSha256, -ContractFile, -ContractSha256, -InputsFile, -InputsSha256 and -OutputFile'
    }
    $registrationPath = Join-Path $PSScriptRoot 'evaluator.json'
    if (!$EvaluatorFile -and (Test-Path -LiteralPath $registrationPath)) {
        $registered = Get-Content -Raw -LiteralPath $registrationPath | ConvertFrom-Json
        $EvaluatorFile = $registered.path
        if (!$EvaluatorSha256) { $EvaluatorSha256 = $registered.sha256 }
        foreach ($dependency in $registered.dependencies) {
            if ((Get-FileHash -LiteralPath $dependency.path -Algorithm SHA256).Hash -ne $dependency.sha256) {
                throw "Evaluator dependency SHA-256 mismatch: $($dependency.path)"
            }
        }
    } elseif (!$EvaluatorFile) {
        $EvaluatorFile = Join-Path $PSScriptRoot '../../../evaluation/grade.py'
        if (!(Test-Path -LiteralPath (Join-Path $PSScriptRoot '../../../.github/workflows/offline-regression.yml'))) {
            throw 'Installed evaluation requires a registered evaluator or -EvaluatorFile and -EvaluatorSha256.'
        }
        if (!$EvaluatorSha256) { $EvaluatorSha256 = (Get-FileHash -LiteralPath $EvaluatorFile).Hash }
    }
    if (!$EvaluatorSha256 -or (Get-FileHash -LiteralPath $EvaluatorFile -Algorithm SHA256).Hash -ne $EvaluatorSha256) {
        throw 'Evaluator SHA-256 mismatch. Register the approved evaluator before evaluation.'
    }
    if (!(Test-Path -LiteralPath $EvaluatorFile -PathType Leaf)) { throw 'Set -EvaluatorFile to evaluation/grade.py in the repository checkout.' }
    & python -B (FullPath $EvaluatorFile) evaluate --evaluation-set $inputPath --evaluation-set-sha256 $ExpectedSha256 `
        --contract (FullPath $ContractFile) --contract-sha256 $ContractSha256 --runs (FullPath $InputsFile) `
        --runs-sha256 $InputsSha256 --output (FullPath $OutputFile)
    exit $LASTEXITCODE
}
$outputPath = '-'
if ($Action -in 'inspect','solve','rerun','rerun-shell','prepare-face-force','read-solid-fields','read-contact-pair','export-solid-mesh','import-step','read-level','verify-nonlinear-block','probe-advanced','inventory-advanced','export-modal-mesh','modal-assembly','read-assembly-static','read-mixed-assembly-static','rerun-mixed-assembly-static','read-edge-weld-static','create-edge-weld-static','inspect-assembly-cad','create-assembly-static','rerun-assembly-static','reopen-assembly-static','shell-gravity','shell-bending','shell-ends','rebuild-prism','plan','export-shell-buckling-mesh','reopen-shell-buckling-mesh','read-thermal-shell','read-thermal','read-assembly-thermal-contact','read-drop-study','rerun-drop','read-plate-boundaries') {
    if (!$OutputDirectory) { throw "$Action requires -OutputDirectory" }
    $outputPath = FullPath $OutputDirectory
} elseif ($Action -eq 'seal') {
    if (!$OutputFile) { throw 'seal requires -OutputFile' }
    $outputPath = FullPath $OutputFile
}
if ($outputPath -ne '-' -and (Test-Path -LiteralPath $outputPath)) { throw "Choose a new output path: $outputPath" }
$online = $Action -in 'inspect','solve','rerun','rerun-shell','prepare-face-force','read-solid-fields','read-contact-pair','export-solid-mesh','import-step','read-level','verify-nonlinear-block','probe-advanced','inventory-advanced','export-modal-mesh','modal-assembly','read-assembly-static','read-mixed-assembly-static','rerun-mixed-assembly-static','read-edge-weld-static','create-edge-weld-static','inspect-assembly-cad','create-assembly-static','rerun-assembly-static','reopen-assembly-static','shell-gravity','shell-bending','shell-ends','rebuild-prism','export-shell-buckling-mesh','reopen-shell-buckling-mesh','read-thermal-shell','read-thermal','read-assembly-thermal-contact','read-drop-study','rerun-drop','read-plate-boundaries'
if ($Action -in 'verify','seal' -and !$InputsFile) { throw "$Action requires -InputsFile with the approved inputs" }
if ($Action -eq 'verify' -and (!$RunDirectory -or !$ExpectedSha256)) { throw 'verify requires -RunDirectory and -ExpectedSha256' }
if ($Action -eq 'plan' -and !$InspectionFile) { throw 'plan requires -InspectionFile' }
$runPath = '-'
if ($RunDirectory) { $runPath = FullPath $RunDirectory }
elseif ($Action -in 'seal','check') { $runPath = Split-Path (Split-Path $inputPath) }
$inspectionPath = '-'
if ($InspectionFile) { $inspectionPath = FullPath $InspectionFile }
elseif ($Action -eq 'seal') { $inspectionPath = Join-Path $runPath 'inspection/inspection.json' }
$listPath = if ($InputsFile) { (Resolve-Path -LiteralPath $InputsFile).ProviderPath } else { '-' }
if (!$ExpectedSha256) { $ExpectedSha256 = '-' }
$remoteEvidencePath = if ($RemoteLoadEvidenceFile) { (Resolve-Path -LiteralPath $RemoteLoadEvidenceFile).ProviderPath } else { '-' }
$remoteEvidenceDigest = if ($RemoteLoadEvidenceSha256) { $RemoteLoadEvidenceSha256 } else { '-' }

$native = Join-Path (Split-Path $PSScriptRoot) 'native'
$compiler = Join-Path $env:SystemRoot 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (!(Test-Path -LiteralPath $compiler -PathType Leaf)) { throw "The Windows x64 .NET Framework compiler is required: $compiler" }
$build = Join-Path ([IO.Path]::GetTempPath()) ('.sw-runtime-' + [guid]::NewGuid().ToString('N'))
[IO.Directory]::CreateDirectory($build) | Out-Null
$exe = Join-Path $build 'sw-static.exe'
$references = @('/reference:System.Web.Extensions.dll')
$sources = @((Join-Path $native 'StudyData.cs'),(Join-Path $native 'ShellBendingData.cs'),(Join-Path $native 'EvidenceBundle.cs'),(Join-Path $native 'AssemblyStaticEvidence.cs'),(Join-Path $native 'NewAssemblyStaticData.cs'))
$sessionLock = $null
$acquired = $false
try {
    if ($online) {
        # Keep the workflow reservation between the solve and the separate reopen process.
        # Each process still takes the native adapter lock for compatibility with older callers.
        $sessionLock = [Threading.Mutex]::new($false, 'Local\SwStaticWorkflow')
        try { $acquired = $sessionLock.WaitOne($NativeWaitSeconds * 1000) }
        catch [Threading.AbandonedMutexException] { $acquired = $true }
        if (!$acquired) { throw 'Another SOLIDWORKS workflow is active. Wait for its independent readback.' }
        $registration = 'Registry::HKEY_CLASSES_ROOT\SldWorks.Application\CLSID'
        if (!(Test-Path -LiteralPath $registration)) { throw 'SOLIDWORKS desktop COM registration is required.' }
        $clsid = (Get-ItemProperty -LiteralPath $registration).'(default)'
        $serverRegistration = "Registry::HKEY_CLASSES_ROOT\CLSID\$clsid\LocalServer32"
        if (!(Test-Path -LiteralPath $serverRegistration)) { throw 'The registered SOLIDWORKS desktop executable is unavailable.' }
        $server = (Get-ItemProperty -LiteralPath $serverRegistration).'(default)'
        $match = [regex]::Match($server, '(?i)^\s*"?([^"]+?\.exe)')
        if (!$match.Success) { throw 'Cannot locate the registered SOLIDWORKS executable.' }
        $api = Join-Path (Split-Path $match.Groups[1].Value) 'api\redist'
        foreach ($assembly in 'sldworks','cosworks','swconst') {
            $name = "SolidWorks.Interop.$assembly.dll"
            $assemblyPath = Join-Path $api $name
            if (!(Test-Path -LiteralPath $assemblyPath -PathType Leaf)) { throw "Required SOLIDWORKS COM assembly is unavailable: $assemblyPath" }
            Copy-Item -LiteralPath $assemblyPath -Destination $build
            $references += '/reference:' + (Join-Path $build $name)
        }
        $sources += Join-Path $native 'StaticRunner.cs'
        $sources += Join-Path $native 'SavedStudy.cs'
        $sources += Join-Path $native 'SavedShell.cs'
        $sources += Join-Path $native 'SavedThermalShell.cs'
        $sources += Join-Path $native 'SavedAssemblyThermal.cs'
        $sources += Join-Path $native 'SavedDropTest.cs'
        $sources += Join-Path $native 'DropGeometry.cs'
        $sources += Join-Path $native 'SavedShellBuckling.cs'
        $sources += Join-Path $native 'AdvancedProbe.cs'
        $sources += Join-Path $native 'ModalAssembly.cs'
        $sources += Join-Path $native 'SavedAssemblyStatic.cs'
        $sources += Join-Path $native 'NewAssemblyStatic.cs'
        $sources += Join-Path $native 'NewAssemblyBolt.cs'
        $sources += Join-Path $native 'NewAssemblyStaticLoads.cs'
        $sources += Join-Path $native 'MixedAssemblyStatic.cs'
        $sources += Join-Path $native 'SavedEdgeWeld.cs'
        $sources += Join-Path $native 'NewAssemblyWeld.cs'
        $sources += Join-Path $native 'WeldPropertyManager.cs'
        $sources += Join-Path $native 'AssemblyStaticDefinition.cs'
        $sources += Join-Path $native 'AssemblyStaticResults.cs'
        $sources += Join-Path $native 'FaceForce.cs'
        $sources += Join-Path $native 'SolidFields.cs'
        $sources += Join-Path $native 'SolidContact.cs'
        $sources += Join-Path $native 'SavedSolidMesh.cs'
        $sources += Join-Path $native 'StepImport.cs'
        $sources += Join-Path $native 'ReadLevel.cs'
        $sources += Join-Path $native 'SavedListing.cs'
        $sources += Join-Path $native 'ShellGravity.cs'
        $sources += Join-Path $native 'ShellBending.cs'
        $sources += Join-Path $native 'ShellProfile.cs'
        $sources += Join-Path $native 'ShellEnds.cs'
        $sources += Join-Path $native 'PrismSheet.cs'
    } else {
        foreach ($name in 'RunEvidence.cs','ShellBendingEvidence.cs','SavedListing.cs','RemoteLoadEvidence.cs','Plan.cs','OfflineRunner.cs') { $sources += Join-Path $native $name }
    }
    & $compiler /nologo /platform:x64 /target:exe @references "/out:$exe" @sources
    if ($LASTEXITCODE -ne 0) { throw 'Native adapter compilation failed.' }
    if ($online) {
        $nativeArgs = @($Action, $inputPath, $outputPath, $NativeWaitSeconds)
        if ($CheckSolverListing) { $nativeArgs += 'check-solver-listing' }
        if ($ImportAsMultibodyPart) { $nativeArgs += 'import-as-multibody-part' }
        if ($assemblySolve -and !$SolveOnly) {
            $solveOutput = & $exe @nativeArgs
            $solveCode = $LASTEXITCODE
            if ($solveCode -eq 0) {
                $solved = $solveOutput | Select-Object -Last 1 | ConvertFrom-Json
                $reopenRequest = Join-Path $build 'assembly-reopen.json'
                @{solve_receipt = $solved.receipt; solve_receipt_sha256 = $solved.sha256; approved_request = $inputPath} |
                    ConvertTo-Json | Set-Content -LiteralPath $reopenRequest -Encoding utf8NoBOM
                $reopenDirectory = $outputPath + '.native-reopen-' + [guid]::NewGuid().ToString('N').Substring(0,8)
                & $exe 'reopen-assembly-static' $reopenRequest $reopenDirectory $NativeWaitSeconds
            }
            if ($LASTEXITCODE -ne 0) { $solveOutput }
        } elseif ($Action -eq 'create-edge-weld-static') {
            $createdOutput = & $exe @nativeArgs
            if ($LASTEXITCODE -eq 0) {
                $created = $createdOutput | Select-Object -Last 1 | ConvertFrom-Json
                if ((Get-FileHash -LiteralPath $created.reopen_request).Hash -ne $created.reopen_request_sha256 -or
                    (Get-FileHash -LiteralPath $created.approved_solve).Hash -ne $created.approved_solve_sha256) {
                    throw 'The saved weld handoff fingerprint differs.'
                }
                $reopenDirectory = Join-Path $outputPath 'definition-reopened'
                & $exe 'read-edge-weld-static' $created.reopen_request $reopenDirectory $NativeWaitSeconds
                if ($LASTEXITCODE -eq 0) {
                    $readback = Join-Path $reopenDirectory 'edge-weld-static.json'
                    $reopened = Get-Content -LiteralPath $readback -Raw -Encoding utf8 | ConvertFrom-Json
                    if ($reopened.native_adapter_process_id -eq $created.native_adapter_process_id -or
                        $reopened.native_solver_invoked -ne $false) {
                        throw 'The created weld was not read independently.'
                    }
                    $created | Add-Member -NotePropertyName readback -NotePropertyValue $readback
                    $created | Add-Member -NotePropertyName readback_sha256 -NotePropertyValue (Get-FileHash -LiteralPath $readback).Hash.ToLowerInvariant()
                    $report = $created | ConvertTo-Json -Compress
                    $report | Set-Content -LiteralPath (Join-Path $outputPath 'weld-creation-verification.json') -Encoding utf8NoBOM
                    $report
                }
            }
            if ($LASTEXITCODE -ne 0) { $createdOutput }
        } elseif ($mixedSolve -and !$SolveOnly) {
            $solveOutput = & $exe @nativeArgs
            if ($LASTEXITCODE -eq 0) {
                $solved = $solveOutput | Select-Object -Last 1 | ConvertFrom-Json
                if ((Get-FileHash -LiteralPath $solved.reopen_request).Hash -ne $solved.reopen_request_sha256) {
                    throw 'The saved mixed reopen request differs from the native solve handoff.'
                }
                $reopenDirectory = $outputPath + '.native-reopen-' + [guid]::NewGuid().ToString('N').Substring(0,8)
                & $exe 'read-mixed-assembly-static' $solved.reopen_request $reopenDirectory $NativeWaitSeconds
                if ($LASTEXITCODE -eq 0) {
                    $readback = Join-Path $reopenDirectory 'mixed-static.json'
                    $reopened = Get-Content -LiteralPath $readback -Raw -Encoding utf8 | ConvertFrom-Json
                    $mesh = Get-Content -LiteralPath (Join-Path $outputPath 'mesh.json') -Raw -Encoding utf8 | ConvertFrom-Json
                    if ($reopened.cwr_sha256 -ne $solved.cwr_sha256 -or $reopened.native_solver_invoked -ne $false -or
                        $reopened.native_adapter_process_id -eq $solved.native_adapter_process_id -or
                        $reopened.NodeCount -ne $mesh.nodes -or $reopened.ElementCount -ne $mesh.elements) {
                        throw 'The independent mixed readback differs from the native solver handoff.'
                    }
                    $solved.native_reopen_succeeded = $true
                    $solved | Add-Member -NotePropertyName readback -NotePropertyValue $readback
                    $solved | Add-Member -NotePropertyName readback_sha256 -NotePropertyValue (Get-FileHash -LiteralPath $readback).Hash.ToLowerInvariant()
                    $solved | ConvertTo-Json -Compress
                }
            }
            if ($LASTEXITCODE -ne 0) { $solveOutput }
        } else {
            & $exe @nativeArgs
        }
    } else { & $exe $Action $inputPath $outputPath $runPath $inspectionPath $listPath $ExpectedSha256 $remoteEvidencePath $remoteEvidenceDigest }
    $code = $LASTEXITCODE
} finally {
    if ($acquired) { $sessionLock.ReleaseMutex() }
    if ($sessionLock) { $sessionLock.Dispose() }
    try {
        foreach ($file in [IO.Directory]::EnumerateFiles($build)) { [IO.File]::Delete($file) }
        [IO.Directory]::Delete($build)
    } catch {
        Write-Warning "Could not remove temporary adapter build at ${build}. $($_.Exception.Message)"
    }
}
exit $code
