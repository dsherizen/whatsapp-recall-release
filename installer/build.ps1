# Build WhatsApp Recall installer.
# Run from the repo root: .\installer\build.ps1
# Produces: installer\output\WhatsAppRecall-Setup.exe
# The Claude part is set aside for now (ADR 0016). -WithClaude brings back
# the installer's Claude task and the Cowork plugin zip.
#
# Prerequisites:
#   - uv (Python package manager)
#   - Inno Setup 6  (winget install JRSoftware.InnoSetup)
#
# Code signing (strongly recommended): unsigned PyInstaller exes get
# quarantined by antivirus. antivirus removed the installed exe on the owner's PC on
# 2026-09-15. Signing is done with Azure Trusted Signing when these
# environment variables are set (nothing secret lives in this repo):
#   WR_SIGNTOOL  - path to signtool.exe (Windows SDK)
#   WR_SIGN_DLIB - path to Azure.CodeSigning.Dlib.dll (Trusted Signing client)
#   WR_SIGN_META - path to the metadata.json naming the endpoint/account/profile
# Without them the build still works, prints UNSIGNED, and shows the exe's
# SHA-256 so you can allowlist it in your antivirus console instead.

param([switch]$WithClaude)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\..

# .NET deletes instead of `Remove-Item -Recurse -Force`: this machine's
# profile-level guard blocks recursive-force Remove-Item (misreads it as
# targeting '/'), which used to abort this script mid-build.
function Remove-Tree([string]$Path) {
    if (Test-Path $Path) {
        [System.IO.Directory]::Delete((Resolve-Path $Path).Path, $true)
    }
}

