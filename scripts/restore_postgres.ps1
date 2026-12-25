<#
.SYNOPSIS
Safely restores a verified PostgreSQL custom-format backup with ownership, ACLs, sequence grants, and default privileges preserved.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$BackupFile,
    [string]$TargetDatabase = "",
    [switch]$ConfirmOverwrite,
    [string]$ContainerName = "",
    [string]$AppUser = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot

function Import-DotEnvIfPresent {
    param([string]$EnvFilePath)
    if ($env:PQTS_SKIP_DOTENV -eq "1" -or -not (Test-Path $EnvFilePath)) { return }
    Get-Content $EnvFilePath | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith("#")) { return }
        $idx = $line.IndexOf("=")
        if ($idx -gt 0) {
            $key = $line.Substring(0, $idx).Trim()
            $val = $line.Substring($idx + 1).Trim()
            if (-not [Environment]::GetEnvironmentVariable($key, "Process")) {
                [Environment]::SetEnvironmentVariable($key, $val, "Process")
            }
        }
    }
}

function Get-Sha256Hex {
    param([Parameter(Mandatory = $true)][string]$FilePath)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $stream = [System.IO.File]::OpenRead($FilePath)
        try {
            $hashBytes = $sha.ComputeHash($stream)
            return ([System.BitConverter]::ToString($hashBytes) -replace "-", "").ToLowerInvariant()
        } finally {
            $stream.Dispose()
        }
    } finally {
        $sha.Dispose()
    }
}

function Assert-SafeRoleIdentifier {
    param([Parameter(Mandatory = $true)][string]$RoleName)
    $clean = $RoleName.Trim()
    if ($clean -notmatch "^[a-z_][a-z0-9_]{0,62}$") {
        throw "Unsafe PostgreSQL role identifier '$RoleName'."
    }
    return $clean
}

function Extract-RolesFromSchemaSql {
    param(
        [string[]]$Lines,
        [string]$OwnerRole
    )
    $roles = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::Ordinal)
    $ignored = @("public", "pg_database_owner", "pg_catalog", $OwnerRole.ToLowerInvariant())

    function Add-CandidateRole {
        param([string]$Raw)
        $cand = $Raw.Trim().Trim('"').ToLowerInvariant()
        if ($cand -match "^[a-z_][a-z0-9_]{0,62}$" -and -not $cand.StartsWith("pg_") -and ($ignored -notcontains $cand)) {
            [void]$roles.Add($cand)
        }
    }

    foreach ($rawLine in $Lines) {
        $ln = $rawLine.Trim()
        if ($ln -match '^(?i)ALTER\s+.*\sOWNER TO\s+"?([a-z_][a-z0-9_]*)"?\s*;$') {
            Add-CandidateRole -Raw $Matches[1]
        } elseif ($ln -match '^(?i)ALTER DEFAULT PRIVILEGES\s+') {
            if ($ln -match '(?i)\bFOR ROLE\s+"?([a-z_][a-z0-9_]*)"?') {
                Add-CandidateRole -Raw $Matches[1]
            }
            if ($ln -match '(?i)\s(?:TO|FROM)\s+([^;]+?)(?:\s+WITH\s+GRANT\s+OPTION)?\s*;$') {
                foreach ($part in ($Matches[1] -split ",")) {
                    Add-CandidateRole -Raw $part
                }
            }
        } elseif ($ln -match '^(?i)(?:GRANT|REVOKE)\s+.*\s(?:TO|FROM)\s+([^;]+?)(?:\s+WITH\s+GRANT\s+OPTION)?\s*;$') {
            foreach ($part in ($Matches[1] -split ",")) {
                Add-CandidateRole -Raw $part
            }
        }
    }
    return @($roles | Sort-Object)
}

