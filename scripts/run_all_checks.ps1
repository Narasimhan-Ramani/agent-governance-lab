<#
Runs every check for agent-governance-lab and saves the evidence.
Collects tests from the whole repo (pyproject.toml settings apply), not just tests/.

Usage (from the repo root):
    powershell -ExecutionPolicy Bypass -File .\scripts\run_all_checks.ps1
    powershell -ExecutionPolicy Bypass -File .\scripts\run_all_checks.ps1 -Repeat 10
#>
param(
    [int]$Repeat = 5,
    [string]$RepeatFilter = "racing or runner or locked"
)

$ErrorActionPreference = "Continue"
$env:PYTHONPATH = (Get-Location).Path
$env:PYTHONPATH = (Get-Location).Path
$stamp  = Get-Date -Format "yyyyMMdd_HHmmss"
$outDir = Join-Path "reports" $stamp
New-Item -ItemType Directory -Force -Path $outDir | Out-Null
$summary = New-Object System.Collections.Generic.List[string]
$failed  = $false

function Has-Module($name) {
    python -c "import $name" 2>$null
    return ($LASTEXITCODE -eq 0)
}

$summary.Add("agent-governance-lab checks  $stamp")
$summary.Add("commit: " + (git rev-parse --short HEAD 2>$null))
$summary.Add("python: " + (python --version 2>&1))
$summary.Add("")

Write-Host "`n[1/3] Full test suite (verbose)" -ForegroundColor Cyan
$args1 = @("-m", "pytest", "-v", "-rA", "--durations=10", "--junitxml=$outDir\junit.xml")
if (Has-Module "pytest_html") { $args1 += @("--html=$outDir\report.html", "--self-contained-html") }
else { Write-Host "  pytest-html not installed: skipping HTML report" -ForegroundColor Yellow }
if (Has-Module "pytest_cov") {
    $args1 += @("--cov=.", "--cov-report=term-missing", "--cov-report=html:$outDir\coverage")
} else { Write-Host "  pytest-cov not installed: skipping coverage" -ForegroundColor Yellow }

python @args1 2>&1 | Tee-Object -FilePath "$outDir\01_tests_verbose.txt"
$code1 = $LASTEXITCODE
$tail = (Get-Content "$outDir\01_tests_verbose.txt" | Select-String -Pattern "passed|failed|error" | Select-Object -Last 1)
$summary.Add("[1] Full suite: " + $(if ($code1 -eq 0) {"PASS"} else {"FAIL"}) + "  $tail")
if ($code1 -ne 0) { $failed = $true }

Write-Host "`n[2/3] Repeating '$RepeatFilter' tests $Repeat times" -ForegroundColor Cyan
$passRuns = 0
for ($i = 1; $i -le $Repeat; $i++) {
    "---- run $i ----" | Tee-Object -FilePath "$outDir\02_repeat_runs.txt" -Append
    python -m pytest -q -k $RepeatFilter 2>&1 | Tee-Object -FilePath "$outDir\02_repeat_runs.txt" -Append
    if ($LASTEXITCODE -eq 0) { $passRuns++ }
    elseif ($LASTEXITCODE -eq 5) { $passRuns = -1; break }
}
if ($passRuns -eq -1) {
    $summary.Add("[2] Repeat runs: SKIPPED (no tests match '$RepeatFilter')")
} else {
    $summary.Add("[2] Repeat runs: $passRuns/$Repeat passed")
    if ($passRuns -ne $Repeat) { $failed = $true }
}

Write-Host "`n[3/3] Demo scripts" -ForegroundColor Cyan
$demos = Get-ChildItem -Path "scripts", "event_dedupe", "authz_matrix" -Filter "*demo*.py" -Recurse -ErrorAction SilentlyContinue
if (-not $demos) { $summary.Add("[3] Demos: none found") }
foreach ($d in $demos) {
    "==== $($d.FullName) ====" | Tee-Object -FilePath "$outDir\03_demos.txt" -Append
    python $d.FullName 2>&1 | Tee-Object -FilePath "$outDir\03_demos.txt" -Append
    $ok = ($LASTEXITCODE -eq 0)
    $summary.Add("[3] Demo $($d.Name): " + $(if ($ok) {"PASS"} else {"FAIL (exit $LASTEXITCODE)"}))
    if (-not $ok) { $failed = $true }
}

$summary.Add("")
$summary.Add("OVERALL: " + $(if ($failed) {"FAIL"} else {"PASS"}))
$summary.Add("Evidence folder: $outDir")
$summary | Set-Content "$outDir\SUMMARY.txt"
Write-Host "`n================ SUMMARY ================" -ForegroundColor Cyan
$summary | ForEach-Object { Write-Host $_ }
if ($failed) { exit 1 } else { exit 0 }
