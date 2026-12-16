# One-time setup of the LOCAL copy of the hosted test environment (MySQL, no Oracle).
#
#     powershell -ExecutionPolicy Bypass -File local-test\setup.ps1      (or double-click setup-local-test.bat)
#
# 1. Local MariaDB (the one the help desk already uses): a SEPARATE database matcher_test and user matcher_test,
#    with rights on that database only. The help desk's database is not touched.
# 2. local-test\.env: MySQL settings, made-up test bank accounts, new random test bank secrets. Never the Oracle .env.
# 3. The same commands as on the server: tables + TEST marker, then test receipts dated today.
# Safe to run again: the database, user and .env are kept.

param([string]$MariaDbRootPassword)

$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$root = Split-Path $here -Parent
$py = Join-Path $root ".venv\Scripts\python.exe"
$envFile = Join-Path $here ".env"
$dbName = "matcher_test"
function Step($text) { Write-Host "`n=== $text" -ForegroundColor Cyan }

if (-not (Test-Path $py)) { throw "No .venv found at $py (see README.md, Set up)." }

Step "Python packages (PyMySQL, a2wsgi)"
& $py -m pip install -q --disable-pip-version-check -r (Join-Path $root "matcher\requirements-dev.txt")
if ($LASTEXITCODE -ne 0) { throw "pip install failed." }
Write-Host "ok"

Step "MariaDB database $dbName and user $dbName"
$mysql = Get-ChildItem "C:\Program Files\MariaDB*\bin\mysql.exe" -ErrorAction SilentlyContinue |
    Sort-Object FullName -Descending | Select-Object -First 1 -ExpandProperty FullName
if (-not $mysql) { throw "MariaDB not found under C:\Program Files\MariaDB*." }
$service = Get-Service -Name "MariaDB*" -ErrorAction SilentlyContinue | Select-Object -First 1
if ($service -and $service.Status -ne "Running") { throw "The MariaDB service is $($service.Status): start it first." }

# The database password: kept from an existing local-test\.env, else a new random one.
$dbPassword = $null
if (Test-Path $envFile) {
    $line = Select-String -Path $envFile -Pattern '^MYSQL_PASSWORD=(.+)$' | Select-Object -First 1
    if ($line) { $dbPassword = $line.Matches[0].Groups[1].Value }
}
if (-not $dbPassword) { $dbPassword = & $py -c "import secrets; print(secrets.token_hex(16))" }

if (-not $MariaDbRootPassword) {
    $hd = Join-Path (Split-Path $root -Parent) "Production Help Desk\dev\local-secrets.ps1"
    if (Test-Path $hd) { . $hd; if ($LocalMariaDbRootPassword) { $MariaDbRootPassword = $LocalMariaDbRootPassword } }
}
if (-not $MariaDbRootPassword) {
    $sec = Read-Host "MariaDB root password" -AsSecureString
    $MariaDbRootPassword = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
        [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
}
$sql = "CREATE DATABASE IF NOT EXISTS $dbName CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;`n"
foreach ($h in "localhost", "127.0.0.1", "::1") {
    $sql += "CREATE USER IF NOT EXISTS '$dbName'@'$h' IDENTIFIED BY '$dbPassword';`n"
    $sql += "ALTER USER '$dbName'@'$h' IDENTIFIED BY '$dbPassword';`n"
    $sql += "GRANT ALL PRIVILEGES ON $dbName.* TO '$dbName'@'$h';`n"
}
$sql += "FLUSH PRIVILEGES;`n"
$env:MYSQL_PWD = $MariaDbRootPassword   # not on the command line
try {
    $sql | & $mysql --user=root --host=127.0.0.1 --port=3306
    if ($LASTEXITCODE -ne 0) { throw "Could not create the database/user as MariaDB root (wrong root password?)." }
} finally { Remove-Item Env:MYSQL_PWD -ErrorAction SilentlyContinue }
Write-Host "database $dbName + user $dbName ready (rights on $dbName only)"

Step "Settings local-test\.env"
if (Test-Path $envFile) {
    Write-Host "exists, kept"
} else {
    $secretLines = & $py -c "import secrets; [print(f'BANK_SECRET_{b}=' + secrets.token_hex(32)) for b in ('ABL','MCB','UBL','HBL','JS','MEEZAN','BOK')]"
    $lines = @(
        "# LOCAL copy of the hosted TEST environment: MySQL only. Never add ORA_* or other Oracle settings here.",
        "DB_BACKEND=mysql",
        "MYSQL_HOST=127.0.0.1",
        "MYSQL_PORT=3306",
        "MYSQL_DATABASE=$dbName",
        "MYSQL_USER=$dbName",
        "MYSQL_PASSWORD=$dbPassword",
        "MYSQL_CLEARING=true",
        "BANK_ACCOUNTS=ABL:9000000001:11268,MCB:9000000002:11272,UBL:9000000003:11271,HBL:9000000004:11269,JS:9000000005:11273,MEEZAN:9000000006:10070,BOK:9000000007:10059",
        "LOG_DIR=$((Join-Path $here 'logs') -replace '\\', '/')"
    ) + $secretLines
    [IO.File]::WriteAllText($envFile, (($lines -join "`n") + "`n"), (New-Object Text.UTF8Encoding $false))
    Write-Host "written (test bank secrets are new and random; copy them into Postman: local-test\run.bat secrets)"
}

Step "Tables and test receipts (the same commands as on the server)"
$env:MATCHER_ENV_FILE = $envFile
Push-Location (Join-Path $root "matcher")
try {
    & $py -m app.manage_mysql setup
    if ($LASTEXITCODE -ne 0) { throw "setup failed (see above)." }
    & $py -m app.manage_mysql seed
    if ($LASTEXITCODE -ne 0) { Write-Host "(kept the existing test receipts; fresh ones: local-test\run.bat reset)" }
    & $py -m app.manage_mysql check
    if ($LASTEXITCODE -ne 0) { throw "check failed (see above)." }
} finally {
    Pop-Location
    Remove-Item Env:MATCHER_ENV_FILE -ErrorAction SilentlyContinue
}

Write-Host "`nLOCAL TEST READY. Start it with start-local-test.bat -> http://127.0.0.1:8001/collections/health" -ForegroundColor Green
