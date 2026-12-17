# Установка Codex Accounts для Windows 10/11.
# Запуск: двойной клик по install.cmd (он запустит этот файл с обходом политики выполнения).
$ErrorActionPreference = 'Stop'
$SelfDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$HomeDir = $env:USERPROFILE
$CodexDir = Join-Path $HomeDir '.codex'
$MultiDir = Join-Path $CodexDir 'multi-auth'
$AppBindDir = Join-Path $MultiDir 'app-bind'
$AccountsDir = Join-Path $HomeDir 'Documents\project\codex-accounts'
$StartupDir = [Environment]::GetFolderPath('Startup')
$DesktopDir = [Environment]::GetFolderPath('Desktop')
$ProgramsDir = [Environment]::GetFolderPath('Programs')
$RouterPort = 7481

function Say([string]$msg) {
    Write-Host ''
    Write-Host ('=== ' + $msg + ' ===') -ForegroundColor Cyan
}

function Refresh-Path {
    $m = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $u = [Environment]::GetEnvironmentVariable('Path', 'User')
    $parts = @()
    if ($m) { $parts += $m }
    if ($u) { $parts += $u }
    $env:Path = ($parts -join ';')
}

function Add-UserPath([string]$dir) {
    if (-not $dir) { return }
    $cur = [Environment]::GetEnvironmentVariable('Path', 'User')
    if (-not $cur) { $cur = '' }
    $parts = @($cur.Split(';') | Where-Object { $_ -ne '' })
    if ($parts -notcontains $dir) {
        $new = if ($cur) { $dir + ';' + $cur } else { $dir }
        [Environment]::SetEnvironmentVariable('Path', $new, 'User')
    }
    $envParts = @($env:Path.Split(';') | Where-Object { $_ -ne '' })
    if ($envParts -notcontains $dir) {
        $env:Path = $dir + ';' + $env:Path
    }
}

function Test-PythonOk([string]$exe) {
    if (-not $exe) { return $false }
    try {
        & $exe -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}

function Find-Python {
    $py = Get-Command 'py.exe' -ErrorAction SilentlyContinue
    if ($py) {
        try {
            $exe = (& $py.Source -3 -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1)
            if ($exe) {
                $exe = $exe.ToString().Trim()
                if (Test-PythonOk $exe) { return $exe }
            }
        } catch {}
    }
    foreach ($name in @('python.exe', 'python3.exe')) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd -and (Test-PythonOk $cmd.Source)) { return $cmd.Source }
    }
    return $null
}

function Test-NodeOk([string]$exe) {
    if (-not $exe) { return $false }
    try {
        $v = (& $exe --version 2>$null | Select-Object -First 1)
        if (-not $v) { return $false }
        $v = $v.ToString().Trim().TrimStart('v')
        $parts = $v.Split('.')
        $major = [int]$parts[0]
        $minor = 0
        if ($parts.Length -gt 1) { $minor = [int]$parts[1] }
        if ($major -gt 22) { return $true }
        if ($major -eq 22 -and $minor -ge 19) { return $true }
        return $false
    } catch { return $false }
}

function Find-Node {
    $cmd = Get-Command 'node.exe' -ErrorAction SilentlyContinue
    if ($cmd -and (Test-NodeOk $cmd.Source)) { return $cmd.Source }
    foreach ($cand in @(
        (Join-Path $env:ProgramFiles 'nodejs\node.exe'),
        (Join-Path ${env:ProgramFiles(x86)} 'nodejs\node.exe')
    )) {
        if ($cand -and (Test-Path $cand) -and (Test-NodeOk $cand)) { return $cand }
    }
    return $null
}

