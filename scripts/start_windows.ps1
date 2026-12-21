[CmdletBinding()]
param(
    [string]$ConfigPath = "config\config.yaml",
    [string]$EnvFile = ".env",
    [switch]$NoPull,
    [switch]$SkipInstall,
    [switch]$UseSystemPython,
    [switch]$StopMcp
)

# Windows PowerShell 5.1 中若设为 Stop，docker 输出到 stderr 的普通警告/进度会被误判为异常，
# 因此使用 Continue 并显式检查每个命令的 $LASTEXITCODE
$ErrorActionPreference = "Continue"

# 切换到项目根目录
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

Write-Host "=== RedNote2TG_MCP Windows 启动器（MCP 走 Docker 镜像 + 主程序跑本机代码）===" -ForegroundColor Cyan
Write-Host "工作目录: $ProjectRoot"

# 1. 检查 Docker 与 Docker Compose 是否可用
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Host "[错误] 未检测到 docker 命令，请先安装并启动 Docker Desktop for Windows。" -ForegroundColor Red
    exit 1
}

cmd /c "docker info >nul 2>&1"
if ($LASTEXITCODE -ne 0) {
    Write-Host "[错误] Docker 引擎未运行，请先启动 Docker Desktop 后重试。" -ForegroundColor Red
    exit 1
}

cmd /c "docker compose version >nul 2>&1"
if ($LASTEXITCODE -ne 0) {
    Write-Host "[错误] 未检测到 docker compose 插件，请更新 Docker Desktop。" -ForegroundColor Red
    exit 1
}

$ComposeArgs = @("-f", "docker-compose.yml", "-f", "docker-compose.windows.yml")

# 快捷操作：仅停止 xhs-mcp 容器
if ($StopMcp) {
    Write-Host "正在停止并移除 xhs-mcp 容器..." -ForegroundColor Yellow
    & docker compose @ComposeArgs stop xhs-mcp
    & docker compose @ComposeArgs rm -f xhs-mcp
    exit $LASTEXITCODE
}

# 2. 确保运行时持久化目录存在
$Dirs = @("config", "data", "data\xhs_cookies", "data\xhs_mcp_data", "logs")
foreach ($d in $Dirs) {
    if (-not (Test-Path $d)) {
        New-Item -ItemType Directory -Path $d -Force | Out-Null
    }
}

# 3. 首次运行自动初始化 .env（自动填充随机 AUTH_TOKEN 与固定指纹 SEED，保证容器与本机代码完全一致）
if (-not (Test-Path $EnvFile)) {
    if (Test-Path ".env.example") {
        $envText = Get-Content ".env.example" -Raw -Encoding UTF8
        $randToken = [Guid]::NewGuid().ToString("N")
        $randSeed = Get-Random -Minimum 10000000 -Maximum 999999999
        $envText = $envText -replace "XHS_MCP_AUTH_TOKEN=replace-with-strong-random-token", "XHS_MCP_AUTH_TOKEN=$randToken"
        $envText = $envText -replace "XHS_FP_SEED=123456789", "XHS_FP_SEED=$randSeed"
        [System.IO.File]::WriteAllText((Join-Path $ProjectRoot $EnvFile), $envText, [System.Text.UTF8Encoding]::new($false))
        Write-Host "[首次运行] 已自动生成 $EnvFile（已填充随机 XHS_MCP_AUTH_TOKEN 与固定 XHS_FP_SEED）。" -ForegroundColor Green
    } else {
        Write-Host "[错误] 缺少 $EnvFile 和 .env.example。" -ForegroundColor Red
        exit 1
    }
}

# 4. 检查 config/config.yaml
if (-not (Test-Path $ConfigPath)) {
    $ExampleConfig = "config\config.example.yaml"
    if (Test-Path $ExampleConfig) {
        Copy-Item $ExampleConfig $ConfigPath
        Write-Host ""
        Write-Host "[首次运行] 已自动生成配置文件: $ConfigPath" -ForegroundColor Yellow
        Write-Host "请先编辑 $ConfigPath，填写 telegram.bot_token / channel_id / admin_user_ids 后重新运行。" -ForegroundColor Yellow
        exit 1
    } else {
        Write-Host "[错误] 未找到配置文件 $ConfigPath，且缺少模板 $ExampleConfig。" -ForegroundColor Red
        exit 1
    }
}

