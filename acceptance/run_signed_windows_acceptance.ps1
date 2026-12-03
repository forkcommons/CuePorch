param(
    [switch]$StandardUser,
    [string]$Python,
    [string]$MediaTools,
    [string]$Commit,
    [string]$SetupName,
    [string]$ProfilePath,
    [ValidateSet('cutover', 'full', 'visual-presets-retest')][string]$Suite = 'cutover'
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root
$evidence = Join-Path $root 'signed-evidence'

if (!$StandardUser) {
    if ($env:GITHUB_ACTIONS -ne 'true') { throw 'This test provisions a standard user on a disposable GitHub runner.' }
    $Python = (Get-Command python.exe).Source
    $MediaTools = Split-Path -Parent (Get-Command ffmpeg.exe).Source
    New-Item -ItemType Directory -Path $evidence | Out-Null
    $account = 'cueporch-ci-' + [Guid]::NewGuid().ToString('N').Substring(0, 8)
    $password = ConvertTo-SecureString ('Cp!r9' + [Guid]::NewGuid().ToString('N')) -AsPlainText -Force
    $user = New-LocalUser -Name $account -Password $password
    try {
        Add-Type -TypeDefinition @'
using System.Runtime.InteropServices;
using System.Text;

public static class CuePorchTestProfile {
    [DllImport("userenv.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    public static extern int CreateProfile(string sid, string userName, StringBuilder path, uint size);
}
'@
        $profileDirectory = [Text.StringBuilder]::new(260)
        $profileResult = [CuePorchTestProfile]::CreateProfile($user.SID.Value, $account, $profileDirectory, $profileDirectory.Capacity)
        if ($profileResult -ne 0) { [Runtime.InteropServices.Marshal]::ThrowExceptionForHR($profileResult) }
        $profilePath = $profileDirectory.ToString()
        if (!(Test-Path -LiteralPath (Join-Path $profilePath 'NTUSER.DAT'))) {
            throw 'The disposable Windows user profile did not initialize.'
        }
        $users = Get-LocalGroup -SID 'S-1-5-32-545'
        if (!(Get-LocalGroupMember -Group $users | Where-Object SID -EQ $user.SID)) {
            Add-LocalGroupMember -Group $users -Member $user
        }
        icacls.exe $root /grant ("${account}:(OI)(CI)(RX)") | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Unable to grant the test user checkout access.' }
        icacls.exe $evidence /grant ("${account}:(OI)(CI)(M)") | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Unable to grant the test user evidence write access.' }
        $arguments = @(
            '-NoProfile', '-NonInteractive', '-File', ('"{0}"' -f $PSCommandPath),
            '-StandardUser', '-Python', ('"{0}"' -f $Python), '-MediaTools', ('"{0}"' -f $MediaTools),
            '-ProfilePath', ('"{0}"' -f $profilePath),
            '-Commit', $env:GITHUB_SHA, '-SetupName', $env:SIGNED_SETUP_NAME, '-Suite', $env:CUEPORCH_SIGNED_TEST_SUITE
        )
        $credential = [PSCredential]::new(".\$account", $password)
        $shell = Join-Path $PSHOME 'pwsh.exe'
        $worker = Start-Process -FilePath $shell -Credential $credential -LoadUserProfile `
            -WorkingDirectory $root -ArgumentList $arguments -WindowStyle Hidden -Wait -PassThru `
            -RedirectStandardOutput (Join-Path $evidence 'standard-user.log') `
            -RedirectStandardError (Join-Path $evidence 'standard-user-errors.log')
        if ($worker.ExitCode -ne 0) { throw "Standard-user acceptance exited with $($worker.ExitCode)." }
    } finally {
        Remove-LocalUser -Name $account
    }
    return
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if ($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'A fresh standard-user desktop is required.'
}
if ($identity.Name -cnotmatch '\\cueporch-ci-[a-f0-9]{8}$') { throw 'Expected the disposable standard-user account.' }
if (!$ProfilePath -or !(Test-Path -LiteralPath "Registry::HKEY_USERS\$($identity.User.Value)")) {
    throw 'The disposable Windows user registry hive is not loaded.'
}
$registeredProfile = Get-ItemPropertyValue -LiteralPath "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\$($identity.User.Value)" -Name ProfileImagePath
if ([Environment]::ExpandEnvironmentVariables($registeredProfile) -ine $ProfilePath) {
    throw 'The process profile does not match the disposable user registration.'
}
# Start-Process can pass the runner's environment to the new identity. Set the
# Windows defaults from the verified profile and its own loaded registry hive.
$env:USERPROFILE = $ProfilePath
$env:LOCALAPPDATA = Join-Path $ProfilePath 'AppData\Local'
$env:APPDATA = Join-Path $ProfilePath 'AppData\Roaming'
New-Item -ItemType Directory -Path $env:LOCALAPPDATA, $env:APPDATA -Force | Out-Null
$shellFolders = "Registry::HKEY_USERS\$($identity.User.Value)\Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
if (!(Test-Path -LiteralPath $shellFolders)) { New-Item -Path $shellFolders -Force | Out-Null }
New-ItemProperty -Path $shellFolders -Name 'Local AppData' -PropertyType ExpandString -Value '%USERPROFILE%\AppData\Local' -Force | Out-Null
New-ItemProperty -Path $shellFolders -Name 'AppData' -PropertyType ExpandString -Value '%USERPROFILE%\AppData\Roaming' -Force | Out-Null
$env:TEMP = Join-Path $env:LOCALAPPDATA 'Temp'
$env:TMP = $env:TEMP
New-Item -ItemType Directory -Path $env:TEMP -Force | Out-Null
$runnerPath = $env:PATH
$env:PATH = $MediaTools + [IO.Path]::PathSeparator + $runnerPath
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $root 'acceptance-browser'
$env:GITHUB_SHA = $Commit
$env:TEXTFLOWKIT_OFFLINE = '1'
$setup = Join-Path $root "intake/$SetupName"
$receiptPath = Join-Path $root 'intake/package-receipt.json'
$receipt = Get-Content -LiteralPath $receiptPath -Raw | ConvertFrom-Json
$launcher = Join-Path $env:LOCALAPPDATA 'Programs/ForkCommons/CuePorch/CuePorch.exe'
$dependency = Join-Path $root 'intake/TextFlowKit-0.1.19-windows-x64-setup.exe'
$textflow = Join-Path $env:LOCALAPPDATA 'Programs/TextFlowKit'
$flags = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART')
$runtime = Join-Path $textflow 'runtime/python.exe'

function Run-QuietSetup([string]$Executable) {
    $process = Start-Process -FilePath $Executable -ArgumentList $flags -WindowStyle Hidden -Wait -PassThru
    if ($process.ExitCode -ne 0) { throw "Setup or uninstall exited with $($process.ExitCode)." }
}

function Assert-ReleaseSignature([string]$Executable) {
    $signature = Get-AuthenticodeSignature -LiteralPath $Executable
    $hash = (Get-FileHash -LiteralPath $Executable).Hash.ToLowerInvariant()
    $proved = @($receipt.windows_signing.executables | Where-Object { $_.azure.signed_sha256 -ceq $hash })
    if ($signature.Status -ne 'Valid' -or !$signature.TimeStamperCertificate -or $proved.Count -ne 1 -or
        ($signature.SignerCertificate.Subject -split ',', 2)[0] -cne 'CN=Scott Converse') {
        throw "Signature or Azure provenance check failed: $Executable ($($signature.Status): $($signature.StatusMessage); matching receipt count $($proved.Count))"
    }
    @{file = Split-Path -Leaf $Executable; sha256 = $hash; publisher = $signature.SignerCertificate.Subject;
        timestamp = $signature.TimeStamperCertificate.Subject; status = [string]$signature.Status}
}

if ((Test-Path -LiteralPath $launcher) -or (Test-Path -LiteralPath $textflow)) {
    throw 'Expected a Windows account with no pre-existing CuePorch or TextFlowKit.'
}
$proof = @{standard_user = $true; source_commit = $receipt.commit; harness_commit = $Commit;
    package_sha256 = $receipt.sha256; signatures = @()}
try {
    $proof.signatures += Assert-ReleaseSignature $setup
    $base = @('acceptance/installed_package.py', $launcher, '.')
    $common = @('--only', 'fresh', '--windows-setup', $setup)
    if ($Suite -eq 'visual-presets-retest') {
        Run-QuietSetup $setup
        & $Python acceptance/installed_matrix.py $launcher $setup (Join-Path $evidence 'installed-workflows') `
            --case visual-highlights --case portable-presets
        if ($LASTEXITCODE -ne 0) { throw 'The focused installed Windows workflows failed.' }
        & acceptance/run_installed_lan_edge.ps1 -Launcher $launcher -Python $Python -Report (Join-Path $evidence 'installed-lan-edge.xml')
        return
    }
    & $Python @base (Join-Path $evidence 'cutover.json') @common --cutover-only
    if ($LASTEXITCODE -ne 0) { throw 'Signed package cutover and recovery acceptance failed.' }

    Run-QuietSetup $dependency
    $model = Join-Path $textflow 'models/whistle.cact'
    if (!(Test-Path -LiteralPath $runtime) -or !(Test-Path -LiteralPath $model)) {
        throw 'TextFlowKit runtime or offline Whistle model is missing.'
    }
    $env:TEXTFLOWKIT_MODELS_DIR = Join-Path $textflow 'models'
    # TextFlowKit's decoder does not provide libx264 for acceptance fixtures.
    $env:PATH = @($MediaTools, (Join-Path $textflow 'bin'), $runnerPath) -join [IO.Path]::PathSeparator
    $proof.textflowkit = @{
        version = (& $runtime -c "from importlib.metadata import version; print(version('textflowkit'))")
        model_sha256 = (Get-FileHash -LiteralPath $model).Hash.ToLowerInvariant()
        offline = $true
    }
    if ($LASTEXITCODE -ne 0 -or $proof.textflowkit.version -cne '0.1.19') { throw 'TextFlowKit 0.1.19 is required.' }
    & $runtime -c 'from textflowkit.cli import main; raise SystemExit(main())' doctor |
        Set-Content -LiteralPath (Join-Path $evidence 'textflowkit-doctor.txt')
    if ($LASTEXITCODE -ne 0) { throw 'TextFlowKit diagnostics failed.' }

    Add-Type -AssemblyName System.Speech
    $speech = Join-Path $env:TEMP 'cueporch-caption-speech.wav'
    $synthesizer = [System.Speech.Synthesis.SpeechSynthesizer]::new()
    try {
        $synthesizer.SetOutputToWaveFile($speech)
        $synthesizer.Speak('The council is now in public session. The meeting is open.')
    } finally {
        $synthesizer.Dispose()
    }

    & $Python @base (Join-Path $evidence 'captions.json') @common --caption-generation-only --caption-speech $speech
    if ($LASTEXITCODE -ne 0) { throw 'Signed package caption generation acceptance failed.' }
    if ($Suite -eq 'full') {
        & $Python @base (Join-Path $evidence 'full.json') @common --review-push
        if ($LASTEXITCODE -ne 0) { throw 'Signed package full installed acceptance failed.' }
        & $Python acceptance/installed_matrix.py $launcher $setup (Join-Path $evidence 'installed-workflows')
        if ($LASTEXITCODE -ne 0) { throw 'Signed package isolated workflows failed.' }
        & acceptance/run_installed_lan_edge.ps1 -Launcher $launcher -Python $Python -Report (Join-Path $evidence 'installed-lan-edge.xml')
    }
} catch {
    $proof.error = $_.Exception.Message
    Write-Warning "Signed acceptance failed before cleanup: $($proof.error)"
    throw
} finally {
    try {
        $app = Split-Path -Parent $launcher
        foreach ($path in @($launcher, (Join-Path $app 'service/cueporch-service.exe'), (Join-Path $app 'unins000.exe'))) {
            if (Test-Path -LiteralPath $path) { $proof.signatures += Assert-ReleaseSignature $path }
        }
        if (Test-Path -LiteralPath (Join-Path $app 'unins000.exe')) {
            Run-QuietSetup (Join-Path $app 'unins000.exe')
        }
        if (Test-Path -LiteralPath (Join-Path $textflow 'unins000.exe')) {
            Run-QuietSetup (Join-Path $textflow 'unins000.exe')
        }
        $proof.uninstalled = $proof.signatures.Count -eq 4 -and !(Test-Path -LiteralPath $launcher) -and !(Test-Path -LiteralPath $runtime)
        if (!$proof.uninstalled -and !$proof.error) { throw 'Installed signatures or uninstall evidence is incomplete.' }
    } finally {
        [IO.File]::WriteAllText(
            (Join-Path $evidence 'signed-acceptance.json'),
            ($proof | ConvertTo-Json -Depth 8),
            [Text.UTF8Encoding]::new($false)
        )
    }
}
