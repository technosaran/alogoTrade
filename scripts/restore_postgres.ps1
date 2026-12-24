<#
.SYNOPSIS
Safely restores a verified PostgreSQL custom-format backup without overwriting active databases unless explicitly confirmed.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$BackupFile,
    [string]$TargetDatabase = "",
    [switch]$ConfirmOverwrite,
    [string]$ContainerName = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot

function Import-DotEnvIfPresent {
    param([string]$EnvFilePath)
    if (-not (Test-Path $EnvFilePath)) { return }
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

try {
    $env:PGPASSWORD = $DbPassword
    $DbExists = $false

    if (-not [string]::IsNullOrWhiteSpace($ContainerName)) {
        $existing = & docker exec -e "PGPASSWORD=$DbPassword" $ContainerName psql -U $DbUser -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '$TargetDatabase';"
        $DbExists = ($existing -and $existing.Trim() -eq "1")
    } else {
        $psql = Get-Command psql -ErrorAction Stop
        $existing = & $psql.Source -h $DbHost -p $DbPort -U $DbUser -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '$TargetDatabase';"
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

    if (-not [string]::IsNullOrWhiteSpace($ContainerName)) {
        $dockerCmd = Get-Command docker -ErrorAction Stop
        if (-not $DbExists) {
            & $dockerCmd.Source exec -e "PGPASSWORD=$DbPassword" $ContainerName createdb -U $DbUser $TargetDatabase
            if ($LASTEXITCODE -ne 0) { throw "createdb failed for '$TargetDatabase'." }
        }
        & $dockerCmd.Source exec -e "PGPASSWORD=$DbPassword" $ContainerName psql -U $DbUser -d $TargetDatabase -v ON_ERROR_STOP=1 -c "ALTER DATABASE $TargetDatabase SET timezone TO 'UTC';" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "Setting UTC timezone failed for '$TargetDatabase'." }
        $ContainerTmp = "/tmp/pqts_restore.dump"
        try {
            & $dockerCmd.Source cp $ResolvedBackup "${ContainerName}:$ContainerTmp"
            if ($LASTEXITCODE -ne 0) { throw "docker cp failed copying backup to container." }
            & $dockerCmd.Source exec -e "PGPASSWORD=$DbPassword" $ContainerName pg_restore `
                -U $DbUser -d $TargetDatabase --clean --if-exists --no-owner --no-privileges $ContainerTmp
            if ($LASTEXITCODE -ne 0) { throw "pg_restore failed." }
        } finally {
            & $dockerCmd.Source exec $ContainerName rm -f $ContainerTmp 2>$null | Out-Null
        }
    } else {
        $psqlCmd = Get-Command psql -ErrorAction Stop
        $createdb = Get-Command createdb -ErrorAction Stop
        $pgRestore = Get-Command pg_restore -ErrorAction Stop
        if (-not $DbExists) {
            & $createdb.Source -h $DbHost -p $DbPort -U $DbUser $TargetDatabase
            if ($LASTEXITCODE -ne 0) { throw "createdb failed for '$TargetDatabase'." }
        }
        & $psqlCmd.Source -h $DbHost -p $DbPort -U $DbUser -d $TargetDatabase -v ON_ERROR_STOP=1 -c "ALTER DATABASE $TargetDatabase SET timezone TO 'UTC';" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "Setting UTC timezone failed for '$TargetDatabase'." }
        & $pgRestore.Source -h $DbHost -p $DbPort -U $DbUser -d $TargetDatabase --clean --if-exists --no-owner --no-privileges $ResolvedBackup
        if ($LASTEXITCODE -ne 0) { throw "pg_restore failed." }
    }

    Write-Output "PASS: Restored '$ResolvedBackup' into database '$TargetDatabase'."
} finally {
    Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
}
