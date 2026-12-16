param(
    [Parameter(Mandatory)][string]$PublishDirectory,
    [Parameter(Mandatory)][string]$Destination
)
$ErrorActionPreference = 'Stop'
# Collect notices from the exact framework packs used by this self-contained build.
$runtime = Get-Content (Join-Path $PublishDirectory 'Luoshu.runtimeconfig.json') -Raw | ConvertFrom-Json
$assets = Get-Content (Join-Path $PSScriptRoot '../../apps/windows/obj/project.assets.json') -Raw | ConvertFrom-Json
$roots = @($assets.packageFolders.PSObject.Properties.Name)
$roots += Join-Path (Split-Path (Get-Command dotnet -CommandType Application).Source -Parent) 'packs'
New-Item -Path $Destination -ItemType Directory -Force | Out-Null
foreach ($name in @('Microsoft.NETCore.App', 'Microsoft.WindowsDesktop.App')) {
    $version = ($runtime.runtimeOptions.includedFrameworks | Where-Object name -eq $name).version
    if (-not $version) { throw "Missing framework version for $name" }
    $packName = "$name.Runtime.win-x64"
    $pack = $null
    foreach ($root in $roots) {
        $candidate = Join-Path $root ($packName.ToLowerInvariant() + '/' + $version)
        if (Test-Path $candidate -PathType Container) { $pack = $candidate; break }
    }
    if (-not $pack) { throw "Missing framework pack for $packName $version" }
    $license = Get-ChildItem -LiteralPath $pack -File | Where-Object Name -in @('LICENSE', 'LICENSE.TXT') | Select-Object -First 1
    if (-not $license) { throw "Missing license for $packName $version" }
    Copy-Item -LiteralPath $license.FullName -Destination (Join-Path $Destination "$name-LICENSE.txt")
    $thirdParty = Join-Path $pack 'THIRD-PARTY-NOTICES.TXT'
    if (Test-Path $thirdParty) {
        Copy-Item -LiteralPath $thirdParty -Destination (Join-Path $Destination "$name-THIRD-PARTY-NOTICES.txt")
    } elseif ($name -eq 'Microsoft.NETCore.App') {
        throw "Missing third-party notices for $packName $version"
    }
}
