<#
.SYNOPSIS
    N2-Unleasher External BL2 Recovery & Backup Tool for Windows (ODROID-N2 / N2+).

.DESCRIPTION
    Reads or restores the 64 KB Amlogic G12B BL2 stage (sectors 1..128, byte offset 512)
    on a removable microSD card without ever touching Sector 0 (MBR partition table).
    Uses dynamic acs__ / ddrs_ / cfg. slot parsing so it works on both ODROID-N2 and N2+.

.PARAMETER VerifyOnly
    Validates the BL2 backup file and lists eligible removable drives without writing.

.PARAMETER BackupOnly
    Reads sectors 1..128 from the selected removable microSD card and saves a verified
    64 KB copy to a user-chosen path (defaults to bl2.backup.bin beside this script).

.PARAMETER Bl2Path
    Optional path to a 64 KB BL2 backup binary (restore source, or save path with -BackupOnly).

.PARAMETER Force
    Overrides the DRAM-type mismatch safety check when restoring a BL2 image.
#>
[CmdletBinding()]
param(
    [switch]$VerifyOnly,
    [switch]$BackupOnly,
    [switch]$Force,
    [string]$Bl2Path
)

$ErrorActionPreference = "Stop"

$Bl2Size = 65536
$Bl2Offset = 512L
$DdrSetStride = 0x270  # 624 bytes
$DdrDramTypeRelOff = 0x0A
$DdrIs2TRelOff = 0x0C
$DdrFreqRelOff = 0x34
$DdrRfcTypeRelOff = 0x3E
$DdrTimingBinRelOff = 0x66

$DramTypeMap = @{
    1 = "DDR4"
    2 = "DDR3"
    3 = "LPDDR3"
    4 = "LPDDR4"
    5 = "LPDDR4X"
}

$UserBackups = @(Get-ChildItem -LiteralPath $PSScriptRoot -File -Filter "*.bin" -ErrorAction SilentlyContinue |
    Where-Object { $_.Length -eq $Bl2Size } |
    Sort-Object LastWriteTime -Descending)
$ExplicitBl2Path = -not [string]::IsNullOrWhiteSpace($Bl2Path)

function Select-Bl2FileDialog {
    param([string]$InitialDir = $PSScriptRoot)
    try {
        Add-Type -AssemblyName System.Windows.Forms -ErrorAction Stop
        $dlg = New-Object System.Windows.Forms.OpenFileDialog
        $dlg.Title = "Select Your Board's 64 KB Stock BL2 Backup (.bin)"
        $dlg.Filter = "BL2 Backup Files (*.bin)|*.bin|All Files (*.*)|*.*"
        if ($InitialDir -and (Test-Path -LiteralPath $InitialDir)) {
            $dlg.InitialDirectory = $InitialDir
        }
        if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
            return $dlg.FileName
        }
        return $null
    } catch {
        Write-Host "File picker dialog unavailable ($($_.Exception.Message)); please enter the path directly." -ForegroundColor Yellow
        return $null
    }
}

function Find-Bytes {
    param([byte[]]$Haystack, [byte[]]$Needle, [int]$Start = 0, [int]$End = -1)
    if ($End -lt 0 -or $End -gt $Haystack.Length) { $End = $Haystack.Length }
    $limit = $End - $Needle.Length
    for ($i = $Start; $i -le $limit; $i++) {
        $match = $true
        for ($j = 0; $j -lt $Needle.Length; $j++) {
            if ($Haystack[$i + $j] -ne $Needle[$j]) { $match = $false; break }
        }
        if ($match) { return $i }
    }
    return -1
}

function Get-BytesSha256 {
    param([byte[]]$Buf)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        return [System.BitConverter]::ToString($sha.ComputeHash($Buf)).Replace("-", "").ToLower()
    } finally {
        $sha.Dispose()
    }
}

