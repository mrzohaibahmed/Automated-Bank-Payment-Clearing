# Build the upload folder for the HOSTED TEST environment (rhombus.global/collections, MySQL only).
#
#     powershell -ExecutionPolicy Bypass -File make-hosted-release.ps1      (or double-click make-hosted-release.bat)
#
# Output: release\payment-clearing-test\  laid out like the server folder ~/payment-clearing-test:
#     matcher\passenger_wsgi.py, matcher\requirements-hosted.txt, matcher\app\ (MySQL files only)
#     setup.sh, run.sh, DEPLOY_HOSTED_TEST.md
# Never included: Oracle code (app\db.py, app\demo.py, app\manage.py, the demo page's static files),
# tests, .env, logs. The MySQL test page (app\testpage.py, static\testpage.*) is included.
# Nothing is uploaded anywhere: you upload the folder yourself with WinSCP.

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$out = Join-Path $root "release\payment-clearing-test"
$problems = New-Object System.Collections.Generic.List[string]
function Step($text) { Write-Host "`n=== $text" -ForegroundColor Cyan }
function Fail($text) { $problems.Add($text); Write-Host "  PROBLEM: $text" -ForegroundColor Red }

$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { throw "No .venv found at $py" }

Step "Tests (all must pass, Oracle ones included)"
Push-Location (Join-Path $root "matcher")
try {
    & $py -m pytest -q -p no:warnings 2>&1 | Select-Object -Last 1 | ForEach-Object { "  $_" }
    if ($LASTEXITCODE -ne 0) { throw "Tests failed: nothing was built." }
} finally { Pop-Location }

Step "Assemble $out"
if (Test-Path $out) { Remove-Item $out -Recurse -Force }
$app = Join-Path $out "matcher\app"
New-Item -ItemType Directory -Force $app | Out-Null
$files = "__init__.py", "adapters.py", "config.py", "db_mysql.py", "main.py", "manage_mysql.py", "matching.py",
         "models.py", "money.py", "payloads.py", "security.py", "store.py", "testpage.py", "webhooks.py",
         "workdays.py"
foreach ($f in $files) { Copy-Item (Join-Path $root "matcher\app\$f") $app }
New-Item -ItemType Directory -Force (Join-Path $app "static") | Out-Null
foreach ($f in "testpage.js", "testpage.css") { Copy-Item (Join-Path $root "matcher\app\static\$f") (Join-Path $app "static") }
Copy-Item (Join-Path $root "matcher\passenger_wsgi.py") (Join-Path $out "matcher")
Copy-Item (Join-Path $root "matcher\requirements-hosted.txt") (Join-Path $out "matcher")
Copy-Item (Join-Path $root "hosting\DEPLOY_HOSTED_TEST.md") $out
foreach ($sh in "setup.sh", "run.sh") {
    # bash on the server needs LF line endings: written byte for byte, CR removed
    $text = [IO.File]::ReadAllText((Join-Path $root "hosting\$sh")) -replace "`r`n", "`n"
    [IO.File]::WriteAllText((Join-Path $out $sh), $text, (New-Object Text.UTF8Encoding $false))
}

Step "Checks"
foreach ($bad in "db.py", "demo.py", "manage.py", "static\demo.js", "static\demo.css") {
    if (Test-Path (Join-Path $app $bad)) { Fail "app\$bad (Oracle) is in the package." }
}
$secretHits = Get-ChildItem $out -Recurse -Force -File | Where-Object { $_.Name -match '^\.env|\.pem$|\.key$' }
if ($secretHits) { Fail "Possible secrets in the package: $($secretHits.Name -join ', ')" } else { "  no .env / secret files" }
$oracleHits = Select-String -Path (Join-Path $app "*.py") -Pattern '^\s*(import oracledb|from \. import db\b)' -List
$oracleHits = $oracleHits | Where-Object { $_.Filename -ne "store.py" }
if ($oracleHits) { Fail "Oracle imports outside store.py: $($oracleHits.Filename -join ', ')" } else { "  no Oracle imports (store.py loads Oracle only when DB_BACKEND=oracle)" }

# Import the packaged app as the server will (DB_BACKEND=mysql), with the Oracle driver blocked.
$check = @'
import os, sys
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split('.')[0] == 'oracledb':
            raise ImportError('blocked')
sys.meta_path.insert(0, Block())
sys.path.insert(0, '.')
from app import main
assert main.store.BACKEND == 'mysql' and 'oracledb' not in sys.modules
assert 'app.demo' not in sys.modules and 'app.db' not in sys.modules
print('  packaged app imports in mysql mode without Oracle (no demo page)')
'@
Push-Location (Join-Path $out "matcher")
try {
    $env:DB_BACKEND = "mysql"
    & $py -I -c $check
    if ($LASTEXITCODE -ne 0) { Fail "The packaged app does not import in mysql mode." }
    & $py -I -m compileall -q . | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail "Python files do not compile." }
    Get-ChildItem . -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force
} finally {
    Remove-Item Env:DB_BACKEND -ErrorAction SilentlyContinue
    Pop-Location
}

$count = (Get-ChildItem $out -Recurse -File).Count
if ($problems.Count) {
    Write-Host "`nRELEASE FAILED:" -ForegroundColor Red
    $problems | ForEach-Object { Write-Host "  - $_" -ForegroundColor Red }
    exit 1
}
Write-Host "`nRelease ready in release\payment-clearing-test ($count files). Upload it as described in DEPLOY_HOSTED_TEST.md." -ForegroundColor Green
