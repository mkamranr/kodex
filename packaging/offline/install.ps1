# Install Kodex from an offline bundle on Windows. No network access is used.
#   powershell -ExecutionPolicy Bypass -File install.ps1 [-Dest C:\path] [-PubKey signer.pub] [-RequireSignature]
#                                                        [-SkipVerify] [-VerifyOnly]
# -PubKey: OpenSSH public key of the bundle signer, obtained out of band (or $env:KODEX_BUNDLE_PUBKEY).
param([string]$Dest = "$env:USERPROFILE\.kodex\venv", [string]$Python = "py", [string]$PubKey = $env:KODEX_BUNDLE_PUBKEY,
      [switch]$RequireSignature, [switch]$SkipVerify, [switch]$VerifyOnly)
$ErrorActionPreference = "Stop"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Sums = Join-Path $Here "SHA256SUMS"
$Sig = Join-Path $Here "SHA256SUMS.sig"

function Fail($msg) { [Console]::Error.WriteLine("ERROR: $msg"); exit 1 }

if ($SkipVerify) {
    Write-Warning "Verification skipped (-SkipVerify)."
} else {
    if (-not (Test-Path $Sums)) { Fail "SHA256SUMS is missing from the bundle." }

    # 1. Signature over SHA256SUMS (authenticity).
    if ($PubKey -or $RequireSignature) {
        if (-not $PubKey) { Fail "-RequireSignature needs -PubKey (the signer's public key)." }
        if (-not (Test-Path $PubKey)) { Fail "public key not found: $PubKey" }
        if (-not (Test-Path $Sig)) { Fail "the bundle is not signed (SHA256SUMS.sig missing)." }
        $keygen = Get-Command ssh-keygen -ErrorAction SilentlyContinue
        if (-not $keygen) { Fail "ssh-keygen (Windows OpenSSH client) is needed to verify the signature." }
        $key = ((Get-Content $PubKey -Raw).Trim() -split '\s+')[0..1] -join ' '
        $signers = New-TemporaryFile
        try {
            Set-Content -Path $signers -Value "kodex-signer namespaces=`"kodex-bundle`" $key" -Encoding ascii
            $null = cmd /c "`"$($keygen.Source)`" -Y verify -f `"$signers`" -I kodex-signer -n kodex-bundle -s `"$Sig`" < `"$Sums`" 2>&1"
            if ($LASTEXITCODE -ne 0) { Fail "signature verification FAILED: do not install this bundle." }
        } finally { Remove-Item $signers -ErrorAction SilentlyContinue }
        [Console]::Error.WriteLine("Signature verified.")
    } elseif (Test-Path $Sig) {
        Write-Warning "The bundle is signed but no -PubKey was given, so the signature was not checked."
    }

    # 2. Checksums, and every wheel must be listed (pip would install an unlisted wheel from the folder).
    $listed = @{}
    Get-Content $Sums | Where-Object { $_.Trim() } | ForEach-Object {
        $parts = $_ -split '\s+', 2
        $listed[($parts[1].TrimStart('*').TrimStart('.', '/'))] = $parts[0].ToLower()
    }
    Get-ChildItem (Join-Path $Here "wheels") -Filter *.whl | ForEach-Object {
        if (-not $listed.ContainsKey($_.Name)) { Fail "wheel not listed in SHA256SUMS: $($_.Name)" }
    }
    foreach ($name in $listed.Keys) {
        $file = Join-Path (Join-Path $Here "wheels") $name
        if (-not (Test-Path $file)) { Fail "missing wheel: $name" }
        $actual = (Get-FileHash -Algorithm SHA256 $file).Hash.ToLower()
        if ($actual -ne $listed[$name]) { Fail "checksum mismatch: $name" }
    }
    [Console]::Error.WriteLine("Checksums verified.")
}

if ($VerifyOnly) { exit 0 }
& $Python -m venv $Dest
& "$Dest\Scripts\python.exe" -m pip install --quiet --no-index --find-links "$Here\wheels" kodex
Write-Host "Installed. Add $Dest\Scripts to PATH, then run: kodex doctor ; kodex models add"
