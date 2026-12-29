# dfcode -- opencode preconfigured for private inference on DreamFort (Windows PowerShell, no admin needed).
#
#   irm https://raw.githubusercontent.com/OpenGradient/opencode-dreamfort/main/install.ps1 | iex
#
# Installs the pinned upstream opencode binary (verified against SHA256SUMS), an isolated opencode config
# pointing at a local OHTTP bridge to DreamFort's TEE enclaves, and its own Python runtime. Never touches a
# normal opencode install. Safe to re-run.
param(
  [string]$Version = $env:DFCODE_VERSION,
  [string]$Binary = "",
  [switch]$NoModifyPath,
  [switch]$BridgeOnly
)

if (-not $PSScriptRoot -or -not (Test-Path "$PSScriptRoot\engine.pin")) {
  $ErrorActionPreference = "Stop"
  $ProgressPreference = "SilentlyContinue"
  $ref = if ($env:DFCODE_REF) { $env:DFCODE_REF } else { "main" }
  $tmp = Join-Path $env:TEMP ("dfcode-install-" + [guid]::NewGuid().ToString("N"))
  New-Item -ItemType Directory -Force -Path $tmp | Out-Null
  try {
    if (-not $env:HTTPS_PROXY) {
      try {
        $u = [Uri]"https://github.com/"; $p = [Net.WebRequest]::GetSystemWebProxy().GetProxy($u)
        if ($p -and $p.AbsoluteUri -ne $u.AbsoluteUri) {
          $env:HTTPS_PROXY = $env:HTTP_PROXY = $p.AbsoluteUri.TrimEnd("/")
          $env:NO_PROXY = "127.0.0.1,localhost"
        }
      } catch {}
    }
    Write-Host "==> Downloading dfcode ($ref)" -ForegroundColor Yellow
    Invoke-WebRequest -UseBasicParsing "https://codeload.github.com/OpenGradient/opencode-dreamfort/zip/refs/heads/$ref" -OutFile "$tmp\src.zip"
    Expand-Archive -Path "$tmp\src.zip" -DestinationPath $tmp -Force
    $src = Join-Path $tmp "opencode-dreamfort-$ref"
    if (-not (Test-Path "$src\engine.pin")) { throw "couldn't unpack the dfcode source archive." }
    $argsList = @("-ExecutionPolicy", "Bypass", "-NoProfile", "-File", "$src\install.ps1")
    if ($Version) { $argsList += @("-Version", $Version) }
    if ($Binary) { $argsList += @("-Binary", $Binary) }
    if ($BridgeOnly) { $argsList += "-BridgeOnly" }
    if ($NoModifyPath -or $env:DFCODE_NO_MODIFY_PATH -eq "1") { $argsList += "-NoModifyPath" }
    & powershell @argsList
    if ($LASTEXITCODE -ne 0) { throw "dfcode was not installed; the reason is above." }
  } finally {
    Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
  }
  return
}

$Repo = $PSScriptRoot
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
foreach ($v in "PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV") { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }

if (-not $Version) {
  Get-Content "$Repo\engine.pin" | ForEach-Object {
    if ($_ -match "^OPENCODE_VERSION=(.+)$") { $Version = $Matches[1].Trim() }
  }
}
$Tag = "v$($Version.TrimStart('v'))"

$HomeDir   = if ($env:DFCODE_HOME) { $env:DFCODE_HOME } else { "$env:USERPROFILE\.dfcode" }
$Priv      = "$HomeDir\privacy"
$Venv      = "$HomeDir\venv"
$Py        = "$Venv\Scripts\python.exe"
$AppBin    = "$HomeDir\bin"
$UserBin   = if ($env:DFCODE_BIN_DIR) { $env:DFCODE_BIN_DIR } else { "$env:USERPROFILE\.local\bin" }
$UvVersion = "0.13.10"
$Uv        = "$HomeDir\uv\uv.exe"
$Log       = "$HomeDir\install.log"

function Say($m) { Write-Host "==> $m" -ForegroundColor Yellow }
function Have($c) { [bool](Get-Command $c -ErrorAction SilentlyContinue) }
function Write-Text($path, $text) { [IO.File]::WriteAllText($path, $text) }
function Check($what) { if ($LASTEXITCODE -ne 0) { throw "$what failed (exit code $LASTEXITCODE)" } }

