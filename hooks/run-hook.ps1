<#
.SYNOPSIS
Run a Reliable C/C++ hook with the first working Python 3.10+ interpreter.

.DESCRIPTION
Codex runs a hook's commandWindows on Windows. A bare "python3" there is
usually missing or the Microsoft Store placeholder, which exits 9009 and turns
every turn into a failed-hook notice. Each candidate is probed before use, so
a placeholder or an old interpreter is skipped, not executed.

Order: $env:RELIABLE_CC_INTERPRETER, python3, python, "py -3", then a
uv-managed interpreter. When none works the hook fails open: SessionStart
reports the problem once, Stop stays silent.

The hook payload and decision are copied as raw bytes. Piping through
PowerShell would re-encode them with the console code page and corrupt
non-ASCII paths. Compatible with Windows PowerShell 5.1.
#>
param([string]$Hook = '')

$ErrorActionPreference = 'Stop'
$KnownHooks = @('session_start', 'stop_quality_gate')
$Probe = 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'
$ProbeTimeoutMs = 15000
$MissingMessage = '{"systemMessage": "reliable-cc hooks are inactive: no Python 3.10+ interpreter was found (tried python3, python, py -3, and uv). Install Python 3.10 or newer, or set RELIABLE_CC_INTERPRETER to its path, then start a new session."}'

function ConvertTo-NativeArgument([string]$Value) {
    # Quote cmd metacharacters too: a candidate may be a .cmd shim, and an
    # unquoted ">=3.10" would otherwise become an output redirection.
    if ($Value -ne '' -and $Value -notmatch '[\s"&|<>^()%!]') { return $Value }
    $escaped = $Value -replace '(\\*)"', '$1$1\"'
    $escaped = $escaped -replace '(\\+)$', '$1$1'
    return '"' + $escaped + '"'
}

function New-NativeProcess([string]$FilePath, [string[]]$Arguments) {
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $FilePath
    $info.Arguments = (@($Arguments | ForEach-Object { ConvertTo-NativeArgument $_ }) -join ' ')
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    return [System.Diagnostics.Process]::Start($info)
}

function Invoke-Captured([string]$FilePath, [string[]]$Arguments) {
    # Run with empty stdin; return stdout text when it exits 0, else $null.
    try {
        $process = New-NativeProcess $FilePath $Arguments
    } catch {
        return $null
    }
    $process.StandardInput.Close()
    $stdout = $process.StandardOutput.ReadToEndAsync()
    $null = $process.StandardError.ReadToEndAsync()
    if (-not $process.WaitForExit($ProbeTimeoutMs)) {
        try { $process.Kill() } catch { }
        return $null
    }
    if ($process.ExitCode -ne 0) { return $null }
    return $stdout.Result
}

function Test-Interpreter([string]$FilePath, [string[]]$Prefix) {
    return $null -ne (Invoke-Captured $FilePath (@($Prefix) + @('-c', $Probe)))
}

function Find-Interpreter {
    $override = $env:RELIABLE_CC_INTERPRETER
    if ($override -and (Test-Interpreter $override @())) {
        return @{ Path = $override; Prefix = @() }
    }
    $candidates = @(
        @{ Name = 'python3'; Prefix = @() },
        @{ Name = 'python'; Prefix = @() },
        @{ Name = 'py'; Prefix = @('-3') }
    )
    foreach ($candidate in $candidates) {
        $commands = @(Get-Command $candidate.Name -CommandType Application -All -ErrorAction SilentlyContinue)
        foreach ($command in $commands) {
            if (Test-Interpreter $command.Source $candidate.Prefix) {
                return @{ Path = $command.Source; Prefix = $candidate.Prefix }
            }
        }
    }
    $uv = @(Get-Command uv -CommandType Application -ErrorAction SilentlyContinue) | Select-Object -First 1
    if ($uv) {
        $found = Invoke-Captured $uv.Source @('python', 'find', '>=3.10')
        if ($found) {
            $path = ($found -split "`r?`n" | Where-Object { $_.Trim() } | Select-Object -First 1)
            if ($path) {
                $path = $path.Trim()
                if (Test-Interpreter $path @()) { return @{ Path = $path; Prefix = @() } }
            }
        }
    }
    return $null
}

if ($KnownHooks -notcontains $Hook) {
    [Console]::Error.WriteLine("reliable-cc: unknown hook '$Hook'")
    exit 0
}

if ($env:RELIABLE_CC_MODE -cne 'auto') { exit 0 }

$interpreter = Find-Interpreter
if ($null -eq $interpreter) {
    if ($Hook -eq 'session_start') {
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($MissingMessage + "`n")
        $out = [Console]::OpenStandardOutput()
        $out.Write($bytes, 0, $bytes.Length)
        $out.Flush()
    }
    exit 0
}

$script = Join-Path $PSScriptRoot "$Hook.py"
$process = New-NativeProcess $interpreter.Path (@($interpreter.Prefix) + @($script))
$stdoutCopy = $process.StandardOutput.BaseStream.CopyToAsync([Console]::OpenStandardOutput())
$stderrCopy = $process.StandardError.BaseStream.CopyToAsync([Console]::OpenStandardError())
try {
    [Console]::OpenStandardInput().CopyTo($process.StandardInput.BaseStream)
} catch {
    # The hook may exit before reading all input; its exit code still decides.
}
try { $process.StandardInput.Close() } catch { }
$process.WaitForExit()
$stdoutCopy.Wait()
$stderrCopy.Wait()
exit $process.ExitCode
