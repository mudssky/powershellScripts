Set-StrictMode -Version Latest

<##
.SYNOPSIS
    判定当前运行平台。
.OUTPUTS
    System.String
    返回 windows、macos 或 linux。
#>
function Get-BrowserDebugPlatform {
    [CmdletBinding()]
    param()
    if ($IsWindows -or $env:OS -eq 'Windows_NT') { return 'windows' }
    if ($IsMacOS) { return 'macos' }
    return 'linux'
}

<##
.SYNOPSIS
    返回当前平台的路径比较语义。
.PARAMETER Platform
    可选平台覆盖，默认取当前平台。
.OUTPUTS
    System.StringComparison
    Linux 文件系统大小写敏感使用 Ordinal，其余平台使用 OrdinalIgnoreCase。
#>
function Get-BrowserDebugPathComparisonType {
    [CmdletBinding()]
    param([string]$Platform = (Get-BrowserDebugPlatform))
    if ($Platform -eq 'linux') { return [System.StringComparison]::Ordinal }
    return [System.StringComparison]::OrdinalIgnoreCase
}

<##
.SYNOPSIS
    按平台语义比较两个路径是否指向同一位置。
.PARAMETER PathA
    第一条路径。
.PARAMETER PathB
    第二条路径。
.PARAMETER Platform
    可选平台覆盖，默认取当前平台。
.OUTPUTS
    System.Boolean
    规范化后按平台大小写语义返回是否相同。
#>
function Test-BrowserDebugSamePath {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$PathA,
        [Parameter(Mandatory)][string]$PathB,
        [string]$Platform = (Get-BrowserDebugPlatform)
    )
    $normalizedA = [System.IO.Path]::GetFullPath($PathA).TrimEnd('\', '/')
    $normalizedB = [System.IO.Path]::GetFullPath($PathB).TrimEnd('\', '/')
    return $normalizedA.Equals($normalizedB, (Get-BrowserDebugPathComparisonType -Platform $Platform))
}

<##
.SYNOPSIS
    校验当前平台是否支持要执行的命令能力。
.PARAMETER Resource
    命令资源：profile 或 ssh。
.PARAMETER Action
    命令动作；list/get 在全部平台放行。
.PARAMETER Mode
    启动或快捷方式模式；lan 仅 Windows 支持。
.PARAMETER Platform
    可选平台覆盖，默认取当前平台。
.OUTPUTS
    None
    平台能力不足时抛出明确错误。
#>
function Assert-BrowserDebugCommandSupport {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][ValidateSet('profile', 'ssh')][string]$Resource,
        [string]$Action,
        [string]$Mode,
        [string]$Platform = (Get-BrowserDebugPlatform)
    )
    if ($Platform -eq 'windows') { return }
    if ($Resource -eq 'ssh') { throw 'ssh 子命令当前仅支持 Windows；macOS/Linux 可直接使用本机 ssh 命令。' }
    if ($Action -in 'list', 'get') { return }
    if ($Mode -eq 'lan') { throw "profile $Action --mode lan 当前仅支持 Windows；macOS/Linux 暂只支持 local 模式。" }
}

<##
.SYNOPSIS
    验证名称可安全用于目录和快捷方式。
.PARAMETER Name
    待验证名称。
.OUTPUTS
    System.String
    返回原始名称。
#>
function Assert-BrowserDebugName {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Name)
    if ([string]::IsNullOrWhiteSpace($Name) -or $Name.IndexOfAny([System.IO.Path]::GetInvalidFileNameChars()) -ge 0 -or $Name -in '.', '..') {
        throw "名称无效: $Name"
    }
    return $Name
}

<##
.SYNOPSIS
    验证 TCP 端口范围。
.PARAMETER Port
    待验证端口。
.OUTPUTS
    System.Int32
    返回有效端口。
#>
function Assert-BrowserDebugPort {
    [CmdletBinding()]
    param([Parameter(Mandatory)][int]$Port)
    if ($Port -lt 1 -or $Port -gt 65535) { throw "端口必须位于 1..65535: $Port" }
    return $Port
}

<##
.SYNOPSIS
    返回 macOS/Linux 下浏览器的候选可执行文件绝对路径。
.PARAMETER Browser
    浏览器类型，支持 chrome 或 edge。
.PARAMETER Platform
    可选平台覆盖，默认取当前平台。
.PARAMETER HomePath
    用户主目录，便于测试注入。
.OUTPUTS
    System.String[]
    返回按优先级排序的候选路径。
#>
function Get-BrowserDebugUnixExecutableCandidates {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][ValidateSet('chrome', 'edge')][string]$Browser,
        [Parameter(Mandatory)][string]$Platform,
        [string]$HomePath = $HOME
    )
    if ($Platform -eq 'macos') {
        $appName = if ($Browser -eq 'chrome') { 'Google Chrome' } else { 'Microsoft Edge' }
        return @(
            (Join-Path '/Applications' "$appName.app/Contents/MacOS/$appName"),
            (Join-Path (Join-Path $HomePath 'Applications') "$appName.app/Contents/MacOS/$appName")
        )
    }
    $commandNames = if ($Browser -eq 'chrome') { @('google-chrome', 'google-chrome-stable') } else { @('microsoft-edge', 'microsoft-edge-stable') }
    return @($commandNames | ForEach-Object { Join-Path '/usr/bin' $_ })
}

<##
.SYNOPSIS
    发现 Chrome 或 Edge 可执行文件。
.PARAMETER Browser
    浏览器类型，支持 chrome 或 edge。
.OUTPUTS
    System.String
    返回浏览器可执行文件绝对路径。
#>
function Resolve-BrowserDebugExecutable {
    [CmdletBinding()]
    param([Parameter(Mandatory)][ValidateSet('chrome', 'edge')][string]$Browser)

    $platform = Get-BrowserDebugPlatform
    if ($platform -eq 'windows') {
        $fileName = if ($Browser -eq 'chrome') { 'chrome.exe' } else { 'msedge.exe' }
        $relativePaths = if ($Browser -eq 'chrome') {
            @('Google\Chrome\Application\chrome.exe')
        }
        else { @('Microsoft\Edge\Application\msedge.exe') }
        $roots = @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:LOCALAPPDATA) | Where-Object { -not [string]::IsNullOrWhiteSpace($_) }
        foreach ($root in $roots) {
            foreach ($relativePath in $relativePaths) {
                $candidate = Join-Path $root $relativePath
                if (Test-Path -LiteralPath $candidate -PathType Leaf) { return [System.IO.Path]::GetFullPath($candidate) }
            }
        }
        $command = Get-Command $fileName -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($command) { return $command.Source }
        throw "未找到 $Browser 浏览器。请先安装浏览器，或确认其位于常见 Windows 安装目录。"
    }
    if ($platform -eq 'macos') {
        foreach ($candidate in (Get-BrowserDebugUnixExecutableCandidates -Browser $Browser -Platform $platform)) {
            if (Test-Path -LiteralPath $candidate -PathType Leaf) { return [System.IO.Path]::GetFullPath($candidate) }
        }
        $appName = if ($Browser -eq 'chrome') { 'Google Chrome' } else { 'Microsoft Edge' }
        throw "未找到 $Browser 浏览器。macOS 下请将 $appName.app 安装到 /Applications 或 ~/Applications。"
    }
    $commandNames = if ($Browser -eq 'chrome') { @('google-chrome', 'google-chrome-stable') } else { @('microsoft-edge', 'microsoft-edge-stable') }
    foreach ($commandName in $commandNames) {
        $command = Get-Command $commandName -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($command) { return $command.Source }
    }
    foreach ($candidate in (Get-BrowserDebugUnixExecutableCandidates -Browser $Browser -Platform $platform)) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return [System.IO.Path]::GetFullPath($candidate) }
    }
    throw "未找到 $Browser 浏览器。Linux 下请先安装 google-chrome 或 microsoft-edge，并确认其在 PATH 中。"
}

<##
.SYNOPSIS
    返回 macOS/Linux 下所选浏览器默认 User Data 路径。
.PARAMETER Browser
    浏览器类型，支持 chrome 或 edge。
.PARAMETER Platform
    可选平台覆盖，默认取当前平台。
.PARAMETER HomePath
    用户主目录，便于测试注入。
.PARAMETER ConfigRoot
    Linux XDG 配置根目录；macOS 忽略。
.OUTPUTS
    System.String
    返回默认 User Data 绝对路径。
#>
function Get-BrowserDebugUnixUserDataPath {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][ValidateSet('chrome', 'edge')][string]$Browser,
        [Parameter(Mandatory)][string]$Platform,
        [string]$HomePath = $HOME,
        [string]$ConfigRoot
    )
    if ($Platform -eq 'macos') {
        $relativePath = if ($Browser -eq 'chrome') { 'Google/Chrome' } else { 'Microsoft Edge' }
        return [System.IO.Path]::GetFullPath((Join-Path $HomePath "Library/Application Support/$relativePath"))
    }
    $configRoot = if (-not [string]::IsNullOrWhiteSpace($ConfigRoot)) { $ConfigRoot } else { Join-Path $HomePath '.config' }
    $relativePath = if ($Browser -eq 'chrome') { 'google-chrome' } else { 'microsoft-edge' }
    return [System.IO.Path]::GetFullPath((Join-Path $configRoot $relativePath))
}

<##
.SYNOPSIS
    解析所选浏览器的默认 User Data 路径。
.PARAMETER Browser
    浏览器类型，支持 chrome 或 edge。
.OUTPUTS
    System.String
    返回当前用户的默认 User Data 绝对路径。
#>
function Resolve-BrowserDebugDefaultUserDataPath {
    [CmdletBinding()]
    param([Parameter(Mandatory)][ValidateSet('chrome', 'edge')][string]$Browser)
    $platform = Get-BrowserDebugPlatform
    if ($platform -eq 'windows') {
        if ([string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) { throw '无法解析 LOCALAPPDATA，必须使用 --source-user-data-path 显式指定来源。' }
        $relativePath = if ($Browser -eq 'chrome') { 'Google\Chrome\User Data' } else { 'Microsoft\Edge\User Data' }
        return [System.IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA $relativePath))
    }
    if ($platform -eq 'macos') { return Get-BrowserDebugUnixUserDataPath -Browser $Browser -Platform $platform }
    return Get-BrowserDebugUnixUserDataPath -Browser $Browser -Platform $platform -ConfigRoot $env:XDG_CONFIG_HOME
}

<##
.SYNOPSIS
    判断候选路径是否等于或位于父路径内。
.PARAMETER Path
    待检查路径。