function Test-Bl2Buffer {
    param([byte[]]$Buf)

    if ($Buf.Length -ne $Bl2Size) {
        throw "Invalid BL2 size: $($Buf.Length) bytes (expected $Bl2Size)."
    }
    $magic = [System.Text.Encoding]::ASCII.GetString($Buf, 0x10, 4)
    if ($magic -ne "@AML") {
        throw "Invalid @AML magic at 0x10: '$magic'."
    }

    $storedSha = [System.BitConverter]::ToString($Buf, 0x50, 32).Replace("-", "").ToLower()
    $covered = New-Object byte[] (0x40 + ($Bl2Size - 0x70))
    [Array]::Copy($Buf, 0x10, $covered, 0, 0x40)
    [Array]::Copy($Buf, 0x70, $covered, 0x40, $Bl2Size - 0x70)
    $calcSha = Get-BytesSha256 -Buf $covered
    if ($storedSha -ne $calcSha) {
        throw "BL2 @AML SHA-256 mismatch! stored=$storedSha calc=$calcSha"
    }

    $acsTag = [System.Text.Encoding]::ASCII.GetBytes("acs__")
    $acsOff = Find-Bytes -Haystack $Buf -Needle $acsTag -Start 0x1000
    if ($acsOff -lt 0) {
        throw "ACS header marker 'acs__' not found in BL2."
    }
    $ddrsTag = [System.Text.Encoding]::ASCII.GetString($Buf, $acsOff + 0x10, 5)
    if ($ddrsTag -ne "ddrs_") {
        throw "Missing 'ddrs_' marker at offset 0x$($($acsOff + 0x10).ToString('x4'))."
    }

    $cfgTag = [System.Text.Encoding]::ASCII.GetBytes("cfg.")
    $scanStart = [Math]::Max(0x1000, $acsOff - 0x2000)
    $slots = @()
    $pos = $scanStart
    while ($true) {
        $idx = Find-Bytes -Haystack $Buf -Needle $cfgTag -Start $pos -End $acsOff
        if ($idx -lt 0) { break }
        if (($idx + $DdrFreqRelOff + 2) -le $acsOff) {
            $freq = [System.BitConverter]::ToUInt16($Buf, $idx + $DdrFreqRelOff)
            if ($freq -ge 600 -and $freq -le 1800) {
                $slots += [PSCustomObject]@{ Offset = $idx; FreqMHz = $freq }
            }
        }
        $pos = $idx + 4
    }
    if ($slots.Count -eq 0) {
        throw "No valid ddr_set_t 'cfg.' slots found before 'acs__'."
    }
    $uniqueFreqs = @($slots.FreqMHz | Select-Object -Unique)
    if ($uniqueFreqs.Count -ne 1) {
        throw "Inconsistent dram_freq values across slots: $($uniqueFreqs -join ', ')"
    }

    $s0 = $slots[0].Offset
    $dramTypeCode = [int]$Buf[$s0 + $DdrDramTypeRelOff]
    $dramType = if ($DramTypeMap.ContainsKey($dramTypeCode)) { $DramTypeMap[$dramTypeCode] } else { "Unknown($dramTypeCode)" }
    $is2t = $Buf[$s0 + $DdrIs2TRelOff]
    $rfcType = $Buf[$s0 + $DdrRfcTypeRelOff]
    $timingBin = [System.BitConverter]::ToUInt16($Buf, $s0 + $DdrTimingBinRelOff)
    return [PSCustomObject]@{
        AcsOffset    = ("0x{0:x4}" -f $acsOff)
        Slots        = ($slots | ForEach-Object { "0x{0:x4}" -f $_.Offset })
        DramTypeCode = $dramTypeCode
        DramType     = $dramType
        FreqMHz      = $uniqueFreqs[0]
        TimingBin    = $(if ($timingBin -eq 0) { "Auto" } else { "$timingBin MHz" })
        RfcType      = $rfcType
        CmdRate      = $(if ($is2t -ne 0) { "2T" } else { "1T" })
        AmlSha256    = $storedSha
    }
}

$RawDiskSource = @"
using System;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

public static class N2RawDisk {
    const uint GENERIC_READ = 0x80000000;
    const uint GENERIC_WRITE = 0x40000000;
    const uint FILE_SHARE_READ = 0x00000001;
    const uint FILE_SHARE_WRITE = 0x00000002;
    const uint OPEN_EXISTING = 3;
    const uint FILE_FLAG_WRITE_THROUGH = 0x80000000;
    const uint FILE_BEGIN = 0;

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern SafeFileHandle CreateFileW(
        string lpFileName, uint dwDesiredAccess, uint dwShareMode,
        IntPtr lpSecurityAttributes, uint dwCreationDisposition,
        uint dwFlagsAndAttributes, IntPtr hTemplateFile);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetFilePointerEx(
        SafeFileHandle hFile, long liDistanceToMove, out long lpNewFilePointer, uint dwMoveMethod);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool WriteFile(
        SafeFileHandle hFile, byte[] lpBuffer, uint nNumberOfBytesToWrite,
        out uint lpNumberOfBytesWritten, IntPtr lpOverlapped);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool ReadFile(
        SafeFileHandle hFile, byte[] lpBuffer, uint nNumberOfBytesToRead,
        out uint lpNumberOfBytesRead, IntPtr lpOverlapped);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool FlushFileBuffers(SafeFileHandle hFile);

