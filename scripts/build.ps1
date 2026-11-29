<#
.SYNOPSIS
  One-command build of hotkey-agent: PyInstaller one-folder build, smoke checks, Inno Setup installer
  (when ISCC.exe is available), portable zip and SHA256SUMS.txt.

.DESCRIPTION
  Run from anywhere:  powershell -ExecutionPolicy Bypass -File scripts/build.ps1 [-SkipTests]
  Output (dist/):
    hotkey-agent/                         one-folder app (hotkey-agent.exe + hk-mcp-proxy.exe + _internal/)
    hotkey-agent-setup-<ver>.exe          Inno Setup installer (only when ISCC.exe was found)
    hotkey-agent-<ver>-portable.zip       always
    SHA256SUMS.txt                        "<sha256>  <file name>" for the installer (if any) and the zip
  Nothing is installed system-wide. Smoke checks run with HOTKEY_AGENT_HOME pointed at a temp folder, so
  they never touch %APPDATA%\hotkey-agent. Exit code is non-zero on any failure.

.PARAMETER SkipTests
  Do not run the unit tests (pytest + ruff).
.PARAMETER SkipGuiSmoke
  Do not start the GUI exe at all (its smoke check is "--uninstall-cleanup --dry-run": no window, no
  hotkeys, no changes; this switch is for machines where even that is unwanted).
.PARAMETER RequireInstaller
  Fail when ISCC.exe is not found (release CI) instead of building only the portable zip.
#>
[CmdletBinding()]
param(
    [switch]$SkipTests,
    [switch]$SkipGuiSmoke,
    [switch]$RequireInstaller
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$Dist = Join-Path $Root 'dist'
$AppDir = Join-Path $Dist 'hotkey-agent'

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host "==> $Text" -ForegroundColor Cyan
}

# Native commands: stderr output must not become a terminating error (Windows PowerShell 5.1 wraps it
# into ErrorRecords when streams are redirected, e.g. in CI); success is decided by the exit code only.
function Invoke-Native {
    param([Parameter(Mandatory)][string]$Exe, [string[]]$Arguments = @())
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $Exe @Arguments
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $old
    }
    if ($code -ne 0) {
        throw "'$Exe $($Arguments -join ' ')' failed with exit code $code"
    }
}

function Get-AppVersion {
    $init = Join-Path $Root 'src\hotkey_agent\__init__.py'
    $m = Select-String -Path $init -Pattern '^__version__\s*=\s*"([^"]+)"' | Select-Object -First 1
    if (-not $m) { throw "cannot read __version__ from $init" }
    $v = $m.Matches[0].Groups[1].Value
    if ($v -notmatch '^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$') { throw "unexpected version format: $v" }
    return $v
}