.PARAMETER ParentPath
    父路径。
.OUTPUTS
    System.Boolean
    返回路径是否相同或存在包含关系。
#>
function Test-BrowserDebugPathWithin {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Path,
        [Parameter(Mandatory)][string]$ParentPath,
        [string]$Platform = (Get-BrowserDebugPlatform)
    )
    $candidate = [System.IO.Path]::GetFullPath($Path).TrimEnd('\', '/')
    $parent = [System.IO.Path]::GetFullPath($ParentPath).TrimEnd('\', '/')
    $comparison = Get-BrowserDebugPathComparisonType -Platform $Platform
    if ($candidate.Equals($parent, $comparison)) { return $true }
    return $candidate.StartsWith($parent + [System.IO.Path]::DirectorySeparatorChar, $comparison)
}

<##
.SYNOPSIS
    从 Chromium 命令行读取显式 user-data-dir。
.PARAMETER CommandLine
    浏览器进程命令行。
.OUTPUTS
    System.String
    返回 user-data-dir 路径，未声明时返回空值。
#>
function Get-BrowserDebugProcessUserDataPath {
    [CmdletBinding()]
    param([string]$CommandLine)
    if ([string]::IsNullOrWhiteSpace($CommandLine)) { return $null }
    if ($CommandLine -match '(?:^|\s)--user-data-dir=(?:"(?<quoted>[^"]+)"|(?<plain>[^\s]+))') {
        $value = if ($Matches.quoted) { $Matches.quoted } else { $Matches.plain }
        return [System.IO.Path]::GetFullPath($value)
    }
    return $null
}

<##
.SYNOPSIS
    判断源 User Data 是否被对应浏览器进程使用。
.PARAMETER BrowserPath
    所选浏览器可执行文件路径。
.PARAMETER SourcePath
    待克隆 User Data 路径。
.PARAMETER DefaultSourcePath
    浏览器默认 User Data 路径。
.OUTPUTS
    System.Boolean
    返回源目录是否可能处于活动写入状态。
#>
function Test-BrowserDebugSourceInUse {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$BrowserPath,
        [Parameter(Mandatory)][string]$SourcePath,
        [Parameter(Mandatory)][string]$DefaultSourcePath
    )
    $source = [System.IO.Path]::GetFullPath($SourcePath)
    $defaultSource = [System.IO.Path]::GetFullPath($DefaultSourcePath)
    foreach ($process in @(Get-BrowserDebugChromiumProcesses)) {
        if (-not (Test-BrowserDebugProcessExecutableMatch -Process $process -ExecutablePath $BrowserPath)) { continue }
        $processUserDataPath = Get-BrowserDebugProcessUserDataPath -CommandLine ([string]$process.CommandLine)
        if ($processUserDataPath) {
            if ((Test-BrowserDebugPathWithin -Path $source -ParentPath $processUserDataPath) -or (Test-BrowserDebugPathWithin -Path $processUserDataPath -ParentPath $source)) { return $true }
            continue
        }
        if (Test-BrowserDebugSamePath -PathA $source -PathB $defaultSource) { return $true }
    }
    return $false
}

<##
.SYNOPSIS
    获取源 User Data 根目录中的 Chromium 锁文件。
.PARAMETER SourcePath
    User Data 来源目录。
.OUTPUTS
    System.IO.FileInfo[]
    返回会表明浏览器仍在运行或未正常关闭的锁文件。
#>
function Get-BrowserDebugSourceLockFiles {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$SourcePath)
    $lockNames = @('SingletonCookie', 'SingletonLock', 'SingletonSocket', 'lockfile', 'DevToolsActivePort')
    return @($lockNames | ForEach-Object {
            $candidate = Join-Path $SourcePath $_
            if (Test-Path -LiteralPath $candidate -PathType Leaf) { Get-Item -LiteralPath $candidate }
        })
}

<##
.SYNOPSIS
    执行可测试的 robocopy User Data 克隆。
.PARAMETER SourcePath
    来源 User Data 路径。
.PARAMETER DestinationPath
    临时目标路径。
.PARAMETER ExcludedFiles
    排除的锁文件和临时文件模式。
.PARAMETER ExcludedDirectories
    排除的运行时缓存与可选扩展目录名称。
.OUTPUTS
    System.Int32
    返回 robocopy 退出码，0..7 表示成功。
#>
function Invoke-BrowserDebugRobocopy {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$SourcePath,
        [Parameter(Mandatory)][string]$DestinationPath,
        [string[]]$ExcludedFiles = @(),
        [string[]]$ExcludedDirectories = @()
    )
    $arguments = @($SourcePath, $DestinationPath, '/E', '/COPY:DAT', '/DCOPY:DAT', '/R:1', '/W:1', '/XJ', '/NFL', '/NDL', '/NJH', '/NJS', '/NP')
    if ($ExcludedFiles.Count -gt 0) { $arguments += '/XF'; $arguments += $ExcludedFiles }
    if ($ExcludedDirectories.Count -gt 0) { $arguments += '/XD'; $arguments += $ExcludedDirectories }
    & robocopy.exe @arguments
    return $LASTEXITCODE
}

<##
.SYNOPSIS
    按平台执行 User Data 克隆。
.PARAMETER SourcePath
    来源 User Data 路径。
.PARAMETER DestinationPath
    临时目标路径。
.PARAMETER ExcludedFiles
    排除的锁文件和临时文件模式。
.PARAMETER ExcludedDirectories
    排除的运行时缓存与可选扩展目录名称。
.PARAMETER Platform
    可选平台覆盖，默认取当前平台。
.OUTPUTS
    System.Int32
    返回平台克隆工具退出码；0 表示成功，Windows robocopy 0..7 均视为成功。
#>
function Invoke-BrowserDebugClone {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$SourcePath,
        [Parameter(Mandatory)][string]$DestinationPath,
        [string[]]$ExcludedFiles = @(),
        [string[]]$ExcludedDirectories = @(),
        [string]$Platform = (Get-BrowserDebugPlatform)
    )
    if ($Platform -eq 'windows') {
        return Invoke-BrowserDebugRobocopy -SourcePath $SourcePath -DestinationPath $DestinationPath -ExcludedFiles $ExcludedFiles -ExcludedDirectories $ExcludedDirectories
    }
    # Unix 克隆工具没有复制期排除能力，先整体克隆再修剪，语义对齐 robocopy /XF /XD 的任意深度匹配。
    if ($Platform -eq 'macos') {
        & ditto $SourcePath $DestinationPath
        $exitCode = $LASTEXITCODE
        if ($exitCode -ne 0) { return $exitCode }
    }
    else {
        New-Item -ItemType Directory -Path $DestinationPath -Force | Out-Null
        & cp -a ($SourcePath.TrimEnd('/') + '/.') ($DestinationPath.TrimEnd('/') + '/')
        $exitCode = $LASTEXITCODE
        if ($exitCode -ne 0) { return $exitCode }
    }
    foreach ($directoryName in $ExcludedDirectories) {
        Get-ChildItem -LiteralPath $DestinationPath -Recurse -Force -Directory -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -eq $directoryName } |
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    }
    foreach ($filePattern in $ExcludedFiles) {
        Get-ChildItem -LiteralPath $DestinationPath -Recurse -Force -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -like $filePattern } |
            Remove-Item -Force -ErrorAction SilentlyContinue
    }
    return 0
}

<##
.SYNOPSIS
    将现有 Chromium User Data 安全克隆到独立调试 Profile。
.PARAMETER BrowserPath
    所选浏览器可执行文件路径。
.PARAMETER SourcePath
    User Data 来源目录。
.PARAMETER DestinationPath
    registry 管理的最终 Profile 路径。
.PARAMETER DefaultSourcePath
    所选浏览器默认 User Data 路径。
.PARAMETER WithoutExtensions
    排除扩展本体和扩展状态目录以节省空间。
.OUTPUTS
    System.Management.Automation.PSCustomObject
    返回来源、目标和扩展复制状态。
#>
function Copy-BrowserDebugUserData {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$BrowserPath,
        [Parameter(Mandatory)][string]$SourcePath,
        [Parameter(Mandatory)][string]$DestinationPath,
        [Parameter(Mandatory)][string]$DefaultSourcePath,
        [switch]$WithoutExtensions
    )
    $source = [System.IO.Path]::GetFullPath($SourcePath)
    $destination = [System.IO.Path]::GetFullPath($DestinationPath)
    if (-not (Test-Path -LiteralPath $source -PathType Container)) { throw "来源 User Data 目录不存在: $source" }
    if ((Test-BrowserDebugPathWithin -Path $destination -ParentPath $source) -or (Test-BrowserDebugPathWithin -Path $source -ParentPath $destination)) {
        throw '来源 User Data 与目标 Profile 不能相同或互相包含；目标必须是独立目录。'
    }
    if (Test-Path -LiteralPath $destination) { throw "目标 Profile 路径已存在，请使用空的新路径: $destination" }
    if (Test-BrowserDebugSourceInUse -BrowserPath $BrowserPath -SourcePath $source -DefaultSourcePath $DefaultSourcePath) {
        throw '来源浏览器仍在运行，继续复制可能产生不一致登录状态。请完全关闭浏览器后重试。'
    }
    $lockFiles = @(Get-BrowserDebugSourceLockFiles -SourcePath $source)
    if ($lockFiles.Count -gt 0) {
        throw "来源 User Data 存在 Chromium 锁文件: $($lockFiles.Name -join ', ')。请完全关闭浏览器后重试；若已关闭，请确认这些锁文件是否为异常退出残留。"
    }
    $parentDirectory = Split-Path -Parent $destination
    New-Item -ItemType Directory -Path $parentDirectory -Force | Out-Null
    $temporaryPath = Join-Path $parentDirectory (".{0}.clone.{1}" -f ([System.IO.Path]::GetFileName($destination)), [guid]::NewGuid().ToString('N'))
    $excludedFiles = @('SingletonCookie', 'SingletonLock', 'SingletonSocket', 'lockfile', 'DevToolsActivePort', 'LOCK', 'LOCK-journal', '*.tmp', '*.temp')
    $excludedDirectories = @('BrowserMetrics', 'Crashpad', 'GrShaderCache', 'GraphiteDawnCache', 'ShaderCache', 'DawnCache')
    if ($WithoutExtensions) {
        # Chromium 的扩展本体、扩展数据库与同步状态分散在多个同名目录，必须一起排除。
        $excludedDirectories += @('Extensions', 'Extension State', 'Local Extension Settings', 'Sync Extension Settings', 'Managed Extension Settings', 'Extension Rules', 'Extension Scripts', 'extensions_crx_cache')
    }
    try {
        $exitCode = Invoke-BrowserDebugClone -SourcePath $source -DestinationPath $temporaryPath -ExcludedFiles $excludedFiles -ExcludedDirectories $excludedDirectories
        $cloneSucceeded = if ((Get-BrowserDebugPlatform) -eq 'windows') { $exitCode -ge 0 -and $exitCode -le 7 } else { $exitCode -eq 0 }
        if (-not $cloneSucceeded) { throw "克隆失败，退出码: $exitCode" }
        [System.IO.Directory]::Move($temporaryPath, $destination)
    }
    catch {
        if (Test-Path -LiteralPath $temporaryPath) { Remove-Item -LiteralPath $temporaryPath -Recurse -Force -ErrorAction SilentlyContinue }
        throw
    }
    return [pscustomobject]@{ sourceUserDataPath = $source; profilePath = $destination; extensionsCopied = -not $WithoutExtensions }
}

