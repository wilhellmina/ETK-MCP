# Starts the ETK Lokal Transbase server in the foreground (no Windows service).
# Stop it with Ctrl+C or by ending the tbmux32 / tbkern32 processes.
param(
    [string]$EtkRoot = (Join-Path $PSScriptRoot '..\BMWgroup\ETKLokal'),
    [int]$Port = 2024
)
$tb = (Resolve-Path (Join-Path $EtkRoot 'transbase')).Path
$env:TRANSBASE = $tb
$env:TRANSBASE_LOCAL = $tb
$env:TRANSBASE_SERVICENAMES = "${Port}:$($Port + 1)"
$env:PATH = "$tb;$env:PATH"
Set-Location $tb
Write-Host "Transbase: $tb  port $Port"
& "$tb\tbmux32.exe" noservice
