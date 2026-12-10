<#
.SYNOPSIS
    启动 WSL sshd 并运行长驻 Windows TCP relay。
.PARAMETER ConfigPath
    由 Initialize-WslSshAccess 安装的无敏感信息 JSON 配置。
.PARAMETER OutputFormat
    保留的兼容参数；长驻 task 通过状态文件报告启动结果。
.OUTPUTS
    无持续 stdout；启动状态写入与 ConfigPath 同目录的 status JSON。
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ConfigPath,
    [ValidateSet('Text', 'Json')][string]$OutputFormat = 'Json'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$statusPath = [IO.Path]::ChangeExtension($ConfigPath, '.status.json')
$document = [ordered]@{
    schemaVersion = 1
    operation     = 'Relay'
    status        = 'Starting'
    exitCode      = 1
    wslIPv4       = ''
    message       = ''
}

function Write-WslSshRelayStatus {
    <#
    .SYNOPSIS
        原子写入 relay 启动状态。
    .PARAMETER Document
        schema v1 状态对象。
    .OUTPUTS
        None。
    #>
    [CmdletBinding()]
    param([Parameter(Mandatory)][System.Collections.IDictionary]$Document)

    $temporaryPath = "$statusPath.tmp"
    [IO.File]::WriteAllText($temporaryPath, ($Document | ConvertTo-Json -Compress), [Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath $temporaryPath -Destination $statusPath -Force
}

function Resolve-WslSshGuestIPv4 {
    <#
    .SYNOPSIS
        解析可从 Windows 侧直接连通的 WSL guest IPv4。
    .DESCRIPTION
        WSL 启动早期（尤其 mirrored 网络）hostname -I 会先返回 169.254.x APIPA 地址，
        网络就绪后该地址消失；长驻 relay 绑上去会让之后所有转发永久失败。因此候选地址
        排除 loopback/APIPA/wildcard，并逐个探测 guest sshd 端口，只返回真正可连的地址。
        探测不到时轮询到超时再抛错，让外层按可恢复状态重试而不是绑一个死地址。
    .PARAMETER Distribution
        已注册的 WSL 发行版名称。
    .PARAMETER GuestPort
        guest sshd 端口。
    .PARAMETER TimeoutSeconds
        等待可达地址的最长秒数。
    .OUTPUTS
        可连通的 guest IPv4 字符串。
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Distribution,
        [Parameter(Mandatory)][int]$GuestPort,
        [int]$TimeoutSeconds = 60
    )

    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    do {
        $rawAddresses = [string]((& wsl.exe -d $Distribution -- hostname -I 2>$null) -join ' ')
        $addresses = (($rawAddresses -replace [char]0, '').Trim() -split '\s+')
        $candidates = @($addresses | Where-Object {
                $_ -match '^\d{1,3}(?:\.\d{1,3}){3}$' -and
                $_ -notmatch '^(?:127\.|0\.0\.0\.0$|169\.254\.|255\.)'
            })
        foreach ($candidate in $candidates) {
            $probe = New-Object Net.Sockets.TcpClient
            try {
                $probe.Connect($candidate, $GuestPort)
                return $candidate
            }
            catch { }
            finally {
                $probe.Dispose()
            }
        }
        Start-Sleep -Seconds 2
    } while ([DateTime]::UtcNow -lt $deadline)

    throw 'cannot resolve a reachable WSL IPv4 (network not ready or sshd down)'
}

try {
    if (-not (Test-Path -LiteralPath $ConfigPath -PathType Leaf)) {
        throw "runtime config does not exist: $ConfigPath"
    }
    $config = Get-Content -LiteralPath $ConfigPath -Raw | ConvertFrom-Json
    if ([int]$config.schemaVersion -ne 1 -or [string]$config.distribution -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]+$' -or
        [string]$config.listenAddress -notmatch '^\d{1,3}(?:\.\d{1,3}){3}$' -or
        [int]$config.listenPort -lt 1 -or [int]$config.listenPort -gt 65535 -or
        [int]$config.guestPort -lt 1 -or [int]$config.guestPort -gt 65535) {
        throw 'runtime config contract is invalid'
    }

    while ($true) {
        $keepalive = $null
        try {
            # wslrelay 依赖活跃的 wsl.exe 会话；keepalive 与 TCP relay 由同一个长驻 task 承载。
            $keepalive = Start-Process -FilePath wsl.exe -ArgumentList @(
        '-d', [string]$config.distribution, '--', 'sleep', 'infinity'
    ) -WindowStyle Hidden -PassThru
    if ($keepalive.HasExited) {
        throw 'cannot start persistent WSL keepalive process'
    }
    & wsl.exe -d ([string]$config.distribution) -u root -- systemctl restart ssh 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw 'cannot restart WSL ssh.service'
    }
    $wslIPv4 = Resolve-WslSshGuestIPv4 -Distribution ([string]$config.distribution) -GuestPort ([int]$config.guestPort)

    $relaySource = @'
using System;
using System.Net;
using System.Net.Sockets;
using System.Diagnostics;
using System.Threading;
using System.Threading.Tasks;

public static class WslSshTcpRelay
{
    // guest IPv4 可能在 relay 生命周期内漂移（网络重建、WSL 重启、NAT 与 mirrored 切换）。
    // 连续多条连接都连不上目标时置位，让外层循环重新解析 guest IPv4 并重建 relay。
    private const int TargetFailureThreshold = 3;
    private static int targetFailures;
    private static volatile bool targetUnhealthy;

    public static void Run(string listenAddress, int listenPort, string targetAddress, int targetPort, int keepaliveProcessId)
    {
        targetFailures = 0;
        targetUnhealthy = false;
        var listener = new TcpListener(IPAddress.Parse(listenAddress), listenPort);
        listener.Start();
        try
        {
            while (true)
            {
                if (targetUnhealthy) throw new InvalidOperationException("relay target became unreachable; re-resolving guest IPv4");
                Process keepalive;
                try { keepalive = Process.GetProcessById(keepaliveProcessId); }
                catch { throw new InvalidOperationException("WSL keepalive process exited"); }
                if (keepalive.HasExited) throw new InvalidOperationException("WSL keepalive process exited");
                if (listener.Pending())
                {
                    var client = listener.AcceptTcpClient();
                    Task.Run(() => Handle(client, targetAddress, targetPort));
                }
                else
                {
                    Thread.Sleep(500);
                }
            }
        }
        finally { listener.Stop(); }
    }

    private static async Task Handle(TcpClient client, string targetAddress, int targetPort)
    {
        using (client)
        using (var target = new TcpClient())
        {
            try
            {
                await target.ConnectAsync(targetAddress, targetPort).ConfigureAwait(false);
                Interlocked.Exchange(ref targetFailures, 0);
                var incoming = client.GetStream();
                var outgoing = target.GetStream();
                await Task.WhenAny(Pump(incoming, outgoing), Pump(outgoing, incoming)).ConfigureAwait(false);
            }
            catch
            {
                // 单连接失败不能终止长驻 relay；连续失败说明目标 IP 已失效，标记后由 Run 重建。
                if (Interlocked.Increment(ref targetFailures) >= TargetFailureThreshold) targetUnhealthy = true;
            }
        }
    }

    private static async Task Pump(NetworkStream source, NetworkStream destination)
    {
        var buffer = new byte[32768];
        while (true)
        {
            var count = await source.ReadAsync(buffer, 0, buffer.Length).ConfigureAwait(false);
            if (count == 0) return;
            await destination.WriteAsync(buffer, 0, count).ConfigureAwait(false);
            await destination.FlushAsync().ConfigureAwait(false);
        }
    }
}
'@
            if (-not ('WslSshTcpRelay' -As [type])) {
                Add-Type -TypeDefinition $relaySource -Language CSharp
            }

            $document.status = 'Running'
            $document.exitCode = 0
            $document.wslIPv4 = $wslIPv4
            $document.message = 'persistent WSL SSH TCP relay is running'
            Write-WslSshRelayStatus -Document $document
            [WslSshTcpRelay]::Run([string]$config.listenAddress, [int]$config.listenPort, $wslIPv4, [int]$config.guestPort, [int]$keepalive.Id)
        }
        catch {
            $document.status = 'Recovering'
            $document.exitCode = 1
            $document.message = $_.Exception.Message
            Write-WslSshRelayStatus -Document $document
            if ($null -ne $keepalive -and -not $keepalive.HasExited) {
                Stop-Process -Id $keepalive.Id -Force -ErrorAction SilentlyContinue
            }
            Start-Sleep -Seconds 5
        }
    }
}
catch {
    $document.status = 'Failed'
    $document.exitCode = 1
    $document.message = $_.Exception.Message
    Write-WslSshRelayStatus -Document $document
    exit 1
}