<##
.SYNOPSIS
    判断端口是否正在监听。
.PARAMETER Port
    TCP 端口。
.PARAMETER Address
    可选目标地址，默认本机。
.OUTPUTS
    System.Boolean
    返回端口是否可建立连接。
#>
function Test-BrowserDebugPortOpen {
    [CmdletBinding()]
    param([Parameter(Mandatory)][int]$Port, [string]$Address = '127.0.0.1')
    $client = [System.Net.Sockets.TcpClient]::new()
    try {
        $task = $client.ConnectAsync($Address, $Port)
        return $task.Wait(250) -and $client.Connected
    }
    catch { return $false }
    finally { $client.Dispose() }
}

<##
.SYNOPSIS
    读取 CDP version endpoint。
.PARAMETER Port
    CDP 端口。
.PARAMETER Address
    探测地址。
.OUTPUTS
    System.Management.Automation.PSCustomObject
    返回 CDP version 对象，失败时返回空值。
#>
function Get-BrowserDebugCdpVersion {
    [CmdletBinding()]
    param([Parameter(Mandatory)][int]$Port, [string]$Address = '127.0.0.1')
    try { return Invoke-RestMethod -Uri "http://${Address}:$Port/json/version" -TimeoutSec 1 -ErrorAction Stop }
    catch { return $null }
}

<##
.SYNOPSIS
    使用 ProcessStartInfo.ArgumentList detached 启动原生命令。
.PARAMETER FilePath
    可执行文件路径。
.PARAMETER Arguments
    原生命令参数数组。
.OUTPUTS
    System.Diagnostics.Process
    返回已启动进程对象。
#>
function Start-BrowserDebugDetachedProcess {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$FilePath,
        [string[]]$Arguments = @()
    )
    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.UseShellExecute = $false
    if ((Get-BrowserDebugPlatform) -eq 'windows') {
        $startInfo.FileName = $FilePath
        foreach ($argument in $Arguments) { $startInfo.ArgumentList.Add($argument) }
        return [System.Diagnostics.Process]::Start($startInfo)
    }
    # Unix 子进程留在父进程组会随父进程退出收到 SIGHUP 并被级联关闭；
    # 经 nohup 忽略 SIGHUP 且 stdio 全部脱离控制终端，exec 保持最终 PID 与浏览器一致。
    $quotedArguments = @((ConvertTo-BrowserDebugShQuotedArgument -Value $FilePath)) + @($Arguments | ForEach-Object { ConvertTo-BrowserDebugShQuotedArgument -Value $_ })
    $startInfo.FileName = '/bin/sh'
    $startInfo.ArgumentList.Add('-c')
    $startInfo.ArgumentList.Add('exec nohup ' + ($quotedArguments -join ' ') + ' </dev/null >/dev/null 2>&1')
    return [System.Diagnostics.Process]::Start($startInfo)
}

<##
.SYNOPSIS
    解析 Unix ps 输出为进程对象。
.PARAMETER Lines
    `ps -o pid=,args=` 的原始输出行。
.OUTPUTS
    System.Object[]
    返回包含 PID 和命令行的进程对象；ExecutablePath 留空由所有权前缀匹配判定。
#>
function ConvertFrom-BrowserDebugPsProcesses {
    [CmdletBinding()]
    param([AllowEmptyCollection()][string[]]$Lines)
    $processes = foreach ($line in @($Lines)) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        # 仅保留 Chromium 家族进程，行为对齐 Windows 侧按映像名过滤。
        if ($line -notmatch '(?i)chrome|msedge|edge') { continue }
        if ($line -notmatch '^\s*(?<pid>\d+)\s+(?<arguments>.+)$') { continue }
        [pscustomobject]@{
            ProcessId      = [int]$Matches.pid
            ExecutablePath = $null
            CommandLine    = $Matches.arguments.TrimEnd()
        }
    }
    return @($processes)
}

<##
.SYNOPSIS
    获取可能由本工具启动的 Chromium 进程。
.OUTPUTS
    System.Object[]
    返回包含 PID、可执行文件和命令行的进程对象。
#>
function Get-BrowserDebugChromiumProcesses {
    [CmdletBinding()]
    param([string]$Platform = (Get-BrowserDebugPlatform))
    if ($Platform -eq 'windows') {
        return @(Get-CimInstance Win32_Process -Filter "Name='chrome.exe' OR Name='msedge.exe'" -ErrorAction SilentlyContinue)
    }
    $psArguments = if ($Platform -eq 'macos') { @('-axo', 'pid=,args=') } else { @('-e', '-o', 'pid=,args=') }
    [string[]]$output = @(& ps @psArguments 2>$null)
    return @(ConvertFrom-BrowserDebugPsProcesses -Lines $output)
}

<##
.SYNOPSIS
    判断进程是否以指定浏览器可执行文件启动。
.PARAMETER Process
    进程对象；Unix 解析对象没有 ExecutablePath，按命令行前缀判定。
.PARAMETER ExecutablePath
    期望的浏览器可执行文件路径。
.PARAMETER Platform
    可选平台覆盖，默认取当前平台。
.OUTPUTS
    System.Boolean
    返回进程可执行文件是否匹配。
#>
function Test-BrowserDebugProcessExecutableMatch {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Process,
        [Parameter(Mandatory)][string]$ExecutablePath,
        [string]$Platform = (Get-BrowserDebugPlatform)
    )
    $expected = [System.IO.Path]::GetFullPath($ExecutablePath)
    $comparison = Get-BrowserDebugPathComparisonType -Platform $Platform
    $executableProperty = $Process.PSObject.Properties['ExecutablePath']
    if ($executableProperty -and -not [string]::IsNullOrWhiteSpace([string]$executableProperty.Value)) {
        return [System.IO.Path]::GetFullPath([string]$executableProperty.Value).Equals($expected, $comparison)
    }
    # Unix ps 输出不拆分 argv[0]：应用包路径可含空格，改用整段前缀匹配判定。
    $commandLine = ([string]$Process.CommandLine).TrimStart()
    if (-not $commandLine.StartsWith($expected, $comparison)) { return $false }
    $remainder = $commandLine.Substring($expected.Length)
    return $remainder.Length -eq 0 -or $remainder[0] -eq ' ' -or $remainder[0] -eq "`t"
}

<##
.SYNOPSIS
    判断 Chromium 进程是否明确拥有目标 Profile。
.PARAMETER Process
    进程对象。
.PARAMETER Profile
    Profile 注册对象。
.OUTPUTS
    System.Boolean
    返回进程可执行文件和 user-data-dir 是否同时匹配。
#>
function Test-BrowserDebugProcessOwnership {
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Process, [Parameter(Mandatory)][object]$Profile)
    if (-not (Test-BrowserDebugProcessExecutableMatch -Process $Process -ExecutablePath ([string]$Profile.browserPath))) { return $false }
    $profilePath = [System.IO.Path]::GetFullPath([string]$Profile.profilePath).TrimEnd('\', '/')
    $escaped = [regex]::Escape($profilePath)
    return [string]$Process.CommandLine -match "(?:^|\s)--user-data-dir=(?:[`"']?$escaped[`"']?)(?:\s|$)"
}

<##
.SYNOPSIS
    从 owned Chromium 进程中解析实际 CDP 绑定参数。
.PARAMETER Processes
    已确认拥有目标 Profile 的进程集合。
.OUTPUTS
    System.Management.Automation.PSCustomObject
    返回实际主进程、CDP 端口、监听地址和模式；未找到完整绑定时返回空值。
#>
function Get-BrowserDebugRuntimeBinding {
    [CmdletBinding()]
    param([object[]]$Processes = @())
    foreach ($process in @($Processes)) {
        $commandLine = [string]$process.CommandLine
        if ($commandLine -notmatch '(?:^|\s)--remote-debugging-port=(?<port>\d+)(?:\s|$)') { continue }
        $port = [int]$Matches.port
        if ($port -lt 1 -or $port -gt 65535) { continue }
        if ($commandLine -notmatch '(?:^|\s)--remote-debugging-address=(?<address>[^\s"]+)(?:\s|$)') { continue }
        $address = [string]$Matches.address
        return [pscustomobject]@{
            process       = $process
            port          = $port
            listenAddress = $address
            mode          = if ($address -eq '127.0.0.1') { 'local' } else { 'lan' }
        }
    }
    return $null
}

<##
.SYNOPSIS
    验证 LAN 监听地址为可用的 IPv4 字面量。
.PARAMETER Address
    用户请求的 LAN 监听地址。
.OUTPUTS
    System.String
    返回规范化 IPv4 地址；拒绝回环、广播、组播和非 IPv4 输入。
#>
function Assert-BrowserDebugLanListenAddress {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Address)
    $parsed = $null
    if (-not [System.Net.IPAddress]::TryParse($Address, [ref]$parsed) -or $parsed.AddressFamily -ne [System.Net.Sockets.AddressFamily]::InterNetwork) {
        throw "LAN 监听地址必须是 IPv4 字面量: $Address"
    }
    if ([System.Net.IPAddress]::IsLoopback($parsed) -or $parsed.Equals([System.Net.IPAddress]::Broadcast) -or $parsed.GetAddressBytes()[0] -ge 224) {
        throw "LAN 监听地址不能是回环、广播或组播地址: $Address"
    }
    return $parsed.ToString()
}

<##
.SYNOPSIS
    获取 Profile 的实际运行状态。
.PARAMETER Profile
    Profile 注册对象。
.OUTPUTS
    System.Management.Automation.PSCustomObject
    返回所有权、CDP、端口和监听模式状态。