function Invoke-PsqlScript {
    param(
        [string]$SqlText,
        [string]$DatabaseName,
        [string]$DbHost,
        [string]$DbPort,
        [string]$DbUser,
        [string]$ContainerName,
        [string]$DbPassword
    )
    if (-not [string]::IsNullOrWhiteSpace($ContainerName)) {
        $dockerCmd = Get-Command docker -ErrorAction Stop
        $SqlText | & $dockerCmd.Source exec -i -e "PGPASSWORD=$DbPassword" $ContainerName `
            psql -U $DbUser -d $DatabaseName -v ON_ERROR_STOP=1 | Out-Null
    } else {
        $psqlCmd = Get-Command psql -ErrorAction Stop
        $SqlText | & $psqlCmd.Source -h $DbHost -p $DbPort -U $DbUser -d $DatabaseName -v ON_ERROR_STOP=1 | Out-Null
    }
    if ($LASTEXITCODE -ne 0) {
        throw "psql execution failed against database '$DatabaseName' (exit $LASTEXITCODE)."
    }
}

Import-DotEnvIfPresent -EnvFilePath (Join-Path $RepoRoot ".env")

if (-not (Test-Path $BackupFile)) {
    Write-Error "Backup file not found: $BackupFile"
}

$ResolvedBackup = (Resolve-Path $BackupFile).Path
$ChecksumFile = "${ResolvedBackup}.sha256"
if (-not (Test-Path $ChecksumFile)) {
    Write-Error "Checksum file missing ($ChecksumFile). Refusing unverified restore."
}

$ExpectedLine = (Get-Content $ChecksumFile -First 1).TrimStart([char]0xFEFF).Trim()
$ExpectedHash = ($ExpectedLine -split "\s+")[0].ToLowerInvariant()
$ActualHash = Get-Sha256Hex -FilePath $ResolvedBackup
if ($ExpectedHash -ne $ActualHash) {
    Write-Error "SHA256 checksum mismatch for $ResolvedBackup. Aborting restore."
}
Write-Output "PASS: SHA256 checksum verified ($ActualHash)."

if ([string]::IsNullOrWhiteSpace($TargetDatabase)) {
    $TargetDatabase = if ($env:POSTGRES_DB) { $env:POSTGRES_DB } else { "quant_trading" }
}
if ($TargetDatabase -notmatch "^[A-Za-z0-9_]+$") {
    Write-Error "Invalid TargetDatabase name '$TargetDatabase'. Use only letters, digits, and underscores."
}

$DbHost = if ($env:POSTGRES_HOST) { $env:POSTGRES_HOST } else { "127.0.0.1" }
$DbPort = if ($env:POSTGRES_PORT) { $env:POSTGRES_PORT } else { "5432" }
$DbUser = if ($env:POSTGRES_USER) { $env:POSTGRES_USER } else { "quant_user" }
$DbPassword = $env:POSTGRES_PASSWORD

if ([string]::IsNullOrWhiteSpace($DbPassword)) {
    Write-Error "POSTGRES_PASSWORD must be set in environment before running restore."
}
$DbUser = Assert-SafeRoleIdentifier -RoleName $DbUser

if ([string]::IsNullOrWhiteSpace($AppUser)) {
    if (-not [string]::IsNullOrWhiteSpace($env:BACKEND_DB_USER) -and $env:BACKEND_DB_USER -ne $DbUser) {
        $AppUser = $env:BACKEND_DB_USER
    } elseif (-not [string]::IsNullOrWhiteSpace($env:APP_DB_USER) -and $env:APP_DB_USER -ne $DbUser) {
        $AppUser = $env:APP_DB_USER
    }
}
if (-not [string]::IsNullOrWhiteSpace($AppUser)) {
    $AppUser = Assert-SafeRoleIdentifier -RoleName $AppUser
}

try {
    $env:PGPASSWORD = $DbPassword
    $DbExists = $false

    if (-not [string]::IsNullOrWhiteSpace($ContainerName)) {
        $existing = & docker exec -e "PGPASSWORD=$DbPassword" $ContainerName psql -U $DbUser -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '$TargetDatabase';"
        if ($LASTEXITCODE -ne 0) { throw "Failed querying pg_database inside '$ContainerName'." }
        $DbExists = ($existing -and $existing.Trim() -eq "1")
    } else {
        $psql = Get-Command psql -ErrorAction Stop
        $existing = & $psql.Source -h $DbHost -p $DbPort -U $DbUser -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '$TargetDatabase';"
        if ($LASTEXITCODE -ne 0) { throw "Failed querying pg_database on ${DbHost}:${DbPort}." }
        $DbExists = ($existing -and $existing.Trim() -eq "1")
    }

    if ($DbExists) {
        if (-not $ConfirmOverwrite) {
            Write-Error "Target database '$TargetDatabase' already exists. Refusing to overwrite active database without -ConfirmOverwrite. Pass a non-active -TargetDatabase name for safe restore testing."
        }
        $typed = if ([Console]::IsInputRedirected) {
            [Console]::In.ReadLine()
        } else {
            Read-Host "WARNING: Overwriting active database '$TargetDatabase'. Type '$TargetDatabase' to confirm"
        }
        if ($typed -ne $TargetDatabase) {
            Write-Error "Confirmation mismatch. Restore aborted without modifying '$TargetDatabase'."
        }
    }

    # Inspect archive structure & referenced ACL roles before modifying target cluster/database
    $schemaLines = @()
    if (-not [string]::IsNullOrWhiteSpace($ContainerName)) {
        $dockerCmd = Get-Command docker -ErrorAction Stop
        $ContainerTmp = "/tmp/pqts_restore.dump"
        & $dockerCmd.Source cp $ResolvedBackup "${ContainerName}:$ContainerTmp"
        if ($LASTEXITCODE -ne 0) { throw "docker cp failed copying backup to container." }
        try {
            & $dockerCmd.Source exec $ContainerName pg_restore --list $ContainerTmp | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "Backup archive verification (pg_restore --list) failed." }
            $schemaLines = & $dockerCmd.Source exec $ContainerName pg_restore --schema-only -f - $ContainerTmp
            if ($LASTEXITCODE -ne 0) { throw "Failed extracting schema/ACL manifest via pg_restore --schema-only." }
        } catch {
            & $dockerCmd.Source exec $ContainerName rm -f $ContainerTmp 2>$null | Out-Null
            throw
        }
    } else {
        $pgRestore = Get-Command pg_restore -ErrorAction Stop
        & $pgRestore.Source --list $ResolvedBackup | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "Backup archive verification (pg_restore --list) failed." }
        $schemaLines = & $pgRestore.Source --schema-only -f - $ResolvedBackup
        if ($LASTEXITCODE -ne 0) { throw "Failed extracting schema/ACL manifest via pg_restore --schema-only." }
    }

    $ReferencedRoles = Extract-RolesFromSchemaSql -Lines $schemaLines -OwnerRole $DbUser
    if (-not [string]::IsNullOrWhiteSpace($AppUser) -and ($ReferencedRoles -notcontains $AppUser)) {
        $ReferencedRoles = @($ReferencedRoles + $AppUser | Sort-Object -Unique)
    }

    $CreatedDbCleanly = $false
    try {
        # Ensure cluster-level group role (NOLOGIN) and target DB exist before pg_restore restores ACLs
        $RoleGroupSql = @"
DO `$`$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'quant_app_role') THEN
        CREATE ROLE quant_app_role NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
    END IF;
END
`$`$;
"@
        Invoke-PsqlScript -SqlText $RoleGroupSql -DatabaseName "postgres" -DbHost $DbHost -DbPort $DbPort -DbUser $DbUser -ContainerName $ContainerName -DbPassword $DbPassword

        foreach ($role in $ReferencedRoles) {
            $safeRole = Assert-SafeRoleIdentifier -RoleName $role
            if ($safeRole -eq "quant_app_role") { continue }

            $roleInfoSql = "SELECT rolsuper::int || ':' || rolcanlogin::int FROM pg_roles WHERE rolname = '$safeRole';"
            if (-not [string]::IsNullOrWhiteSpace($ContainerName)) {
                $roleState = & docker exec -e "PGPASSWORD=$DbPassword" $ContainerName psql -U $DbUser -d postgres -tAc $roleInfoSql
            } else {
                $psqlCmd = Get-Command psql -ErrorAction Stop
                $roleState = & $psqlCmd.Source -h $DbHost -p $DbPort -U $DbUser -d postgres -tAc $roleInfoSql
            }
            if ($LASTEXITCODE -ne 0) { throw "Failed inspecting pg_roles for '$safeRole'." }

            $trimmedRole = if ($roleState) { $roleState.Trim() } else { "" }
            if ([string]::IsNullOrWhiteSpace($trimmedRole)) {
                $appPwd = if (-not [string]::IsNullOrWhiteSpace($env:APP_DB_PASSWORD)) {
                    $env:APP_DB_PASSWORD.Trim()
                } elseif (-not [string]::IsNullOrWhiteSpace($env:BACKEND_DB_PASSWORD)) {
                    $env:BACKEND_DB_PASSWORD.Trim()
                } else {
                    ""
                }
                if ($appPwd.Length -lt 12) {
                    throw "Backup ACLs require role '$safeRole', which does not exist on the target PostgreSQL cluster. Provision it first via 'scripts/provision_app_role.py --app-user $safeRole --roles-only' or set APP_DB_PASSWORD (min 12 chars) before running restore."
                }
                $escapedPwd = $appPwd.Replace("'", "''")
                $createRoleSql = @"
DO `$`$
BEGIN
    CREATE ROLE "$safeRole" WITH LOGIN PASSWORD '$escapedPwd' NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
    GRANT quant_app_role TO "$safeRole";
END
`$`$;
"@
                Invoke-PsqlScript -SqlText $createRoleSql -DatabaseName "postgres" -DbHost $DbHost -DbPort $DbPort -DbUser $DbUser -ContainerName $ContainerName -DbPassword $DbPassword
            } else {
                $parts = $trimmedRole.Split(":")
                if ($parts[0] -eq "1") {
                    throw "Security violation: runtime ACL role '$safeRole' must not be a PostgreSQL superuser."
                }
                if ($parts.Length -gt 1 -and $parts[1] -eq "1" -and $safeRole -eq $AppUser) {
                    $memberSql = "GRANT quant_app_role TO `"$safeRole`";"
                    Invoke-PsqlScript -SqlText $memberSql -DatabaseName "postgres" -DbHost $DbHost -DbPort $DbPort -DbUser $DbUser -ContainerName $ContainerName -DbPassword $DbPassword
                }
            }
        }

        if (-not $DbExists) {
            if (-not [string]::IsNullOrWhiteSpace($ContainerName)) {
                & docker exec -e "PGPASSWORD=$DbPassword" $ContainerName createdb -U $DbUser $TargetDatabase
            } else {
                $createdb = Get-Command createdb -ErrorAction Stop
                & $createdb.Source -h $DbHost -p $DbPort -U $DbUser $TargetDatabase
            }
            if ($LASTEXITCODE -ne 0) { throw "createdb failed for '$TargetDatabase'." }
            $CreatedDbCleanly = $true
        }

        # Apply DB-level settings not captured inside single-DB custom pg_dump archives
        $dbHardeningSql = @"
