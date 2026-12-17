# Codex Multi Auth router watchdog.
# 1) Every 20s checks if port 7481 is listening; if the router is dead,
#    restarts it via Startup "Codex Multi Auth Runtime Router.cmd" (hidden).
# 2) Every ~2 minutes runs "limits --refresh" so quota cache stays fresh
#    (stale cache can keep the router stuck on quota-exhausted after reset).
# 3) Keeps the Codex desktop app running with --remote-debugging-port=9222
#    (restarts it once with the flag if launched without it) and keeps
#    banner-watchdog.mjs alive (hides the stale usage banner without restart).
# Log: %USERPROFILE%\.codex\multi-auth\app-bind\router-watchdog.log

try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch {}

$routerCmd = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\Codex Multi Auth Runtime Router.cmd'
$log = Join-Path $env:USERPROFILE '.codex\multi-auth\app-bind\router-watchdog.log'

# Resolve codex-multi-auth.cmd (PATH first, then default npm location).
$cli = (Get-Command 'codex-multi-auth.cmd' -ErrorAction SilentlyContinue).Source
if (-not $cli) {
    $candidate = Join-Path $env:APPDATA 'npm\codex-multi-auth.cmd'
    if (Test-Path $candidate) { $cli = $candidate }
}

# Resolve node.exe (for banner-watchdog.mjs) and bind-state fallbacks.
$nodeExe = (Get-Command 'node.exe' -ErrorAction SilentlyContinue).Source
if (-not $nodeExe) {
    $bindPath = Join-Path $env:USERPROFILE '.codex\multi-auth\app-bind\runtime-rotation-app-bind.json'
    try {
        if (Test-Path $bindPath) {
            $bindState = Get-Content $bindPath -Raw | ConvertFrom-Json
            if ($bindState.nodePath -and (Test-Path $bindState.nodePath)) { $nodeExe = $bindState.nodePath }
        }
    } catch {}
}
if (-not $nodeExe) {
    foreach ($cand in @(
        (Join-Path $env:ProgramFiles 'nodejs\node.exe'),
        (Join-Path ${env:ProgramFiles(x86)} 'nodejs\node.exe')
    )) {
        if ($cand -and (Test-Path $cand)) { $nodeExe = $cand; break }
    }
}
if (-not $nodeExe) { $nodeExe = 'node' }

# Порт и путь автозапуска берём из bind-state (порт выбирает codex-multi-auth).
$routerPort = 7481
$bindStatePath = Join-Path $env:USERPROFILE '.codex\multi-auth\app-bind\runtime-rotation-app-bind.json'
try {
    if (Test-Path $bindStatePath) {
        $bs0 = Get-Content $bindStatePath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($bs0.port) { $routerPort = [int]$bs0.port }
        if ($bs0.startupPath -and (Test-Path $bs0.startupPath)) { $routerCmd = $bs0.startupPath }
    }
} catch {}

# Optional proxy: quota refresh needs it (OpenAI usage API blocks RU IPs).
# Reads proxy.json next to this script: { server, username, password }.
$proxyFile = Join-Path (Split-Path -Parent $PSCommandPath) 'proxy.json'
if (Test-Path $proxyFile) {
    try {
        $pj = Get-Content $proxyFile -Raw -Encoding UTF8 | ConvertFrom-Json
        $server0 = [string]$pj.server
        if ($server0 -and $server0 -notmatch '^https?://HOST:PORT/?$' -and $server0 -notmatch '^HOST:PORT/?$') {
            $s = $server0 -replace '^https?://', ''
            if ($pj.username -and $pj.password) {
                $u = [uri]::EscapeDataString([string]$pj.username)
                $p = [uri]::EscapeDataString([string]$pj.password)
                $env:HTTPS_PROXY = "http://${u}:${p}@${s}"
            } else {
                $env:HTTPS_PROXY = "http://$s"
            }
            $env:HTTP_PROXY = $env:HTTPS_PROXY
            $env:NO_PROXY = 'localhost,127.0.0.1,::1'
            $env:NODE_USE_ENV_PROXY = '1'
        }
    } catch {}
}