#>
function Get-BrowserDebugProfileRuntimeStatus {
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Profile)
    $owned = @(Get-BrowserDebugChromiumProcesses | Where-Object { Test-BrowserDebugProcessOwnership -Process $_ -Profile $Profile })
    $binding = Get-BrowserDebugRuntimeBinding -Processes $owned
    $actualPort = if ($binding) { [int]$binding.port } else { [int]$Profile.cdpPort }
    $listenAddress = if ($binding) { [string]$binding.listenAddress } else { $null }
    $mode = if ($binding) { [string]$binding.mode } else { $null }
    $probeAddress = if ($listenAddress -and $listenAddress -ne '0.0.0.0') { $listenAddress } else { '127.0.0.1' }
    $cdp = Get-BrowserDebugCdpVersion -Port $actualPort -Address $probeAddress
    $portOpen = Test-BrowserDebugPortOpen -Port $actualPort -Address $probeAddress
    return [pscustomobject]@{
        name          = $Profile.name
        running       = $owned.Count -gt 0
        owned         = $owned.Count -gt 0
        processId     = if ($binding) { [int]$binding.process.ProcessId } else { $null }
        processIds    = @($owned | ForEach-Object { [int]$_.ProcessId })
        portOpen      = $portOpen
        cdpAvailable  = $null -ne $cdp
        cdpPort       = $actualPort
        mode          = $mode
        listenAddress = $listenAddress
        endpoint      = "http://${probeAddress}:$actualPort"
        cdpVersion    = $cdp
    }
}

<##
.SYNOPSIS
    detached 启动浏览器并等待 CDP 可用。
.PARAMETER Profile
    Profile 注册对象。
.PARAMETER Mode
    监听模式 local 或 lan。
.PARAMETER ListenAddress
    lan 模式可选监听地址。
.PARAMETER StartupTimeoutSeconds
    等待目标 Profile 进程和 CDP 同时就绪的超时秒数。
.OUTPUTS
    System.Management.Automation.PSCustomObject
    返回拥有目标 Profile 的 PID、launcher PID、endpoint 和监听信息。
#>
function Start-BrowserDebugProfileProcess {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Profile,
        [ValidateSet('local', 'lan')][string]$Mode = 'local',
        [string]$ListenAddress,
        [ValidateRange(1, 60)][int]$StartupTimeoutSeconds = 10
    )
    $status = Get-BrowserDebugProfileRuntimeStatus -Profile $Profile
    if ($status.running) { throw "Profile 已在运行: $($Profile.name)" }
    if ($status.portOpen) { throw "CDP 端口已被未知进程占用: $($Profile.cdpPort)" }
    $address = if ($Mode -eq 'local') { '127.0.0.1' } elseif ([string]::IsNullOrWhiteSpace($ListenAddress)) { '0.0.0.0' } else { Assert-BrowserDebugLanListenAddress -Address $ListenAddress }
    $probeAddress = if ($address -eq '0.0.0.0') { '127.0.0.1' } else { $address }
    $browserArguments = @(
        "--user-data-dir=$($Profile.profilePath)",
        "--remote-debugging-port=$($Profile.cdpPort)",
        "--remote-debugging-address=$address",
        '--no-first-run',
        '--no-default-browser-check'
    )
    $process = Start-BrowserDebugDetachedProcess -FilePath ([string]$Profile.browserPath) -Arguments $browserArguments
    if ($null -eq $process) { throw '浏览器进程启动失败。' }
    $deadline = [DateTime]::UtcNow.AddSeconds($StartupTimeoutSeconds)
    $launcherExitCode = $null
    do {
        Start-Sleep -Milliseconds 200
        $version = Get-BrowserDebugCdpVersion -Port ([int]$Profile.cdpPort) -Address $probeAddress
        $ownedProcesses = @(Get-BrowserDebugChromiumProcesses | Where-Object { Test-BrowserDebugProcessOwnership -Process $_ -Profile $Profile })
        $binding = Get-BrowserDebugRuntimeBinding -Processes $ownedProcesses
        if ($null -ne $version -and $ownedProcesses.Count -gt 0 -and $binding) {
            $actualProbeAddress = if ([string]$binding.listenAddress -eq '0.0.0.0') { '127.0.0.1' } else { [string]$binding.listenAddress }
            return [pscustomobject]@{
                processId        = [int]$binding.process.ProcessId
                processIds       = @($ownedProcesses | ForEach-Object { [int]$_.ProcessId })
                launcherProcessId = $process.Id
                cdpPort          = [int]$binding.port
                mode             = [string]$binding.mode
                listenAddress    = [string]$binding.listenAddress
                endpoint         = "http://${actualProbeAddress}:$($binding.port)"
                cdpVersion       = $version
            }
        }
        if ($process.HasExited) {
            $launcherExitCode = $process.ExitCode
            # Edge 的 launcher 可正常退出 0 并由子进程接管；只有非零退出且没有任何接管证据时才快速失败。
            if ($launcherExitCode -ne 0 -and $null -eq $version -and $ownedProcesses.Count -eq 0) {
                throw "浏览器启动器异常退出，退出码: $launcherExitCode，且未发现目标 Profile 进程或 CDP。"
            }
        }
    } while ([DateTime]::UtcNow -lt $deadline)
    if ($null -ne $launcherExitCode) {
        throw "浏览器启动器已退出，退出码: $launcherExitCode，但目标 Profile 进程和 CDP 未在超时内同时就绪: http://127.0.0.1:$($Profile.cdpPort)/json/version"
    }
    throw "浏览器已启动，但目标 Profile 进程和 CDP 未在超时内同时就绪: http://127.0.0.1:$($Profile.cdpPort)/json/version"
}

<##
.SYNOPSIS
    只停止明确拥有目标 Profile 的浏览器进程。
.PARAMETER Profile
    Profile 注册对象。
.OUTPUTS
    System.Int32[]
    返回停止前确认拥有目标 Profile、并实际请求停止的进程 PID。
#>
function Stop-BrowserDebugProfileProcess {
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Profile)
    $owned = @(Get-BrowserDebugChromiumProcesses | Where-Object { Test-BrowserDebugProcessOwnership -Process $_ -Profile $Profile })
    foreach ($process in $owned) {
        try { Stop-Process -Id ([int]$process.ProcessId) -Force -ErrorAction Stop }
        catch {
            $alreadyExited = $_.CategoryInfo.Category -eq [System.Management.Automation.ErrorCategory]::ObjectNotFound -and
                $_.FullyQualifiedErrorId.StartsWith('NoProcessFoundForGivenId', [System.StringComparison]::Ordinal)
            if ($alreadyExited) { continue }
            throw
        }
    }
    return @($owned | ForEach-Object { [int]$_.ProcessId })
}

<##
.SYNOPSIS
    返回指定平台和模式的快捷方式文件名。
.PARAMETER Name
    Profile 名称。
.PARAMETER Mode
    快捷方式模式 local 或 lan。
.PARAMETER Platform
    可选平台覆盖，默认取当前平台。
.OUTPUTS
    System.String
    返回带平台扩展名的文件名。
#>
function Get-BrowserDebugShortcutFileName {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Name,
        [Parameter(Mandatory)][ValidateSet('local', 'lan')][string]$Mode,
        [string]$Platform = (Get-BrowserDebugPlatform)
    )
    $extension = switch ($Platform) {
        'windows' { '.lnk' }
        'macos' { '.command' }
        default { '.desktop' }
    }
    if ($Mode -eq 'lan') { return "$Name-LAN$extension" }
    return "$Name$extension"
}

<##
.SYNOPSIS
    按 POSIX shell 单引号规则转义参数。
.PARAMETER Value
    原始参数值。
.OUTPUTS
    System.String
    返回可安全嵌入 .command 脚本的引号参数。
#>
function ConvertTo-BrowserDebugShQuotedArgument {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Value)
    return "'" + $Value.Replace("'", "'\''") + "'"
}

<##
.SYNOPSIS
    按 freedesktop Exec 规则转义单个参数。
.PARAMETER Value
    原始参数值。
.OUTPUTS
    System.String
    返回可安全嵌入 .desktop Exec 行的参数。
#>
function ConvertTo-BrowserDebugDesktopExecArgument {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Value)
    if ($Value -match '^[a-zA-Z0-9_./:@+=-]+$') { return $Value }
    return '"' + $Value.Replace('\', '\\').Replace('"', '\"').Replace('$', '\$').Replace('`', '\`') + '"'
}

<##
.SYNOPSIS
    探测可独立运行的 pwsh 启动器路径。
.OUTPUTS
    System.String
    返回脱离当前 shell 环境仍能启动的 pwsh 绝对路径。
#>
function Test-BrowserDebugUnixExecutable {
    <#
    .SYNOPSIS
        判断候选可执行文件存在且带可执行位（仅 Unix 平台检查执行位）。

    .DESCRIPTION
        Get-Command 会把 PATH 上不可执行的文件也列为 Application 候选；
        而原生命令启动失败时 $LASTEXITCODE 不更新、stderr 重定向下 $? 也可能被吞没，
        所以在探测调用前先用文件系统事实做预检。

    .PARAMETER Path
        候选文件绝对路径。

    .OUTPUTS
        System.Boolean。可执行返回 $true。
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$Path
    )

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
    if ($IsWindows) { return $true }
    $item = Get-Item -LiteralPath $Path -Force
    $modeProperty = $item.PSObject.Properties['UnixFileMode']
    if (-not $modeProperty) { return $true }
    $unixMode = $modeProperty.Value
    $executeMask = [int]([System.IO.UnixFileMode]::UserExecute -bor
        [System.IO.UnixFileMode]::GroupExecute -bor
        [System.IO.UnixFileMode]::OtherExecute)
    return 0 -ne ([int]$unixMode -band $executeMask)
}

