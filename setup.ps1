# ──────────────────────────────────────────────────────────────
# Samsung Notes x Claude — one-click installer
# (install.bat runs this file)
# ──────────────────────────────────────────────────────────────
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$serverPy = Join-Path $here "server.py"
$venv = Join-Path $here ".venv"
$venvPy = Join-Path $venv "Scripts\python.exe"

function Step($msg)  { Write-Host ""; Write-Host "> $msg" -ForegroundColor Cyan }
function Ok($msg)    { Write-Host "  [OK] $msg" -ForegroundColor Green }
function Fail($msg)  { Write-Host ""; Write-Host "[FAILED] $msg" -ForegroundColor Red }

Write-Host "=============================================" -ForegroundColor Yellow
Write-Host "   Samsung Notes x Claude — setup"             -ForegroundColor Yellow
Write-Host "=============================================" -ForegroundColor Yellow

# ── 1. Samsung Notes app ─────────────────────────────────────
Step "Checking for the Samsung Notes Windows app"
$pkg = Get-ChildItem "$env:LOCALAPPDATA\Packages" -Directory -Filter "SAMSUNGELECTRONICSCoLtd.SamsungNotes_*" -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $pkg) {
    Fail "Samsung Notes is not installed."
    Write-Host "   1) Install 'Samsung Notes' from the Microsoft Store"
    Write-Host "   2) Open it, sign in with your Samsung account, and check your notes appear"
    Write-Host "   3) Run this installer again"
    exit 1
}
$db = Join-Path $pkg.FullName "LocalState\Storage.sqlite"
if (-not (Test-Path $db)) {
    Fail "Samsung Notes is installed but has no note data yet."
    Write-Host "   Open Samsung Notes, sign in and let it sync, then run this again."
    exit 1
}
Ok "Samsung Notes data found"

# ── 2. Python (install if missing) ───────────────────────────
Step "Checking for Python 3.10+"
$python = $null
foreach ($cand in @("python", "py")) {
    $cmd = Get-Command $cand -ErrorAction SilentlyContinue
    if ($cmd) {
        try {
            $v = & $cmd.Source --version 2>$null
            if ($v -match "Python 3\.(\d+)") {
                if ([int]$Matches[1] -ge 10) { $python = $cmd.Source; break }
            }
        } catch {}
    }
}
if (-not $python) {
    Write-Host "  Python not found — installing it (1-2 minutes)..."
    $winget = "$env:LOCALAPPDATA\Microsoft\WindowsApps\winget.exe"
    if (-not (Test-Path $winget)) { $winget = "winget" }
    & $winget install --id Python.Python.3.12 --silent --accept-package-agreements --accept-source-agreements
    Write-Host ""
    Write-Host "  Python is installed." -ForegroundColor Yellow
    Write-Host "  Close this window and run install.bat once more (so the new PATH is picked up)." -ForegroundColor Yellow
    exit 0
}
Ok "Python found: $python"

# ── 3. Private environment + packages ────────────────────────
# A project-local venv keeps this server's packages separate from your
# global Python. The list of packages is in pyproject.toml; it includes a
# private copy of Node.js for drawing handwriting, so nothing else is needed.
Step "Installing required packages into .venv (1-2 minutes)"
if (-not (Test-Path $venvPy)) { & $python -m venv $venv }
& $venvPy -m pip install --quiet --disable-pip-version-check --upgrade $here
if ($LASTEXITCODE -ne 0) {
    Fail "Installing the Python packages failed (see the messages above)."
    Write-Host "   Check your internet connection, then run install.bat again."
    exit 1
}
Ok "Packages installed"

# ── 4. Self-test (also downloads the handwriting renderer) ───
Step "Test: reading your notes"
$test = & $venvPy $serverPy check
if ($LASTEXITCODE -ne 0) {
    Fail "Reading notes failed. Make sure Samsung Notes has finished syncing and you are online."
    exit 1
}
# Not ConvertFrom-Json: Windows PowerShell garbles folder names that are not in English
$count = if (($test | Out-String) -match '"notes": (\d+)') { $Matches[1] } else { 0 }
Ok "Found $count notes — working!"

# ── 5. Register with Claude Desktop ──────────────────────────
Step "Registering with Claude Desktop"
if (Test-Path "$env:APPDATA\Claude") {
    $cfgPath = "$env:APPDATA\Claude\claude_desktop_config.json"
    if (Test-Path $cfgPath) { Copy-Item $cfgPath "$cfgPath.bak" -Force }
    $env:SN_SERVER = $serverPy
    $env:SN_PY = $venvPy
    & $venvPy -c @"
import json, os, pathlib
p = pathlib.Path(os.environ['APPDATA']) / 'Claude' / 'claude_desktop_config.json'
cfg = json.loads(p.read_text(encoding='utf-8')) if p.exists() else {}
cfg.setdefault('mcpServers', {})['samsung-notes'] = {
    'command': os.environ['SN_PY'], 'args': [os.environ['SN_SERVER']]}
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')
"@
    Ok "Registered with Claude Desktop (restart Claude Desktop). Old config backed up to claude_desktop_config.json.bak"
} else {
    Write-Host "  Claude Desktop not found — skipping. (https://claude.ai/download)"
}

# ── 6. Register with Claude Code ─────────────────────────────
Step "Registering with Claude Code"
$claudeCmd = Get-Command claude -ErrorAction SilentlyContinue
if ($claudeCmd) {
    # PowerShell passes arguments directly, so spaces in paths are safe
    try { & $claudeCmd.Source mcp remove --scope user samsung-notes *> $null } catch {}
    & $claudeCmd.Source mcp add --scope user samsung-notes -- $venvPy $serverPy
    if ($LASTEXITCODE -eq 0) {
        Ok "Registered with Claude Code (available from your next session)"
    } else {
        Write-Host "  Claude Code registration failed. Run this yourself:" -ForegroundColor Yellow
        Write-Host "    claude mcp add --scope user samsung-notes -- `"$venvPy`" `"$serverPy`""
    }
} else {
    Write-Host "  Claude Code not found — skipping."
}

# ── Done ─────────────────────────────────────────────────────
Write-Host ""
Write-Host "=============================================" -ForegroundColor Green
Write-Host "   Setup complete!"                             -ForegroundColor Green
Write-Host "=============================================" -ForegroundColor Green
Write-Host ""
Write-Host "Restart Claude Desktop, then try:"
Write-Host '   "Show my Samsung Notes folders"'
Write-Host '   "Search my Samsung Notes for quadratic equations"'
Write-Host '   "Show me the first page of the <name> note"  (handwriting is visible too)'
Write-Host ""
Write-Host "Note: if you move this folder, run install.bat again to re-register."
