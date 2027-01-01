# Installs Parlens on Windows. You don't need Python for it.
#
#   powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/abdullah-enes-ceylan/parlens/main/install.ps1 | iex"
#
# 1. It says what it will do, and asks.
# 2. It installs uv (https://docs.astral.sh/uv), a tool that installs Python programs, unless you have it.
# 3. uv installs Parlens, with a Python of its own that nothing else uses.
# 4. `parlens init` asks which folders and apps you want to use.
#
# It needs no administrator rights. With $env:PARLENS_YES=1 it doesn't ask, and leaves out step 4.
# Other ways to install: https://github.com/abdullah-enes-ceylan/parlens#quick-start

function Install-Parlens {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'
    $failed = "Parlens was not installed: {0}`nOther ways: https://github.com/abdullah-enes-ceylan/parlens#quick-start"
    $uvDir = if ($env:UV_INSTALL_DIR) { $env:UV_INSTALL_DIR } else { Join-Path $env:USERPROFILE '.local\bin' }
    function Find-Program($name) {
        (Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    }

    foreach ($name in 'parlens', (Join-Path $env:USERPROFILE '.local\bin\parlens')) {
        if ($there = Find-Program $name) {
            Write-Host "You already have Parlens: $(& $there --version) ($there)"
            Write-Host 'To update it, run: parlens update'
            return
        }
    }
    if (Find-Program 'py') {
        $there = cmd /c 'py -m parlens --version 2>nul'  # pip puts `parlens` where Windows often doesn't look
        if ($LASTEXITCODE -eq 0) {
            Write-Host "You already have Parlens: $there. To update it, run: py -m parlens update"
            return
        }
    }

    $uv = Find-Program 'uv'
    if (-not $uv) { $uv = Find-Program (Join-Path $uvDir 'uv') }

    Write-Host 'This installs Parlens for your user account:'
    if (-not $uv) { Write-Host "  - uv, which installs Python programs, to $uvDir" }
    Write-Host '  - Parlens, with a Python of its own'
    Write-Host 'Then it asks which folders and apps you want to use.'
    if (-not $env:PARLENS_YES) {
        if ([Console]::IsInputRedirected) {
            throw $failed -f 'there is no terminal to ask in. To install without questions, set PARLENS_YES=1.'
        }
        if ((Read-Host 'Go on? [Y/n]') -match '^\s*n') {
            Write-Host 'Nothing was changed.'
            return
        }
    }

    if (-not $uv) {
        $env:UV_INSTALL_DIR = $uvDir
        # In a process of its own: it ends the one it runs in when something goes wrong.
        & (Get-Process -Id $PID).Path -NoProfile -ExecutionPolicy ByPass -c 'irm https://astral.sh/uv/install.ps1 | iex'
        $uv = Find-Program (Join-Path $uvDir 'uv')
        if (-not $uv) { throw $failed -f 'uv could not be installed.' }
    }
    # Not the Python of the system: it can be too old, and it can change or go away.
    $before = $env:UV_PYTHON_PREFERENCE
    $env:UV_PYTHON_PREFERENCE = 'only-managed'
    & $uv tool install --python 3.13 parlens
    $code = $LASTEXITCODE
    $env:UV_PYTHON_PREFERENCE = $before
    if ($code -ne 0) { throw $failed -f 'uv reported an error, see above.' }
    $bin = "$(& $uv tool dir --bin)".Trim()
    $parlens = Find-Program (Join-Path $bin 'parlens')
    if (-not $parlens) { throw $failed -f "there is no parlens in $bin." }
    & $parlens --version
    if ($LASTEXITCODE -ne 0) { throw $failed -f "$parlens doesn't start." }

    $newTerminal = ($env:PATH -split ';') -notcontains $bin
    if ($newTerminal) {
        if (-not $env:UV_NO_MODIFY_PATH) { cmd /c "`"$uv`" tool update-shell >nul 2>&1" }
        $env:PATH = "$bin;$env:PATH"
    }

    $config = if ($env:PARLENS_CONFIG) { $env:PARLENS_CONFIG } else { Join-Path $env:USERPROFILE '.parlens\config.json' }
    if ($env:PARLENS_YES) {
        Write-Host 'Parlens is installed. Next: parlens init'
    } elseif (Test-Path -LiteralPath $config) {
        Write-Host 'Parlens is installed. It uses your settings from before.'
    } else {
        Write-Host ''
        & $parlens init
        if ($LASTEXITCODE -ne 0) { Write-Host 'Parlens is installed, but not set up yet. Later: parlens init' }
    }
    if ($newTerminal) { Write-Host 'If `parlens` is not found, open a new terminal.' }
}

Install-Parlens
