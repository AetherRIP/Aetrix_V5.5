#Requires -Version 5.1
<#
.SYNOPSIS
  Aetrix V5.5 — operate the production backend on arm-free-1 from Windows.

.DESCRIPTION
  Wraps SSH/SCP so routine production work never needs a manual login. The SSH
  key is passphrase-protected, so ssh asks for the passphrase interactively; the
  passphrase is never stored by this script.

.EXAMPLES
  .\aetrix.ps1 status
  .\aetrix.ps1 health
  .\aetrix.ps1 deploy              # deploy committed HEAD (refuses a dirty tree)
  .\aetrix.ps1 deploy -AllowDirty  # deploy the working tree as <sha>-local
  .\aetrix.ps1 rollback
  .\aetrix.ps1 logs api 150
  .\aetrix.ps1 restart api
  .\aetrix.ps1 releases
  .\aetrix.ps1 version
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)][string]$Command = 'help',
    [Parameter(Position = 1)][string]$Target = '',
    [Parameter(Position = 2)][int]$Lines = 100,
    [switch]$AllowDirty
)

$ErrorActionPreference = 'Stop'

$VmHost = 'ubuntu@139.185.60.57'
$SshKey = 'C:\Projects\AETRIX A1\arm-free-1'
$RepoRoot = Split-Path -Parent $PSScriptRoot
$BackendDir = Join-Path $RepoRoot 'backend'
$WorkDir = Join-Path $env:TEMP 'aetrix-deploy'
$PublicApi = 'https://arm-free-1.tail06bb75.ts.net'
$NginxConf = Join-Path $RepoRoot 'deploy\vm\nginx-aetrix.conf'
# Git for Windows puts an MSYS tar first on PATH, and it reads a Windows output
# path as a remote host ("Cannot connect to C:").  Windows ships bsdtar, which
# keeps the path local.
$TarExe = Join-Path $env:SystemRoot 'System32\tar.exe'
if (-not (Test-Path $TarExe)) { $TarExe = 'tar' }
# A Git-bundled MSYS ssh earlier on PATH answers "Permission denied (publickey)"
# for the deploy key; the Windows OpenSSH client is the one the key was issued to.
$WinOpenSsh = Join-Path $env:SystemRoot 'System32\OpenSSH'
$SshExe = Join-Path $WinOpenSsh 'ssh.exe'
if (-not (Test-Path $SshExe)) { $SshExe = 'ssh' }
$ScpExe = Join-Path $WinOpenSsh 'scp.exe'
if (-not (Test-Path $ScpExe)) { $ScpExe = 'scp' }

function Invoke-Ssh {
    param([string]$RemoteCommand)
    & $SshExe -i $SshKey -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=20 $VmHost $RemoteCommand
    if ($LASTEXITCODE -ne 0) { throw "remote command failed (exit $LASTEXITCODE): $RemoteCommand" }
}

function Send-RemoteScript {
    param([string]$LocalScript)
    $text = (Get-Content -Raw $LocalScript) -replace "`r`n", "`n"
    $text | & $SshExe -i $SshKey -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=20 $VmHost 'bash -s'
    if ($LASTEXITCODE -ne 0) { throw "remote script failed (exit $LASTEXITCODE)" }
}

function Get-ReleaseId {
    $sha = (& git -C $RepoRoot rev-parse --short HEAD).Trim()
    $dirty = (& git -C $RepoRoot status --porcelain backend) -ne $null -and
             ((& git -C $RepoRoot status --porcelain backend) | Measure-Object).Count -gt 0
    if ($dirty -and -not $AllowDirty) {
        throw "The backend working tree has uncommitted changes. Commit them, or pass -AllowDirty to deploy them as $sha-local-<build>."
    }
    if ($dirty) {
        # A dirty build cannot be reproduced from a commit id alone, so its
        # identity carries the moment it was cut.  Two dirty builds of one
        # commit are different code and must not share a release directory.
        return ("{0}-local-{1}" -f $sha, (Get-Date -Format 'yyyyMMddHHmmss'))
    }
    return $sha
}

