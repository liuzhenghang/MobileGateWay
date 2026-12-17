param(
    [Parameter(Position = 0)]
    [string]$Prompt,
    [switch]$Print,
    [switch]$Json,
    [switch]$ReadOnly
)

$ErrorActionPreference = 'Stop'
$node = (Get-Command node -CommandType Application).Source
$pi = Join-Path $PSScriptRoot 'node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js'
if (-not (Test-Path -LiteralPath $pi)) {
    throw 'Pi is missing. Run npm ci --ignore-scripts in pi_agent first.'
}
if (($Print -or $Json) -and [string]::IsNullOrWhiteSpace($Prompt)) {
    throw 'Pass a prompt with -Print or -Json.'
}
if ($Print -and $Json) { throw 'Choose either -Print or -Json.' }

$runtime = Join-Path $PSScriptRoot '.runtime'
$profile = Join-Path $runtime 'profile'
New-Item -ItemType Directory -Path $profile -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'models.json') -Destination $profile -Force
$key = (Get-Content -LiteralPath (Join-Path $runtime 'model-key.txt') -Raw).Trim()
if (-not $key) { throw 'The execution model key file is empty.' }

$tools = @('mobile_status', 'mobile_tree')
if (-not $ReadOnly) { $tools += 'mobile_control' }
if ($env:MOBILE_PI_EXPERT_URL -and $env:MOBILE_PI_EXPERT_MODEL -and $env:MOBILE_PI_EXPERT_TOKEN) {
    $tools += 'consult_expert'
}
$piArgs = @(
    '--agent-dir', $profile,
    '--model', 'mobile-worker/qwen35-9b', '--thinking', 'off', '--offline',
    '--no-context-files', '--no-extensions', '--no-mcp', '--no-skills', '--no-prompt-templates',
    '--extension', (Join-Path $PSScriptRoot 'mobile.ts'),
    '--append-system-prompt', (Join-Path $PSScriptRoot 'SYSTEM.md'),
    '--tools', ($tools -join ',')
)
if ($Print) { $piArgs += @('--print', '--no-session') }
if ($Json) { $piArgs += @('--mode', 'json', '--no-session') }
if ($Prompt) { $piArgs += $Prompt }

$previousKey = $env:MOBILE_PI_MODEL_KEY
$previousGatewayToken = $env:MOBILE_PI_GATEWAY_TOKEN_FILE
try {
    $env:MOBILE_PI_MODEL_KEY = $key
    $env:MOBILE_PI_GATEWAY_TOKEN_FILE = Join-Path (Split-Path $PSScriptRoot -Parent) 'mobile_gateway/.runtime/token.txt'
    & $node $pi @piArgs
    $piExit = $LASTEXITCODE
} finally {
    $env:MOBILE_PI_MODEL_KEY = $previousKey
    $env:MOBILE_PI_GATEWAY_TOKEN_FILE = $previousGatewayToken
}
exit $piExit