function Install-WingetPackage([string]$id, [string]$label) {
    $wg = Get-Command 'winget.exe' -ErrorAction SilentlyContinue
    if (-not $wg) {
        Write-Host ("winget не найден — установите $label вручную и запустите install.cmd снова.") -ForegroundColor Yellow
        return $false
    }
    Write-Host ("Ставлю $label через winget (может занять пару минут)...")
    & $wg.Source install -e --id $id --accept-package-agreements --accept-source-agreements --silent
    Refresh-Path
    Start-Sleep -Seconds 2
    return $true
}

function New-RandomHex([int]$bytes) {
    $buf = New-Object byte[] $bytes
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    $rng.GetBytes($buf)
    return (($buf | ForEach-Object { $_.ToString('x2') }) -join '')
}

function Write-Utf8NoBom([string]$path, [string]$text) {
    $dir = Split-Path -Parent $path
    if ($dir -and -not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    [IO.File]::WriteAllText($path, $text, (New-Object System.Text.UTF8Encoding($false)))
}

function New-Shortcut([string]$lnk, [string]$target, [string]$workdir, [string]$desc) {
    try {
        $ws = New-Object -ComObject WScript.Shell
        $s = $ws.CreateShortcut($lnk)
        $s.TargetPath = $target
        $s.WorkingDirectory = $workdir
        $s.Description = $desc
        $s.Save()
    } catch {}
}

try {
    Say 'Python и Node.js'
    $python = Find-Python
    if (-not $python) {
        if (Install-WingetPackage 'Python.Python.3.12' 'Python 3.12') {
            $python = Find-Python
        }
    }
    if (-not $python) { throw 'Python 3.10+ не найден. Установите Python с python.org и запустите install.cmd снова.' }
    if (-not (Get-Command 'py.exe' -ErrorAction SilentlyContinue)) {
        # Окно аккаунтов запускает скрипты через лаунчер py — если его нет, ставим Python с лаунчером.
        Install-WingetPackage 'Python.Python.3.12' 'Python 3.12 (с лаунчером py)' | Out-Null
        $py2 = Find-Python
        if ($py2) { $python = $py2 }
    }
    Write-Host ('Python: ' + $python)
    $pyDir = Split-Path -Parent $python
    Add-UserPath $pyDir
    if (-not (Get-Command 'py.exe' -ErrorAction SilentlyContinue)) {
        Write-Host 'ВНИМАНИЕ: лаунчер py.exe не найден — окно аккаунтов может не запустить скрипты.' -ForegroundColor Yellow
    }

    $node = Find-Node
    if (-not $node) {
        if (Install-WingetPackage 'OpenJS.NodeJS.LTS' 'Node.js LTS') {
            $node = Find-Node
        }
    }
    if (-not $node) { throw 'Node.js 22.19+ не найден. Установите Node.js LTS с nodejs.org и запустите install.cmd снова.' }
    Write-Host ('Node.js: ' + $node)
    $nodeDir = Split-Path -Parent $node
    Add-UserPath $nodeDir

    Say 'Пакет codex-multi-auth'
    $npm = Join-Path $nodeDir 'npm.cmd'
    if (-not (Test-Path $npm)) {
        $npmCmd = Get-Command 'npm.cmd' -ErrorAction SilentlyContinue
        if ($npmCmd) { $npm = $npmCmd.Source }
    }
    if (-not (Test-Path $npm)) { throw 'npm не найден рядом с Node.js.' }
    & $npm install -g codex-multi-auth
    if ($LASTEXITCODE -ne 0) { throw 'Не удалось установить codex-multi-auth через npm.' }
    $npmPrefix = (& $npm config get prefix | Select-Object -First 1).ToString().Trim()
    if (-not $npmPrefix) { $npmPrefix = Join-Path $env:APPDATA 'npm' }
    Add-UserPath $npmPrefix
    $npmRoot = (& $npm root -g | Select-Object -First 1).ToString().Trim()
    $cli = Join-Path $npmPrefix 'codex-multi-auth.cmd'
    if (-not (Test-Path $cli)) {
        $cliCmd = Get-Command 'codex-multi-auth.cmd' -ErrorAction SilentlyContinue
        if ($cliCmd) { $cli = $cliCmd.Source }
    }
    $routerScript = Join-Path $npmRoot 'codex-multi-auth\scripts\codex-app-router.js'
    if (-not (Test-Path $routerScript)) {
        throw ('Не найден роутер codex-multi-auth: ' + $routerScript)
    }
    Write-Host ('Роутер: ' + $routerScript)

    Say 'Файлы и настройки'
    foreach ($d in @($CodexDir, $MultiDir, $AppBindDir, $AccountsDir)) {
        if (-not (Test-Path $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
    }
    $exeSrc = Join-Path $SelfDir 'bin\codex-accounts-gui.exe'
    $guiExe = Join-Path $AccountsDir 'codex-accounts-gui.exe'
    if (Test-Path $exeSrc) {
        Get-Process -Name 'codex-accounts-gui' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 300
        Copy-Item $exeSrc $guiExe -Force
        Write-Host ('GUI: ' + $guiExe)
    } else {
        Write-Host ('ВНИМАНИЕ: не найден ' + $exeSrc) -ForegroundColor Yellow
    }

    $scripts = @(
        'auto-login.py', 'fivesim_api.py', 'sms_service.py', 'totp.py',
        'apply-per-account-proxy-patch.py', 'banner-watchdog.mjs',
        'router-watchdog.ps1', 'router-launcher.ps1',
        'health-check.py', 'backup.py', 'diagnostics.py', 'version-switch.py'
    )
    foreach ($s in $scripts) {
        $src = Join-Path $SelfDir ('scripts\' + $s)
        if (Test-Path $src) {
            Copy-Item $src (Join-Path $AccountsDir $s) -Force
        } else {
            Write-Host ('ВНИМАНИЕ: нет файла ' + $src) -ForegroundColor Yellow
        }
    }

    $accountsTxt = Join-Path $AccountsDir 'accounts.txt'
    if (-not (Test-Path $accountsTxt)) {
        Write-Utf8NoBom $accountsTxt "# email | password | TOTP-секрет [| телефон]`r`n"
    }
    $proxyJson = Join-Path $AccountsDir 'proxy.json'
    if (-not (Test-Path $proxyJson)) {
        $proxyText = "{`r`n    `"server`": `"http://HOST:PORT`",`r`n    `"username`": `"USER`",`r`n    `"password`": `"PASS`"`r`n}`r`n"
        Write-Utf8NoBom $proxyJson $proxyText
        Write-Host ('ВНИМАНИЕ: создан шаблон ' + $proxyJson + ' — впишите свой прокси.') -ForegroundColor Yellow
    }
    $poolPath = Join-Path $MultiDir 'openai-codex-accounts.json'
    if (-not (Test-Path $poolPath)) {
        $pool = @{
            version = 1
            affinityGeneration = 0
            activeIndex = 0
            activeIndexByFamily = @{}
            accounts = @()
        } | ConvertTo-Json -Depth 10
        Write-Utf8NoBom $poolPath $pool
        Write-Host 'Создан пустой пул аккаунтов.'
    }
    $configPath = Join-Path $CodexDir 'config.toml'
    if (-not (Test-Path $configPath)) {
        $toml = @"
# codex-multi-auth native provider begin
model_provider = "openai"
openai_base_url = "http://127.0.0.1:$RouterPort"
experimental_realtime_ws_base_url = "http://127.0.0.1:$RouterPort"
# codex-multi-auth native provider end
model = "gpt-6.3-astra"
model_reasoning_effort = "low"
service_tier = "priority"
"@
        Write-Utf8NoBom $configPath ($toml + "`r`n")
        Write-Host ('Создан ' + $configPath)
    } else {
        Write-Host ('Уже есть: ' + $configPath + ' (не трогаю)')
    }

    # Привязка приложения к локальному роутеру штатной командой пакета:
    # корректный bind-state (с boundConfigHash), дополнение config.toml и автозапуск.
    $env:CODEX_MULTI_AUTH_DIR = $MultiDir
    $env:CODEX_MULTI_AUTH_APP_BIND_DIR = $AppBindDir
    $bindStatePath = Join-Path $AppBindDir 'runtime-rotation-app-bind.json'
    $bindCmd = $cli
    if (-not $bindCmd -or -not (Test-Path $bindCmd)) {
        $bindCmd = (Get-Command 'codex-multi-auth.cmd' -ErrorAction SilentlyContinue).Source
    }
    Write-Host 'Привязываю приложение к роутеру (codex-multi-auth rotation bind-app --native)...'
    if ($bindCmd -and (Test-Path $bindCmd)) {
        & $bindCmd rotation bind-app --native
        if ($LASTEXITCODE -ne 0) {
            Write-Host 'ВНИМАНИЕ: bind-app завершился с ошибкой — приложение может не видеть роутер.' -ForegroundColor Yellow
        }
    } else {
        Write-Host 'ВНИМАНИЕ: не найден codex-multi-auth.cmd для привязки приложения.' -ForegroundColor Yellow
    }
    if (-not (Test-Path $bindStatePath)) {
        Write-Host 'ВНИМАНИЕ: bind-state не создан — перезапустите install.cmd после исправления ошибки.' -ForegroundColor Yellow
    }

    # Патч: каждый аккаунт ходит через свой прокси
    $proxyFetch = Join-Path $npmRoot 'codex-multi-auth\dist\lib\request\proxy-fetch.js'
    $patchScript = Join-Path $AccountsDir 'apply-per-account-proxy-patch.py'
    if (Test-Path $proxyFetch) {
        & $python $patchScript $proxyFetch
        if ($LASTEXITCODE -ne 0) {
            Write-Host 'ВНИМАНИЕ: не удалось применить патч прокси (будет использоваться общий прокси).' -ForegroundColor Yellow
        }
    }

    Say 'Python-зависимости для входа (camoufox)'
    $hasCamou = $false
    try {
        & $python -c "import camoufox" 2>$null
        if ($LASTEXITCODE -eq 0) { $hasCamou = $true }
    } catch { $hasCamou = $false }
    if (-not $hasCamou) {
        Write-Host 'Ставлю camoufox[geoip]...'
        & $python -m pip install --user "camoufox[geoip]"
        if ($LASTEXITCODE -ne 0) {
            & $python -m ensurepip --user 2>$null
            & $python -m pip install --user "camoufox[geoip]"
        }
        if ($LASTEXITCODE -ne 0) {
            Write-Host 'ВНИМАНИЕ: не удалось поставить camoufox — авто-вход может не работать.' -ForegroundColor Yellow
        }
    }
    $browserFound = $false
    foreach ($cand in @(
        (Join-Path $env:LOCALAPPDATA 'camoucat\Cache\browsers'),
        (Join-Path $env:LOCALAPPDATA 'camoucat\browsers'),
        (Join-Path $HomeDir '.cache\camoucat\browsers'),
        (Join-Path $env:LOCALAPPDATA 'camoufox\Cache\browsers'),
        (Join-Path $env:LOCALAPPDATA 'camoufox\browsers')
    )) {
        if ($cand -and (Test-Path $cand)) { $browserFound = $true; break }
    }
    if (-not $browserFound) {
        Write-Host 'Скачиваю браузер для входа (может занять время)...'
        & $python -m camoufox fetch
        if ($LASTEXITCODE -ne 0) {
            Write-Host 'ВНИМАНИЕ: не удалось скачать браузер camoufox.' -ForegroundColor Yellow
        }
    }

    Say 'Автозапуск и ярлыки'
    if (-not (Test-Path $StartupDir)) { New-Item -ItemType Directory -Path $StartupDir -Force | Out-Null }
    $routerCmdPath = Join-Path $StartupDir 'Codex Multi Auth Runtime Router.cmd'
    $cmdText = "@echo off`r`npowershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"%USERPROFILE%\Documents\project\codex-accounts\router-launcher.ps1`"`r`n"
    [IO.File]::WriteAllText($routerCmdPath, $cmdText, [Text.Encoding]::ASCII)

    $watchdogVbs = Join-Path $StartupDir 'Codex Router Watchdog.vbs'
    $vbsText = "Set sh = CreateObject(`"WScript.Shell`")`r`np = sh.ExpandEnvironmentStrings(`"%USERPROFILE%`") & `"\Documents\project\codex-accounts\router-watchdog.ps1`"`r`nsh.Run `"powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"`"`" & p & `"`"`"`", 0, False`r`n"
    [IO.File]::WriteAllText($watchdogVbs, $vbsText, [Text.Encoding]::ASCII)

    if ($guiExe -and (Test-Path $guiExe)) {
        if ($DesktopDir) { New-Shortcut (Join-Path $DesktopDir 'Codex Accounts.lnk') $guiExe $AccountsDir 'Аккаунты Codex' }
        if ($ProgramsDir) { New-Shortcut (Join-Path $ProgramsDir 'Codex Accounts.lnk') $guiExe $AccountsDir 'Аккаунты Codex' }
        if ($StartupDir) { New-Shortcut (Join-Path $StartupDir 'Codex Accounts GUI.lnk') $guiExe $AccountsDir 'Аккаунты Codex' }
    }

    Say 'Запуск'
    # Перезапускаем сторож, чтобы подхватились обновлённые скрипты.
    try {
        $procs = Get-CimInstance Win32_Process -Filter "Name='powershell.exe' OR Name='pwsh.exe'" -ErrorAction SilentlyContinue
        foreach ($p in $procs) {
            if ($p.CommandLine -and $p.CommandLine -like '*router-watchdog.ps1*') {
                Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
            }
        }
    } catch {}
    Start-Sleep -Milliseconds 300

    # Если роутер ещё не слушает свой порт из bind-state — запускаем через лаунчер.
    $routerPort = 7481
    try {
        if (Test-Path $bindStatePath) {
            $bs = Get-Content $bindStatePath -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($bs.port) { $routerPort = [int]$bs.port }
        }
    } catch {}
    $listening = Get-NetTCPConnection -LocalPort $routerPort -State Listen -ErrorAction SilentlyContinue
    if (-not $listening) {
        Start-Process -FilePath 'cmd.exe' -ArgumentList '/c', ('"' + $routerCmdPath + '"') -WindowStyle Hidden
    }

    $wdPath = Join-Path $AccountsDir 'router-watchdog.ps1'
    if (Test-Path $wdPath) {
        Start-Process -FilePath 'powershell.exe' -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden', '-File', ('"' + $wdPath + '"')) -WindowStyle Hidden
    }
    if ($guiExe -and (Test-Path $guiExe)) {
        Start-Process -FilePath $guiExe -WorkingDirectory $AccountsDir
    }

    Say 'Готово'
    Write-Host 'Всё установлено.'
    Write-Host ('  * Прокси: ' + $proxyJson + ' — впишите свой server/username/password.')
    Write-Host ('  * Аккаунты: добавляйте кнопкой «+» в окне (или заполните ' + $accountsTxt + ').')
    Write-Host '  * Приложение Codex запускайте как обычно — роутер и сторож уже работают.'
    Write-Host '  * Окно аккаунтов откроется само и будет запускаться при входе в Windows.'
    Write-Host '  * Если что-то не так — перезапустите компьютер или запустите install.cmd снова.'
    exit 0
} catch {
    Write-Host ''
    Write-Host ('ОШИБКА: ' + $_.Exception.Message) -ForegroundColor Red
    Write-Host 'Установка не завершена. Исправьте проблему и запустите install.cmd снова.'
    exit 1
}