function Get-BrowserDebugRunnablePwshPath {
    [CmdletBinding()]
    param()

    $envCommand = $null
    $envCandidates = @(
        Get-Command env -CommandType Application -All -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty Source -Unique
    )
    foreach ($envCandidate in $envCandidates) {
        if (-not (Test-BrowserDebugUnixExecutable -Path $envCandidate)) { continue }
        try {
            # 成败只看 stdout 哨兵：$LASTEXITCODE 在启动失败时不更新，$? 可能被重定向吞没。
            $envProbe = @(
                & $envCandidate '-i' 'sh' '-c' 'echo BROWSER_DEBUG_ENV_PROBE_OK' 2>&1
            )
            if ($envProbe -contains 'BROWSER_DEBUG_ENV_PROBE_OK') {
                $envCommand = $envCandidate
                break
            }
        }
        catch { continue }
    }
    if (-not $envCommand) {
        throw '未找到可用的 env 启动器，无法验证 pwsh 是否可脱离当前 shell 环境运行。'
    }

    $candidates = @(
        Get-Command pwsh -CommandType Application -All -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty Source -Unique
    )
    foreach ($candidate in $candidates) {
        if (-not (Test-BrowserDebugUnixExecutable -Path $candidate)) { continue }
        try {
            # 父 pwsh 会向子进程注入 DOTNET_ROOT，令裸 apphost 在探测时“假可用”；
            # 用 env -i 只保留 PATH/HOME/TMPDIR，模拟桌面双击的干净环境。
            # stderr 井入捕获以免丢弃诊断；成败只看 stdout 哨兵，
            # $LASTEXITCODE 在启动失败时不更新、$? 可能被重定向吞没，都不作判断依据。
            $probeOutput = @(
                & $envCommand '-i' "PATH=$env:PATH" "HOME=$env:HOME" "TMPDIR=$env:TMPDIR" `
                    $candidate -NoProfile -Command 'Write-Output BROWSER_DEBUG_PWSH_PROBE_OK' 2>&1
            )
            if ($probeOutput -contains 'BROWSER_DEBUG_PWSH_PROBE_OK') { return $candidate }
        }
        catch { continue }
    }
    throw '未找到可独立运行的 pwsh 启动器；请确认 PATH 中的 pwsh 可用后再生成快捷方式。'
}

<##
.SYNOPSIS
    创建 Profile 桌面快捷方式。
.PARAMETER Profile
    Profile 注册对象。
.PARAMETER ShortcutDirectory
    快捷方式目录。
.PARAMETER RepoRoot
    仓库根目录。
.PARAMETER Mode
    快捷方式启动模式，支持 local 或 lan。
.PARAMETER ShortcutPath
    可选的精确输出路径，事务层使用临时文件时传入。
.OUTPUTS
    System.String
    返回快捷方式路径。
#>
function New-BrowserDebugShortcut {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Profile,
        [Parameter(Mandatory)][string]$ShortcutDirectory,
        [Parameter(Mandatory)][string]$RepoRoot,
        [ValidateSet('local', 'lan')][string]$Mode = 'local',
        [string]$ShortcutPath
    )
    New-Item -ItemType Directory -Path $ShortcutDirectory -Force | Out-Null
    $platform = Get-BrowserDebugPlatform
    $entryPath = Join-Path $RepoRoot 'bin/browser-debug.ps1'
    if (-not (Test-Path -LiteralPath $entryPath -PathType Leaf)) { $entryPath = Join-Path $RepoRoot 'scripts/pwsh/devops/browser-debug/main.ps1' }
    if ([string]::IsNullOrWhiteSpace($ShortcutPath)) {
        $ShortcutPath = Join-Path $ShortcutDirectory (Get-BrowserDebugShortcutFileName -Name $Profile.name -Mode $Mode -Platform $platform)
    }
    if ($platform -eq 'windows') {
        $modulePath = Join-Path $RepoRoot 'psutils/modules/win.psm1'
        Import-Module $modulePath -Force -ErrorAction Stop
        $pwshPath = (Get-Command pwsh.exe -ErrorAction Stop).Source
        # 入口位于 UNC（仓库在 WSL 文件系统）时受 RemoteSigned 执行策略拦截，快捷方式必须自带 Bypass 才能双击运行。
        $executionPolicyArgument = if ($entryPath.StartsWith('\\', [System.StringComparison]::Ordinal)) { '-ExecutionPolicy Bypass ' } else { '' }
        $arguments = "-NoProfile ${executionPolicyArgument}-File `"$entryPath`" profile start `"$($Profile.name)`" --mode $Mode --open-guide --yes"
        New-Shortcut -TargetPath $pwshPath -ShortcutPath $ShortcutPath -Arguments $arguments -WorkingDirectory $RepoRoot -IconLocation $Profile.browserPath
        return $ShortcutPath
    }
    $pwshPath = Get-BrowserDebugRunnablePwshPath
    if ($platform -eq 'macos') {
        $startArguments = "profile start $(ConvertTo-BrowserDebugShQuotedArgument -Value $Profile.name) --mode $Mode --open-guide --yes"
        $content = "#!/bin/sh`n# browser-debug 双击启动入口: $($Profile.name) ($Mode)`nexec $(ConvertTo-BrowserDebugShQuotedArgument -Value $pwshPath) -NoProfile -File $(ConvertTo-BrowserDebugShQuotedArgument -Value $entryPath) $startArguments`n"
        Set-Content -LiteralPath $ShortcutPath -Value $content -Encoding utf8NoBOM
        & chmod +x $ShortcutPath
        if ($LASTEXITCODE -ne 0) { throw "快捷方式添加执行权限失败: $ShortcutPath" }
        return $ShortcutPath
    }
    $execArguments = @(
        (ConvertTo-BrowserDebugDesktopExecArgument -Value $pwshPath),
        '-NoProfile',
        '-File',
        (ConvertTo-BrowserDebugDesktopExecArgument -Value $entryPath),
        'profile',
        'start',
        (ConvertTo-BrowserDebugDesktopExecArgument -Value ([string]$Profile.name)),
        '--mode',
        $Mode,
        '--open-guide',
        '--yes'
    )
    $browserProperty = $Profile.PSObject.Properties['browser']
    $iconName = if ($browserProperty -and [string]$browserProperty.Value -eq 'edge') { 'microsoft-edge' } else { 'google-chrome' }
    $content = @"
[Desktop Entry]
Type=Application
Version=1.0
Name=$($Profile.name) browser-debug
Comment=browser-debug $Mode 启动入口
Exec=$($execArguments -join ' ')
Terminal=false
Icon=$iconName
Categories=Development;
"@
    Set-Content -LiteralPath $ShortcutPath -Value $content -Encoding utf8NoBOM
    return $ShortcutPath
}

<##
.SYNOPSIS
    获取 Profile 已登记的指定模式快捷方式路径。
.PARAMETER Profile
    Profile 注册对象。
.PARAMETER Mode
    快捷方式模式 local 或 lan。
.OUTPUTS
    System.String
    返回结构化路径；旧 registry 的 local 模式回退到 shortcutPath。
#>
function Get-BrowserDebugRegisteredShortcutPath {
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Profile, [Parameter(Mandatory)][ValidateSet('local', 'lan')][string]$Mode)
    $shortcutPathsProperty = $Profile.PSObject.Properties['shortcutPaths']
    if ($shortcutPathsProperty -and $null -ne $shortcutPathsProperty.Value) {
        $modeProperty = $shortcutPathsProperty.Value.PSObject.Properties[$Mode]
        if ($modeProperty -and -not [string]::IsNullOrWhiteSpace([string]$modeProperty.Value)) { return [string]$modeProperty.Value }
        if ($shortcutPathsProperty.Value -is [System.Collections.IDictionary] -and -not [string]::IsNullOrWhiteSpace([string]$shortcutPathsProperty.Value[$Mode])) {
            return [string]$shortcutPathsProperty.Value[$Mode]
        }
    }
    if ($Mode -eq 'local') {
        $legacyProperty = $Profile.PSObject.Properties['shortcutPath']
        if ($legacyProperty -and -not [string]::IsNullOrWhiteSpace([string]$legacyProperty.Value)) { return [string]$legacyProperty.Value }
    }
    return $null
}

<##
.SYNOPSIS
    检查已登记快捷方式是否符合当前启动合同。
.PARAMETER ShortcutPath
    快捷方式绝对路径。
.PARAMETER Profile
    Profile 注册对象。
.PARAMETER Mode
    快捷方式模式 local 或 lan。
.OUTPUTS
    System.Boolean
    参数包含目标 Profile、模式、帮助页和免确认切换选项时返回 true。
#>
function Test-BrowserDebugShortcutCurrent {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$ShortcutPath,
        [Parameter(Mandatory)][object]$Profile,
        [Parameter(Mandatory)][ValidateSet('local', 'lan')][string]$Mode
    )
    if (-not (Test-Path -LiteralPath $ShortcutPath -PathType Leaf)) { return $false }
    try {
        # 不能命名为 $isWindows：与只读自动变量 $IsWindows 冲突，赋值会抛异常并被 catch 吞掉。
        $onWindows = (Get-BrowserDebugPlatform) -eq 'windows'
        if ($onWindows) {
            $arguments = [string](New-Object -ComObject WScript.Shell).CreateShortcut($ShortcutPath).Arguments
        }
        else {
            $arguments = [string](Get-Content -LiteralPath $ShortcutPath -Raw)
        }
        $profilePattern = [regex]::Escape([string]$Profile.name)
        $modePattern = [regex]::Escape($Mode)
        $baseContract = $arguments -match ('profile start\s+["'']?' + $profilePattern + '["'']?(?:\s|$)') -and
            $arguments -match ('--mode\s+' + $modePattern + '(?:\s|$)') -and
            $arguments -match '(?:^|\s)--open-guide(?:\s|$)' -and
            $arguments -match '(?:^|\s)--yes(?:\s|$)'
        if (-not $baseContract) { return $false }
        if (-not $onWindows) { return $true }
        # UNC 入口受 RemoteSigned 拦截；连续两个反斜杠只会出现在 UNC 路径中（Profile 名禁止 `\`），兼容带 FileSystem:: 前缀的旧路径。
        $referencesUncEntry = $arguments.Contains('\\')
        $hasBypass = $arguments -match '(?:^|\s)-ExecutionPolicy Bypass(?:\s|$)'
        return -not $referencesUncEntry -or $hasBypass
    }
    catch { return $false }
}

<##
.SYNOPSIS
    事务式创建或迁移单个模式的 Profile 快捷方式。
.PARAMETER Profile
    Profile 注册对象。
.PARAMETER Mode
    快捷方式模式 local 或 lan。
.PARAMETER ShortcutDirectory
    目标快捷方式目录。
.PARAMETER RepoRoot
    仓库根目录。
.PARAMETER PersistScriptBlock
    文件就绪后持久化 registry 的回调，接收最终路径。
.OUTPUTS
    System.String
    返回已登记或新创建的快捷方式路径。