function Build-Release {
    param([string]$ReleaseId)
    New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null
    $tar = Join-Path $WorkDir "release-$ReleaseId.tar.gz"
    if (Test-Path $tar) { Remove-Item $tar -Force }

    # A local build ships the working tree, so its identity must travel *inside*
    # the artifact: the VM installs it through sudo, which drops the environment
    # the commit was passed in, and an artifact built earlier by ``git archive``
    # carried no metadata at all (it recorded commit=unknown and the wrong
    # migration head).  Writing it here makes the installed release name itself.
    $metadata = Join-Path $BackendDir 'RELEASE_METADATA.json'
    $metadataWritten = $false
    if ($ReleaseId -like '*-local*') {
        $metadataPython = Join-Path $BackendDir '.venv\Scripts\python.exe'
        if (-not (Test-Path $metadataPython)) { throw 'no backend venv to write release metadata' }
        $head = (& git -C $RepoRoot rev-parse HEAD).Trim()
        & $metadataPython (Join-Path $BackendDir 'scripts\write_release_metadata.py') `
            --out $metadata --commit $head --release $ReleaseId --working-tree-dirty | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'release metadata writer failed' }
        $metadataWritten = $true
    }

    try {
    if ($ReleaseId -like '*-local*') {
        Push-Location $RepoRoot
        try {
            # bsdtar matches these globs against whole path names, so a
            # directory needs its contents excluded too: excluding only the
            # directory name still shipped every stored student scan (563 MB)
            # into the artifact.
            & $TarExe -czf $tar `
                --exclude='backend/.venv' --exclude='backend/.venv/*' `
                --exclude='__pycache__' --exclude='__pycache__/*' --exclude='*.pyc' `
                --exclude='backend/.env' --exclude='.pytest_cache' --exclude='.pytest_cache/*' `
                --exclude='backend/aetrix_engine.egg-info' --exclude='backend/aetrix_engine.egg-info/*' `
                --exclude='backend/tests' --exclude='backend/tests/*' `
                --exclude='backend/data/documents' --exclude='backend/data/documents/*' `
                --exclude='backend/.tmp' --exclude='backend/.tmp/*' `
                --exclude='backend/.tools' --exclude='backend/.tools/*' `
                --exclude='backend/.ruff_cache' --exclude='backend/.ruff_cache/*' `
                --exclude='backend/.mypy_cache' --exclude='backend/.mypy_cache/*' `
                --exclude='backend/.aetrix-*' `
                --exclude='backend/data/*.db' --exclude='backend/*.log' backend
            if ($LASTEXITCODE -ne 0) { throw 'tar failed' }
        } finally { Pop-Location }
    } else {
        & git -C $RepoRoot archive --format=tar.gz -o $tar HEAD backend
        if ($LASTEXITCODE -ne 0) { throw 'git archive failed' }
    }
    } finally {
        # Generated, never committed: leaving it behind would ship a stale
        # identity with the next build.
        if ($metadataWritten) { Remove-Item $metadata -Force -ErrorAction SilentlyContinue }
    }
    return $tar
}

function Assert-LocalChecks {
    $python = Join-Path $BackendDir '.venv\Scripts\python.exe'
    if (-not (Test-Path $python)) { Write-Host '  (no venv; skipping local import check)' -ForegroundColor Yellow; return }
    Push-Location $BackendDir
    try {
        & $python -c "import app.main" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Backend does not import locally — refusing to deploy.' }
        Write-Host '  local import check: ok' -ForegroundColor Green
    } finally { Pop-Location }
}

function Deploy-Release {
    $releaseId = Get-ReleaseId
    Write-Host "release: $releaseId" -ForegroundColor Cyan
    Assert-LocalChecks

    $tar = Build-Release -ReleaseId $releaseId
    Write-Host ("artifact: {0:N0} KB" -f ((Get-Item $tar).Length / 1KB)) -ForegroundColor Cyan

    Invoke-Ssh 'mkdir -p /tmp/aetrix-bootstrap'
    & $ScpExe -q -i $SshKey -o IdentitiesOnly=yes -o BatchMode=yes $tar "${VmHost}:/tmp/aetrix-bootstrap/release.tar.gz"
    if ($LASTEXITCODE -ne 0) { throw 'scp failed' }

    # The repository's nginx file is uploaded beside the deploy state so the
    # activation can diff it against what is actually installed. Uploading the
    # identity, not just the file, is what makes drift detectable.
    & $ScpExe -q -i $SshKey -o IdentitiesOnly=yes -o BatchMode=yes $NginxConf "${VmHost}:/tmp/aetrix-bootstrap/nginx-aetrix.conf"
    if ($LASTEXITCODE -ne 0) { throw 'scp of nginx-aetrix.conf failed' }
    Invoke-Ssh 'sudo -n install -d -m 755 /opt/aetrix/deploy && sudo -n install -m 644 -o root -g root /tmp/aetrix-bootstrap/nginx-aetrix.conf /opt/aetrix/deploy/nginx-aetrix.conf'

    # The VM's release tooling is deployed beside the release it installs.  A
    # host left running an older deploy script would keep answering /health
    # with no release identity even though this repository writes one.
    & $ScpExe -q -i $SshKey -o IdentitiesOnly=yes -o BatchMode=yes (Join-Path $RepoRoot 'deploy\vm\aetrix-deploy.sh') "${VmHost}:/tmp/aetrix-bootstrap/aetrix-deploy.sh"
    if ($LASTEXITCODE -ne 0) { throw 'scp of aetrix-deploy.sh failed' }
    Invoke-Ssh 'sudo -n install -m 755 -o root -g root /tmp/aetrix-bootstrap/aetrix-deploy.sh /opt/aetrix/deploy/aetrix-deploy.sh'

    # The commit the artifact was cut from travels with the install, so the
    # release metadata written on the VM names this build and not whatever HEAD
    # happens to be when someone reads /health later.
    $commit = (& git -C $RepoRoot rev-parse HEAD).Trim()
    $remote = Join-Path $WorkDir 'remote-deploy.sh'
    # The remote shell is bash: a BOM or a CRLF line ending is a syntax error
    # there ("$'\r': command not found"), which failed the post-activation gate
    # even though the release had already activated cleanly.
    $remoteScript = @"
#!/usr/bin/env bash
set -uo pipefail
RID=$releaseId
# sudo drops the caller's environment, so exporting the commit here never
# reached the deploy script and every clean release recorded commit=unknown.
# Passing it through ``sudo -n env`` is what actually carries it.
sudo -n env AETRIX_RELEASE_COMMIT=$commit /opt/aetrix/deploy/aetrix-deploy.sh deploy "`$RID" /tmp/aetrix-bootstrap/release.tar.gz || exit 1
sudo -n systemctl enable aetrix-api >/dev/null 2>&1 || true
"@
    [System.IO.File]::WriteAllText($remote, ($remoteScript -replace "`r`n", "`n"), (New-Object System.Text.UTF8Encoding($false)))

    Send-RemoteScript $remote

    # Activation already refuses a release whose contract or nginx config does
    # not match; repeat the gate so the operator sees each verdict.
    Invoke-Ssh 'sudo -n /opt/aetrix/deploy/aetrix-deploy.sh verify'
    Write-Host "deployed $releaseId" -ForegroundColor Green
}

switch ($Command.ToLower()) {
    'status'   { Invoke-Ssh 'sudo -n /opt/aetrix/deploy/aetrix-deploy.sh status' }
    'health'   { Invoke-Ssh "curl -sS --max-time 10 $PublicApi/health; echo; curl -sS --max-time 10 $PublicApi/ready; echo" }
    'version'  { Invoke-Ssh "cat /opt/aetrix/deploy/active 2>/dev/null; curl -sS --max-time 10 $PublicApi/version" }
    'releases' { Invoke-Ssh 'sudo -n /opt/aetrix/deploy/aetrix-deploy.sh releases' }
    'verify'   { Invoke-Ssh 'sudo -n /opt/aetrix/deploy/aetrix-deploy.sh verify' }
    'deploy'   { Deploy-Release }
    'update'   { Deploy-Release }
    'rollback' { Invoke-Ssh 'sudo -n /opt/aetrix/deploy/aetrix-deploy.sh rollback' }
    'restart'  {
        if ($Target -notin @('api', 'worker')) { throw 'usage: aetrix.ps1 restart api|worker' }
        Invoke-Ssh "sudo -n systemctl restart aetrix-$Target; sleep 4; systemctl is-active aetrix-$Target"
    }
    'logs'     {
        if ($Target -notin @('api', 'worker', 'nginx')) { throw 'usage: aetrix.ps1 logs api|worker|nginx [lines]' }
        if ($Target -eq 'nginx') { Invoke-Ssh "sudo -n tail -n $Lines /var/log/nginx/error.log" }
        else { Invoke-Ssh "sudo -n tail -n $Lines /opt/aetrix/shared/logs/$Target.log" }
    }
    default {
        Get-Help $PSCommandPath -Detailed | Out-String | Write-Host
    }
}
