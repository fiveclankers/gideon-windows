# One-command WhatsApp QR login helper for GIDEON Windows
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$CourierScript = Join-Path $ScriptDir "wa_send.mjs"

$NodeCmd = Get-Command node.exe -ErrorAction SilentlyContinue
if ($NodeCmd) {
    $NodeExe = $NodeCmd.Source
} elseif (Test-Path "C:\Users\cat\AppData\Local\Programs\nodejs-22.23.4\node.exe") {
    $NodeExe = "C:\Users\cat\AppData\Local\Programs\nodejs-22.23.4\node.exe"
} else {
    Write-Error "Node.js executable not found on PATH or at C:\Users\cat\AppData\Local\Programs\nodejs-22.23.4\node.exe"
    exit 1
}

& $NodeExe $CourierScript login @args
exit $LASTEXITCODE
