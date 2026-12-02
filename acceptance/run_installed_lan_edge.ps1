param(
    [Parameter(Mandatory = $true)][string]$Launcher,
    [Parameter(Mandatory = $true)][string]$Report,
    [string]$Python = 'python'
)

$ErrorActionPreference = 'Stop'
$Launcher = (Resolve-Path -LiteralPath $Launcher).Path
$isWindowsLauncher = [IO.Path]::GetExtension($Launcher) -eq '.exe'
$serviceName = 'cueporch-service'
if ($isWindowsLauncher) {
    $serviceName += '.exe'
    $help = Start-Process -FilePath $Launcher -ArgumentList '--lan-edge', '--help' -Wait -PassThru -WindowStyle Hidden
    if ($help.ExitCode -ne 0) { throw 'The installed LAN edge command did not start.' }
} else {
    & $Launcher --lan-edge --help
    if ($LASTEXITCODE -ne 0) { throw 'The installed LAN edge command did not start.' }
}
$service = Join-Path (Split-Path -Parent $Launcher) "service/$serviceName"
$env:CUEPORCH_TEST_LAN_EDGE_SERVICE = (Resolve-Path -LiteralPath $service).Path
$env:CUEPORCH_TEST_LAN_EDGE_CAPACITY = '1'
$env:PYTHONPATH = Split-Path -Parent $PSScriptRoot
& $Python -m pytest -q -o junit_family=xunit1 "--junitxml=$Report" acceptance/test_lan_edge.py::test_lan_edge_reuses_one_authorized_body_for_two_playing_clients
if ($LASTEXITCODE -ne 0) { throw 'Installed LAN edge acceptance failed.' }