    public static byte[] ReadRegion(string devicePath, long offset, int length) {
        using (SafeFileHandle h = CreateFileW(
            devicePath, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
            IntPtr.Zero, OPEN_EXISTING, 0, IntPtr.Zero))
        {
            if (h.IsInvalid)
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error(), "CreateFileW failed");
            long newPos;
            if (!SetFilePointerEx(h, offset, out newPos, FILE_BEGIN) || newPos != offset)
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error(), "SetFilePointerEx failed");
            byte[] buf = new byte[length];
            uint nRead;
            if (!ReadFile(h, buf, (uint)length, out nRead, IntPtr.Zero) || nRead != length)
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error(), "ReadFile failed");
            return buf;
        }
    }

    public static byte[] WriteAndVerify(string devicePath, long offset, byte[] data) {
        using (SafeFileHandle h = CreateFileW(
            devicePath, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
            IntPtr.Zero, OPEN_EXISTING, FILE_FLAG_WRITE_THROUGH, IntPtr.Zero))
        {
            if (h.IsInvalid)
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error(), "CreateFileW failed");
            long newPos;
            if (!SetFilePointerEx(h, offset, out newPos, FILE_BEGIN) || newPos != offset)
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error(), "SetFilePointerEx failed (write)");
            uint written;
            if (!WriteFile(h, data, (uint)data.Length, out written, IntPtr.Zero) || written != data.Length)
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error(), "WriteFile failed");
            if (!FlushFileBuffers(h))
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error(), "FlushFileBuffers failed");
            if (!SetFilePointerEx(h, offset, out newPos, FILE_BEGIN) || newPos != offset)
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error(), "SetFilePointerEx failed (readback)");
            byte[] rb = new byte[data.Length];
            uint nRead;
            if (!ReadFile(h, rb, (uint)rb.Length, out nRead, IntPtr.Zero) || nRead != rb.Length)
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error(), "ReadFile readback failed");
            return rb;
        }
    }
}
"@

Write-Host "=== N2-Unleasher External BL2 Recovery Tool (ODROID-N2 / N2+) ===" -ForegroundColor Cyan

$bl2Bytes = $null
$bl2Info = $null
$expectedFileHash = $null

