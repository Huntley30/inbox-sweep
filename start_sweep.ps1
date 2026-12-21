# Opened by the reminder's Run Now button. Starts an AI CLI on a read-only sweep.
# Without a CLI it runs the scan itself and puts the prompt on the clipboard.
$ErrorActionPreference = 'Stop'
$code = 1
try {
    Set-Location -LiteralPath $PSScriptRoot
    $prompt = 'Use the inbox-sweep skill. Run the read-only scan first, show me the tiered plan, and wait for my approval before changing anything.'
    $cfgPath = Join-Path $PSScriptRoot 'config.local.json'
    if (-not (Test-Path -LiteralPath $cfgPath)) { $cfgPath = Join-Path $PSScriptRoot 'config.example.json' }
    $cli = (Get-Content -LiteralPath $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json).ai_command
    if ($cli -and (Get-Command $cli -ErrorAction SilentlyContinue)) {
        & $cli $prompt
        $code = $LASTEXITCODE
    } else {
        python "$PSScriptRoot\scan.py"
        $code = $LASTEXITCODE
        Set-Clipboard -Value $prompt
        Write-Host "`n'$cli' is not installed, so only the scan ran. The sweep prompt is on your clipboard: paste it into Claude." -ForegroundColor Yellow
        Read-Host 'Press Enter to close' | Out-Null
        exit $code
    }
} catch {
    Write-Host $_ -ForegroundColor Red
}
if ($code -ne 0) { Read-Host "Finished with exit code $code. Press Enter to close" | Out-Null }
exit $code
