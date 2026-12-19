# Windows installer: put `wiki` on the user PATH, create the data repo, wire the agents on this machine
# and show what is left. Windows PowerShell 5.1 or PowerShell 7.
#   .\install.ps1                 the CLI, an empty wiki, the skill, and every agent found here
#   .\install.ps1 claude-code     the CLI, an empty wiki, and only the named agents
#                                 (claude-code, codex, droid, opencode, pi, omp, agy)
#   .\install.ps1 --dry-run       list what would be wired and change nothing
#   irm https://raw.githubusercontent.com/safzanpirani/wiki-memory/main/install.ps1 | iex
#                                 the same without a checkout: clones to ~\.local\share\wiki-memory\src first
#                                 ($env:WIKI_SRC picks another folder)
# Errors throw instead of calling exit, so a run piped into iex never closes the terminal.

function Find-WikiPython {
    # The py launcher first (it skips the Microsoft Store stub), then python on PATH; 3.9 or newer.
    $probe = 'import sys; sys.version_info >= (3, 9) and print(sys.executable)'
    foreach ($cmd in @(@('py', '-3'), @('python'), @('python3'))) {
        if (-not (Get-Command $cmd[0] -ErrorAction SilentlyContinue)) { continue }
        $rest = @($cmd | Select-Object -Skip 1)
        try { $exe = (& $cmd[0] @rest -c $probe 2>$null | Select-Object -Last 1) } catch { continue }
        if ($LASTEXITCODE -eq 0 -and $exe -and (Test-Path -LiteralPath $exe)) { return $exe }
    }
    return $null
}

function Install-WikiMemory {
    $ErrorActionPreference = 'Stop'
    $python = Find-WikiPython
    if (-not $python) {
        throw 'install: Python 3.9 or newer is required (winget install Python.Python.3.13, then open a new terminal)'
    }
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        throw 'install: git is required (winget install --id Git.Git -e, then open a new terminal)'
    }

    $here = $script:WikiInstallRoot
    if (-not $here -or -not (Test-Path -LiteralPath (Join-Path $here 'wiki.py'))) {
        # Piped into iex: there is no checkout beside this script.
        $here = if ($env:WIKI_SRC) { $env:WIKI_SRC } else { Join-Path $HOME '.local\share\wiki-memory\src' }
        if (Test-Path -LiteralPath (Join-Path $here '.git')) {
            git -C $here pull --quiet --ff-only
        } else {
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $here) | Out-Null
            git clone --quiet https://github.com/safzanpirani/wiki-memory $here
        }
        if ($LASTEXITCODE -ne 0) { throw 'install: git could not fetch wiki-memory' }
        Write-Output "wiki-memory source: $here"
    }
    $wiki = Join-Path $here 'wiki.py'
    $passthru = @($args)

    if ($passthru -contains '--dry-run') {
        & $python -X utf8 $wiki install @passthru
        if ($LASTEXITCODE -ne 0) { throw "install: dry run failed (exit $LASTEXITCODE)" }
        return
    }
    $named = @($passthru | Where-Object { -not "$_".StartsWith('-') }).Count -gt 0

    & $python -X utf8 $wiki init
    if ($LASTEXITCODE -ne 0) { throw "install: wiki init failed (exit $LASTEXITCODE)" }
    # Windows has no sandbox for the model passes (sandbox-exec and bubblewrap are macOS and Linux tools).
    # They still edit a scratch copy, and only the CLI writes the live wiki.
    & $python -X utf8 $wiki config set WIKI_SANDBOX 0 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "install: wiki config failed (exit $LASTEXITCODE)" }
    Write-Output 'note: model passes run without a sandbox on Windows (WIKI_SANDBOX=0); they edit a scratch copy, and only wiki itself writes the live wiki'
    if ($named) {
        & $python -X utf8 $wiki install bin @passthru
    } else {
        & $python -X utf8 $wiki install @passthru
    }
    if ($LASTEXITCODE -ne 0) { throw "install: wiki install failed (exit $LASTEXITCODE)" }
    & $python -X utf8 $wiki doctor
    Write-Output 'Open a new terminal so `wiki` is on PATH, then start a new agent session to load the memory.'
}

$script:WikiInstallRoot = $PSScriptRoot
Install-WikiMemory @args