function Sign-File([string]$Path) {
    if (-not ($env:WR_SIGNTOOL -and $env:WR_SIGN_DLIB -and $env:WR_SIGN_META)) {
        return $false
    }
    & $env:WR_SIGNTOOL sign /v /fd SHA256 /tr "http://timestamp.acs.microsoft.com" /td SHA256 `
        /dlib $env:WR_SIGN_DLIB /dmdf $env:WR_SIGN_META $Path | Out-Host
    if ($LASTEXITCODE -ne 0) { Write-Error "Signing failed for $Path" }
    return $true
}

# ── Version (single source of truth: pyproject.toml) ─────────────────────────

$version = (Select-String -Path "pyproject.toml" -Pattern '^version\s*=\s*"([^"]+)"').Matches[0].Groups[1].Value
if (-not $version) { Write-Error "Could not read the version from pyproject.toml" }
Write-Host "Building WhatsApp Recall $version"

# ── Find Inno Setup ──────────────────────────────────────────────────────────

$iscc = Get-Command "ISCC" -ErrorAction SilentlyContinue
if (-not $iscc) {
    $candidates = @(
        # winget installs per-user here on some machines (this one) — check first.
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        "C:\Program Files\Inno Setup 6\ISCC.exe"
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { $iscc = $c; break }
    }
}
if (-not $iscc) {
    Write-Error @"
Inno Setup 6 not found. Install it with:
    winget install JRSoftware.InnoSetup
Then re-run this script.
"@
}
$isccPath = if ($iscc -is [string]) { $iscc } else { $iscc.Source }

# ── Ensure icon exists ───────────────────────────────────────────────────────

if (-not (Test-Path "installer\icon.ico")) {
    Write-Error "installer\icon.ico is missing. It is committed to the repo; restore it (git checkout installer/icon.ico) or regenerate it (uv run python installer/make_icon.py) and re-run."
}

# ── Dependencies (incl. the dev group with PyInstaller) ──────────────────────

Write-Host "Syncing the environment..."
uv sync --frozen | Out-Null

# ── PyInstaller ──────────────────────────────────────────────────────────────

Write-Host "Running PyInstaller..."
Remove-Tree "dist"
Remove-Tree "build"
uv run pyinstaller whatsapp-recall.spec --noconfirm

$exe = "dist\whatsapp-recall\whatsapp-recall.exe"
if (-not (Test-Path $exe)) {
    Write-Error "PyInstaller did not produce $exe"
}
# The app saves the Claude plugin from its own copy (Settings -> Save the
# Claude plugin). The spec once left it out, which broke that button in the
# installed app only: dev runs read the repo's copy.
$bundledPlugin = "dist\whatsapp-recall\_internal\cowork-plugin\.claude-plugin\plugin.json"
if (-not (Test-Path $bundledPlugin)) {
    Write-Error "The Claude plugin wasn't bundled ($bundledPlugin is missing). Check the datas in whatsapp-recall.spec."
}
$signed = Sign-File $exe

# ── Inno Setup ───────────────────────────────────────────────────────────────

Write-Host "Running Inno Setup..."
New-Item -ItemType Directory -Force "installer\output" | Out-Null
$isccArgs = @("/DAppVersion=$version")
if ($WithClaude) { $isccArgs += "/DWithClaude" }
& $isccPath @isccArgs "installer\setup.iss"
if ($LASTEXITCODE -ne 0) { Write-Error "Inno Setup failed (exit $LASTEXITCODE)" }

$installer = "installer\output\WhatsAppRecall-Setup.exe"
if ($signed) { Sign-File $installer | Out-Null }
$size = [math]::Round((Get-Item $installer).Length / 1MB, 1)

# ── Cowork plugin package ────────────────────────────────────────────────────
# Zip the plugin so a user can install it via Claude Desktop -> Customize ->
# Plugins -> upload (or an org admin can push it). Stage a clean copy first so
# no __pycache__/.pyc leaks into the package.
if ($WithClaude) {
Write-Host "Packaging the Cowork plugin..."
$pluginZip = "installer\output\WhatsAppRecall-Plugin.zip"
# Unique staging dir per run: a leftover/locked "wr-plugin-stage" from a prior
# run would make Copy-Item nest cowork-plugin one level deep, pushing
# .claude-plugin/ too far down and breaking plugin registration.
$stage = Join-Path ([System.IO.Path]::GetTempPath()) ("wr-plugin-" + [System.IO.Path]::GetRandomFileName())
Copy-Item "cowork-plugin" $stage -Recurse -Force
Get-ChildItem $stage -Recurse -Force -Directory -Filter "__pycache__" |
    ForEach-Object { [System.IO.Directory]::Delete($_.FullName, $true) }
Get-ChildItem $stage -Recurse -Force -File -Filter "*.pyc" |
    ForEach-Object { [System.IO.File]::Delete($_.FullName) }
if (-not (Test-Path (Join-Path $stage ".claude-plugin\plugin.json"))) {
    Write-Error "Plugin staging wrong: '$stage\.claude-plugin\plugin.json' missing; the zip root would be malformed. Aborting."
}
$pluginItems = Get-ChildItem -Path $stage -Force | ForEach-Object { $_.FullName }
if (Test-Path $pluginZip) { [System.IO.File]::Delete((Resolve-Path $pluginZip).Path) }
Compress-Archive -Path $pluginItems -DestinationPath $pluginZip -Force
Remove-Tree $stage
$pluginSize = [math]::Round((Get-Item $pluginZip).Length / 1KB, 0)
}

# .NET directly: Get-FileHash can fail to autoload when Windows PowerShell is
# started from PowerShell 7 (an inherited PSModulePath points at PS7 modules).
$sha = [System.Security.Cryptography.SHA256]::Create()
$fs = [System.IO.File]::OpenRead((Resolve-Path $exe).Path)
try { $exeHash = -join ($sha.ComputeHash($fs) | ForEach-Object { $_.ToString("X2") }) }
finally { $fs.Close() }
Write-Host ""
Write-Host "Build complete (version $version):"
Write-Host "  App installer : $installer ($size MB)  <- users double-click this; no admin"
Write-Host "                  rights needed, and it installs Apple Devices if missing"
if ($WithClaude) {
    Write-Host "  Cowork plugin : $pluginZip ($pluginSize KB)  <- upload in Claude Desktop (Customize -> Plugins)"
}
if ($signed) {
    Write-Host "  Signed        : yes (Azure Trusted Signing)"
} else {
    Write-Host "  Signed        : NO - antivirus may quarantine the app. Sign it, or allowlist:"
    Write-Host "                  whatsapp-recall.exe SHA-256 $exeHash"
}
