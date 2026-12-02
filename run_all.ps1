# run_all.ps1  (v2)
# Setup, test, start, and smoke-check the MCP Adaptive Gateway.
# Run from the project root:
#   powershell -ExecutionPolicy Bypass -File .\run_all.ps1

param(
    [int]$Port = 8000,
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

$BaseUrl = "http://127.0.0.1:$Port"
$LogDir  = Join-Path $ProjectRoot "logs"
$VenvPy  = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$Script:Passed = 0
$Script:Failed = 0

New-Item -ItemType Directory -Force -Path $LogDir, (Join-Path $ProjectRoot "audit") | Out-Null

function Write-Step($msg) { Write-Host ""; Write-Host "==> $msg" -ForegroundColor Cyan }
function Write-Ok($msg)   { Write-Host "    OK  $msg" -ForegroundColor Green;  $Script:Passed++ }
function Write-Bad($msg)  { Write-Host "    FAIL $msg" -ForegroundColor Red;   $Script:Failed++ }
function Write-Note($msg) { Write-Host "    --  $msg" -ForegroundColor Yellow }

function Invoke-Checked($exe, [string[]]$arguments) {
    & $exe @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed (exit $LASTEXITCODE): $exe $($arguments -join ' ')"
    }
}

function Post-Json($path, $obj) {
    $body = $obj | ConvertTo-Json -Depth 10 -Compress
    return Invoke-RestMethod -Method Post -Uri "$BaseUrl$path" -ContentType "application/json" -Body $body
}

# ── 1. Python ───────────────────────────────────────────────────────────────
Write-Step "1/6  Checking Python"
if (Get-Command py -ErrorAction SilentlyContinue) {
    $SysPy = "py"
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    $SysPy = "python"
} else {
    throw "Python not found. Install Python 3.11+ from python.org and tick 'Add Python to PATH'."
}
& $SysPy --version

# ── 2. Virtual environment ──────────────────────────────────────────────────
Write-Step "2/6  Preparing virtual environment (.venv)"
if (-not (Test-Path $VenvPy)) {
    Invoke-Checked $SysPy @("-m", "venv", ".venv")
}
Write-Ok "venv ready: $VenvPy"

# ── 3. Dependencies ─────────────────────────────────────────────────────────
Write-Step "3/6  Installing dependencies"
Invoke-Checked $VenvPy @("-m", "pip", "install", "--quiet", "--upgrade", "pip")
try {
    Invoke-Checked $VenvPy @("-m", "pip", "install", "--quiet", "-r", "requirements.txt", "pytest", "pytest-asyncio")
    Write-Ok "requirements installed"
} catch {
    Write-Note "Full install failed (often scikit-learn). Retrying without it; the router will use heuristics."
    Get-Content "requirements.txt" | Where-Object { $_ -notmatch "scikit-learn" } | Set-Content "requirements-min.txt"
    Invoke-Checked $VenvPy @("-m", "pip", "install", "--quiet", "-r", "requirements-min.txt", "pytest", "pytest-asyncio")
    Write-Ok "minimal requirements installed"
}

# ── 4. Tests (non-fatal) ────────────────────────────────────────────────────
if ($SkipTests) {
    Write-Step "4/6  Tests skipped"
} else {
    Write-Step "4/6  Running test suite"
    & $VenvPy -m pytest tests/ -q
    if ($LASTEXITCODE -eq 0) { Write-Ok "pytest passed" }
    else { Write-Bad "pytest reported failures (see above). Continuing with live checks." }
}

# ── 5. Start gateway ────────────────────────────────────────────────────────
Write-Step "5/6  Starting gateway on $BaseUrl"
$Proc = $null
try {
    $h = Invoke-RestMethod -Uri "$BaseUrl/health" -TimeoutSec 2
    Write-Note "A gateway is already running on port $Port. Reusing it."
} catch {
    $Proc = Start-Process -FilePath $VenvPy `
        -ArgumentList @("-m", "uvicorn", "gateway.server:app", "--host", "127.0.0.1", "--port", "$Port") `
        -WorkingDirectory $ProjectRoot -PassThru -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $LogDir "server.out.log") `
        -RedirectStandardError  (Join-Path $LogDir "server.err.log")

    $h = $null
    for ($i = 0; $i -lt 30 -and -not $h; $i++) {
        Start-Sleep -Seconds 1
        if ($Proc.HasExited) { break }
        try { $h = Invoke-RestMethod -Uri "$BaseUrl/health" -TimeoutSec 2 } catch { }
    }
    if (-not $h) {
        Write-Host "Gateway failed to start. Last lines of logs\server.err.log:" -ForegroundColor Red
        if (Test-Path (Join-Path $LogDir "server.err.log")) {
            Get-Content (Join-Path $LogDir "server.err.log") -Tail 25
        }
        throw "Gateway did not start."
    }
}
Write-Ok "gateway up. Servers: $($h.servers -join ', ')"

# ── 6. Live smoke tests ─────────────────────────────────────────────────────
Write-Step "6/6  Smoke tests"

try {
    $ft = Invoke-RestMethod -Method Post -Uri "$BaseUrl/find_tools" -ContentType "application/json" `
          -Body '{"query":"search","tags":["read"]}'
    Write-Ok "/find_tools returned $($ft.tools.Count) tools"
} catch { Write-Bad "/find_tools: $($_.Exception.Message)" }

try {
    $ct = Post-Json "/call_tool" @{
        server_id = "web_search"; tool_name = "search_web"
        arguments = @{ query = "MCP" }; caller_id = "alice"; risk_level = "low"
    }
    Write-Ok "/call_tool mode=$($ct.mode) latency=$($ct.latency_ms)ms"
} catch { Write-Bad "/call_tool: $($_.Exception.Message)" }

for ($n = 1; $n -le 5; $n++) {
    try {
        $rt = Post-Json "/route_task" @{
            description = "search the web then save a summary"
            server_id = "web_search"; tool_name = "search_web"
            arguments = @{ query = "MCP routing" }; caller_id = "alice"; risk_level = "low"
        }
        Write-Ok "/route_task run $n mode=$($rt.mode) latency=$($rt.latency_ms)ms"
    } catch { Write-Bad "/route_task run $n : $($_.Exception.Message)" }
}

try {
    Post-Json "/call_tool" @{
        server_id = "database"; tool_name = "delete_records"
        arguments = @{}; caller_id = "alice"; risk_level = "low"
    } | Out-Null
    Write-Bad "delete_records was NOT blocked"
} catch {
    $code = [int]$_.Exception.Response.StatusCode
    if ($code -eq 403) { Write-Ok "policy blocked delete_records (403)" }
    else { Write-Bad "expected 403 for delete_records, got $code" }
}

try {
    $au = Invoke-RestMethod -Uri "$BaseUrl/audit/recent?limit=5"
    Write-Ok "audit log has $($au.entries.Count) recent entries"
    $au.entries | ForEach-Object { Write-Host ("        {0}  {1}  {2}" -f $_.ts, $_.event, $_.status) }
} catch { Write-Bad "/audit/recent: $($_.Exception.Message)" }

# ── Summary ─────────────────────────────────────────────────────────────────
Write-Host ""
Write-Host "Summary: $Script:Passed passed, $Script:Failed failed" -ForegroundColor $(if ($Script:Failed) { "Yellow" } else { "Green" })
Write-Host "Docs: $BaseUrl/docs"
Write-Host ""
Read-Host "Press Enter to stop the gateway (if this script started it)" | Out-Null

if ($Proc -and -not $Proc.HasExited) {
    Stop-Process -Id $Proc.Id -Force
    Write-Host "Gateway stopped."
}