$refreshEvery = 6   # 6 iterations x 20s = ~120s
$loopCount = 0
$firstRefreshLogged = $false

# Accounts GUI auto-launch when the ChatGPT desktop app starts:
# if the app (process 'ChatGPT') is running and the GUI is not open yet —
# open it once per app run. When the app closes, the flag resets.
$guiExe = $null
foreach ($candidate in @(
    (Join-Path (Split-Path -Parent $PSCommandPath) 'codex-accounts-gui.exe'),
    (Join-Path $env:USERPROFILE 'Documents\project\codex-accounts\account-gui\target\release\codex-accounts-gui.exe'),
    (Join-Path $env:USERPROFILE 'Documents\project\codex-accounts\account-gui\dist\staging\codex-accounts-gui.exe')
)) {
    if (Test-Path $candidate) { $guiExe = $candidate; break }
}
$guiLaunched = $false

# CDP re-arm: the Codex desktop app must run with --remote-debugging-port=9222
# so banner-watchdog.mjs can reach its renderer. If the app runs without the
# port (started from Start Menu / after an update), restart it once with the
# flag (cooldown 3 min to avoid flapping).
$bannerScript = Join-Path (Split-Path -Parent $PSCommandPath) 'banner-watchdog.mjs'
$bannerLog = Join-Path (Split-Path -Parent $PSCommandPath) 'banner-watchdog.log'
$lastCdpRearm = [datetime]::MinValue

function Write-Log([string]$msg) {
    try {
        $ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
        Add-Content -Path $log -Value "$ts $msg" -ErrorAction Stop
    } catch {}
}

# Desktop identity sync: if the account shown by the Codex desktop app
# (identity in ~/.codex/auth.json) is exhausted on the 5h window, replace
# auth.json tokens with the least-used healthy account from the pool.
$storePath = Join-Path $env:USERPROFILE '.codex\multi-auth\openai-codex-accounts.json'
$authPath = Join-Path $env:USERPROFILE '.codex\auth.json'

function Account-Blocked($acc) {
    if (-not $acc) { return $true }
    if ($acc.enabled -eq $false) { return $true }
    if ($acc.cooldownReason) { return $true }
    if ($acc.authInvalidationErrorCode) { return $true }
    if ($acc.authInvalidatedAt -and ([double]$acc.authInvalidatedAt -gt 0)) { return $true }
    return $false
}

function Quota-Used($q, [string]$window) {
    if (-not $q) { return $null }
    $w = $q.$window
    if (-not $w) { return $null }
    $v = $w.usedPercent
    if ($null -eq $v) { return $null }
    try { return [double]$v } catch { return $null }
}

function Get-Prop($obj, [string]$name) {
    if ($null -eq $obj) { return $null }
    if ($obj -is [hashtable]) {
        if ($obj.ContainsKey($name)) { return $obj[$name] }
        return $null
    }
    $p = $obj.PSObject.Properties[$name]
    if ($p) { return $p.Value }
    return $null
}

function Set-Prop($obj, [string]$name, $value) {
    if ($obj -is [hashtable]) {
        $obj[$name] = $value
        return
    }
    if ($obj.PSObject.Properties[$name]) {
        $obj.$name = $value
    } else {
        $obj | Add-Member -NotePropertyName $name -NotePropertyValue $value
    }
}

