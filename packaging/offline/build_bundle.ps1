# Build an offline bundle on Windows (run on a connected machine matching the target's Python version/arch).
#   build_bundle.ps1 [-Python py] [-SignKey C:\keys\kodex_signing]
# -SignKey: OpenSSH private key used to sign SHA256SUMS (or $env:KODEX_SIGNING_KEY). Installers verify
#           SHA256SUMS.sig with -PubKey <key>.pub.
param([string]$Python = "py", [string]$SignKey = $env:KODEX_SIGNING_KEY)
$ErrorActionPreference = "Stop"
$Root = Resolve-Path "$PSScriptRoot\..\.."
$Ver = & $Python -c "import sys; print(f'{sys.version_info[0]}{sys.version_info[1]}')"
$Plat = & $Python -c "import sysconfig; print(sysconfig.get_platform().replace('-', '_').replace('.', '_'))"
$Name = "kodex-offline-py$Ver-$Plat"
$Out = "$Root\packaging\offline\bundle\$Name"
Remove-Item -Recurse -Force $Out -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force "$Out\wheels" | Out-Null
& $Python -m pip wheel --quiet $Root --wheel-dir "$Out\wheels"
Copy-Item "$Root\packaging\offline\install.ps1", "$Root\packaging\offline\install.sh", "$Root\README.md" $Out
$lines = Get-ChildItem "$Out\wheels\*.whl" | ForEach-Object { "$((Get-FileHash -Algorithm SHA256 $_).Hash.ToLower())  ./$($_.Name)" }
# LF line endings and no BOM, so sha256sum -c and ssh-keygen -Y verify on Linux read the same bytes.
[IO.File]::WriteAllText("$Out\SHA256SUMS", (($lines -join "`n") + "`n"))
if ($SignKey) {
    & ssh-keygen -Y sign -q -f $SignKey -n kodex-bundle "$Out\SHA256SUMS"
    if ($LASTEXITCODE -ne 0) { throw "signing failed" }
    Write-Host "Signed: SHA256SUMS.sig (verify with install.ps1 -PubKey <key>.pub)"
} else {
    Write-Warning "Bundle is unsigned (pass -SignKey or set KODEX_SIGNING_KEY)."
}
Compress-Archive -Force -Path $Out -DestinationPath "$Out.zip"
Write-Host "Bundle: $Out.zip"