#>
function Add-BrowserDebugProfileShortcut {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Profile,
        [Parameter(Mandatory)][ValidateSet('local', 'lan')][string]$Mode,
        [Parameter(Mandatory)][string]$ShortcutDirectory,
        [Parameter(Mandatory)][string]$RepoRoot,
        [Parameter(Mandatory)][scriptblock]$PersistScriptBlock
    )
    $directory = [System.IO.Path]::GetFullPath($ShortcutDirectory)
    $fileName = Get-BrowserDebugShortcutFileName -Name $Profile.name -Mode $Mode
    $finalPath = Join-Path $directory $fileName
    $registeredPath = Get-BrowserDebugRegisteredShortcutPath -Profile $Profile -Mode $Mode
    $registeredMatches = -not [string]::IsNullOrWhiteSpace($registeredPath) -and
        (Test-BrowserDebugSamePath -PathA $registeredPath -PathB $finalPath)
    $shortcutPathsProperty = $Profile.PSObject.Properties['shortcutPaths']
    $hasStructuredRegistration = $false
    if ($shortcutPathsProperty -and $null -ne $shortcutPathsProperty.Value) {
        if ($shortcutPathsProperty.Value -is [System.Collections.IDictionary]) {
            $hasStructuredRegistration = -not [string]::IsNullOrWhiteSpace([string]$shortcutPathsProperty.Value[$Mode])
        }
        else {
            $modeProperty = $shortcutPathsProperty.Value.PSObject.Properties[$Mode]
            $hasStructuredRegistration = $modeProperty -and -not [string]::IsNullOrWhiteSpace([string]$modeProperty.Value)
        }
    }
    if ($registeredMatches -and $hasStructuredRegistration -and (Test-BrowserDebugShortcutCurrent -ShortcutPath $finalPath -Profile $Profile -Mode $Mode)) { return $finalPath }
    if ((Test-Path -LiteralPath $finalPath -PathType Leaf) -and -not $registeredMatches) { throw "目标快捷方式已存在但未由该 Profile 登记: $finalPath" }

    New-Item -ItemType Directory -Path $directory -Force | Out-Null
    $transactionId = [guid]::NewGuid().ToString('N')
    $temporaryPath = Join-Path $directory (".$fileName.$transactionId.tmp.lnk")
    $backupPath = $null
    $promoted = $false
    try {
        New-BrowserDebugShortcut -Profile $Profile -ShortcutDirectory $directory -RepoRoot $RepoRoot -Mode $Mode -ShortcutPath $temporaryPath | Out-Null
        if (-not [string]::IsNullOrWhiteSpace($registeredPath) -and (Test-Path -LiteralPath $registeredPath -PathType Leaf)) {
            $backupPath = "$registeredPath.$transactionId.bak"
            Move-Item -LiteralPath $registeredPath -Destination $backupPath -ErrorAction Stop
        }
        Move-Item -LiteralPath $temporaryPath -Destination $finalPath -ErrorAction Stop
        $promoted = $true
        & $PersistScriptBlock $finalPath | Out-Null
        # registry 已提交后，历史备份清理失败不应把文件回滚到旧路径造成状态不一致。
        if ($backupPath -and (Test-Path -LiteralPath $backupPath)) { Remove-Item -LiteralPath $backupPath -Force -ErrorAction SilentlyContinue }
        return $finalPath
    }
    catch {
        $transactionError = $_
        if ($promoted -and (Test-Path -LiteralPath $finalPath)) { Remove-Item -LiteralPath $finalPath -Force -ErrorAction SilentlyContinue }
        if ($backupPath -and (Test-Path -LiteralPath $backupPath)) { Move-Item -LiteralPath $backupPath -Destination $registeredPath -Force -ErrorAction SilentlyContinue }
        if (Test-Path -LiteralPath $temporaryPath) { Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction SilentlyContinue }
        throw $transactionError
    }
}

<##
.SYNOPSIS
    判断 IPv4 字符串是否落在 Tailscale CGNAT 网段。
.PARAMETER Value
    待校验的 IPv4 字符串。
.OUTPUTS
    System.Boolean
    返回该地址是否属于 100.64.0.0/10（100.64.0.0-100.127.255.255）。
#>
function Test-BrowserDebugCgnatIpv4 {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$Value)
    if ($Value -notmatch '^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$') { return $false }
    foreach ($octetText in @($Matches[1], $Matches[2], $Matches[3], $Matches[4])) {
        if ([int]$octetText -gt 255) { return $false }
    }
    $secondOctet = [int]$Matches[2]
    return ([int]$Matches[1] -eq 100) -and ($secondOctet -ge 64) -and ($secondOctet -le 127)
}

<##
.SYNOPSIS
    运行 tailscale status --json 并返回标准输出。
.PARAMETER ExecutablePath
    tailscale 可执行文件绝对路径。
.OUTPUTS
    System.String
    返回 JSON 文本；不可执行、非零退出或 3 秒超时返回 $null。
#>
function Invoke-BrowserDebugTailscaleStatus {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string]$ExecutablePath)
    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = $ExecutablePath
    $startInfo.Arguments = 'status --json'
    $startInfo.UseShellExecute = $false
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.CreateNoWindow = $true
    $process = [System.Diagnostics.Process]::Start($startInfo)
    if (-not $process) { return $null }
    # 先异步读满 stdout，避免管道缓冲写满导致子进程阻塞到超时。
    $outputTask = $process.StandardOutput.ReadToEndAsync()
    if (-not $process.WaitForExit(3000)) {
        $process.Kill()
        return $null
    }
    if ($process.ExitCode -ne 0) { return $null }
    return $outputTask.GetAwaiter().GetResult()
}

<##
.SYNOPSIS
    只读探测本机 Tailscale 地址信息。
.PARAMETER StatusInvoker
    测试注入点：接收返回 `tailscale status --json` JSON 文本的脚本块；提供后跳过可执行文件定位与进程执行。
.OUTPUTS
    System.Management.Automation.PSCustomObject
    返回 ipv4、magicDnsName、hostName；tailscale 缺失、未登录、超时或解析失败返回 $null。
#>
function Resolve-BrowserDebugTailscaleAddress {
    [CmdletBinding()]
    param([scriptblock]$StatusInvoker)

    try {
        $statusJson = $null
        if ($StatusInvoker) {
            # 脚本块可能按行输出，合并为单字符串后再解析。
            $statusJson = @(& $StatusInvoker) -join "`n"
        }
        else {
            $command = Get-Command tailscale.exe, tailscale -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
            if (-not $command) { return $null }
            $statusJson = Invoke-BrowserDebugTailscaleStatus -ExecutablePath $command.Source
        }
        if ([string]::IsNullOrWhiteSpace([string]$statusJson)) { return $null }
        $parsed = ([string]$statusJson) | ConvertFrom-Json
        $selfProperty = $parsed.PSObject.Properties['Self']
        if (-not $selfProperty) { return $null }
        $self = $selfProperty.Value
        $ipv4 = $null
        $ipsProperty = $self.PSObject.Properties['TailscaleIPs']
        if ($ipsProperty) {
            foreach ($candidate in @($ipsProperty.Value)) {
                if (Test-BrowserDebugCgnatIpv4 -Value ([string]$candidate)) { $ipv4 = [string]$candidate; break }
            }
        }
        if (-not $ipv4) { return $null }
        $magicDnsName = $null
        $dnsNameProperty = $self.PSObject.Properties['DNSName']
        if ($dnsNameProperty) {
            $candidate = ([string]$dnsNameProperty.Value).Trim().TrimEnd('.')
            if ($candidate) { $magicDnsName = $candidate }
        }
        $hostName = $null
        $hostNameProperty = $self.PSObject.Properties['HostName']
        if ($hostNameProperty) { $hostName = ([string]$hostNameProperty.Value).Trim() }
        if ($hostName -and $hostName -notmatch '^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?$') { $hostName = $null }
        # 原始 HostName 缺失或含非法字符（如中文设备名）时，一律回退 MagicDNS 域名首段。
        if (-not $hostName -and $magicDnsName) { $hostName = $magicDnsName.Split('.')[0] }
        return [pscustomobject]@{
            ipv4         = $ipv4
            magicDnsName = $magicDnsName
            hostName     = if ($hostName) { $hostName } else { $null }
        }
    }
    catch {
        return $null
    }
}

<##
.SYNOPSIS
    构造启动帮助页使用的不可变快照。
.PARAMETER Profile
    Profile 注册对象。
.PARAMETER StartResult
    本次启动或复用的实际运行结果。
.PARAMETER Registry
    当前 registry，用于解析关联 SSH 配置。
.OUTPUTS
    System.Management.Automation.PSCustomObject
    返回不包含浏览器敏感数据的帮助页快照。
#>
function New-BrowserDebugGuideSnapshot {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][object]$Profile,
        [Parameter(Mandatory)][object]$StartResult,
        [Parameter(Mandatory)][object]$Registry
    )
    $actualPort = if ($StartResult.PSObject.Properties['cdpPort']) { [int]$StartResult.cdpPort } else { [int]$Profile.cdpPort }
    $endpoint = "http://127.0.0.1:$actualPort"
    $snapshotProfile = $Profile.PSObject.Copy()
    $snapshotProfile.cdpPort = $actualPort
    $sshInfo = @(
        $Registry.sshConfigurations |
            Where-Object { [string]$_.profile -eq [string]$Profile.name } |
            ForEach-Object { New-BrowserDebugSshInfo -Configuration $_ -Profile $snapshotProfile }
    )
    $cdpBrowser = if ($StartResult.cdpVersion -and $StartResult.cdpVersion.PSObject.Properties['Browser']) { [string]$StartResult.cdpVersion.Browser } else { $null }
    $localPrompt = "请连接现有浏览器，不要创建新的浏览器实例。先确认 $endpoint/json/version 可访问，然后执行 ``playwright-cli attach --cdp=$endpoint``。"
    # Chrome/Edge 在三平台都只把 CDP 绑定到回环，远程设备必须经 Tailscale Serve 或 ssh -L 接入，
    # 因此远程方案快照不区分 local/lan，Local 页面同样渲染 Tailnet 地址。
    $tailscaleAddress = Resolve-BrowserDebugTailscaleAddress
    $tailscaleHost = if ($tailscaleAddress) { $tailscaleAddress.ipv4 } else { '<本机 MagicDNS 或 Tailscale IP>' }
    $tailscaleEndpoint = "http://${tailscaleHost}:$actualPort"
    $tailscale = [pscustomobject]@{
        enableCommand     = "tailscale serve --bg --yes --tcp=$actualPort tcp://127.0.0.1:$actualPort"
        statusCommand     = 'tailscale serve status'
        disableCommand    = "tailscale serve --tcp=$actualPort off"
        endpoint          = $tailscaleEndpoint
        hostnameEndpoint  = if ($tailscaleAddress -and $tailscaleAddress.hostName) { "http://$($tailscaleAddress.hostName):$actualPort" } else { $null }
        aliasEndpoint     = if ($tailscaleAddress -and $tailscaleAddress.magicDnsName) { "http://$($tailscaleAddress.magicDnsName):$actualPort" } else { $null }
        detected          = [bool]$tailscaleAddress
        probeUrl          = "$tailscaleEndpoint/json/version"
        playwrightCommand = "playwright-cli attach --cdp=$tailscaleEndpoint"
        agentPrompt       = "请通过 Tailnet 连接现有浏览器，不要创建新的浏览器实例。先确认 $tailscaleEndpoint/json/version 可访问，然后执行 ``playwright-cli attach --cdp=$tailscaleEndpoint``；访问权限受 Tailscale ACL/Grants 控制。"
    }
    $sshCommand = "ssh -N -o ExitOnForwardFailure=yes -L ${actualPort}:127.0.0.1:$actualPort <本机用户>@<本机主机>"
    $sshLocalForward = [pscustomobject]@{
        sshCommand        = $sshCommand
        endpoint          = $endpoint
        probeUrl          = "$endpoint/json/version"
        playwrightCommand = "playwright-cli attach --cdp=$endpoint"
        agentPrompt       = "请在远端设备执行 ``$sshCommand``，然后连接现有浏览器，不要创建新的浏览器实例。先确认 $endpoint/json/version 可访问，再执行 ``playwright-cli attach --cdp=$endpoint``。"
    }
    return [pscustomobject]@{
        generatedAt        = (Get-Date).ToString('o')
        name               = [string]$Profile.name
        browser            = [string]$Profile.browser
        profilePath        = [string]$Profile.profilePath
        cdpPort            = $actualPort
        mode               = [string]$StartResult.mode
        listenAddress      = [string]$StartResult.listenAddress
        nativeLanReachable = $false
        endpoint           = $endpoint
        probeUrl           = "$endpoint/json/version"
        playwrightCommand  = "playwright-cli attach --cdp=$endpoint"
        cdpVersion         = $cdpBrowser
        tailscale          = $tailscale
        sshLocalForward    = $sshLocalForward
        sshConfigurations  = $sshInfo
        agentPrompt        = $localPrompt
    }
}

