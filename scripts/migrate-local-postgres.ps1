param(
    [string]$PostgresBin = 'C:\Program Files\PostgreSQL\17\bin'
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$psql = Join-Path $PostgresBin 'psql.exe'
$restore = Join-Path $PostgresBin 'pg_restore.exe'
$base = @('-f', 'docker-compose.yml')
$local = @('-f', 'docker-compose.yml', '-f', 'docker-compose.local-postgres.yml')
$names = @{
    AUTH_DB_PASSWORD = @('auth', 'DATABASE_URL', 'auth_svc')
    ORCHESTRATOR_DB_PASSWORD = @('orchestrator', 'DATABASE_URL', 'orchestrator_svc')
    ORDERS_AGENT_DB_PASSWORD = @('orders-agent', 'MEMORY_DATABASE_URL', 'orders_agent_svc')
    ORDERS_TOOLS_DB_PASSWORD = @('orders-tools', 'DATABASE_URL', 'orders_tools_svc')
    AUDIT_DB_PASSWORD = @('audit', 'DATABASE_URL', 'audit_svc')
}
$originalEnv = @{}
$dumpName = 'agent-support-' + [guid]::NewGuid().ToString('N') + '.dump'
$containerDump = "/tmp/$dumpName"
$localDump = Join-Path ([System.IO.Path]::GetTempPath()) $dumpName
$containerId = $null
$paused = $false
$switched = $false

function Check-Exit([string]$operation) {
    if ($LASTEXITCODE -ne 0) { throw "$operation failed (exit $LASTEXITCODE)." }
}

Push-Location $root
try {
    if (-not (Test-Path $psql) -or -not (Test-Path $restore)) {
        throw "PostgreSQL client tools not found in $PostgresBin. Supply -PostgresBin."
    }

    $running = @(docker compose @base ps --services --status running)
    Check-Exit 'Checking the source stack'
    if ('postgres' -notin $running) {
        throw 'The Docker PostgreSQL service must be running before migration.'
    }
    $containerId = (docker compose @base ps -q postgres).Trim()
    Check-Exit 'Finding the source database container'

    # Read the effective Compose configuration without displaying credentials.
    $configText = docker compose @local config --format json
    Check-Exit 'Reading the local PostgreSQL configuration'
    $config = $configText | Out-String | ConvertFrom-Json
    foreach ($key in $names.Keys) {
        $service, $setting, $role = $names[$key]
        $url = [uri]$config.services.$service.environment.$setting
        $parts = $url.UserInfo -split ':', 2
        if ($parts.Count -ne 2 -or $parts[0] -ne $role) {
            throw "Invalid database credentials for $service in the Compose configuration."
        }
        $password = [uri]::UnescapeDataString($parts[1])
        $sourcePassword = (docker compose @base exec -T postgres printenv $key).Trim()
        Check-Exit "Reading the source configuration for $role"
        if ($password -ne $sourcePassword -or -not $password) {
            throw "The current Compose password for $role differs from the Docker database."
        }
        $originalEnv[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
        [Environment]::SetEnvironmentVariable($key, $password, 'Process')
    }

    $originalEnv['PGPASSWORD'] = [Environment]::GetEnvironmentVariable('PGPASSWORD', 'Process')
    $securePassword = Read-Host 'Local PostgreSQL password for postgres' -AsSecureString
    $credential = New-Object System.Net.NetworkCredential('postgres', $securePassword)
    $env:PGPASSWORD = $credential.Password
    $credential = $null
    $securePassword.Dispose()

    $checkSql = @"
SELECT current_setting('server_version_num'),
       (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)::int,
       (SELECT count(*) FROM pg_database WHERE datname = 'agent_support'),
       (SELECT count(*) FROM pg_roles WHERE rolname IN
         ('auth_svc','orchestrator_svc','orders_agent_svc','orders_tools_svc','audit_svc'));
"@
    $check = & $psql -X -w -h 127.0.0.1 -p 5432 -U postgres -d postgres -A -t -F '|' -v ON_ERROR_STOP=1 -c $checkSql
    Check-Exit 'Connecting to the local PostgreSQL server'
    $fields = $check.Trim() -split '\|'
    if ($fields.Count -ne 4 -or [int]$fields[0] -lt 170000 -or $fields[1] -ne '1') {
        throw 'The local server must be PostgreSQL 17 or newer and postgres must be a superuser.'
    }
    $restoreVersion = & $restore --version
    Check-Exit 'Checking the restore tool version'
    if ($restoreVersion -notmatch '(\d+)\.\d+' -or
        [int]$Matches[1] -ne [math]::Floor([int]$fields[0] / 10000)) {
        throw 'pg_restore must have the same major version as the local PostgreSQL server.'
    }
    if ($fields[2] -ne '0' -or $fields[3] -ne '0') {
        throw 'The agent_support database or an app role already exists locally; nothing was overwritten.'
    }

    docker run --rm --network bridge -e PGPASSWORD postgres:16-alpine `
        psql -X -w -h host.docker.internal -p 5432 -U postgres -d postgres -c 'SELECT 1'
    Check-Exit 'Connecting to local PostgreSQL from Docker'

    # Stop the front door first, then drain the worker before stopping the remaining writers.
    $paused = $true
    foreach ($service in @('gateway', 'orchestrator-worker')) {
        if ($service -in $running) {
            docker compose @base stop --timeout 180 $service
            Check-Exit "Stopping $service"
        }
    }
    $application = @('orchestrator', 'orders-agent', 'orders-tools', 'auth', 'audit',
                     'help-agent', 'kb-tools', 'guardrails', 'llm-gateway')
    $other = @($running | Where-Object { $_ -in $application })
    if ($other.Count -gt 0) {
        docker compose @base stop --timeout 180 @other
        Check-Exit 'Stopping the remaining application services'
    }

    docker compose @base exec -T postgres pg_dump -U postgres -d platform -Fc -f $containerDump
    Check-Exit 'Creating the source database snapshot'
    docker cp "${containerId}:${containerDump}" $localDump
    Check-Exit 'Copying the source database snapshot'

    $rolesSql = @'
\getenv auth_pw AUTH_DB_PASSWORD
\getenv orchestrator_pw ORCHESTRATOR_DB_PASSWORD
\getenv orders_agent_pw ORDERS_AGENT_DB_PASSWORD
\getenv orders_tools_pw ORDERS_TOOLS_DB_PASSWORD
\getenv audit_pw AUDIT_DB_PASSWORD
BEGIN;
CREATE ROLE auth_svc LOGIN PASSWORD :'auth_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE orchestrator_svc LOGIN PASSWORD :'orchestrator_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE orders_agent_svc LOGIN PASSWORD :'orders_agent_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE orders_tools_svc LOGIN PASSWORD :'orders_tools_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
CREATE ROLE audit_svc LOGIN PASSWORD :'audit_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
COMMIT;
'@
    # Capture errors rather than printing SQL that could contain a password.
    $previousPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $null = $rolesSql | & $psql -X -w -q -h 127.0.0.1 -p 5432 -U postgres -d postgres -v ON_ERROR_STOP=1 2>&1
        $roleExit = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousPreference
    }
    if ($roleExit -ne 0) { throw "Creating the local application roles failed (exit $roleExit)." }
    & $psql -X -w -h 127.0.0.1 -p 5432 -U postgres -d postgres -v ON_ERROR_STOP=1 -c 'CREATE DATABASE agent_support'
    Check-Exit 'Creating the local database'
    & $restore -w -h 127.0.0.1 -p 5432 -U postgres -d agent_support --exit-on-error --single-transaction $localDump
    Check-Exit 'Restoring the local database'

    docker compose @local up -d --wait gateway orchestrator-worker audit llm-gateway
    Check-Exit 'Starting the application with local PostgreSQL'
    $switched = $true
    Write-Host 'Migration complete. Use both Compose files for subsequent commands.'
}
catch {
    Write-Error -ErrorAction Continue $_
    if ($paused -and -not $switched) {
        Write-Warning 'Restarting the original Docker-backed application. Any local database or roles created before the failure were not deleted.'
        docker compose @base up -d --wait gateway orchestrator-worker audit llm-gateway
        if ($LASTEXITCODE -ne 0) {
            Write-Warning 'Could not restart the original stack; inspect docker compose ps and logs.'
        }
    }
    throw
}
finally {
    if ($containerId) {
        $null = docker compose @base exec -T postgres rm -f -- $containerDump 2>&1
        if ($LASTEXITCODE -ne 0) { Write-Warning "Could not remove the temporary source dump $containerDump." }
    }
    if (Test-Path $localDump) {
        try { Remove-Item -LiteralPath $localDump -Force }
        catch { Write-Warning "Could not remove the temporary dump $localDump." }
    }
    foreach ($key in $originalEnv.Keys) {
        [Environment]::SetEnvironmentVariable($key, $originalEnv[$key], 'Process')
    }
    Pop-Location
}