function Sync-DesktopAuth([string]$LimitsJson) {
    try {
        $data = $LimitsJson | ConvertFrom-Json
        $limitAccounts = @()
        if ($data -and $data.accounts) { $limitAccounts = @($data.accounts) }
        if (-not (Test-Path $storePath)) { return }
        $store = Get-Content $storePath -Raw -Encoding UTF8 | ConvertFrom-Json
        if (-not $store -or -not $store.accounts -or $store.accounts.Count -eq 0) { return }

        $auth = $null
        $authExists = Test-Path $authPath
        if ($authExists) {
            try { $auth = Get-Content $authPath -Raw -Encoding UTF8 | ConvertFrom-Json } catch { $auth = $null }
        }

        $curEmail = ''
        if ($auth) {
            $em0 = Get-Prop $auth 'email'
            if ($em0) { $curEmail = ([string]$em0).ToLower().Trim() }
        }
        $curIdx = -1
        if ($curEmail) {
            for ($i = 0; $i -lt $store.accounts.Count; $i++) {
                $em = $store.accounts[$i].email
                if ($em -and (([string]$em).ToLower().Trim() -eq $curEmail)) { $curIdx = $i; break }
            }
        }

        $needSwitch = $false
        $reason = ''
        if (-not $auth) {
            $needSwitch = $true
            $reason = 'auth.json missing'
        } elseif ($curIdx -lt 0) {
            return  # identity not in pool — leave it alone
        } else {
            $curAcc = $store.accounts[$curIdx]
            if (Account-Blocked $curAcc) {
                $needSwitch = $true
                $reason = 'blocked'
            } else {
                $curQuota = $null
                foreach ($a in $limitAccounts) { if ([int]$a.index -eq $curIdx) { $curQuota = $a.quota; break } }
                $cp = Quota-Used $curQuota 'primary'
                $cs = Quota-Used $curQuota 'secondary'
                if (($cp -ne $null -and $cp -ge 100) -or ($cs -ne $null -and $cs -ge 100)) {
                    $needSwitch = $true
                    $reason = 'quota'
                }
            }
        }
        if (-not $needSwitch) { return }

        $bestIdx = -1
        $bestScore = [double]::MaxValue
        $bestTotal = [double]::MaxValue
        $bestP = $null
        $bestS = $null
        for ($i = 0; $i -lt $store.accounts.Count; $i++) {
            if ($i -eq $curIdx) { continue }
            $acc = $store.accounts[$i]
            if (Account-Blocked $acc) { continue }
            if (-not $acc.accessToken -or -not $acc.refreshToken) { continue }
            $q = $null
            foreach ($a in $limitAccounts) { if ([int]$a.index -eq $i) { $q = $a.quota; break } }
            $p = Quota-Used $q 'primary'
            $s = Quota-Used $q 'secondary'
            if ($q -and $q.primary) {
                if ($p -eq $null -or $p -ge 100) { continue }
            } else {
                $p = 0
            }
            if ($q -and $q.secondary) {
                if ($s -eq $null -or $s -ge 100) { continue }
            } else {
                $s = 0
            }
            $score = [Math]::Max($p, $s)
            $total = $p + $s
            if ($score -lt $bestScore -or ($score -eq $bestScore -and $total -lt $bestTotal)) {
                $bestScore = $score; $bestTotal = $total; $bestIdx = $i; $bestP = $p; $bestS = $s
            }
        }
        if ($bestIdx -lt 0) { return }

        $target = $store.accounts[$bestIdx]
        if ($authExists) {
            $bakPath = $authPath + '.bak-watchdog'
            if (-not (Test-Path $bakPath)) { Copy-Item $authPath $bakPath -Force }
        }
        if (-not $auth) {
            $auth = @{
                auth_mode = 'chatgpt'
                OPENAI_API_KEY = $null
                email = $target.email
                tokens = @{}
            }
        }
        $tokens = Get-Prop $auth 'tokens'
        if (-not $tokens) { $tokens = @{}; Set-Prop $auth 'tokens' $tokens }

        Set-Prop $auth 'email' $target.email
        Set-Prop $auth 'auth_mode' 'chatgpt'
        Set-Prop $auth 'OPENAI_API_KEY' $null
        $oldAccountId = [string](Get-Prop $tokens 'account_id')
        $newAccountId = [string]$target.accountId
        $identityChanged = ($curIdx -lt 0) -or ($curEmail -ne ([string]$target.email).ToLower().Trim()) -or ($oldAccountId -and $newAccountId -and ($oldAccountId -ne $newAccountId))
        Set-Prop $tokens 'access_token' $target.accessToken
        Set-Prop $tokens 'refresh_token' $target.refreshToken
        $targetIdToken = Get-Prop $target 'idToken'
        if ($targetIdToken -and ([string]$targetIdToken).Trim()) {
            Set-Prop $tokens 'id_token' $targetIdToken
        } elseif ($identityChanged) {
            if ($tokens -is [hashtable]) { $tokens.Remove('id_token') }
            elseif ($tokens.PSObject.Properties['id_token']) { $tokens.PSObject.Properties.Remove('id_token') }
        }
        if ($target.accountId) {
            Set-Prop $tokens 'account_id' $target.accountId
        } elseif ($identityChanged -and $tokens -is [hashtable]) {
            $tokens.Remove('account_id')
        }
        $owner = $target.loginOwnerId
        if (-not $owner) { $owner = $target.login_owner_id }
        if ($owner) {
            Set-Prop $tokens 'login_owner_id' $owner
        } elseif ($identityChanged) {
            if ($tokens -is [hashtable]) { $tokens.Remove('login_owner_id'); $tokens.Remove('oauth_provenance') }
            else {
                foreach ($nm in @('login_owner_id', 'oauth_provenance')) {
                    if ($tokens.PSObject.Properties[$nm]) { $tokens.PSObject.Properties.Remove($nm) }
                }
            }
        }
        $nowIso = [DateTimeOffset]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ss.fffZ')
        Set-Prop $auth 'last_refresh' $nowIso
        Set-Prop $auth 'codexMultiAuthSyncVersion' ([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds())

        $json = $auth | ConvertTo-Json -Depth 30
        $tmpAuth = $authPath + '.tmp-watchdog'
        [IO.File]::WriteAllText($tmpAuth, $json, (New-Object System.Text.UTF8Encoding($false)))
        try {
            if (Test-Path $authPath) { [IO.File]::Replace($tmpAuth, $authPath, $null) }
            else { Move-Item -Path $tmpAuth -Destination $authPath -Force }
        } catch {
            Copy-Item -Path $tmpAuth -Destination $authPath -Force -ErrorAction SilentlyContinue
            Remove-Item -Path $tmpAuth -Force -ErrorAction SilentlyContinue
        }
        try { $acl = Get-Acl $authPath; $acl.SetAccessRuleProtection($true, $false) } catch {}
        try {
            icacls $authPath /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null
        } catch {}

        $fromLabel = 'none'
        if ($curIdx -ge 0) { $fromLabel = $store.accounts[$curIdx].email }
        Write-Log ('auth.json synced: ' + $fromLabel + ' (' + $reason + ') -> ' + $target.email + ' (5h=' + $bestP + '%, week=' + $bestS + '%)')

        try {
            $chatgptProcs = @(Get-Process -Name ChatGPT -ErrorAction SilentlyContinue)
            if ($chatgptProcs.Count -gt 0 -and
                ((Get-Date) - $lastCdpRearm).TotalMinutes -ge 3) {
                $mainProc = $chatgptProcs | Where-Object { $_.Path } |
                    Sort-Object StartTime | Select-Object -First 1
                if ($mainProc -and $mainProc.Path) {
                    $chatgptProcs | Stop-Process -Force -ErrorAction SilentlyContinue
                    Start-Sleep -Seconds 3
                    Start-Process -FilePath $mainProc.Path -ArgumentList '--remote-debugging-port=9222'
                    $script:lastCdpRearm = Get-Date
                    Write-Log 'app restarted to pick up the new identity (CDP flag)'
                }
            }
        } catch {
            Write-Log ('app restart after auth sync error: ' + $_.Exception.Message)
        }
    } catch {
        Write-Log ('auth sync error: ' + $_.Exception.Message)
    }
}

Write-Log ('watchdog started, cli=' + $(if ($cli) { $cli } else { 'NOT FOUND' }) + ', node=' + $nodeExe + ', proxy=' + $(if ($env:HTTPS_PROXY) { 'set' } else { 'none' }))

while ($true) {
    try {
        $listening = Get-NetTCPConnection -LocalPort $routerPort -State Listen -ErrorAction SilentlyContinue
        if (-not $listening) {
            Write-Log 'router down -> restart'
            Start-Process -FilePath 'cmd.exe' -ArgumentList '/c', "`"$routerCmd`"" -WindowStyle Hidden
            Start-Sleep -Seconds 15
            $listening = Get-NetTCPConnection -LocalPort $routerPort -State Listen -ErrorAction SilentlyContinue
            if ($listening) { Write-Log ('router restarted OK (pid ' + ($listening.OwningProcess -join ',') + ')') }
            else { Write-Log 'router STILL down after restart' }
        }
    } catch {
        Write-Log ('watchdog error: ' + $_.Exception.Message)
    }

    # GUI auto-launch on ChatGPT app start.
    if ($guiExe) {
        try {
            $appRunning = [bool](Get-Process -Name ChatGPT -ErrorAction SilentlyContinue)
            if (-not $appRunning) {
                $guiLaunched = $false
            } elseif (-not $guiLaunched) {
                if ([bool](Get-Process -Name codex-accounts-gui -ErrorAction SilentlyContinue)) {
                    $guiLaunched = $true  # already open — don't open a second copy
                } else {
                    Start-Process -FilePath $guiExe
                    $guiLaunched = $true
                    Write-Log ('gui launched (ChatGPT app start): ' + $guiExe)
                }
            }
        } catch {
            Write-Log ('gui check error: ' + $_.Exception.Message)
        }
    }

    # CDP re-arm for the desktop app + banner watcher keep-alive.
    try {
        $chatgptProcs = @(Get-Process -Name ChatGPT -ErrorAction SilentlyContinue)
        if ($chatgptProcs.Count -gt 0) {
            $cdpListening = [bool](Get-NetTCPConnection -LocalPort 9222 -State Listen -ErrorAction SilentlyContinue)
            if (-not $cdpListening) {
                $mainProc = $chatgptProcs | Where-Object { $_.StartTime } | Sort-Object StartTime | Select-Object -First 1
                $exePath = $null
                if ($mainProc) { $exePath = $mainProc.Path }
                $appAge = if ($mainProc) { (Get-Date) - $mainProc.StartTime } else { [timeSpan]::MaxValue }
                if ($exePath -and $appAge.TotalSeconds -gt 30 -and
                    ((Get-Date) - $lastCdpRearm).TotalMinutes -ge 3) {
                    $lastCdpRearm = Get-Date
                    Write-Log 'app running without CDP port -> restart with --remote-debugging-port=9222'
                    $chatgptProcs | Stop-Process -Force -ErrorAction SilentlyContinue
                    Start-Sleep -Seconds 3
                    Start-Process -FilePath $exePath -ArgumentList '--remote-debugging-port=9222'
                    Write-Log 'app relaunched with CDP flag'
                }
            }
        }
    } catch {
        Write-Log ('cdp re-arm error: ' + $_.Exception.Message)
    }

    # Keep banner-watchdog.mjs alive.
    try {
        $bwRunning = [bool](Get-CimInstance Win32_Process -Filter "Name='node.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -like '*banner-watchdog.mjs*' })
        if (-not $bwRunning -and (Test-Path $bannerScript)) {
            Start-Process -FilePath $nodeExe -ArgumentList "`"$bannerScript`"" -WindowStyle Hidden `
                -RedirectStandardOutput $bannerLog -RedirectStandardError ($bannerLog + '.err')
            Write-Log ('banner watcher launched: ' + $bannerScript)
        }
    } catch {
        Write-Log ('banner watcher check error: ' + $_.Exception.Message)
    }

    # Periodic quota refresh (~every 2 minutes) + desktop auth.json sync.
    $loopCount++
    if ($cli -and ($loopCount % $refreshEvery -eq 0)) {
        try {
            $out = & cmd.exe /c "`"$cli`" limits --json --refresh" 2>$null
            if ($LASTEXITCODE -ne 0) {
                Write-Log ('limits refresh failed, exit=' + $LASTEXITCODE)
            } else {
                if (-not $firstRefreshLogged) {
                    $firstRefreshLogged = $true
                    Write-Log 'limits refresh ok (first)'
                }
                Sync-DesktopAuth -LimitsJson $out
            }
        } catch {
            Write-Log ('limits refresh error: ' + $_.Exception.Message)
        }
    }

    Start-Sleep -Seconds 20
}
