[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('inspect','solve')][string]$Action,
    [Parameter(Mandatory)][string]$InputFile,
    [Parameter(Mandatory)][string]$OutputDirectory
)
$ErrorActionPreference = 'Stop'
$inputPath = (Resolve-Path -LiteralPath $InputFile).ProviderPath
$outputPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory)
if (Test-Path -LiteralPath $outputPath) { throw "Choose a new output directory: $outputPath" }
$clsid = (Get-ItemProperty 'Registry::HKEY_CLASSES_ROOT\SldWorks.Application\CLSID').'(default)'
$server = (Get-ItemProperty "Registry::HKEY_CLASSES_ROOT\CLSID\$clsid\LocalServer32").'(default)'
$match = [regex]::Match($server, '(?i)^\s*"?([^"]+?\.exe)')
if (-not $match.Success) { throw 'Cannot locate the registered SOLIDWORKS executable.' }
$api = Join-Path (Split-Path $match.Groups[1].Value) 'api\redist'
$source = Join-Path (Split-Path $PSScriptRoot) 'native\StaticRunner.cs'
$compiler = Join-Path $env:SystemRoot 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$cache = Join-Path (Split-Path $outputPath) ('.sw-runtime-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $cache -Force | Out-Null
$refs = foreach ($assembly in 'sldworks','cosworks') {
    $name = "SolidWorks.Interop.$assembly.dll"
    $reference = Join-Path $api $name
    if (-not (Test-Path -LiteralPath $reference)) { throw "Missing SOLIDWORKS API assembly $reference" }
    Copy-Item -LiteralPath $reference -Destination $cache
    '/reference:' + (Join-Path $cache $name)
}
$exe = Join-Path $cache 'sw-static.exe'
& $compiler /nologo /platform:x64 /target:exe /reference:System.Web.Extensions.dll @refs "/out:$exe" $source
if ($LASTEXITCODE -ne 0) { throw 'Native adapter compilation failed.' }
& $exe $Action $inputPath $outputPath
exit $LASTEXITCODE