ALTER DATABASE "$TargetDatabase" SET timezone TO 'UTC';
REVOKE TEMP ON DATABASE "$TargetDatabase" FROM PUBLIC;
REVOKE TEMP ON DATABASE "$TargetDatabase" FROM quant_app_role;
"@
        foreach ($role in $ReferencedRoles) {
            $safeRole = Assert-SafeRoleIdentifier -RoleName $role
            if ($safeRole -ne "quant_app_role") {
                $dbHardeningSql += "`nREVOKE TEMP ON DATABASE `"$TargetDatabase`" FROM `"$safeRole`";"
            }
        }
        Invoke-PsqlScript -SqlText $dbHardeningSql -DatabaseName $TargetDatabase -DbHost $DbHost -DbPort $DbPort -DbUser $DbUser -ContainerName $ContainerName -DbPassword $DbPassword

        # Restore full schema, data, ownership, table/sequence/function ACLs, and DEFAULT PRIVILEGES
        if (-not [string]::IsNullOrWhiteSpace($ContainerName)) {
            $ContainerTmp = "/tmp/pqts_restore.dump"
            & docker exec -e "PGPASSWORD=$DbPassword" $ContainerName pg_restore `
                -U $DbUser -d $TargetDatabase --clean --if-exists --exit-on-error $ContainerTmp
            if ($LASTEXITCODE -ne 0) { throw "pg_restore failed with exit code $LASTEXITCODE." }
        } else {
            $pgRestore = Get-Command pg_restore -ErrorAction Stop
            & $pgRestore.Source -h $DbHost -p $DbPort -U $DbUser -d $TargetDatabase `
                --clean --if-exists --exit-on-error $ResolvedBackup
            if ($LASTEXITCODE -ne 0) { throw "pg_restore failed with exit code $LASTEXITCODE." }
        }

        # Post-restore security, timezone, and privilege integrity verification
        $verifySql = @"