if (-not $BackupOnly) {
    if (-not $ExplicitBl2Path) {
        if ($VerifyOnly) {
            if ($UserBackups.Count -gt 0) {
                $Bl2Path = $UserBackups[0].FullName
            }
        } else {
            Write-Host ""
            Write-Host "No vendor BL2 binary is bundled. Please select your own board's 64 KB stock BL2 backup." -ForegroundColor Cyan
            if ($UserBackups.Count -gt 0) {
                Write-Host "Detected 64 KB .bin file(s) in ${PSScriptRoot}:" -ForegroundColor Green
                foreach ($b in $UserBackups) {
                    Write-Host "  - $($b.Name) ($($b.LastWriteTime))"
                }
                $defaultPath = $UserBackups[0].FullName
                $userInput = Read-Host "Enter/drag path, type B to browse, or press Enter for '$defaultPath'"
                if ([string]::IsNullOrWhiteSpace($userInput)) {
                    $Bl2Path = $defaultPath
                } elseif ($userInput.Trim() -ieq "B") {
                    $Bl2Path = Select-Bl2FileDialog
                } else {
                    $Bl2Path = $userInput.Trim().Trim('"').Trim("'")
                }
            } else {
                $userInput = Read-Host "Enter/drag path to your BL2 backup (.bin), or press B to browse (Enter to cancel)"
                if ([string]::IsNullOrWhiteSpace($userInput)) {
                    Write-Host "Cancelled. Back up your board's stock BL2 first via N2-Unleasher or '-BackupOnly'."
                    exit 0
                } elseif ($userInput.Trim() -ieq "B") {
                    $Bl2Path = Select-Bl2FileDialog
                } else {
                    $Bl2Path = $userInput.Trim().Trim('"').Trim("'")
                }
            }
            if ([string]::IsNullOrWhiteSpace($Bl2Path)) {
                Write-Host "No backup file selected. Cancelled."
                exit 0
            }
        }
    }

    if (-not [string]::IsNullOrWhiteSpace($Bl2Path)) {
        if (-not (Test-Path -LiteralPath $Bl2Path)) {
            throw "BL2 backup file not found: $Bl2Path`nCreate your own board's stock BL2 backup first via N2-Unleasher or '-BackupOnly'."
        }
        $bl2Bytes = [System.IO.File]::ReadAllBytes($Bl2Path)
        $bl2Info = Test-Bl2Buffer -Buf $bl2Bytes
        $expectedFileHash = Get-BytesSha256 -Buf $bl2Bytes

        Write-Host "Backup file : $Bl2Path ($($bl2Bytes.Length) bytes)"
        Write-Host "File SHA256 : $expectedFileHash"
        Write-Host "@AML SHA256 : $($bl2Info.AmlSha256)"
        Write-Host "ACS offset  : $($bl2Info.AcsOffset) | Slots: $($bl2Info.Slots -join ', ')"
        Write-Host "DRAM Type   : $($bl2Info.DramType) (code $($bl2Info.DramTypeCode))"
        Write-Host "DRAM Freq   : $($bl2Info.FreqMHz) MHz ($($bl2Info.DramType)-$($bl2Info.FreqMHz * 2))"
        Write-Host "Straps      : TimingBin=$($bl2Info.TimingBin) | RfcType=$($bl2Info.RfcType) | CmdRate=$($bl2Info.CmdRate)"
    } else {
        Write-Host "No BL2 backup file provided (no vendor blob is bundled)." -ForegroundColor Yellow
        Write-Host "  To verify a backup : .\restore-bl2-sd.ps1 -VerifyOnly -Bl2Path C:\path\to\bl2-stock.bin"
        Write-Host "  To create a backup : .\restore-bl2-sd.ps1 -BackupOnly"
    }
}

$eligibleDisks = @(Get-Disk | Where-Object {
    ($_.BusType -in @('USB', 'SD', 'MMC')) -and (-not $_.IsBoot) -and (-not $_.IsSystem)
})

Write-Host ""
Write-Host "Eligible removable disks (USB / SD / MMC, non-boot, non-system):" -ForegroundColor Yellow
if ($eligibleDisks.Count -eq 0) {
    Write-Host "  (none currently connected)"
} else {
    $eligibleDisks | Select-Object Number, FriendlyName, BusType,
        @{Name='SizeGB'; Expression={[math]::Round($_.Size / 1GB, 2)}},
        PartitionStyle | Format-Table -AutoSize
}

if ($VerifyOnly) {
    Write-Host "VerifyOnly mode: dynamic BL2 validation passed; no disks were modified." -ForegroundColor Green
    exit 0
}

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Administrator privileges are required. Right-click PowerShell -> Run as Administrator."
}
if ($eligibleDisks.Count -eq 0) {
    throw "No eligible removable USB/SD/MMC disk found."
}

$diskInput = Read-Host "Enter the target Disk Number (or press Enter to cancel)"
if ([string]::IsNullOrWhiteSpace($diskInput)) { exit 0 }
if ($diskInput -notmatch '^\d+$') { throw "Invalid disk number: '$diskInput'" }
$targetNum = [int]$diskInput
$targetDisk = $eligibleDisks | Where-Object { $_.Number -eq $targetNum } | Select-Object -First 1
if (-not $targetDisk) {
    throw "Disk $targetNum is NOT in the eligible removable disk list. Refusing to continue."
}

Add-Type -TypeDefinition $RawDiskSource
$devPath = "\\.\PhysicalDrive$targetNum"

