[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('inspect','solve','rerun','rerun-shell','prepare-face-force','read-solid-fields','read-contact-pair','export-solid-mesh','import-step','read-level','verify-nonlinear-block','probe-advanced','inventory-advanced','export-modal-mesh','modal-assembly','shell-gravity','shell-bending','shell-ends','rebuild-prism','plan','check','seal','verify','export-shell-buckling-mesh','reopen-shell-buckling-mesh','read-thermal-shell')][string]$Action,
    [Parameter(Mandatory)][string]$InputFile,
    [string]$OutputDirectory,
    [string]$OutputFile,
    [string]$RunDirectory,
    [string]$InspectionFile,
    [string]$InputsFile,
    [string]$ExpectedSha256,
    [string]$RemoteLoadEvidenceFile,
    [string]$RemoteLoadEvidenceSha256,
    [ValidateRange(0,2147483)][int]$NativeWaitSeconds = 0,
    [switch]$CheckSolverListing,
    [switch]$ImportAsMultibodyPart
)
$ErrorActionPreference = 'Stop'
if (([bool]$RemoteLoadEvidenceFile -ne [bool]$RemoteLoadEvidenceSha256) -or ($RemoteLoadEvidenceFile -and $Action -ne 'verify')) {
    throw 'Remote-load evidence requires -Action verify and both -RemoteLoadEvidenceFile and -RemoteLoadEvidenceSha256'
}
if ($CheckSolverListing -and $Action -ne 'read-level') { throw '-CheckSolverListing requires read-level' }
if ($ImportAsMultibodyPart -and $Action -ne 'import-step') { throw '-ImportAsMultibodyPart requires import-step' }
function FullPath([string]$PathValue) {
    $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($PathValue)
}
$inputPath = (Resolve-Path -LiteralPath $InputFile).ProviderPath
$outputPath = '-'
if ($Action -in 'inspect','solve','rerun','rerun-shell','prepare-face-force','read-solid-fields','read-contact-pair','export-solid-mesh','import-step','read-level','verify-nonlinear-block','probe-advanced','inventory-advanced','export-modal-mesh','modal-assembly','shell-gravity','shell-bending','shell-ends','rebuild-prism','plan','export-shell-buckling-mesh','reopen-shell-buckling-mesh','read-thermal-shell') {
    if (!$OutputDirectory) { throw "$Action requires -OutputDirectory" }
    $outputPath = FullPath $OutputDirectory
} elseif ($Action -eq 'seal') {
    if (!$OutputFile) { throw 'seal requires -OutputFile' }
    $outputPath = FullPath $OutputFile
}
if ($outputPath -ne '-' -and (Test-Path -LiteralPath $outputPath)) { throw "Choose a new output path: $outputPath" }
$online = $Action -in 'inspect','solve','rerun','rerun-shell','prepare-face-force','read-solid-fields','read-contact-pair','export-solid-mesh','import-step','read-level','verify-nonlinear-block','probe-advanced','inventory-advanced','export-modal-mesh','modal-assembly','shell-gravity','shell-bending','shell-ends','rebuild-prism','export-shell-buckling-mesh','reopen-shell-buckling-mesh','read-thermal-shell'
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
$buildParent = if ($online) { Split-Path $outputPath } else { [IO.Path]::GetTempPath() }
$build = Join-Path $buildParent ('.sw-runtime-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $build -Force | Out-Null
$exe = Join-Path $build 'sw-static.exe'
$references = @('/reference:System.Web.Extensions.dll')
$sources = @((Join-Path $native 'StudyData.cs'),(Join-Path $native 'ShellBendingData.cs'))
try {
    if ($online) {
        $clsid = (Get-ItemProperty 'Registry::HKEY_CLASSES_ROOT\SldWorks.Application\CLSID').'(default)'
        $server = (Get-ItemProperty "Registry::HKEY_CLASSES_ROOT\CLSID\$clsid\LocalServer32").'(default)'
        $match = [regex]::Match($server, '(?i)^\s*"?([^"]+?\.exe)')
        if (!$match.Success) { throw 'Cannot locate the registered SOLIDWORKS executable.' }
        $api = Join-Path (Split-Path $match.Groups[1].Value) 'api\redist'
        foreach ($assembly in 'sldworks','cosworks','swconst') {
            $name = "SolidWorks.Interop.$assembly.dll"
            Copy-Item -LiteralPath (Join-Path $api $name) -Destination $build
            $references += '/reference:' + (Join-Path $build $name)
        }
        $sources += Join-Path $native 'StaticRunner.cs'
        $sources += Join-Path $native 'SavedStudy.cs'
        $sources += Join-Path $native 'SavedShell.cs'
        $sources += Join-Path $native 'SavedThermalShell.cs'
        $sources += Join-Path $native 'SavedShellBuckling.cs'
        $sources += Join-Path $native 'AdvancedProbe.cs'
        $sources += Join-Path $native 'ModalAssembly.cs'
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
        & $exe @nativeArgs
    } else { & $exe $Action $inputPath $outputPath $runPath $inspectionPath $listPath $ExpectedSha256 $remoteEvidencePath $remoteEvidenceDigest }
    $code = $LASTEXITCODE
} finally {
    if (!$online) {
        [IO.File]::Delete($exe)
        [IO.Directory]::Delete($build)
    }
}
exit $code
