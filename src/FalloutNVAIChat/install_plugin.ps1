param(
    [switch]$CloseGame
)

$ErrorActionPreference = 'Stop'
$gameRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$source = Join-Path $PSScriptRoot 'build\FalloutNVAIChat.dll'
$pluginDir = Join-Path $gameRoot 'Data\NVSE\Plugins'
$destination = Join-Path $pluginDir 'FalloutNVAIChat.dll'
$legacyDuplicate = Join-Path $pluginDir 'Sentient\FalloutNVAIChat.dll'

if (-not ('SentientRestartManager.Native' -as [type])) {
    Add-Type @"
using System;
using System.Text;
using System.Runtime.InteropServices;

namespace SentientRestartManager {
    [StructLayout(LayoutKind.Sequential)]
    public struct RM_UNIQUE_PROCESS {
        public int dwProcessId;
        public System.Runtime.InteropServices.ComTypes.FILETIME ProcessStartTime;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    public struct RM_PROCESS_INFO {
        public RM_UNIQUE_PROCESS Process;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 256)] public string strAppName;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 64)] public string strServiceShortName;
        public uint ApplicationType;
        public uint AppStatus;
        public uint TSSessionId;
        [MarshalAs(UnmanagedType.Bool)] public bool bRestartable;
    }

    public static class Native {
        [DllImport("rstrtmgr.dll", CharSet = CharSet.Unicode)]
        public static extern int RmStartSession(out uint sessionHandle, int flags, StringBuilder sessionKey);
        [DllImport("rstrtmgr.dll", CharSet = CharSet.Unicode)]
        public static extern int RmRegisterResources(uint sessionHandle, uint fileCount, string[] files, uint appCount, RM_UNIQUE_PROCESS[] apps, uint serviceCount, string[] services);
        [DllImport("rstrtmgr.dll", CharSet = CharSet.Unicode)]
        public static extern int RmGetList(uint sessionHandle, out uint needed, ref uint count, [In, Out] RM_PROCESS_INFO[] infos, out uint rebootReasons);
        [DllImport("rstrtmgr.dll")]
        public static extern int RmEndSession(uint sessionHandle);
    }
}
"@
}

function Get-PluginModuleOwners {
    $owners = @()
    foreach ($process in @(Get-Process -ErrorAction SilentlyContinue)) {
        try {
            $loaded = @($process.Modules | Where-Object { $_.FileName -ieq $destination })
            if ($loaded.Count -gt 0) {
                $owners += $process
            }
        } catch {
            # Access to another process's module list can be denied; keep going.
        }
    }
    return $owners
}

function Get-RestartManagerOwners {
    $session = [uint32]0
    $key = New-Object System.Text.StringBuilder 64
    $emptyApps = New-Object 'SentientRestartManager.RM_UNIQUE_PROCESS[]' 0
    $emptyServices = New-Object 'System.String[]' 0
    $emptyInfos = New-Object 'SentientRestartManager.RM_PROCESS_INFO[]' 0
    $rc = [SentientRestartManager.Native]::RmStartSession([ref]$session, 0, $key)
    if ($rc -ne 0) {
        Write-Warning "Restart Manager could not start (code $rc)."
        return @()
    }
    try {
        $files = [string[]]@($destination)
        $rc = [SentientRestartManager.Native]::RmRegisterResources($session, 1, $files, 0, $emptyApps, 0, $emptyServices)
        if ($rc -ne 0) {
            Write-Warning "Restart Manager could not register the DLL (code $rc)."
            return @()
        }
        [uint32]$needed = 0
        [uint32]$count = 0
        [uint32]$reasons = 0
        $rc = [SentientRestartManager.Native]::RmGetList($session, [ref]$needed, [ref]$count, $emptyInfos, [ref]$reasons)
        if ($rc -ne 234 -and $rc -ne 0) {
            Write-Warning "Restart Manager could not list DLL owners (code $rc)."
            return @()
        }
        if ($needed -eq 0) { return @() }
        $infos = New-Object 'SentientRestartManager.RM_PROCESS_INFO[]' $needed
        $count = $needed
        $rc = [SentientRestartManager.Native]::RmGetList($session, [ref]$needed, [ref]$count, $infos, [ref]$reasons)
        if ($rc -ne 0) {
            Write-Warning "Restart Manager could not read DLL owners (code $rc)."
            return @()
        }
        return @($infos | Select-Object @{Name='ProcessId';Expression={$_.Process.dwProcessId}}, @{Name='AppName';Expression={$_.strAppName}}, @{Name='Service';Expression={$_.strServiceShortName}})
    } finally {
        [void][SentientRestartManager.Native]::RmEndSession($session)
    }
}

if (-not (Test-Path -LiteralPath $source)) {
    Write-Error "Built plugin not found: $source"
    exit 1
}

if ($CloseGame) {
    foreach ($name in @('FalloutNV', 'nvse_loader')) {
        $processes = @(Get-Process -Name $name -ErrorAction SilentlyContinue)
        foreach ($process in $processes) {
            try {
                if ($process.MainWindowHandle -ne 0) {
                    [void]$process.CloseMainWindow()
                }
                if (-not $process.WaitForExit(3000)) {
                    $process.Kill()
                    $process.WaitForExit(3000)
                }
            } catch {
                # The process may have exited between discovery and shutdown.
            }
        }
    }
}

$owners = @(Get-PluginModuleOwners)
foreach ($owner in $owners) {
    if ($owner.ProcessName -in @('FalloutNV', 'nvse_loader')) {
        Write-Host "Closing confirmed plugin owner: $($owner.ProcessName) [$($owner.Id)]"
        try {
            Stop-Process -Id $owner.Id -Force -ErrorAction SilentlyContinue
        } catch {
        }
    } else {
        Write-Warning "The plugin is loaded by $($owner.ProcessName) [$($owner.Id)]; leaving that unrelated process untouched."
    }
}

if ($owners.Count -gt 0) {
    Start-Sleep -Milliseconds 500
}

New-Item -ItemType Directory -Path $pluginDir -Force | Out-Null
if (Test-Path -LiteralPath $legacyDuplicate) {
    Remove-Item -LiteralPath $legacyDuplicate -Force
    Write-Host 'Removed the stray Sentient-folder copy of FalloutNVAIChat.dll.'
}
for ($attempt = 1; $attempt -le 20; $attempt++) {
    try {
        Copy-Item -LiteralPath $source -Destination $destination -Force
        Write-Host 'Installed the updated FalloutNVAIChat plugin.'
        exit 0
    } catch {
        if ($attempt -lt 20) {
            Start-Sleep -Milliseconds 500
        }
    }
}

$remaining = @(Get-PluginModuleOwners)
if ($remaining.Count -eq 0) {
    $restartOwners = @(Get-RestartManagerOwners)
    if ($restartOwners.Count -eq 0) {
        Write-Error 'The DLL is still locked, but Windows did not expose an owner.'
    } else {
        foreach ($restartOwner in $restartOwners) {
            Write-Error "The DLL is locked by $($restartOwner.AppName) [$($restartOwner.ProcessId)] service=$($restartOwner.Service)."
        }
    }
} else {
    foreach ($remainingOwner in $remaining) {
        Write-Error "The DLL is still loaded by $($remainingOwner.ProcessName) [$($remainingOwner.Id)]."
    }
}
exit 1
