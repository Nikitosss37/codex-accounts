# Запуск локального роутера codex-multi-auth (порт 7481).
# Читает proxy.json и bind-state, запускает node router в текущем (скрытом) окне.
$ErrorActionPreference = 'SilentlyContinue'

$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$CodexDir = Join-Path $env:USERPROFILE '.codex'
$AppBindDir = Join-Path $CodexDir 'multi-auth\app-bind'
$StatePath = Join-Path $AppBindDir 'runtime-rotation-app-bind.json'
$ProxyFile = Join-Path $Here 'proxy.json'

$bind = $null
if (Test-Path $StatePath) {
    try { $bind = Get-Content $StatePath -Raw -Encoding UTF8 | ConvertFrom-Json } catch {}
}

$node = $null
if ($bind -and $bind.nodePath -and (Test-Path $bind.nodePath)) { $node = $bind.nodePath }
if (-not $node) {
    $cmd = Get-Command 'node.exe' -ErrorAction SilentlyContinue
    if ($cmd) { $node = $cmd.Source }
}
if (-not $node) {
    foreach ($cand in @(
        (Join-Path $env:ProgramFiles 'nodejs\node.exe'),
        (Join-Path ${env:ProgramFiles(x86)} 'nodejs\node.exe')
    )) {
        if ($cand -and (Test-Path $cand)) { $node = $cand; break }
    }
}

$router = $null
if ($bind -and $bind.routerScriptPath -and (Test-Path $bind.routerScriptPath)) {
    $router = $bind.routerScriptPath
}
if (-not $router) {
    $cand = Join-Path $env:APPDATA 'npm\node_modules\codex-multi-auth\scripts\codex-app-router.js'
    if (Test-Path $cand) { $router = $cand }
}

if (-not $node -or -not $router) {
    $msg = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + " router-launcher: node or router script not found (node=$node router=$router)`r`n"
    try { [IO.File]::AppendAllText((Join-Path $AppBindDir 'runtime-rotation-app-router.log'), $msg) } catch {}
    exit 1
}

# Прокси из proxy.json (если заполнен реальный адрес, а не шаблон).
if (Test-Path $ProxyFile) {
    try {
        $pj = Get-Content $ProxyFile -Raw -Encoding UTF8 | ConvertFrom-Json
        $server = [string]$pj.server
        if ($server -and $server -notmatch '^https?://HOST:PORT/?$' -and $server -notmatch '^HOST:PORT/?$') {
            $s = $server -replace '^https?://', ''
            if ($pj.username -and $pj.password -and $s) {
                $u = [uri]::EscapeDataString([string]$pj.username)
                $p = [uri]::EscapeDataString([string]$pj.password)
                $env:HTTPS_PROXY = "http://${u}:${p}@${s}"
            } else {
                $env:HTTPS_PROXY = "http://$s"
            }
            $env:HTTP_PROXY = $env:HTTPS_PROXY
            $env:NO_PROXY = 'localhost,127.0.0.1,::1'
            $env:no_proxy = 'localhost,127.0.0.1,::1'
            $env:NODE_USE_ENV_PROXY = '1'
        }
    } catch {}
}

$env:CODEX_MULTI_AUTH_DIR = Join-Path $CodexDir 'multi-auth'
$env:CODEX_MULTI_AUTH_APP_BIND_DIR = $AppBindDir
$env:NODE_USE_ENV_PROXY = '1'

$statusPath = Join-Path $AppBindDir 'runtime-rotation-app-bind-status.json'
$logPath = Join-Path $AppBindDir 'runtime-rotation-app-router.log'
$identity = ''
$port = '7481'
if ($bind) {
    if ($bind.statusPath) { $statusPath = $bind.statusPath }
    if ($bind.logPath) { $logPath = $bind.logPath }
    if ($bind.identityToken) { $identity = [string]$bind.identityToken }
    if ($bind.port) { $port = [string]$bind.port }
}

$nodeArgs = @(
    $router,
    '--port', $port,
    '--status', $statusPath,
    '--state', $StatePath,
    '--log', $logPath,
    '--max-log-bytes', '1048576'
)
if ($identity) { $nodeArgs += @('--identity-token', $identity) }

try {
    & $node @nodeArgs *>> $logPath
} catch {}