function Find-Iscc {
    $cmd = Get-Command 'ISCC.exe' -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $candidates = @()
    if (${env:ProgramFiles(x86)}) { $candidates += Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe' }
    if ($env:ProgramFiles) { $candidates += Join-Path $env:ProgramFiles 'Inno Setup 6\ISCC.exe' }
    if ($env:LOCALAPPDATA) { $candidates += Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe' }
    foreach ($c in $candidates) {
        if (Test-Path -LiteralPath $c -PathType Leaf) { return $c }
    }
    return $null
}

function New-ChildProcess {
    param([string]$Exe, [string]$Arguments, [string]$HomeDir, [switch]$Stdio)
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Exe
    $psi.Arguments = $Arguments
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.WorkingDirectory = $HomeDir
    $psi.EnvironmentVariables['HOTKEY_AGENT_HOME'] = $HomeDir
    foreach ($name in 'HK_IPC_ADDRESS', 'HK_IPC_KEY') {
        if ($psi.EnvironmentVariables.ContainsKey($name)) { $psi.EnvironmentVariables.Remove($name) }
    }
    if ($Stdio) {
        $psi.RedirectStandardInput = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.StandardOutputEncoding = New-Object System.Text.UTF8Encoding $false
        $psi.StandardErrorEncoding = New-Object System.Text.UTF8Encoding $false
    }
    # Windows PowerShell (.NET Framework) creates the child's stdin writer with Console.InputEncoding and
    # AutoFlush, which sends a UTF-8 BOM right at start when the console code page is 65001. A BOM in
    # front of the first JSON-RPC line is a parse error, so start the child with a BOM-less encoding.
    $oldIn = $null
    if ($Stdio) {
        try {
            $oldIn = [Console]::InputEncoding
            [Console]::InputEncoding = New-Object System.Text.UTF8Encoding $false
        } catch {
            $oldIn = $null  # no console (some CI hosts): nothing to switch
        }
    }
    try {
        return [System.Diagnostics.Process]::Start($psi)
    } finally {
        if ($oldIn) { try { [Console]::InputEncoding = $oldIn } catch { } }
    }
}

function Stop-Child([System.Diagnostics.Process]$Proc) {
    if ($Proc -and -not $Proc.HasExited) {
        # taskkill /T: the proxy must not leave children behind if it ever started any.
        & taskkill.exe /PID $Proc.Id /T /F 2>$null | Out-Null
    }
}

function Read-JsonLine([System.Diagnostics.Process]$Proc, [int]$TimeoutMs) {
    $task = $Proc.StandardOutput.ReadLineAsync()
    if (-not $task.Wait($TimeoutMs)) { throw 'hk-mcp-proxy: no reply within the timeout' }
    $line = $task.Result
    if ($null -eq $line) { throw 'hk-mcp-proxy: stdout closed before replying' }
    return ($line | ConvertFrom-Json)
}

# The frozen proxy without IPC env runs degraded (no Windows-MCP, only AskUser). Check that it speaks
# MCP over stdio, then that it exits cleanly (code 0) within 10 s once stdin is closed.
function Test-ProxySmoke([string]$HomeDir) {
    $exe = Join-Path $AppDir 'hk-mcp-proxy.exe'
    $p = New-ChildProcess -Exe $exe -Arguments '' -HomeDir $HomeDir -Stdio
    $stderr = $p.StandardError.ReadToEndAsync()
    try {
        # Own BOM-less UTF-8 writer, independent of the console code page (see New-ChildProcess).
        $stdin = New-Object System.IO.StreamWriter($p.StandardInput.BaseStream, (New-Object System.Text.UTF8Encoding $false))
        $stdin.NewLine = "`n"
        $stdin.WriteLine('{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"build-smoke","version":"0"}}}')
        $stdin.Flush()
        $init = Read-JsonLine $p 10000
        if ($init.id -ne 1 -or $init.result.serverInfo.name -ne 'hk') { throw 'hk-mcp-proxy: unexpected initialize reply' }
        $stdin.WriteLine('{"jsonrpc":"2.0","method":"notifications/initialized"}')
        $stdin.WriteLine('{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}')
        $stdin.Flush()
        $list = Read-JsonLine $p 10000
        $names = @($list.result.tools | ForEach-Object { $_.name })
        if ($list.id -ne 2 -or $names -notcontains 'AskUser') { throw 'hk-mcp-proxy: tools/list has no AskUser' }
        $stdin.Close()
        if (-not $p.WaitForExit(10000)) { throw 'hk-mcp-proxy did not exit within 10 s after stdin was closed' }
        $p.WaitForExit()
        if ($p.ExitCode -ne 0) { throw "hk-mcp-proxy exited with code $($p.ExitCode)" }
        $rest = $p.StandardOutput.ReadToEnd()
        if ($rest.Trim()) { throw 'hk-mcp-proxy wrote unexpected data to stdout' }
        Write-Host "hk-mcp-proxy: initialize + tools/list ok (tools: $($names -join ', ')), clean exit"
    } catch {
        if ($stderr.Wait(2000) -and $stderr.Result) { Write-Host $stderr.Result }
        throw
    } finally {
        Stop-Child $p
    }
}

function Test-GuiSmoke([string]$HomeDir) {
    $exe = Join-Path $AppDir 'hotkey-agent.exe'
    $p = New-ChildProcess -Exe $exe -Arguments '--uninstall-cleanup --dry-run' -HomeDir $HomeDir
    try {
        if (-not $p.WaitForExit(30000)) { throw 'hotkey-agent.exe --uninstall-cleanup --dry-run did not finish in 30 s' }
        $p.WaitForExit()
        if ($p.ExitCode -ne 0) { throw "hotkey-agent.exe --uninstall-cleanup --dry-run exited with code $($p.ExitCode)" }
        Write-Host 'hotkey-agent.exe: --uninstall-cleanup --dry-run ok (bundle imports, nothing changed)'
    } finally {
        Stop-Child $p
    }
}

function Write-Sha256Sums([string[]]$Files) {
    $lines = foreach ($f in $Files) {
        $hash = (Get-FileHash -LiteralPath $f -Algorithm SHA256).Hash.ToLowerInvariant()
        "$hash  $(Split-Path -Leaf $f)"
    }
    $text = ($lines -join "`n") + "`n"
    [System.IO.File]::WriteAllText((Join-Path $Dist 'SHA256SUMS.txt'), $text, (New-Object System.Text.UTF8Encoding $false))
    $lines | ForEach-Object { Write-Host $_ }
}

$exitCode = 0
$smokeHome = $null
Push-Location $Root
try {
    $uv = (Get-Command 'uv' -ErrorAction SilentlyContinue)
    if (-not $uv) { throw 'uv не знайдено. Встановіть: winget install astral-sh.uv' }

    $version = Get-AppVersion
    Write-Step "hotkey-agent $version"

    Write-Step 'uv sync (dev + build groups)'
    Invoke-Native 'uv' @('sync', '--locked', '--group', 'dev', '--group', 'build')

    if (-not $SkipTests) {
        Write-Step 'ruff + pytest'
        Invoke-Native 'uv' @('run', '--no-sync', 'ruff', 'check', '.')
        $oldQpa = $env:QT_QPA_PLATFORM
        $env:QT_QPA_PLATFORM = 'offscreen'
        try {
            Invoke-Native 'uv' @('run', '--no-sync', 'pytest')
        } finally {
            $env:QT_QPA_PLATFORM = $oldQpa
        }
    }

    Write-Step 'PyInstaller'
    if (Test-Path -LiteralPath $Dist) {
        Get-ChildItem -LiteralPath $Dist -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -like 'hotkey-agent-setup-*.exe' -or $_.Name -like 'hotkey-agent-*-portable.zip' -or $_.Name -eq 'SHA256SUMS.txt' } |
            Remove-Item -Force
    }
    Invoke-Native 'uv' @('run', '--no-sync', 'pyinstaller', 'packaging/hotkey-agent.spec', '--noconfirm', '--clean')
    foreach ($exe in 'hotkey-agent.exe', 'hk-mcp-proxy.exe') {
        if (-not (Test-Path -LiteralPath (Join-Path $AppDir $exe) -PathType Leaf)) { throw "missing dist\hotkey-agent\$exe" }
    }
    $size = (Get-ChildItem -LiteralPath $AppDir -Recurse -File | Measure-Object -Property Length -Sum).Sum
    Write-Host ("dist\hotkey-agent: {0:N1} MB" -f ($size / 1MB))

    Write-Step 'Smoke checks'
    $smokeHome = Join-Path ([System.IO.Path]::GetTempPath()) ("hk-build-smoke-" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $smokeHome | Out-Null
    Test-ProxySmoke $smokeHome
    if ($SkipGuiSmoke) {
        Write-Host 'hotkey-agent.exe: skipped (-SkipGuiSmoke)'
    } else {
        Test-GuiSmoke $smokeHome
    }

    $artifacts = @()
    Write-Step 'Inno Setup'
    $iscc = Find-Iscc
    if ($iscc) {
        $fileVersion = ($version -split '[-+]')[0]
        Invoke-Native $iscc @('/Qp', "/DAppVersion=$version", "/DAppFileVersion=$fileVersion", (Join-Path $Root 'packaging\hotkey-agent.iss'))
        $setup = Join-Path $Dist "hotkey-agent-setup-$version.exe"
        if (-not (Test-Path -LiteralPath $setup -PathType Leaf)) { throw "installer not found: $setup" }
        Write-Host "installer: $(Split-Path -Leaf $setup)"
        $artifacts += $setup
    } elseif ($RequireInstaller) {
        throw 'ISCC.exe (Inno Setup 6) not found, but -RequireInstaller was given'
    } else {
        Write-Host 'Inno Setup 6 не знайдено, інсталятор не зібрано (portable-zip буде створено).' -ForegroundColor Yellow
        Write-Host 'Щоб збирати інсталятор, встановіть Inno Setup 6:  winget install JRSoftware.InnoSetup' -ForegroundColor Yellow
        Write-Host 'і запустіть скрипт знову.' -ForegroundColor Yellow
    }

    Write-Step 'Portable zip'
    $zip = Join-Path $Dist "hotkey-agent-$version-portable.zip"
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::CreateFromDirectory($AppDir, $zip, [System.IO.Compression.CompressionLevel]::Optimal, $true)
    Write-Host ("{0} ({1:N1} MB)" -f (Split-Path -Leaf $zip), ((Get-Item -LiteralPath $zip).Length / 1MB))
    $artifacts += $zip

    Write-Step 'SHA256SUMS.txt'
    Write-Sha256Sums $artifacts

    Write-Step 'Done'
} catch {
    Write-Host ''
    Write-Host "BUILD FAILED: $($_.Exception.Message)" -ForegroundColor Red
    $exitCode = 1
} finally {
    if ($smokeHome -and (Test-Path -LiteralPath $smokeHome)) {
        Remove-Item -LiteralPath $smokeHome -Recurse -Force -ErrorAction SilentlyContinue
    }
    Pop-Location
}
exit $exitCode