New-Item -ItemType Directory -Force -Path $HomeDir | Out-Null
Set-Content -Path "$Log" -Value "" -Encoding UTF8
$lock = $null
try { $lock = [IO.File]::Open("$HomeDir\.installing", "OpenOrCreate", "ReadWrite", "None") }
catch { throw "dfcode is already being installed or updated. Wait for it to finish." }

try {
  Say "Checking proxy and uv"
  if (-not $env:HTTPS_PROXY) {
    try {
      $u = [Uri]"https://chat-api.memchat.io/"; $p = [Net.WebRequest]::GetSystemWebProxy().GetProxy($u)
      if ($p -and $p.AbsoluteUri -ne $u.AbsoluteUri) {
        $env:HTTPS_PROXY = $env:HTTP_PROXY = $p.AbsoluteUri.TrimEnd("/")
        $env:NO_PROXY = "127.0.0.1,localhost"
      }
    } catch {}
  }
  $env:UV_CACHE_DIR = "$HomeDir\cache\uv"; $env:UV_PYTHON_INSTALL_DIR = "$HomeDir\python"
  $env:UV_SYSTEM_CERTS = "1"; $env:UV_NATIVE_TLS = "1"
  if (-not ((Test-Path $Uv) -and "$(& $Uv --version)".StartsWith("uv $UvVersion"))) {
    $env:UV_UNMANAGED_INSTALL = "$HomeDir\uv"
    try { Invoke-RestMethod "https://astral.sh/uv/$UvVersion/install.ps1" | Invoke-Expression } catch { Add-Content -Path $Log -Value $_ }
    Remove-Item Env:UV_UNMANAGED_INSTALL -ErrorAction SilentlyContinue
    if (-not (Test-Path $Uv)) {
      if (-not (Have uv)) { throw "couldn't download uv, which brings dfcode's Python (from astral.sh and github.com)." }
      $Uv = "uv"
    }
  }

  Say "Stopping any previous dfcode bridge"
  if ((Test-Path "$Priv\launch.py") -and (Test-Path $Py)) {
    $prevEap = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    try { & $Py -Es -c "import sys; sys.path.insert(0, sys.argv[1]); import launch; launch.stop_bridge()" $Priv | Out-Null } catch {}
    $ErrorActionPreference = $prevEap
  }

  Say "Installing the privacy bridge (Python dependencies)"
  New-Item -ItemType Directory -Force -Path $Priv | Out-Null
  if (Test-Path "$Priv\__pycache__") { Remove-Item -Recurse -Force "$Priv\__pycache__" }
  Copy-Item "$Repo\privacy\*.py" $Priv -Force
  Copy-Item "$Repo\pyproject.toml", "$Repo\uv.lock" $Priv -Force
  Copy-Item "$Repo\opencode.json" "$Priv\opencode.template.json" -Force
  $env:UV_PROJECT_ENVIRONMENT = $Venv
  Push-Location $Priv
  try {
    $prevEap = $ErrorActionPreference; $ErrorActionPreference = "Continue"
    & $Uv sync --managed-python --python 3.11 --frozen --no-dev
    $ErrorActionPreference = $prevEap
    Check "uv sync"
  } finally {
    Pop-Location
    Remove-Item Env:UV_PROJECT_ENVIRONMENT -ErrorAction SilentlyContinue
  }
  & $Py -Es -c "import sys; sys.path.insert(0, sys.argv[1]); import bridge, launch, df_login, doctor, spend" $Priv
  Check "bridge import check"

  if (-not $BridgeOnly) {
  Say "Installing opencode $Tag (SHA-256 verified)"
  New-Item -ItemType Directory -Force -Path $AppBin | Out-Null
  $dest = "$AppBin\opencode.exe"
  if ($Binary) {
    if (-not (Test-Path $Binary)) { throw "binary not found: $Binary" }
    Copy-Item $Binary $dest -Force
  } else {
    $current = if (Test-Path $dest) { (& $dest --version | Out-String) } else { "" }
    if ("$current" -notlike "*$Version*") {
      $arch = (Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Environment" -ErrorAction SilentlyContinue).PROCESSOR_ARCHITECTURE
      if (-not $arch) { $arch = $env:PROCESSOR_ARCHITECTURE }
      $target = if ($arch -eq "ARM64") { "windows-arm64" } else { "windows-x64" }
      if ($target -eq "windows-x64") {
        $ps = "(Add-Type -MemberDefinition `"[DllImport(\`"kernel32.dll\`")] public static extern bool IsProcessorFeaturePresent(int ProcessorFeature);`" -Name Kernel32 -Namespace Win32 -PassThru)::IsProcessorFeaturePresent(40)"
        $out = try { (& powershell -NoProfile -NonInteractive -Command $ps 2>$null) -join "" } catch { "" }
        if ($out.Trim() -ne "True") { $target = "windows-x64-baseline" }
      }
      $asset = "opencode-$target.zip"
      $baseUrl = "https://github.com/anomalyco/opencode/releases/download/$Tag"
      $tmp = Join-Path $env:TEMP ("dfcode-oc-" + [guid]::NewGuid().ToString("N"))
      New-Item -ItemType Directory -Force -Path $tmp | Out-Null
      try {
        Invoke-WebRequest -UseBasicParsing "$baseUrl/$asset" -OutFile "$tmp\$asset"
        Invoke-WebRequest -UseBasicParsing "$baseUrl/SHA256SUMS" -OutFile "$tmp\SHA256SUMS"
        $line = Get-Content "$tmp\SHA256SUMS" | Where-Object { ($_ -split "\s+")[1] -eq $asset } | Select-Object -First 1
        $expected = ($line -split "\s+")[0].ToLower()
        $actual = (Get-FileHash -Algorithm SHA256 "$tmp\$asset").Hash.ToLower()
        if (-not $expected -or $expected -ne $actual) { throw "checksum mismatch for $asset" }
        Expand-Archive -Path "$tmp\$asset" -DestinationPath "$tmp\out" -Force
        Copy-Item "$tmp\out\opencode.exe" $dest -Force
      } finally {
        Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
      }
    }
  }
  & $dest --version | Out-Null
  Check "opencode --version"
  }

  Say "Installing the dfcode command and default config"
  New-Item -ItemType Directory -Force -Path $UserBin | Out-Null
  $homeForCmd = if ($HomeDir -eq "$env:USERPROFILE\.dfcode") { "%USERPROFILE%\.dfcode" } else { $HomeDir }
  $cmd = "@echo off`r`nset `"DFCODE_HOME=$homeForCmd`"`r`n`"%DFCODE_HOME%\venv\Scripts\python.exe`" -Es `"%DFCODE_HOME%\privacy\launch.py`" %*`r`nexit /b %ERRORLEVEL%`r`n"
  Write-Text "$UserBin\dfcode.cmd" $cmd
  if ($BridgeOnly) {
    & "$UserBin\dfcode.cmd" help | Out-Null
    Check "dfcode help"
    New-Item -ItemType File -Force -Path "$HomeDir\bridge-only" | Out-Null
  } else {
    & $Py -Es -c "import sys; sys.path.insert(0, sys.argv[1]); import launch; launch.write_config(launch.saved_port())" $Priv
    Check "dfcode config"
    & "$UserBin\dfcode.cmd" --version | Out-Null
    Check "dfcode --version"
    Remove-Item "$HomeDir\bridge-only" -ErrorAction SilentlyContinue
  }

  $env:Path = "$UserBin;$env:Path"
  if (-not $NoModifyPath -and $env:DFCODE_NO_MODIFY_PATH -ne "1") {
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $parts = @($userPath -split ";" | Where-Object { $_ })
    if ($parts -notcontains $UserBin) {
      [Environment]::SetEnvironmentVariable("Path", (($parts + $UserBin) -join ";"), "User")
    }
  }

  Write-Host ""
  $who = (& "$UserBin\dfcode.cmd" login --status)
  if ($BridgeOnly) { Write-Host "  Run dfcode login, then dfcode bridge to prepare your OpenCode config." -ForegroundColor Green }
  elseif ($LASTEXITCODE -eq 0) { Write-Host "  dfcode is ready. $who." -ForegroundColor Green }
  else { Write-Host "  dfcode is ready. It asks you to log in the first time you run it." -ForegroundColor Green }
  Write-Host "`n    dfcode`n"
} finally {
  if ($lock) { $lock.Dispose() }
  Remove-Item "$HomeDir\.installing" -Force -ErrorAction SilentlyContinue
}
