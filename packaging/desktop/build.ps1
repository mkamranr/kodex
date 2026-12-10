# Build the Kodex desktop installers on Windows (Tauri 2): MSI (WiX) and NSIS setup.exe.
#   packaging\desktop\build.ps1 [-SignKey C:\keys\kodex_signing]
#
# Authenticode hooks (optional, from the environment; without them the installers are unsigned):
#   KODEX_WINDOWS_CERT_THUMBPRINT   certificate in the current user's store, signed with SHA-256 and
#                                   timestamped via KODEX_WINDOWS_TIMESTAMP_URL (default DigiCert)
#   KODEX_WINDOWS_SIGN_COMMAND      custom command instead (HSM, Azure Trusted Signing, signtool with a
#                                   token...). "%1" is replaced by the file to sign.
# -SignKey (or $env:KODEX_SIGNING_KEY) also signs the SHA256SUMS of the output with ssh-keygen.
param([string]$SignKey = $env:KODEX_SIGNING_KEY)
$ErrorActionPreference = "Stop"
$Root = Resolve-Path "$PSScriptRoot\..\.."
$App = Join-Path $Root "apps\desktop"
$Dist = Join-Path $Root "packaging\desktop\dist"

$windows = @{}
if ($env:KODEX_WINDOWS_SIGN_COMMAND) {
    $windows.signCommand = $env:KODEX_WINDOWS_SIGN_COMMAND
    Write-Host "Windows: signing with KODEX_WINDOWS_SIGN_COMMAND"
} elseif ($env:KODEX_WINDOWS_CERT_THUMBPRINT) {
    $windows.certificateThumbprint = $env:KODEX_WINDOWS_CERT_THUMBPRINT
    $windows.digestAlgorithm = "sha256"
    $windows.timestampUrl = if ($env:KODEX_WINDOWS_TIMESTAMP_URL) { $env:KODEX_WINDOWS_TIMESTAMP_URL } else { "http://timestamp.digicert.com" }
    Write-Host "Windows: signing with certificate $($env:KODEX_WINDOWS_CERT_THUMBPRINT)"
} else {
    Write-Warning "No Authenticode settings: installers will be unsigned (SmartScreen will warn)."
}

$extra = @()
if ($windows.Count) {
    $overlay = New-TemporaryFile
    @{ bundle = @{ windows = $windows } } | ConvertTo-Json -Depth 5 | Set-Content -Encoding utf8 $overlay
    $extra = @("--config", $overlay.FullName)
}

Push-Location $App
try {
    npm ci
    if ($LASTEXITCODE -ne 0) { throw "npm ci failed" }
    npm run tauri build -- --bundles msi,nsis @extra
    if ($LASTEXITCODE -ne 0) { throw "tauri build failed" }
} finally { Pop-Location }

Remove-Item -Recurse -Force $Dist -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $Dist | Out-Null
Get-ChildItem (Join-Path $App "src-tauri\target\release\bundle") -Recurse -Include *.msi, *-setup.exe |
    Copy-Item -Destination $Dist
$lines = Get-ChildItem $Dist -File | ForEach-Object { "$((Get-FileHash -Algorithm SHA256 $_).Hash.ToLower())  ./$($_.Name)" }
[IO.File]::WriteAllText((Join-Path $Dist "SHA256SUMS"), (($lines -join "`n") + "`n"))
if ($SignKey) {
    & ssh-keygen -Y sign -q -f $SignKey -n kodex-bundle (Join-Path $Dist "SHA256SUMS")
    if ($LASTEXITCODE -ne 0) { throw "signing failed" }
    Write-Host "Signed: $Dist\SHA256SUMS.sig"
}
Write-Host "Installers: $Dist"