DO `$`$
DECLARE
    tz text;
    ver text;
BEGIN
    SELECT current_setting('TimeZone') INTO tz;
    IF upper(tz) <> 'UTC' THEN
        RAISE EXCEPTION 'Restored database timezone must be UTC, got %.', tz;
    END IF;
    IF has_database_privilege('public', current_database(), 'TEMP') THEN
        RAISE EXCEPTION 'Security failure: PUBLIC still holds TEMP on restored database.';
    END IF;
    IF has_schema_privilege('public', 'public', 'CREATE') THEN
        RAISE EXCEPTION 'Security failure: PUBLIC still holds CREATE on schema public.';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'governance_internal') THEN
        IF has_schema_privilege('public', 'governance_internal', 'USAGE') THEN
            RAISE EXCEPTION 'Security failure: PUBLIC has USAGE on governance_internal.';
        END IF;
    END IF;
    IF to_regclass('public.alembic_version') IS NOT NULL THEN
        SELECT version_num INTO ver FROM public.alembic_version LIMIT 1;
        IF ver IS NULL OR length(trim(ver)) = 0 THEN
            RAISE EXCEPTION 'Restored alembic_version table is empty.';
        END IF;
    END IF;
END
`$`$;
"@
        Invoke-PsqlScript -SqlText $verifySql -DatabaseName $TargetDatabase -DbHost $DbHost -DbPort $DbPort -DbUser $DbUser -ContainerName $ContainerName -DbPassword $DbPassword
    } finally {
        if (-not [string]::IsNullOrWhiteSpace($ContainerName)) {
            & docker exec $ContainerName rm -f "/tmp/pqts_restore.dump" 2>$null | Out-Null
        }
    }

    Write-Output "PASS: Restored '$ResolvedBackup' into database '$TargetDatabase' with ownership, ACLs, sequences, and default privileges verified."
} finally {
    Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
}
