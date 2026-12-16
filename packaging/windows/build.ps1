param(
    [switch]$LiveTests,
    [switch]$SkipLiveTests,
    [switch]$SignedRelease,
    [string]$CertificateThumbprint,
    [string]$TimestampServer
)
$ErrorActionPreference = 'Stop'
$root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$app = Join-Path $root 'apps/windows'
$output = Join-Path $root 'output\windows'
if ($LiveTests -and $SkipLiveTests) { throw 'Choose either -LiveTests or -SkipLiveTests.' }
$SkipLiveTests = -not $LiveTests
$project = Join-Path $app 'Luoshu.csproj'
$version = ([xml](Get-Content $project -Raw)).Project.PropertyGroup.Version
if ($version -notmatch '^\d+\.\d+\.\d+(-[a-z0-9.]+)?$') { throw 'Invalid release version.' }
# Stage only this build. An older or manually modified output directory must not ship.
$payload = Join-Path $output ('stage-' + [guid]::NewGuid().ToString('N'))
$publish = Join-Path $payload 'Main'
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$dataRoot = Join-Path $env:ProgramData ('Luoshu\' + $sid)
$existingInstall = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\{DDAB645C-F9BB-4F3C-9AB0-0E45865AD8F4}_is1'
if ((Test-Path $existingInstall) -or (Test-Path $dataRoot)) {
    $SkipLiveTests = $true
    Write-Output 'Existing Luoshu settings detected. Running non-mutating checks and packaging.'
}
if ($SignedRelease) {
    if ($SkipLiveTests) { throw 'Signed release requires -LiveTests on a fresh Windows build machine.' }
    if ($CertificateThumbprint -notmatch '^[a-fA-F0-9]{40}$') { throw 'Provide the signing certificate thumbprint.' }
    if ($TimestampServer -notmatch '^https://[a-zA-Z0-9.-]+(/[a-zA-Z0-9./_-]*)?$') { throw 'Provide an HTTPS RFC 3161 timestamp URL.' }
    $signTool = (Get-Command signtool.exe -ErrorAction Stop).Source
    $signArgs = @('sign', '/sha1', $CertificateThumbprint, '/fd', 'SHA256', '/tr', $TimestampServer, '/td', 'SHA256')
}
function Assert-LuoshuSignature([string]$Path) {
    $signature = Get-AuthenticodeSignature -LiteralPath $Path
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Thumbprint -ne $CertificateThumbprint -or
        -not $signature.TimeStamperCertificate) { throw "Signature or timestamp verification failed for $Path" }
}
New-Item $publish -ItemType Directory -Force | Out-Null
dotnet publish $project -c Release -r win-x64 --self-contained true -o $publish
if ($LASTEXITCODE -ne 0) { throw 'Windows publish failed.' }
& (Join-Path $PSScriptRoot 'Copy-RuntimeNotices.ps1') -PublishDirectory $publish -Destination (Join-Path $payload 'licenses')
$sysroot = (& rustc --print sysroot).Trim()
Copy-Item -LiteralPath (Join-Path $sysroot 'share/doc/rust/COPYRIGHT-library.html') -Destination (Join-Path $payload 'licenses/Rust-COPYRIGHT-library.html')
Copy-Item -LiteralPath (Join-Path $root 'LICENSE') -Destination (Join-Path $payload 'licenses/LuoShift-MIT.txt')
Move-Item (Join-Path $publish 'Luoshu.exe') (Join-Path $publish 'Luoshu.Managed.exe') -Force
$vswhere = Join-Path ([Environment]::GetEnvironmentVariable('ProgramFiles(x86)')) 'Microsoft Visual Studio\Installer\vswhere.exe'
$visualStudio = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $visualStudio) { throw 'Microsoft C++ build tools are required for the native launcher.' }
$vcvars = Join-Path $visualStudio 'VC\Auxiliary\Build\vcvars64.bat'
$launcher = Join-Path $publish 'Luoshu.exe'
$resource = Join-Path $output 'Launcher.res'
$compile = 'call "' + $vcvars + '" >nul && cd /d "' + $PSScriptRoot + '" && ' +
    'rc.exe /nologo /fo "' + $resource + '" Launcher.rc && ' +
    'cl.exe /nologo /utf-8 /O2 /MT /W4 /WX /DUNICODE /D_UNICODE /Fo:"' + (Join-Path $output 'Launcher.obj') + '" /Fe:"' + $launcher +
    '" Launcher.c "' + $resource + '" /link /SUBSYSTEM:WINDOWS /MANIFEST:NO'
