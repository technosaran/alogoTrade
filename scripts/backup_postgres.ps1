<#
.SYNOPSIS
Creates a verified, timestamped local PostgreSQL custom-format backup with retention pruning.
#>
[CmdletBinding()]
param(
    [string]$BackupDir = "",
    [int]$RetentionDays = 14,
    [int]$MinKeep = 5,
    [string]$ContainerName = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($BackupDir)) {
    $BackupDir = Join-Path $RepoRoot "backups"
}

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

Import-DotEnvIfPresent -EnvFilePath (Join-Path $RepoRoot ".env")

$DbHost = if ($env:POSTGRES_HOST) { $env:POSTGRES_HOST } else { "127.0.0.1" }
$DbPort = if ($env:POSTGRES_PORT) { $env:POSTGRES_PORT } else { "5432" }
$DbName = if ($env:POSTGRES_DB) { $env:POSTGRES_DB } else { "quant_trading" }
$DbUser = if ($env:POSTGRES_USER) { $env:POSTGRES_USER } else { "quant_user" }
$DbPassword = $env:POSTGRES_PASSWORD

if ($DbName -notmatch "^[A-Za-z0-9_]+$") {
    Write-Error "Invalid POSTGRES_DB name '$DbName'. Use only letters, digits, and underscores."
}

if ([string]::IsNullOrWhiteSpace($DbPassword)) {
    Write-Error "POSTGRES_PASSWORD must be set in environment or .env before running backup."
}

New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null

$Timestamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
$DumpFileName = "${DbName}_${Timestamp}.dump"
$DumpPath = Join-Path $BackupDir $DumpFileName
$ChecksumPath = "${DumpPath}.sha256"

try {
    $env:PGPASSWORD = $DbPassword
    $BackupSucceeded = $false
    if (-not [string]::IsNullOrWhiteSpace($ContainerName)) {
        $dockerCmd = Get-Command docker -ErrorAction Stop
        $ContainerTmp = "/tmp/$DumpFileName"
        try {
            # Preserve ownership, table/sequence/function ACLs, and ALTER DEFAULT PRIVILEGES
            # inside the custom archive while keeping cluster-global password hashes out of backups.
            & $dockerCmd.Source exec -e "PGPASSWORD=$DbPassword" $ContainerName pg_dump `
                -U $DbUser -d $DbName --format=custom --file=$ContainerTmp
            if ($LASTEXITCODE -ne 0) { throw "pg_dump inside container '$ContainerName' failed." }

            & $dockerCmd.Source exec $ContainerName pg_restore --list $ContainerTmp | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "Backup integrity check (pg_restore --list) failed." }

            & $dockerCmd.Source cp "${ContainerName}:$ContainerTmp" $DumpPath
            if ($LASTEXITCODE -ne 0) { throw "docker cp failed retrieving '$ContainerTmp'." }
        } finally {
            & $dockerCmd.Source exec $ContainerName rm -f $ContainerTmp 2>$null | Out-Null
        }
    } else {
        $pgDump = Get-Command pg_dump -ErrorAction Stop
        $pgRestore = Get-Command pg_restore -ErrorAction Stop
        # Preserve ownership, table/sequence/function ACLs, and ALTER DEFAULT PRIVILEGES
        # inside the custom archive while keeping cluster-global password hashes out of backups.
        & $pgDump.Source -h $DbHost -p $DbPort -U $DbUser -d $DbName `
            --format=custom --file=$DumpPath
        if ($LASTEXITCODE -ne 0) { throw "pg_dump failed with exit code $LASTEXITCODE." }

        & $pgRestore.Source --list $DumpPath | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "Backup integrity check (pg_restore --list) failed." }
    }

    $FileInfo = Get-Item $DumpPath
    if ($FileInfo.Length -le 0) {
        Remove-Item -Force -ErrorAction SilentlyContinue $DumpPath
        throw "Backup file '$DumpPath' is empty."
    }

    $Hash = Get-Sha256Hex -FilePath $DumpPath
    [System.IO.File]::WriteAllText(
        $ChecksumPath,
        "$Hash  $DumpFileName`n",
        (New-Object System.Text.UTF8Encoding $false)
    )

    Write-Output "PASS: Backup created and verified at $DumpPath (SHA256: $Hash)"
    $BackupSucceeded = $true

    $AllDumps = Get-ChildItem -Path $BackupDir -Filter "${DbName}_*.dump" | Sort-Object LastWriteTimeUtc -Descending
    $Cutoff = (Get-Date).ToUniversalTime().AddDays(-$RetentionDays)
    for ($i = 0; $i -lt $AllDumps.Count; $i++) {
        if ($i -ge $MinKeep -and $AllDumps[$i].LastWriteTimeUtc -lt $Cutoff) {
            $oldDump = $AllDumps[$i].FullName
            $oldSha = "${oldDump}.sha256"
            Remove-Item -Force -Path $oldDump
            if (Test-Path $oldSha) { Remove-Item -Force -Path $oldSha }
            Write-Output "PRUNED: Removed expired backup $oldDump"
        }
    }
} finally {
    if (-not $BackupSucceeded) {
        Remove-Item -Force -ErrorAction SilentlyContinue $DumpPath, $ChecksumPath
    }
    Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
}