if ($BackupOnly) {
    $defaultOut = Join-Path $PSScriptRoot "bl2.backup.bin"
    if ($ExplicitBl2Path) {
        $outPath = $Bl2Path
    } else {
        $outInput = Read-Host "Save backup to path (press Enter for '$defaultOut')"
        $outPath = if ([string]::IsNullOrWhiteSpace($outInput)) { $defaultOut } else { $outInput.Trim().Trim('"').Trim("'") }
    }
    $outParent = Split-Path -Parent $outPath
    if ($outParent -and -not (Test-Path -LiteralPath $outParent)) {
        New-Item -ItemType Directory -Path $outParent -Force | Out-Null
    }
    Write-Host "Reading 65536 bytes (sectors 1..128) from $devPath..."
    $readBuf = [N2RawDisk]::ReadRegion($devPath, $Bl2Offset, $Bl2Size)
    $info = Test-Bl2Buffer -Buf $readBuf
    [System.IO.File]::WriteAllBytes($outPath, $readBuf)
    $hash = Get-BytesSha256 -Buf $readBuf
    Write-Host "SUCCESS: Saved verified BL2 backup to $outPath" -ForegroundColor Green
    Write-Host "  DRAM Type   : $($info.DramType) (code $($info.DramTypeCode))"
    Write-Host "  DRAM Freq   : $($info.FreqMHz) MHz | TimingBin=$($info.TimingBin) | RfcType=$($info.RfcType) | CmdRate=$($info.CmdRate) | Slots: $($info.Slots -join ', ')"
    Write-Host "  File SHA256 : $hash"
    exit 0
}

Write-Host ""
Write-Host "Inspecting current BL2 on $devPath (sectors 1..128)..."
$curBuf = [N2RawDisk]::ReadRegion($devPath, $Bl2Offset, $Bl2Size)
$curInfo = $null
try {
    $curInfo = Test-Bl2Buffer -Buf $curBuf
} catch {
    Write-Host "WARNING: Current SD card BL2 failed validation ($($_.Exception.Message))." -ForegroundColor Yellow
    Write-Host "         (This is expected if the BL2 region was previously corrupted.)" -ForegroundColor Yellow
}

if ($curInfo) {
    Write-Host ""
    Write-Host "Current SD BL2 : $($curInfo.DramType) @ $($curInfo.FreqMHz) MHz | TimingBin=$($curInfo.TimingBin) | RfcType=$($curInfo.RfcType) | CmdRate=$($curInfo.CmdRate) | @AML=$($curInfo.AmlSha256.Substring(0,16))..."
    Write-Host "Restore Backup : $($bl2Info.DramType) @ $($bl2Info.FreqMHz) MHz | TimingBin=$($bl2Info.TimingBin) | RfcType=$($bl2Info.RfcType) | CmdRate=$($bl2Info.CmdRate) | @AML=$($bl2Info.AmlSha256.Substring(0,16))..."
    if ($curInfo.DramTypeCode -ne $bl2Info.DramTypeCode) {
        if (-not $Force) {
            Write-Host ""
            Write-Host "ERROR: DRAM TYPE MISMATCH — REFUSING TO WRITE!" -ForegroundColor Red
            Write-Host "  Target SD card has $($curInfo.DramType) BL2, but backup is $($bl2Info.DramType)." -ForegroundColor Red
            Write-Host "  Flashing a mismatched BL2 (e.g. DDR4 N2 image onto LPDDR4 N2L / GO Ultra) will break boot!" -ForegroundColor Red
            Write-Host "  Provide the matching board backup via -Bl2Path (or pass -Force only if you are certain)." -ForegroundColor Red
            exit 1
        } else {
            Write-Host "WARNING: Proceeding across DRAM type mismatch due to -Force!" -ForegroundColor Red
        }
    }
}

Write-Host ""
Write-Host "Target: Disk $($targetDisk.Number) | $($targetDisk.FriendlyName) | $($targetDisk.BusType) | $([math]::Round($targetDisk.Size / 1GB, 2)) GB" -ForegroundColor Yellow
Write-Host "Writes ONLY bytes 512..66047 (sectors 1..128). Sector 0 (MBR) & partitions are untouched."
$confirm = Read-Host "Type RESTORE to proceed"
if ($confirm -cne "RESTORE") {
    Write-Host "Cancelled."
    exit 0
}

$readback = [N2RawDisk]::WriteAndVerify($devPath, $Bl2Offset, $bl2Bytes)
$rbHash = Get-BytesSha256 -Buf $readback
if ($rbHash -ne $expectedFileHash) {
    throw "READBACK MISMATCH! expected=$expectedFileHash actual=$rbHash"
}

Write-Host "SUCCESS: Restored $($bl2Info.DramType) $($bl2Info.FreqMHz) MHz BL2 and verified exact SHA-256 readback!" -ForegroundColor Green
Write-Host "  SHA-256: $rbHash"
Write-Host "Safely eject the microSD card and boot your ODROID-N2 / N2+."