& $env:ComSpec /D /S /C $compile
if ($LASTEXITCODE -ne 0) { throw 'Native launcher compilation failed.' }
if ($SignedRelease) {
    foreach ($filename in @('Luoshu.exe', 'Luoshu.Managed.exe', 'Luoshu.dll', 'luoshift_core.dll')) {
        $file = Join-Path $publish $filename
        & $signTool @signArgs $file
        if ($LASTEXITCODE -ne 0) { throw "Signing failed for $filename" }
        Assert-LuoshuSignature $file
    }
}
Copy-Item $launcher (Join-Path $publish 'LuoshuRecovery.exe') -Force
$recoveryPayload = Join-Path $payload 'Recovery'
New-Item $recoveryPayload -ItemType Directory -Force | Out-Null
Copy-Item (Join-Path $publish '*') $recoveryPayload -Recurse -Force
$report = Join-Path $output 'windows-tests.json'
$arguments = @('--self-test', '--output', ('"' + $report + '"'))
if (-not $SkipLiveTests) { $arguments += '--live-network-test' }
$oldHooks = $env:DOTNET_STARTUP_HOOKS
$oldModules = $env:PSModulePath
$env:DOTNET_STARTUP_HOOKS = Join-Path $env:TEMP 'Luoshu-Nonexistent-Startup-Hook.dll'
$env:PSModulePath = Join-Path $env:TEMP 'Luoshu-Nonexistent-Modules'
try { $process = Start-Process (Join-Path $publish 'Luoshu.exe') -ArgumentList $arguments -PassThru -Wait }
finally { $env:DOTNET_STARTUP_HOOKS = $oldHooks; $env:PSModulePath = $oldModules }
if ($process.ExitCode -ne 0) {
    if (Test-Path $report) { Get-Content $report }
    throw 'Windows runtime checks failed.'
}
$testResult = Get-Content $report -Raw | ConvertFrom-Json
if (-not $testResult.success -or $testResult.liveNetworkChecks -ne (-not $SkipLiveTests)) { throw 'Windows runtime checks did not pass.' }
$compiler = Join-Path ([Environment]::GetEnvironmentVariable('ProgramFiles(x86)')) 'Inno Setup 6\ISCC.exe'
if (-not (Test-Path $compiler)) {
    $compiler = (Get-Command ISCC.exe -ErrorAction Stop).Source
}
$compilerArgs = @("/DPayloadDir=$payload", "/DProductVersion=$version")
if ($SignedRelease) {
    # Inno Setup expands $q and $f to quotes and the filename to sign.
    $signCommand = '$q' + $signTool + '$q ' + ($signArgs -join ' ') + ' $f'
    $compilerArgs += @('/DSignedBuild', ('/Sluoshu=' + $signCommand))
}
& $compiler @compilerArgs (Join-Path $PSScriptRoot 'installer.iss')
if ($LASTEXITCODE -ne 0) { throw 'Installer creation failed.' }
$installer = Join-Path $output "LuoShift-$version-win-x64-Setup.exe"
if ($SignedRelease) { Assert-LuoshuSignature $installer }
$installDir = Join-Path $env:TEMP ('luoshu-install-test-' + [guid]::NewGuid().ToString('N'))
$installLog = Join-Path $output 'install-smoke.log'
if (-not $SkipLiveTests) {
    $install = Start-Process $installer -ArgumentList @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART',
        ('/DIR="' + $installDir + '"'), ('/LOG="' + $installLog + '"')) -PassThru -Wait
    if ($install.ExitCode -ne 0) { throw ('Installer smoke check failed: ' + $install.ExitCode) }
    foreach ($relative in @('Main\Luoshu.exe', 'Recovery\LuoshuRecovery.exe', 'Main\luoshift_core.dll', 'Recovery\luoshift_core.dll', 'licenses\YamlDotNet.txt',
        'licenses\Microsoft.NETCore.App-LICENSE.txt', 'licenses\Microsoft.NETCore.App-THIRD-PARTY-NOTICES.txt',
        'licenses\Microsoft.WindowsDesktop.App-LICENSE.txt', 'unins000.exe')) {
        if (-not (Test-Path (Join-Path $installDir $relative) -PathType Leaf)) { throw "Installation missing $relative" }
    }
    if ($SignedRelease) {
        foreach ($relative in @('Main\Luoshu.exe', 'Recovery\LuoshuRecovery.exe', 'Main\luoshift_core.dll', 'Recovery\luoshift_core.dll', 'unins000.exe')) {
            Assert-LuoshuSignature (Join-Path $installDir $relative)
        }
    }
    $inspectReport = Join-Path $output 'installed-inspection.json'
    $inspect = Start-Process (Join-Path $installDir 'Main\Luoshu.exe') -ArgumentList @('--inspect', '--output', ('"' + $inspectReport + '"')) -PassThru -Wait
    if ($inspect.ExitCode -ne 0) { throw 'Installed application inspection failed.' }
    Remove-Item (Join-Path $installDir 'Main') -Recurse -Force
    $recoveryInspect = Start-Process (Join-Path $installDir 'Recovery\LuoshuRecovery.exe') -ArgumentList @(
        '--inspect', '--output', ('"' + (Join-Path $output 'independent-recovery-inspection.json') + '"')) -PassThru -Wait
    if ($recoveryInspect.ExitCode -ne 0) { throw 'Independent recovery inspection after main removal failed.' }
    $uninstall = Start-Process (Join-Path $installDir 'unins000.exe') -ArgumentList @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART') -PassThru -Wait
    if ($uninstall.ExitCode -ne 0 -or (Test-Path (Join-Path $installDir 'Recovery\LuoshuRecovery.exe')) -or
        (Test-Path $existingInstall) -or (Test-Path $dataRoot)) { throw 'Uninstaller smoke check failed.' }
}
Copy-Item (Join-Path $app 'README.md') (Join-Path $output 'Windows-使用说明.md') -Force
$hash = (Get-FileHash $installer -Algorithm SHA256).Hash.ToLowerInvariant()
($hash + '  ' + (Split-Path $installer -Leaf)) | Set-Content (Join-Path $output 'SHA256SUMS.txt') -Encoding ascii
@{
    version = $version
    signedBuild = [bool]$SignedRelease
    target = 'Windows 11 x64'
    runtimeTests = $testResult.count
    installedInspection = (-not $SkipLiveTests)
    installationAndUninstallation = (-not $SkipLiveTests)
    independentRecoveryAfterMainRemoval = (-not $SkipLiveTests)
    signature = (Get-AuthenticodeSignature $installer).Status.ToString()
    sha256 = $hash
    realEnterpriseVpnCoexistence = 'Requires testing on target computer'
} | ConvertTo-Json | Set-Content (Join-Path $output 'build-verification.json') -Encoding utf8
Remove-Item -LiteralPath $payload -Recurse -Force
Write-Output $installer
