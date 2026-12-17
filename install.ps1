# Installs Claude and Codex voice for the current Windows user.
#   From a copy of the repository:  powershell -ExecutionPolicy Bypass -File install.ps1
#   Straight from GitHub:           irm https://raw.githubusercontent.com/sneid1/claude-codex-voice/main/install.ps1 | iex
# Safe to run again to update or repair.
$ErrorActionPreference = 'Stop'

if ($PSScriptRoot) {
    $dir = $PSScriptRoot
} else {
    # run from the web: fetch the code into the user's folder first
    $dir = Join-Path $env:USERPROFILE 'claude-codex-voice'
    $zip = Join-Path $env:TEMP 'claude-codex-voice.zip'
    Write-Host "> Downloading the program to $dir"
    Invoke-WebRequest 'https://github.com/sneid1/claude-codex-voice/archive/refs/heads/main.zip' -OutFile $zip
    $unpacked = Join-Path $env:TEMP 'claude-codex-voice-main'
    if (Test-Path $unpacked) { Remove-Item $unpacked -Recurse -Force }
    Expand-Archive $zip $env:TEMP -Force
    New-Item -ItemType Directory -Force $dir | Out-Null
    Copy-Item "$unpacked\*" $dir -Recurse -Force    # settings.json and models already there are kept
    Remove-Item $zip, $unpacked -Recurse -Force
}
if ($dir -match ' ') { throw "Put the program somewhere without spaces in its path (it is in $dir)." }

# NVIDIA cards run everything on the card with CUDA. Other cards (AMD, Intel) run the voice through
# DirectML and speech recognition on the processor.
$nvidia = [bool](Get-Command nvidia-smi -ErrorAction SilentlyContinue)
Write-Host ('> Graphics: ' + $(if ($nvidia) { 'NVIDIA (CUDA)' } else { 'not NVIDIA: DirectML for the voice, processor for speech recognition' }))

Write-Host '> Python 3.12'
$py = $null
if (Get-Command py -ErrorAction SilentlyContinue) {
    $found = & py -3.12 -c "import sys; print(sys.executable)" 2>$null
    if ($LASTEXITCODE -eq 0) { $py = $found.Trim() }
}
if (-not $py) {
    Write-Host '  not found: installing it with winget'
    winget install --exact --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements
    $py = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'
    if (-not (Test-Path $py)) { throw "Python 3.12 did not install where expected ($py)." }
}
Write-Host "  $py"

$venv = Join-Path $dir '.venv'
if (-not (Test-Path "$venv\Scripts\python.exe")) {
    Write-Host '> Making the program''s own Python environment'
    & $py -m venv $venv
    if ($LASTEXITCODE) { throw 'Could not make the environment.' }
}
Write-Host '> Installing packages (about 2 GB the first time)'
& "$venv\Scripts\python.exe" -m pip install --quiet --upgrade pip
& "$venv\Scripts\python.exe" -m pip install --quiet -r (Join-Path $dir 'requirements.txt')
if ($LASTEXITCODE) { throw 'Package install failed: see the messages above.' }
# faster-whisper pulls in the processor-only onnxruntime, which shares files with the graphics-card
# builds and hides the card from the voice. Remove it and lay the right build's files down.
& "$venv\Scripts\python.exe" -m pip uninstall --yes --quiet onnxruntime onnxruntime-gpu onnxruntime-directml
if ($nvidia) {
    & "$venv\Scripts\python.exe" -m pip install --quiet -r (Join-Path $dir 'requirements-nvidia.txt')
    & "$venv\Scripts\python.exe" -m pip install --quiet --force-reinstall --no-deps 'onnxruntime-gpu==1.32.0'
} else {
    & "$venv\Scripts\python.exe" -m pip install --quiet --force-reinstall --no-deps 'onnxruntime-directml==1.24.4'
}
if ($LASTEXITCODE) { throw 'Could not set up the graphics-card runtime.' }

& "$venv\Scripts\python.exe" (Join-Path $dir 'install.py')
if ($LASTEXITCODE) { throw 'Setup failed: see the messages above.' }