<##
.SYNOPSIS
    将帮助页快照渲染为静态 HTML。
.PARAMETER Snapshot
    启动帮助页快照。
.OUTPUTS
    System.String
    返回已对全部动态内容进行 HTML 编码的页面文本。
#>
function ConvertTo-BrowserDebugGuideHtml {
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Snapshot)
    $templatePath = Join-Path $PSScriptRoot 'browser-debug-guide.template.html'
    if (-not (Test-Path -LiteralPath $templatePath -PathType Leaf)) { throw "browser-debug 指南模板不存在: $templatePath" }
    $template = Get-Content -LiteralPath $templatePath -Raw -Encoding utf8
    # 额外编码 @，防止动态值在模板替换阶段伪造占位符。
    $encode = { param([object]$Value) ([System.Net.WebUtility]::HtmlEncode([string]$Value)).Replace('@', '&#64;') }
    $copyField = {
        param([string]$Label, [string]$Value, [string]$Tone = 'default')
        $encodedLabel = & $encode $Label
        $encodedValue = & $encode $Value
        return @"
<div class="command-field command-$Tone">
<div class="command-label">$encodedLabel</div>
<div class="copy-field"><code>$encodedValue</code><button class="copy-button" type="button" data-copy="$encodedValue" title="复制 $encodedLabel" aria-label="复制 $encodedLabel"><svg aria-hidden="true"><use href="#icon-copy"></use></svg></button></div>
</div>
"@
    }
    $sshRows = [System.Collections.Generic.List[string]]::new()
    foreach ($ssh in @($Snapshot.sshConfigurations)) {
        $sshName = & $encode $ssh.name
        $sshFields = [System.Collections.Generic.List[string]]::new()
        $sshFields.Add((& $copyField 'SSH 命令' ([string]$ssh.sshCommand) 'ssh'))
        foreach ($field in @(@('endpoint', 'CDP endpoint', 'connect'), @('probeUrl', '探测地址', 'default'), @('playwrightCommand', 'Playwright attach', 'default'))) {
            $property = $ssh.PSObject.Properties[$field[0]]
            if ($property -and -not [string]::IsNullOrWhiteSpace([string]$property.Value)) { $sshFields.Add((& $copyField $field[1] ([string]$property.Value) $field[2])) }
        }
        $sshRows.Add("<article class=`"connection-item`"><div class=`"connection-heading`"><span class=`"connection-address`">$sshName</span><span class=`"semantic-tag tag-ssh`">SSH</span></div>$($sshFields -join [Environment]::NewLine)</article>")
    }
    $promptRows = [System.Collections.Generic.List[string]]::new()
    $promptRows.Add((& $copyField '本机 Agent Prompt' ([string]$Snapshot.agentPrompt) 'prompt'))
    # 旧快照对象可能没有远程方案字段（StrictMode 下禁止直接访问不存在属性），统一走存在性探测。
    $tailscaleProperty = $Snapshot.PSObject.Properties['tailscale']
    $sshForwardProperty = $Snapshot.PSObject.Properties['sshLocalForward']
    $hasRemotePlans = $tailscaleProperty -and $null -ne $tailscaleProperty.Value -and $sshForwardProperty -and $null -ne $sshForwardProperty.Value
    if ($hasRemotePlans) {
        $promptRows.Add((& $copyField 'Tailscale Serve Agent Prompt' ([string]$Snapshot.tailscale.agentPrompt) 'prompt'))
        $promptRows.Add((& $copyField 'SSH local forward Agent Prompt' ([string]$Snapshot.sshLocalForward.agentPrompt) 'prompt'))
    }
    foreach ($ssh in @($Snapshot.sshConfigurations)) { $promptRows.Add((& $copyField "SSH $($ssh.name)" ([string]$ssh.agentPrompt) 'prompt')) }
    $modeLabel = if ([string]$Snapshot.mode -eq 'lan') { 'LAN 调试' } else { '本机调试' }
    $statusGrid = "<div class=`"status-item`"><span class=`"status-label`">运行模式</span><span class=`"status-value`">$(& $encode $modeLabel)</span></div><div class=`"status-item`"><span class=`"status-label`">CDP 端口</span><span class=`"status-value`">$(& $encode $Snapshot.cdpPort)</span></div><div class=`"status-item`"><span class=`"status-label`">浏览器版本</span><span class=`"status-value`">$(& $encode $Snapshot.cdpVersion)</span></div><div class=`"status-item`"><span class=`"status-label`">快照时间</span><span class=`"status-value`">$(& $encode $Snapshot.generatedAt)</span></div>"
    $localSection = "<section class=`"tool-panel quick-connect`"><div class=`"panel-heading`"><div><span class=`"section-kicker`">快速连接</span><h2>本机 CDP</h2></div><span class=`"semantic-tag tag-connect`">Ready</span></div>$(& $copyField 'CDP endpoint' ([string]$Snapshot.endpoint) 'connect')$(& $copyField '探测地址' ([string]$Snapshot.probeUrl))$(& $copyField 'Playwright attach' ([string]$Snapshot.playwrightCommand))</section>"
    $metadataSection = "<aside class=`"tool-panel metadata-panel`"><div class=`"panel-heading`"><div><span class=`"section-kicker`">运行上下文</span><h2>Profile metadata</h2></div></div><dl class=`"metadata-grid`"><div class=`"meta-row`"><dt class=`"meta-label`">Profile 路径</dt><dd class=`"meta-value`">$(& $encode $Snapshot.profilePath)</dd></div><div class=`"meta-row`"><dt class=`"meta-label`">浏览器</dt><dd class=`"meta-value`">$(& $encode $Snapshot.browser)</dd></div><div class=`"meta-row`"><dt class=`"meta-label`">请求监听地址</dt><dd class=`"meta-value`">$(& $encode $Snapshot.listenAddress)</dd></div><div class=`"meta-row`"><dt class=`"meta-label`">请求模式</dt><dd class=`"meta-value`">$(& $encode $Snapshot.mode)</dd></div></dl></aside>"
    $remoteGuidance = ''
    if ($hasRemotePlans) {
        $tailscaleDetectedProperty = $Snapshot.tailscale.PSObject.Properties['detected']
        $tailscaleDetected = $tailscaleDetectedProperty -and [bool]$tailscaleDetectedProperty.Value
        $tailscaleAliasFields = ''
        foreach ($aliasField in @(@('hostnameEndpoint', '主机名别名 endpoint'), @('aliasEndpoint', 'MagicDNS 别名 endpoint'))) {
            $aliasProperty = $Snapshot.tailscale.PSObject.Properties[$aliasField[0]]
            if ($aliasProperty -and -not [string]::IsNullOrWhiteSpace([string]$aliasProperty.Value)) {
                $tailscaleAliasFields += $(& $copyField $aliasField[1] ([string]$aliasProperty.Value) 'connect')
            }
        }
        $lanNote = '只在 Tailnet 内提供访问，权限仍受 Tailscale ACL/Grants 控制；关闭示例只关闭当前 CDP TCP 端口。'
        if (-not $tailscaleDetected) { $lanNote += '未在本机检测到可用的 Tailscale（未安装或未登录），endpoint 为占位符，请自行替换。' }
        $directNotice = if ([string]$Snapshot.mode -eq 'lan') { '当前 Windows Chrome/Edge 实际只监听 127.0.0.1；LAN 模式与请求监听地址不代表存在真实 LAN listener。请选择 Tailscale Serve 或 ssh -L。' } else { '当前 Chrome/Edge 的 CDP 实际只监听 127.0.0.1，其他设备无法直接访问本机端口。请选择 Tailscale Serve 或 ssh -L。' }
        $remoteGuidance = "<aside class=`"risk-notice unavailable`" role=`"note`"><div class=`"risk-icon`" aria-hidden=`"true`">!</div><div><strong>远程 CDP 直连当前不生效</strong><p>$directNotice</p></div></aside><div class=`"scenario-stack`"><section class=`"scenario-section lan-section`"><div class=`"section-heading`"><div><span class=`"section-kicker`">推荐 · 多设备共享</span><h2>Tailscale Serve</h2></div><span class=`"semantic-tag tag-lan`">Tailnet</span></div><p class=`"connection-note`">$lanNote</p>$(& $copyField '启用 TCP forwarder' ([string]$Snapshot.tailscale.enableCommand) 'ssh')$(& $copyField '查看 Serve 状态' ([string]$Snapshot.tailscale.statusCommand))$(& $copyField '关闭当前 CDP 端口' ([string]$Snapshot.tailscale.disableCommand))$(& $copyField 'Tailnet endpoint' ([string]$Snapshot.tailscale.endpoint) 'connect')$tailscaleAliasFields$(& $copyField '探测地址' ([string]$Snapshot.tailscale.probeUrl))$(& $copyField 'Playwright attach' ([string]$Snapshot.tailscale.playwrightCommand))</section><section class=`"scenario-section ssh-section`"><div class=`"section-heading`"><div><span class=`"section-kicker`">单设备 · 临时连接</span><h2>SSH local forward</h2></div><span class=`"semantic-tag tag-ssh`">远端执行</span></div>$(& $copyField 'ssh -L 命令' ([string]$Snapshot.sshLocalForward.sshCommand) 'ssh')$(& $copyField '远端本地 endpoint' ([string]$Snapshot.sshLocalForward.endpoint) 'connect')$(& $copyField '探测地址' ([string]$Snapshot.sshLocalForward.probeUrl))$(& $copyField 'Playwright attach' ([string]$Snapshot.sshLocalForward.playwrightCommand))</section></div>"
    }
    $registeredSshSection = if ($sshRows.Count -gt 0) { "<section class=`"scenario-section registered-ssh-section`"><div class=`"section-heading`"><div><span class=`"section-kicker`">已登记高级配置</span><h2>SSH configurations</h2></div><span class=`"section-count`">$($sshRows.Count) 个配置</span></div><div class=`"connection-list`">$($sshRows -join [Environment]::NewLine)</div></section>" } else { '' }
    $agentSection = "<section class=`"scenario-section agent-section`"><div class=`"section-heading`"><div><span class=`"section-kicker`">Agent 交接</span><h2>Agent Prompts</h2></div></div><div class=`"connection-list`">$($promptRows -join [Environment]::NewLine)</div></section>"
    $replacements = [ordered]@{
        '@@BROWSER_DEBUG_PAGE_TITLE@@'             = "browser-debug - $(& $encode $Snapshot.name)"
        '@@BROWSER_DEBUG_PROFILE_NAME@@'           = & $encode $Snapshot.name
        '@@BROWSER_DEBUG_BROWSER@@'                = & $encode $Snapshot.browser
        '@@BROWSER_DEBUG_STATUS_GRID@@'            = $statusGrid
        '@@BROWSER_DEBUG_LOCAL_SECTION@@'          = $localSection
        '@@BROWSER_DEBUG_METADATA_SECTION@@'       = $metadataSection
        '@@BROWSER_DEBUG_REMOTE_GUIDANCE@@'        = $remoteGuidance
        '@@BROWSER_DEBUG_REGISTERED_SSH_SECTION@@' = $registeredSshSection
        '@@BROWSER_DEBUG_AGENT_SECTION@@'          = $agentSection
    }
    foreach ($token in $replacements.Keys) {
        $count = ([regex]::Matches($template, [regex]::Escape($token))).Count
        if ($count -ne 1) { throw "browser-debug 指南模板占位符必须且只能出现一次: $token (实际 $count)" }
    }
    $declaredPattern = ($replacements.Keys | ForEach-Object { [regex]::Escape($_) }) -join '|'
    $template = [regex]::Replace(
        $template,
        $declaredPattern,
        [System.Text.RegularExpressions.MatchEvaluator]{ param($match) [string]$replacements[$match.Value] }
    )
    $remaining = [regex]::Match($template, '@@BROWSER_DEBUG_[A-Z0-9_]+@@')
    if ($remaining.Success) { throw "browser-debug 指南模板存在未解析占位符: $($remaining.Value)" }
    return $template
}

<##
.SYNOPSIS
    原子写入模式专属帮助页。
.PARAMETER Snapshot
    启动帮助页快照。
.PARAMETER RegistryPath
    registry 路径，用于确定 guides 同级目录。
.OUTPUTS
    System.String
    返回生成的 HTML 绝对路径。
#>
function Write-BrowserDebugGuide {
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Snapshot, [Parameter(Mandatory)][string]$RegistryPath)
    Assert-BrowserDebugName -Name ([string]$Snapshot.name) | Out-Null
    if ([string]$Snapshot.mode -notin 'local', 'lan') { throw "帮助页模式无效: $($Snapshot.mode)" }
    $guideDirectory = Join-Path (Split-Path -Parent $RegistryPath) 'guides'
    New-Item -ItemType Directory -Path $guideDirectory -Force | Out-Null
    $guidePath = Join-Path $guideDirectory "$($Snapshot.name)-$($Snapshot.mode).html"
    $temporaryPath = Join-Path $guideDirectory (".{0}.{1}.tmp" -f ([System.IO.Path]::GetFileName($guidePath)), [guid]::NewGuid().ToString('N'))
    try {
        ConvertTo-BrowserDebugGuideHtml -Snapshot $Snapshot | Set-Content -LiteralPath $temporaryPath -Encoding utf8NoBOM
        [System.IO.File]::Move($temporaryPath, $guidePath, $true)
    }
    catch {
        if (Test-Path -LiteralPath $temporaryPath) { Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction SilentlyContinue }
        throw
    }
    return $guidePath
}

<##
.SYNOPSIS
    使用目标浏览器和同一 User Data 打开静态帮助页。
.PARAMETER Profile
    Profile 注册对象。
.PARAMETER GuidePath
    已生成的 HTML 路径。
.OUTPUTS
    System.Diagnostics.Process
    返回浏览器启动器进程对象。
#>
function Open-BrowserDebugGuide {
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Profile, [Parameter(Mandatory)][string]$GuidePath)
    $guideUri = [System.Uri]::new([System.IO.Path]::GetFullPath($GuidePath)).AbsoluteUri
    $process = Start-BrowserDebugDetachedProcess -FilePath ([string]$Profile.browserPath) -Arguments @("--user-data-dir=$($Profile.profilePath)", $guideUri)
    if ($null -eq $process) { throw '浏览器未返回可用的帮助页启动进程。' }
    return $process
}

<##
.SYNOPSIS
    构造 SSH 转发与 Agent 交接对象。
.PARAMETER Configuration
    SSH 配置对象。
.PARAMETER Profile
    关联 Profile 对象。
.OUTPUTS
    System.Management.Automation.PSCustomObject
    返回 SSH 参数、endpoint、Playwright 命令与中文 Prompt。
#>
function New-BrowserDebugSshInfo {
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Configuration, [Parameter(Mandatory)][object]$Profile)
    $forward = if ($Configuration.direction -eq 'local-forward') {
        "-L $($Configuration.agentPort):127.0.0.1:$($Profile.cdpPort)"
    }
    else { "-R $($Configuration.agentPort):127.0.0.1:$($Profile.cdpPort)" }
    $arguments = @('-4', '-N', '-o', 'ExitOnForwardFailure=yes')
    if ($Configuration.verboseLogging) { $arguments += '-vv' }
    if (-not [string]::IsNullOrWhiteSpace([string]$Configuration.sshConfigPath)) { $arguments += @('-F', [string]$Configuration.sshConfigPath) }
    $arguments += @($forward.Split(' ', 2)[0], $forward.Split(' ', 2)[1], [string]$Configuration.target)
    $sshCommand = 'ssh ' + (($arguments | ForEach-Object { if ($_ -match '\s') { '"' + $_.Replace('"', '\"') + '"' } else { $_ } }) -join ' ')
    $endpoint = "http://127.0.0.1:$($Configuration.agentPort)"
    $attachCommand = "playwright-cli attach --cdp=$endpoint"
    $prompt = "请连接现有浏览器，不要创建新的浏览器实例。先确认 $endpoint/json/version 可访问，然后执行 ``$attachCommand``；失败时检查 SSH 隧道和 browser-debug profile status $($Profile.name)。"
    return [pscustomobject]@{
        name              = $Configuration.name
        direction         = $Configuration.direction
        profile           = $Profile.name
        cdpPort           = [int]$Profile.cdpPort
        agentPort         = [int]$Configuration.agentPort
        endpoint          = $endpoint
        sshArguments      = $arguments
        sshCommand        = $sshCommand
        playwrightCommand = $attachCommand
        probeUrl          = "$endpoint/json/version"
        agentPrompt       = $prompt
    }
}

<##
.SYNOPSIS
    获取 SSH 进程信息。
.PARAMETER ProcessId
    SSH 进程 PID。
.OUTPUTS
    System.Management.Automation.PSCustomObject
    返回 Win32_Process 对象，不存在时为空。
#>
function Get-BrowserDebugSshProcess {
    [CmdletBinding()]
    param([int]$ProcessId)
    if ($ProcessId -le 0 -or -not ($IsWindows -or $env:OS -eq 'Windows_NT')) { return $null }
    return Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId AND Name='ssh.exe'" -ErrorAction SilentlyContinue
}

<##
.SYNOPSIS
    验证 SSH 进程仍属于目标转发配置。
.PARAMETER Process
    Win32_Process 对象。
.PARAMETER Info
    SSH 交接对象。
.OUTPUTS
    System.Boolean
    返回完整转发参数和 target 是否匹配。
#>
function Test-BrowserDebugSshProcessOwnership {
    [CmdletBinding()]
    param([object]$Process, [Parameter(Mandatory)][object]$Info)
    if ($null -eq $Process) { return $false }
    $commandLine = [string]$Process.CommandLine
    foreach ($argument in @($Info.sshArguments)) {
        $escapedArgument = [regex]::Escape([string]$argument)
        if ($commandLine -notmatch "(?:^|\s)(?:`"$escapedArgument`"|$escapedArgument)(?=\s|$)") { return $false }
    }
    return $true
}

<##
.SYNOPSIS
    detached 启动 reverse-forward SSH。
.PARAMETER Info
    SSH 交接对象。
.OUTPUTS
    System.Int32
    返回 SSH PID。
#>
function Start-BrowserDebugSshProcess {
    [CmdletBinding()]
    param([Parameter(Mandatory)][object]$Info)
    if ($Info.direction -ne 'reverse-forward') { throw 'local-forward 必须在远端 Agent 主机执行，Windows CLI 只生成命令。' }
    $sshPath = (Get-Command ssh.exe -ErrorAction Stop).Source
    $process = Start-BrowserDebugDetachedProcess -FilePath $sshPath -Arguments @($Info.sshArguments)
    if ($null -eq $process) { throw 'SSH 进程启动失败。' }
    Start-Sleep -Milliseconds 300
    if ($process.HasExited) { throw "SSH 启动后立即退出，退出码: $($process.ExitCode)" }
    return $process.Id
}