# 5. 加载 .env 环境变量到当前进程（使本机主程序与 xhs-mcp 容器共用 AUTH_TOKEN / FP_SEED）
Write-Host "加载环境变量文件: $EnvFile"
Get-Content $EnvFile -Encoding UTF8 | ForEach-Object {
    $line = $_.Trim()
    if (-not $line -or $line.StartsWith("#")) { return }
    $idx = $line.IndexOf("=")
    if ($idx -le 0) { return }
    $key = $line.Substring(0, $idx).Trim()
    $val = $line.Substring($idx + 1).Trim()
    if (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'"))) {
        $val = $val.Substring(1, $val.Length - 2)
    }
    if ($val -ne "") {
        [Environment]::SetEnvironmentVariable($key, $val, "Process")
    }
}

# 6. 仅拉取并启动 xhs-mcp Docker 镜像容器
if (-not $NoPull) {
    Write-Host ""
    Write-Host "[1/3] 正在拉取 xiaohongshu-mcp Docker 镜像..." -ForegroundColor Cyan
    & docker compose @ComposeArgs pull xhs-mcp
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[拉取失败] 若镜像为私有，请先执行: docker login ghcr.io" -ForegroundColor Red
        exit $LASTEXITCODE
    }
} else {
    $env:XHS_MCP_PULL_POLICY = "missing"
    Write-Host "[1/3] 已跳过 xhs-mcp 镜像拉取 (-NoPull)。" -ForegroundColor Yellow
}

Write-Host "[2/3] 正在启动 xhs-mcp 容器（端口映射到 127.0.0.1:18060）..." -ForegroundColor Cyan
& docker compose @ComposeArgs up -d xhs-mcp
if ($LASTEXITCODE -ne 0) {
    Write-Host "[错误] 启动 xhs-mcp 容器失败。" -ForegroundColor Red
    exit $LASTEXITCODE
}

# 等待 xhs-mcp 健康就绪（最多 30 秒）
$HealthUrl = "http://127.0.0.1:18060/health"
$Ready = $false
Write-Host "等待 xhs-mcp 就绪 ($HealthUrl)..." -ForegroundColor Cyan
for ($i = 0; $i -lt 15; $i++) {
    try {
        $resp = Invoke-WebRequest -Uri $HealthUrl -TimeoutSec 2 -UseBasicParsing -ErrorAction Stop
        if ($resp.StatusCode -eq 200) {
            $Ready = $true
            break
        }
    } catch {
        Start-Sleep -Seconds 2
    }
}
if ($Ready) {
    Write-Host "xhs-mcp 容器已就绪: $HealthUrl" -ForegroundColor Green
} else {
    Write-Host "[提示] 等待 xhs-mcp 超时，仍将继续启动主程序（稍后可用 /ping 检查）。" -ForegroundColor Yellow
}

# 7. 准备本机 Python 环境（默认复用项目内 .venv）
Write-Host ""
Write-Host "[3/3] 准备本机 Python 运行环境..." -ForegroundColor Cyan
$PythonExe = $null
if ($UseSystemPython) {
    $PythonExe = "python"
} else {
    $VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path $VenvPython)) {
        Write-Host "正在创建 Python 虚拟环境 (.venv)..." -ForegroundColor Cyan
        & python -m venv .venv
        if ($LASTEXITCODE -ne 0) {
            Write-Host "[错误] 创建 .venv 失败，请确认本机已安装 Python 3.11+ 并加入 PATH。" -ForegroundColor Red
            exit 1
        }
    }
    $PythonExe = $VenvPython
}

if (-not $SkipInstall) {
    Write-Host "检查并安装 Python 依赖..." -ForegroundColor Cyan
    & $PythonExe -m pip install -q -r requirements.txt
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[错误] 安装依赖失败，请检查网络或代理设置。" -ForegroundColor Red
        exit 1
    }
}

# 8. 覆盖本机主程序连接参数，直接运行本地代码
$env:REDNOTE2TG_CONFIG = (Resolve-Path $ConfigPath).Path
$env:XHS_MCP_BASE_URL = "http://127.0.0.1:18060"
$env:XHS_COOKIES_PATH = Join-Path $ProjectRoot "data\xhs_cookies\cookies.json"

Write-Host ""
Write-Host "正在启动本机 RedNote2TG_MCP 代码..." -ForegroundColor Green
Write-Host "  REDNOTE2TG_CONFIG = $env:REDNOTE2TG_CONFIG"
Write-Host "  XHS_MCP_BASE_URL  = $env:XHS_MCP_BASE_URL (Docker 容器)"
Write-Host "  XHS_COOKIES_PATH  = $env:XHS_COOKIES_PATH (与容器共享目录)"
Write-Host ""

& $PythonExe -m rednote2tg_mcp
exit $LASTEXITCODE
