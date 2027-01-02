# Installs Parlens on Windows. You don't need Python for it.
#
#   powershell -NoProfile -ExecutionPolicy ByPass -c "cd ~; irm https://raw.githubusercontent.com/abdullah-enes-ceylan/parlens/main/install.ps1 -OutFile install-parlens.ps1; ./install-parlens.ps1"
#
# 1. It says what it will do, and asks.
# 2. It installs uv (https://docs.astral.sh/uv), a tool that installs Python programs, unless you have it.
# 3. uv installs Parlens, with a Python of its own that nothing else uses.
# 4. `parlens init` asks which folders and apps you want to use.
#
# It needs no administrator rights. With $env:PARLENS_YES=1 it doesn't ask, and leaves out step 4.
# Other ways to install: https://github.com/abdullah-enes-ceylan/parlens#quick-start

function Install-Parlens {
    Set-StrictMode -Off  # a profile may have turned it on
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'
    $failed = "Parlens was not installed: {0}`nOther ways: https://github.com/abdullah-enes-ceylan/parlens#quick-start"
    $uvDir = if ($env:UV_INSTALL_DIR) { $env:UV_INSTALL_DIR } else { Join-Path $env:USERPROFILE '.local\bin' }
    function Find-Program($name) {
        (Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    }

    # Without its error messages, and not in the current folder, which could have a parlens.py of its own.
    function Invoke-Quietly($command) {
        $ErrorActionPreference = 'Continue'
        Push-Location $env:SystemRoot
        try { & $command 2>$null } finally { Pop-Location }
    }

    foreach ($name in 'parlens', (Join-Path $env:USERPROFILE '.local\bin\parlens')) {
        if ($there = Find-Program $name) {
            Write-Host "You already have Parlens: $(& $there --version) ($there)"
            Write-Host "To update it, run: & '$there' update"
            return
        }
    }
    # pip puts `parlens` where Windows often doesn't look.
    foreach ($python in 'py', 'python') {
        if ($program = Find-Program $python) {
            $there = Invoke-Quietly { & $program -m parlens --version }
            if ($LASTEXITCODE -eq 0) {
                Write-Host "You already have Parlens: $there. To update it, run: $python -m parlens update"
                return
            }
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
        $before = $env:UV_INSTALL_DIR
        $env:UV_INSTALL_DIR = $uvDir
        # As a file: on some computers a script that goes through a pipe arrives line by line. 3072 is TLS 1.2, for an old Windows 10.
        $file = Join-Path ([IO.Path]::GetTempPath()) "uv-install-$PID.ps1"
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072
        try {
            Microsoft.PowerShell.Utility\Invoke-RestMethod https://astral.sh/uv/install.ps1 -OutFile $file
        } catch { throw $failed -f "uv could not be downloaded. $_" }
        # In a process of its own: it ends the one it runs in when something goes wrong.
        & (Get-Process -Id $PID).Path -NoProfile -ExecutionPolicy ByPass -File $file
        Remove-Item -LiteralPath $file
        $env:UV_INSTALL_DIR = $before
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
    # Not asked from uv: this PowerShell garbles a user name with letters such as an accented o.
    $bin = @($env:UV_TOOL_BIN_DIR, $env:XDG_BIN_HOME, (Join-Path $env:USERPROFILE '.local\bin') | Where-Object { $_ })[0]
    $parlens = Find-Program (Join-Path $bin 'parlens')
    if (-not $parlens) { throw $failed -f "there is no parlens in $bin." }
    & $parlens --version
    if ($LASTEXITCODE -ne 0) { throw $failed -f "$parlens doesn't start." }

    $newTerminal = ($env:PATH -split ';') -notcontains $bin
    if ($newTerminal) {
        if (-not $env:UV_NO_MODIFY_PATH) {
            Invoke-Quietly { & $uv tool update-shell } | Out-Null
            if ($LASTEXITCODE -ne 0) { Write-Host "Please add this folder to your PATH: $bin" }
        }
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
