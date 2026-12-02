# Creates the local Resource360 PostgreSQL role and database (idempotent; never drops anything).
# Reads the application DB password from backend\.env and prompts securely for the postgres superuser password.
$ErrorActionPreference = 'Stop'
$psql = 'C:\Program Files\PostgreSQL\17\bin\psql.exe'
$envFile = Join-Path $PSScriptRoot '..\backend\.env'

$line = Get-Content $envFile | Where-Object { $_ -like 'DATABASE_URL=*' }
if ($line -notmatch '://([^:]+):([^@]+)@([^:/]+):(\d+)/(.+)$') { throw 'Could not parse DATABASE_URL in backend\.env' }
$appUser = $Matches[1]; $appPw = $Matches[2]; $dbHost = $Matches[3]; $port = $Matches[4]; $dbName = $Matches[5]

$sec = Read-Host -AsSecureString "Enter the PostgreSQL 'postgres' superuser password"
$env:PGPASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
try {
    $roleExists = (& $psql -h $dbHost -p $port -U postgres -d postgres -tAc "SELECT 1 FROM pg_roles WHERE rolname='$appUser'")
    if ($LASTEXITCODE -ne 0) { throw 'Could not connect as postgres (wrong password?)' }
    $dbExists = (& $psql -h $dbHost -p $port -U postgres -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='$dbName'")

    if ($roleExists -eq '1') { Write-Host "Role '$appUser' already exists - leaving it unchanged." }
    else {
        # SQL is piped via stdin so the app password never appears on a command line.
        "CREATE ROLE ""$appUser"" LOGIN PASSWORD '$appPw' NOSUPERUSER NOCREATEDB NOCREATEROLE;" | & $psql -h $dbHost -p $port -U postgres -d postgres -v ON_ERROR_STOP=1 -q
        if ($LASTEXITCODE -ne 0) { throw 'CREATE ROLE failed' }
        Write-Host "Created role '$appUser'."
    }
    if ($dbExists -eq '1') { Write-Host "Database '$dbName' already exists - leaving it unchanged." }
    else {
        & $psql -h $dbHost -p $port -U postgres -d postgres -v ON_ERROR_STOP=1 -q -c "CREATE DATABASE ""$dbName"" OWNER ""$appUser"";"
        if ($LASTEXITCODE -ne 0) { throw 'CREATE DATABASE failed' }
        Write-Host "Created database '$dbName' owned by '$appUser'."
    }
} finally { Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue }
Write-Host 'Done.'
