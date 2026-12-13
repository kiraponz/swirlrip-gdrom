#!/usr/bin/env python3
"""SwirlRip: standalone GD-ROM ripper and verifier for Windows (Python 3.10+).

Drive operations target ASUS DRW-24D5MT firmware 2.00. Temporary XDATA
changes are restored and checked on exit. No Flash or EEPROM writes.
Redump commands use an external Logiqx XML DAT.
"""

import argparse
import ctypes
import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zlib
from binascii import crc_hqx
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


# ---------------------------------------------------------------------------
# Windows SCSI transport
# ---------------------------------------------------------------------------

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 1
FILE_SHARE_WRITE = 2
OPEN_EXISTING = 3
IOCTL_SCSI_PASS_THROUGH_DIRECT = 0x4D014
SCSI_IOCTL_DATA_IN = 1
SCSI_IOCTL_DATA_UNSPECIFIED = 2


class SCSI_PASS_THROUGH_DIRECT(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_ushort),
        ("ScsiStatus", ctypes.c_ubyte),
        ("PathId", ctypes.c_ubyte),
        ("TargetId", ctypes.c_ubyte),
        ("Lun", ctypes.c_ubyte),
        ("CdbLength", ctypes.c_ubyte),
        ("SenseInfoLength", ctypes.c_ubyte),
        ("DataIn", ctypes.c_ubyte),
        ("DataTransferLength", ctypes.c_ulong),
        ("TimeOutValue", ctypes.c_ulong),
        ("DataBuffer", ctypes.c_void_p),
        ("SenseInfoOffset", ctypes.c_ulong),
        ("Cdb", ctypes.c_ubyte * 16),
    ]


class SPTD_WITH_SENSE(ctypes.Structure):
    _fields_ = [
        ("sptd", SCSI_PASS_THROUGH_DIRECT),
        ("Filler", ctypes.c_ulong),
        ("SenseBuf", ctypes.c_ubyte * 32),
    ]


kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class OpticalDrive:
    def __init__(self, drive_letter: str):
        letter = drive_letter.rstrip("\\/").rstrip(":") + ":"
        self.path = f"\\\\.\\{letter}"
        self.h = kernel32.CreateFileW(
            self.path,
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        if self.h in (0, -1, wintypes.HANDLE(-1).value):
            raise OSError(f"Failed to open {self.path} (Win32 error {ctypes.get_last_error()})")

    def close(self):
        if self.h:
            kernel32.CloseHandle(self.h)
            self.h = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def scsi(self, cdb, data_in=SCSI_IOCTL_DATA_IN, xfer_len=0, timeout=15):
        buf = (ctypes.c_ubyte * max(xfer_len, 1))()
        sws = SPTD_WITH_SENSE()
        sws.sptd.Length = ctypes.sizeof(SCSI_PASS_THROUGH_DIRECT)
        sws.sptd.CdbLength = len(cdb)
        sws.sptd.SenseInfoLength = 32
        sws.sptd.DataIn = data_in
        sws.sptd.DataTransferLength = xfer_len
        sws.sptd.TimeOutValue = timeout
        sws.sptd.DataBuffer = ctypes.addressof(buf) if xfer_len > 0 else 0
        sws.sptd.SenseInfoOffset = SPTD_WITH_SENSE.SenseBuf.offset
        for i, b in enumerate(cdb):
            sws.sptd.Cdb[i] = b
        ret = wintypes.DWORD(0)
        ok = kernel32.DeviceIoControl(
            self.h,
            IOCTL_SCSI_PASS_THROUGH_DIRECT,
            ctypes.byref(sws),
            ctypes.sizeof(sws),
            ctypes.byref(sws),
            ctypes.sizeof(sws),
            ctypes.byref(ret),
            None,
        )
        if not ok:
            return False, -ctypes.get_last_error(), b"", bytes(18)
        sense = bytes(sws.SenseBuf[:18])
        return True, sws.sptd.ScsiStatus, bytes(buf[:xfer_len]), sense

    @staticmethod
    def fmt_sense(s: bytes) -> str:
        if len(s) < 14:
            return "??/??/??"
        return f"{s[2] & 0x0F:02X}/{s[12]:02X}/{s[13]:02X}"

    def inquiry(self):
        ok, st, data, s = self.scsi([0x12, 0, 0, 0, 96, 0], SCSI_IOCTL_DATA_IN, 96)
        if not (ok and st == 0 and len(data) >= 36):
            return None, self.fmt_sense(s)
        vendor = data[8:16].decode("ascii", "replace").strip()
        product = data[16:32].decode("ascii", "replace").strip()
        rev = data[32:36].decode("ascii", "replace").strip()
        extra = data[36:56].decode("ascii", "replace").strip()
        return {"vendor": vendor, "product": product, "rev": rev, "extra": extra, "raw": data}, "00/00/00"

    def test_unit_ready(self):
        ok, st, _, s = self.scsi([0x00, 0, 0, 0, 0, 0], SCSI_IOCTL_DATA_UNSPECIFIED, 0)
        return ok and st == 0, self.fmt_sense(s)

    def read_buffer(self, mode: int, bid: int, offset: int, length: int):
        if mode == 0x0B:
            raise ValueError("Refusing to send READ BUFFER Mode 0x0B (known timeout).")
        cdb = [
            0x3C,
            mode & 0xFF,
            bid & 0xFF,
            (offset >> 16) & 0xFF,
            (offset >> 8) & 0xFF,
            offset & 0xFF,
            (length >> 16) & 0xFF,
            (length >> 8) & 0xFF,
            length & 0xFF,
            0x00,
        ]
        ok, st, data, s = self.scsi(cdb, SCSI_IOCTL_DATA_IN, length)
        return ok and st == 0, data, self.fmt_sense(s)

    def peek(self, addr: int, retries: int = 4):
        cdb = [0xF1, 0x02, 0x00, 0x00, (addr >> 8) & 0xFF, addr & 0xFF, 0x01, 0, 0, 0, 0, 0]
        for _ in range(retries):
            ok, st, data, _ = self.scsi(cdb, SCSI_IOCTL_DATA_IN, 4)
            if ok and st == 0 and len(data) >= 4:
                return data[3]
            time.sleep(0.025)
        return None


# ---------------------------------------------------------------------------
# Drive access and restoration
# ---------------------------------------------------------------------------

class VolatileDrive(OpticalDrive):
    def poke(self, addr: int, val: int) -> bool:
        if 0x5010 <= addr <= 0x505F:
            raise ValueError(f"Refusing to POKE laser write-power register 0x{addr:04X}!")
        cdb = [0xF1, 0x01, 0x00, 0x00, (addr >> 8) & 0xFF, addr & 0xFF, 0x00, 0, 0, val & 0xFF, 0, 0]
        ok, st, _, _ = self.scsi(cdb, SCSI_IOCTL_DATA_UNSPECIFIED, 0)
        return ok and st == 0

    def seek(self, lba: int):
        cdb = [0x2B, 0, (lba >> 24) & 0xFF, (lba >> 16) & 0xFF, (lba >> 8) & 0xFF, lba & 0xFF, 0, 0, 0, 0]
        ok, st, _, s = self.scsi(cdb, SCSI_IOCTL_DATA_UNSPECIFIED, 0, timeout=15)
        return ok, st, self.fmt_sense(s)

    def read_cd(self, lba: int, sec_type: int = 0x00):
        cdb = [
            0xBE, sec_type,
            (lba >> 24) & 0xFF, (lba >> 16) & 0xFF, (lba >> 8) & 0xFF, lba & 0xFF,
            0, 0, 1, 0xF8, 0x02, 0x00,
        ]
        ok, st, data, s = self.scsi(cdb, SCSI_IOCTL_DATA_IN, 2368, timeout=15)
        return ok, st, self.fmt_sense(s), data

    def read_subq(self) -> str:
        ok, st, d, s = self.scsi([0x42, 0x02, 0x40, 0x01, 0, 0, 0, 0, 16, 0], SCSI_IOCTL_DATA_IN, 16)
        if ok and st == 0 and len(d) >= 12:
            return f"ctl={d[5]:02X} trk={d[6]:02X} idx={d[7]:02X} abs={d[9]:02d}:{d[10]:02d}:{d[11]:02d}"
        return f"ERR({self.fmt_sense(s)})"


class ReadTestDrive(VolatileDrive):
    def poke(self, addr: int, val: int) -> bool:
        if (0x5010 <= addr <= 0x505F) or (0x5000 <= addr <= 0x5002):
            raise ValueError(f"Refusing to POKE WPC register 0x{addr:04X}!")
        return super().poke(addr, val)

    def set_cd_speed(self, read_kbps: int):
        cdb = [0xBB, 0x00, (read_kbps >> 8) & 0xFF, read_kbps & 0xFF, 0xFF, 0xFF, 0, 0, 0, 0, 0, 0]
        ok, st, _, s = self.scsi(cdb, SCSI_IOCTL_DATA_UNSPECIFIED, 0, timeout=10)
        return ok and st == 0, self.fmt_sense(s)

    def read_cd_raw(self, lba: int, count: int = 1):
        # READ CD (0xBE): Expected Sector Type=0 (any), Flags=0xF8 (Sync+Header+User+EDC/ECC = 2352B), SubCh=0x00
        cdb = [
            0xBE, 0x00,
            (lba >> 24) & 0xFF, (lba >> 16) & 0xFF, (lba >> 8) & 0xFF, lba & 0xFF,
            (count >> 16) & 0xFF, (count >> 8) & 0xFF, count & 0xFF,
            0xF8, 0x00, 0x00,
        ]
        ok, st, data, s = self.scsi(cdb, SCSI_IOCTL_DATA_IN, 2352 * count, timeout=20)
        return ok and st == 0, st, self.fmt_sense(s), data

    def read_10(self, lba: int, count: int = 1):
        cdb = [
            0x28, 0x00,
            (lba >> 24) & 0xFF, (lba >> 16) & 0xFF, (lba >> 8) & 0xFF, lba & 0xFF,
            0x00, (count >> 8) & 0xFF, count & 0xFF, 0x00,
        ]
        ok, st, data, s = self.scsi(cdb, SCSI_IOCTL_DATA_IN, 2048 * count, timeout=20)
        return ok and st == 0, st, self.fmt_sense(s), data


TOC_BASES = (0x85FC, 0x86FB, 0x8824)
CAPTURE_CONTROL = 0x412F
CAPTURE_COUNT = (0x412C, 0x412D)
WRITABLE = (
    *range(0x85FC, 0x8600),
    *range(0x86FB, 0x86FE),
    *range(0x8824, 0x8827),
    CAPTURE_CONTROL,
)


class DirectCaptureDrive(ReadTestDrive):
    writable = WRITABLE

    def poke(self, addr, val):
        if addr not in self.writable:
            raise ValueError(f"POKE outside this probe's write allowlist: 0x{addr:04X}")
        if not super().poke(addr, val):
            raise RuntimeError(f"POKE failed at 0x{addr:04X}")
        return True

    def read_buffer(self, mode, bid, offset, length):
        if mode != 0x02:
            raise ValueError("This probe only uses READ BUFFER Mode 0x02")
        ok, data, sense = super().read_buffer(mode, bid, offset, length)
        if not ok or len(data) != length:
            raise RuntimeError(f"READ BUFFER failed at 0x{offset:X}: {sense}")
        return ok, data, sense


def peek_required(drive, addr):
    value = drive.peek(addr, retries=1)
    if value is None:
        raise RuntimeError(f"PEEK failed at 0x{addr:04X}")
    return value


def check_ld(drive, label):
    ok, status, sense, raw = drive.read_cd_raw(100)
    print(f"{label} LD READ CD(100): ok={ok} st={status} sense={sense} len={len(raw)}")
    if not (ok and status == 0 and sense == "00/00/00" and len(raw) == 2352):
        raise RuntimeError(f"{label} LD read failed")


def set_speed(drive, limit):
    ok, sense = drive.set_cd_speed(limit)
    print(f"SET CD SPEED {limit}: ok={ok} sense={sense}")
    if not ok:
        raise RuntimeError(f"Could not set speed cap {limit}")


def restore(drive, original, settle_capture=None, *, recover_ld=None):
    errors = []
    # Restore the capture control first, then make an independent readback pass.
    for addr in reversed(original):
        for attempt in range(2):
            try:
                drive.poke(addr, original[addr])
            except (OSError, RuntimeError) as exc:
                if attempt == 1:
                    errors.append(str(exc))
            else:
                break
    mismatches = {}
    for addr, expected in original.items():
        restored = drive.peek(addr, retries=2)
        if addr == CAPTURE_CONTROL and restored != expected:
            # The firmware can briefly update this control byte during LD recovery.
            for _ in range(4):
                time.sleep(0.10)
                restored = drive.peek(addr, retries=1)
                if restored == expected:
                    break
        if restored != expected:
            mismatches[addr] = restored
    print(f"XDATA restore readback: {len(original) - len(mismatches)}/{len(original)} match")
    try:
        set_speed(drive, 0xFFFF)
    except (OSError, RuntimeError) as exc:
        errors.append(str(exc))
    try:
        check_ld(drive, "Restored")
    except (OSError, RuntimeError) as exc:
        if recover_ld is None or mismatches:
            errors.append(str(exc))
        else:
            try:
                stopped, sense = recover_ld()
                print(f"Spindle stop for LD recovery (no eject): ok={stopped} sense={sense}")
                if not stopped:
                    raise RuntimeError(f"LD recovery spindle stop failed: {sense}")
                check_ld(drive, "Recovered")
            except (OSError, RuntimeError) as recovery_error:
                errors.extend((str(exc), str(recovery_error)))
    if settle_capture is not None and mismatches.keys() == {CAPTURE_CONTROL}:
        for _ in range(5):
            actual = drive.peek(CAPTURE_CONTROL, retries=2)
            if actual == original[CAPTURE_CONTROL]:
                break
            time.sleep(0.10)
        if actual == original[CAPTURE_CONTROL]:
            mismatches.clear()
            print(f"XDATA restore readback after LD verification: {len(original)}/{len(original)} match")
        else:
            mismatches[CAPTURE_CONTROL] = actual
    capture_registers = {CAPTURE_CONTROL, *CAPTURE_COUNT}
    stop_needed = (
        (CAPTURE_CONTROL in mismatches and original[CAPTURE_CONTROL] == 0x40)
        or any(addr in mismatches for addr in CAPTURE_COUNT)
    )
    if settle_capture is not None and mismatches.keys() <= capture_registers and stop_needed:
        stopped, sense = settle_capture()
        print(f"Spindle stop to settle capture control (no eject): ok={stopped} sense={sense}")
        if stopped:
            # The DSP can update the count until capture has settled, even after a POKE.
            count_to_restore = [addr for addr in CAPTURE_COUNT if addr in original]
            for addr in count_to_restore:
                try:
                    drive.poke(addr, original[addr])
                except (OSError, RuntimeError) as exc:
                    errors.append(str(exc))
            mismatches = {}
            for addr, expected in original.items():
                actual = drive.peek(addr, retries=2)
                if actual != expected:
                    mismatches[addr] = actual
            print(f"XDATA restore readback after settling: {len(original) - len(mismatches)}/{len(original)} match")
            try:
                set_speed(drive, 0xFFFF)
                check_ld(drive, "Settled")
            except (OSError, RuntimeError) as exc:
                errors.append(str(exc))
            for addr in count_to_restore:
                actual = drive.peek(addr, retries=2)
                if actual != original[addr]:
                    mismatches[addr] = actual
        else:
            errors.append(f"Could not stop spindle: {sense}")
    errors.extend(f"0x{addr:04X} expected 0x{original[addr]:02X}, got {actual!r}" for addr, actual in mismatches.items())
    if errors:
        raise RuntimeError(f"Drive restoration check failed: {', '.join(errors)}")


# ---------------------------------------------------------------------------
# HD acquisition and drive control
# ---------------------------------------------------------------------------

HD_READ_SPEED_KBPS = 2822
PAUSE_TARGET_MINUTE = 0x8912


# Precomputed 256-entry ECMA-130 Mode 1 EDC (CRC-32, reflected poly 0xD8018001) table
def _make_edc_table():
    tbl = []
    for i in range(256):
        crc = i
        for _ in range(8):
            crc = ((crc >> 1) ^ 0xD8018001) if (crc & 1) else (crc >> 1)
        tbl.append(crc & 0xFFFFFFFF)
    return tbl


EDC_TABLE = _make_edc_table()


def cd_edc_fast(sector_2064: bytes) -> int:
    crc = 0
    tbl = EDC_TABLE
    for b in sector_2064:
        crc = tbl[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return crc & 0xFFFFFFFF


def msf_to_lba(m: int, s: int, f: int) -> int:
    return (m * 60 + s) * 75 + f - 150


def lba_to_msf_str(lba: int) -> str:
    tot = lba + 150
    m = tot // 4500
    s = (tot % 4500) // 75
    f = tot % 75
    return f"{m:02d}:{s:02d}:{f:02d}"


class GDROMDrive(OpticalDrive):
    def poke(self, addr: int, val: int) -> bool:
        if (0x5010 <= addr <= 0x505F) or (0x5000 <= addr <= 0x5002):
            raise ValueError(f"Refusing to POKE WPC register 0x{addr:04X}!")
        if 0x5508 <= addr <= 0x550B or addr in (0x572D, 0x5767, 0x5783):
            raise ValueError(f"Refusing to POKE servo register 0x{addr:04X}!")
        cdb = [0xF1, 0x01, 0x00, 0x00, (addr >> 8) & 0xFF, addr & 0xFF, 0x00, 0, 0, val & 0xFF, 0, 0]
        ok, st, _, _ = self.scsi(cdb, SCSI_IOCTL_DATA_UNSPECIFIED, 0)
        return ok and st == 0

    def set_cd_speed(self, read_kbps: int):
        cdb = [0xBB, 0x00, (read_kbps >> 8) & 0xFF, read_kbps & 0xFF, 0xFF, 0xFF, 0, 0, 0, 0, 0, 0]
        ok, st, _, s = self.scsi(cdb, SCSI_IOCTL_DATA_UNSPECIFIED, 0, timeout=10)
        return ok and st == 0, self.fmt_sense(s)

    def seek(self, lba: int):
        cdb = [0x2B, 0, (lba >> 24) & 0xFF, (lba >> 16) & 0xFF, (lba >> 8) & 0xFF, lba & 0xFF, 0, 0, 0, 0]
        ok, st, _, s = self.scsi(cdb, SCSI_IOCTL_DATA_UNSPECIFIED, 0, timeout=15)
        return ok and st == 0, st, self.fmt_sense(s)

    def stop_spindle(self):
        # START STOP UNIT (0x1B, LoEj=0, Start=0): resets servo cleanly (5503=22) without ejecting tray!
        ok, st, _, s = self.scsi([0x1B, 0, 0, 0, 0x00, 0], SCSI_IOCTL_DATA_UNSPECIFIED, 0, timeout=10)
        time.sleep(0.5)
        return ok and st == 0, self.fmt_sense(s)

    def read_cd_raw(self, lba: int, count: int = 1, sec_type: int = 0x00):
        cdb = [
            0xBE, sec_type,
            (lba >> 24) & 0xFF, (lba >> 16) & 0xFF, (lba >> 8) & 0xFF, lba & 0xFF,
            (count >> 16) & 0xFF, (count >> 8) & 0xFF, count & 0xFF,
            0xF8, 0x00, 0x00,
        ]
        ok, st, data, s = self.scsi(cdb, SCSI_IOCTL_DATA_IN, 2352 * count, timeout=20)
        return ok and st == 0, st, self.fmt_sense(s), data

    def read_subq_raw(self):
        ok, st, d, s = self.scsi([0x42, 0x02, 0x40, 0x01, 0, 0, 0, 0, 16, 0], SCSI_IOCTL_DATA_IN, 16)
        if ok and st == 0 and len(d) >= 12:
            ctl = d[5]
            trk = d[6]
            idx = d[7]
            m, sec, f = d[9], d[10], d[11]
            return ctl, trk, idx, m, sec, f
        return None

    def read_ld_toc(self):
        cdb = [0x43, 0x00, 0x00, 0, 0, 0, 0, 0x03, 0x24, 0]
        ok, st, data, s = self.scsi(cdb, SCSI_IOCTL_DATA_IN, 0x324)
        if not (ok and st == 0 and len(data) >= 4):
            raise RuntimeError(f"READ TOC failed: sense={self.fmt_sense(s)}")
        tlen = int.from_bytes(data[0:2], "big") + 2
        tracks = []
        leadout = None
        for off in range(4, min(tlen, len(data)), 8):
            desc = data[off : off + 8]
            if len(desc) < 8:
                break
            adr_ctrl, tno = desc[1], desc[2]
            lba = int.from_bytes(desc[4:8], "big")
            if tno == 0xAA:
                leadout = lba
            else:
                tracks.append({"num": tno, "start": lba, "data": bool(adr_ctrl & 0x04), "area": "LD"})
        return tracks, leadout


class VolatileBypass:
    """Manages the volatile XDATA TOC bypass for ASUS DRW-24D5MT (Rev 2.00)."""

    def __init__(self, drv: GDROMDrive, max_lba=0x84C1, toc_cache=0x85FC, trk2_msf=0x86F8, lo1=0x86FB, lo2=0x8824, cache_b0=0x85B0):
        self.d = drv
        self.max_lba = max_lba
        self.toc_cache = toc_cache
        self.cache_b0 = cache_b0
        self.trk2_msf = trk2_msf
        self.lo1 = lo1
        self.lo2 = lo2
        self.orig = {}

    def save_original(self):
        for base, n in [(self.max_lba, 4), (self.toc_cache, 4), (self.cache_b0, 4), (self.trk2_msf, 3), (self.lo1, 3), (self.lo2, 3)]:
            for i in range(n):
                self.orig[base + i] = self.d.peek(base + i)
        self.orig[PAUSE_TARGET_MINUTE] = self.d.peek(PAUSE_TARGET_MINUTE)
        if None in self.orig.values():
            failed = ", ".join(f"0x{addr:04X}" for addr, val in self.orig.items() if val is None)
            raise RuntimeError(f"Unable to save XDATA at {failed}")

    def write(self, addr: int, val: int):
        if not self.d.poke(addr, val):
            raise RuntimeError(f"POKE failed at 0x{addr:04X}")

    def apply(self, force_data_mode: bool = True):
        # Extend master 32-bit disc capacity (0x84C1..0x84C4, 258 FW refs) to LBA 549,300 (0x000861B4)
        for i, v in enumerate([0x00, 0x08, 0x61, 0xB4]):
            self.write(self.max_lba + i, v)
        # Extend track cache & mirror (0x85FC and 0x85B0) to LBA 549,300 (0x0861B4)
        for i, v in enumerate([0x02, 0x08, 0x61, 0xB4]):
            self.write(self.toc_cache + i, v)
        for i, v in enumerate([0x00, 0x08, 0x61, 0xB4]):
            self.write(self.cache_b0 + i, v)
        # Extend Lead-out MSF + mirror to 122:04:00 (0x7A 0x04 0x00)
        for base in (self.lo1, self.lo2):
            for i, v in enumerate([0x7A, 0x04, 0x00]):
                self.write(base + i, v)
        # Track 2 start MSF: push to 122:04:00 so HD area is treated as Data Track 1,
        # or keep original (00:35:55) when seeking / reading HD Audio tracks.
        self.set_hd_track_mode(is_data=force_data_mode)

    def set_hd_track_mode(self, is_data: bool):
        if is_data:
            vals = [0x7A, 0x04, 0x00]
        else:
            # Restore original Track 2 Audio start (fallback 00:35:55 if orig was already patched)
            orig_t2 = [self.orig.get(self.trk2_msf + i, 0) for i in range(3)]
            vals = orig_t2 if orig_t2 != [0x7A, 0x04, 0x00] else [0x00, 0x23, 0x37]
        for i, v in enumerate(vals):
            self.write(self.trk2_msf + i, v)

    def restore(self):
        failed = [f"0x{addr:04X}" for addr, val in self.orig.items() if not self.d.poke(addr, val)]
        if failed:
            raise RuntimeError(f"Unable to restore XDATA at {', '.join(failed)}")


def is_hd_leadin(sq):
    if not sq or sq[1] != 0 or sq[4] >= 60 or sq[5] >= 75:
        return False
    # A lead-in position response contains the TOC point and its associated
    # address. The address is not the pickup's current position.
    if (sq[2], sq[3]) in ((0x64, 3), (0x65, 5)):
        return True
    return sq[2] in (3, 4, 5, 0x66) and msf_to_lba(*sq[3:]) >= 45000


def poll_hd_subq(drv: GDROMDrive, polls: int = 5, *, include_leadin: bool = False):
    """Give the drive time to replace a cached LD SubQ response."""
    for attempt in range(polls):
        if attempt:
            time.sleep(0.005)
        sq = drv.read_subq_raw()
        if sq and 3 <= sq[1] <= 99 and sq[4] < 60 and sq[5] < 75:
            return sq
        if include_leadin and is_hd_leadin(sq):
            return sq
    return None


def set_speed_checked(drv: GDROMDrive, speed_kbps: int):
    ok, sense = drv.set_cd_speed(speed_kbps)
    if not ok:
        raise RuntimeError(f"SET CD SPEED {speed_kbps} failed: {sense}")


def prime_hd_reads(drv: GDROMDrive):
    set_speed_checked(drv, HD_READ_SPEED_KBPS)
    for lba in (3400, 100):
        ok, _, sense, data = drv.read_cd_raw(lba)
        if not ok or len(data) != 2352:
            raise RuntimeError(f"LD initialization failed at LBA {lba}: {sense}")


def enter_hd_over_ring(drv: GDROMDrive, bypass: VolatileBypass, *, include_leadin: bool = False) -> bool:
    """Seek via LD to cross the mirror ring and confirm an HD SubQ position."""
    bypass.set_hd_track_mode(is_data=False)
    bypass.write(PAUSE_TARGET_MINUTE, bypass.orig[PAUSE_TARGET_MINUTE])
    if include_leadin:
        # These 16x entries were verified with a lead-out-side LD start.
        entries = (
            (1000, 76000, 0xFFFF), (5500, 72500, 2822), (1000, 120000, 0xFFFF),
            (5500, 64970, 2822), (1000, 85000, 0xFFFF),
            (1000, 150000, 0xFFFF),
        )
    else:
        set_speed_checked(drv, 0xFFFF)
        entries = tuple((1000, lba, 0xFFFF) for lba in (76000, 85000, 95000, 100000, 120000, 150000, 200000))
    for ld_lba, hd_lba, speed in entries:
        cur_spd = drv.peek(0x90F4)
        if cur_spd is not None and cur_spd < 0x10:
            set_speed_checked(drv, HD_READ_SPEED_KBPS)
            for lba in range(100, 1100, 25):
                ok_r, _, _, _ = drv.read_cd_raw(lba, 25)
                if not ok_r:
                    break
            cur_spd = drv.peek(0x90F4)
            if include_leadin:
                print(f"  HD entry re-spun LD -> speed state {cur_spd if cur_spd is not None else -1:02X}", flush=True)
        if include_leadin:
            set_speed_checked(drv, speed)
        drv.seek(ld_lba)
        time.sleep(0.04)
        if include_leadin:
            print(f"  HD entry SEEK {ld_lba} -> {hd_lba}, cap {speed} KB/s (90F4={cur_spd if cur_spd is not None else -1:02X})", flush=True)
        drv.seek(hd_lba)
        time.sleep(0.04)
        if poll_hd_subq(drv, include_leadin=include_leadin):
            return True

    # Retain the direct 120k seek from the earlier successful HD captures.
    drv.seek(120000)
    time.sleep(0.04)
    return poll_hd_subq(drv, include_leadin=include_leadin) is not None


def scan_hd_toc(drv: GDROMDrive, bypass: VolatileBypass = None, max_polls: int = 80):
    """Scan HD Lead-in (trk=0x00) SubQ to discover all HD tracks (Track 3..N) and HD Lead-out."""
    hd_tracks = {}  # tno -> {"num", "start", "data", "area"}
    first_trk = None
    last_trk = None
    hd_leadout = 549150

    print("=== Scanning HD Lead-in (HD TOC via SubQ) ===")
    # Jump cleanly over mirror ring (120k), then step inward cleanly to HD Lead-in (45000 -> trk=00)!
    drv.set_cd_speed(0xFFFF)
    if bypass is not None:
        enter_hd_over_ring(drv, bypass)
    else:
        drv.seek(120000)
        time.sleep(0.05)
    for step_lba in (70000, 55000, 48000, 45500):
        drv.seek(step_lba)
        time.sleep(0.04)
    for sl in (45000, 44950, 44900, 45000):
        drv.seek(sl)
        time.sleep(0.04)
        sq_init = drv.read_subq_raw()
        print(f"  [Scan SEEK {sl}] SubQ={sq_init}")
        for _ in range(max_polls // 2):
            sq = drv.read_subq_raw()
            if not sq:
                time.sleep(0.01)
                continue
            ctl, trk, idx, m, s, f = sq
            if trk != 0x00:
                break
            if idx == 0x64:  # Point A0: first HD track
                first_trk = m
            elif idx == 0x65:  # Point A1: last HD track
                last_trk = m
            elif idx == 0x66:  # Point A2: HD Lead-out (ignore LD Lead-out < 45000!)
                lo = msf_to_lba(m, s, f)
                if lo > 45000:
                    hd_leadout = lo
            elif 3 <= idx <= 99:
                lba = msf_to_lba(m, s, f)
                if idx not in hd_tracks:
                    hd_tracks[idx] = {
                        "num": idx,
                        "start": lba,
                        "data": bool(ctl & 0x04),
                        "area": "HD",
                    }
                    kind = "DATA " if (ctl & 0x04) else "AUDIO"
                    print(f"  Found HD Track {idx:02d} ({kind}): {m:02d}:{s:02d}:{f:02d} (LBA {lba})")
            time.sleep(0.01)
        if first_trk and last_trk and all(t in hd_tracks for t in range(first_trk, last_trk + 1)):
            break

    tracks = [hd_tracks[k] for k in sorted(hd_tracks.keys())]
    if not tracks:
        print("  WARNING: Could not read all HD TOC entries; falling back to single HD track 45000..549150.")
        tracks = [{"num": 3, "start": 45000, "data": True, "area": "HD"}]
    print(f"  HD TOC complete: {len(tracks)} HD track(s), Lead-out LBA {hd_leadout} ({lba_to_msf_str(hd_leadout)})")
    return tracks, hd_leadout


def lock_on_hd(
    drv: GDROMDrive, bypass: VolatileBypass, target_lba: int, is_data: bool = True,
    max_attempts: int = 30, prefetch: int = 0, speed_kbps: int = HD_READ_SPEED_KBPS,
    max_window: int = None, seek_state: dict = None,
):
    """
    Position pickup in HD area slightly before `target_lba` and lock into forward
    READ CD (0xBE) streaming mode. Returns (locked_lba, initial_sector_bytes)
    or None on failure.

    CRITICAL: 0x86F8 (Track 2 MSF) MUST remain at its original value (00 23 37)
    during SEEK commands so SEEK jumps cleanly into the HD area; flip 0x86F8 to
    7A 04 00 only right before READ CD (0xBE) on HD Data tracks!
    """
    sec_type = 0x00 if is_data else 0x04

    def try_read_lock(lba: int, follow_subq: bool = False):
        bypass.write(PAUSE_TARGET_MINUTE, 0x5E)
        set_speed_checked(drv, speed_kbps)
        bypass.set_hd_track_mode(is_data=is_data)
        if follow_subq:
            sq = drv.read_subq_raw()
            if not sq or not (3 <= sq[1] <= 99 and sq[4] < 60 and sq[5] < 75):
                bypass.set_hd_track_mode(is_data=False)
                return None
            cur = msf_to_lba(*sq[3:])
            lba = min(lba, cur + 20)
            if not 1 <= lba - cur <= 38:
                bypass.set_hd_track_mode(is_data=False)
                return None
        t_r = time.monotonic()
        ok, st, sn, d1 = drv.read_cd_raw(lba, 1, sec_type=sec_type)
        if ok and len(d1) == 2352:
            if prefetch:
                ok, _, _, data = drv.read_cd_raw(lba + 1, prefetch, sec_type=sec_type)
                if ok and len(data) == 2352 * prefetch:
                    return lba, d1 + data
            return lba, d1
        print(f"  [try_read_lock LBA {lba} type={sec_type:02X}] FAILED st={st} sn={sn} dt={time.monotonic()-t_r:.2f}s", flush=True)
        bypass.set_hd_track_mode(is_data=False)
        return None

    if target_lba <= 45200:
        def read_near_start(sq):
            if not sq or sq[1] != 3 or sq[4] >= 60 or sq[5] >= 75:
                return None
            current = msf_to_lba(*sq[3:])
            if target_lba - 38 <= current <= target_lba + 8:
                return try_read_lock(target_lba)
            return None

        def should_glide(sq):
            return is_hd_leadin(sq) or (
                sq is not None and sq[1] == 3 and sq[4] < 60 and sq[5] < 75
                and 44850 <= msf_to_lba(*sq[3:]) < target_lba - 38
            )

        def glide_to_start():
            set_speed_checked(drv, speed_kbps)
            ok, status, _, _ = drv.scsi(
                [0x4B, 0, 0, 0, 0, 0, 0, 0, 1, 0], SCSI_IOCTL_DATA_UNSPECIFIED, 0,
            )
            if not ok or status != 0:
                print(f"  [glide] RESUME failed st={status}", flush=True)
                return None
            deadline = time.monotonic() + 12.0
            last_sq = None
            while time.monotonic() < deadline:
                sq = drv.read_subq_raw()
                if sq:
                    last_sq = sq
                if sq and sq[1] == 3 and sq[4] < 60 and sq[5] < 75:
                    current = msf_to_lba(*sq[3:])
                    if target_lba - 38 <= current <= target_lba + 8:
                        print(f"  [glide] reached trk=03 LBA {current}, trying read_lock({target_lba})", flush=True)
                        locked = try_read_lock(target_lba)
                        if locked is not None:
                            return locked
                        break
                    if current > target_lba + 8:
                        print(f"  [glide] overshot to trk=03 LBA {current}", flush=True)
                        break
                if sq and sq[1] in (4, 5):
                    print(f"  [glide] already past Track 3 (trk={sq[1]:02X} LBA {msf_to_lba(*sq[3:])})", flush=True)
                    break
                if sq and sq[1] in (1, 2, 0xAA):
                    print(f"  [glide] dropped to LD trk={sq[1]:02X} LBA {msf_to_lba(*sq[3:])}", flush=True)
                    return None
                time.sleep(0.005)
            print(f"  [glide] ended without lock (last_sq={last_sq})", flush=True)
            drv.scsi([0x4B, 0, 0, 0, 0, 0, 0, 0, 0, 0], SCSI_IOCTL_DATA_UNSPECIFIED, 0)
            if last_sq and is_hd_leadin(last_sq):
                print(f"  [glide] still in HD lead-in, trying direct read_lock({target_lba})", flush=True)
                locked = try_read_lock(target_lba)
                if locked is not None:
                    return locked
            return None

        last_landing = None
        seen_hd_subq_lock = False
        hd_landings = 0
        for attempt in range(min(8, max_attempts)):
            bypass.set_hd_track_mode(is_data=False)
            set_speed_checked(drv, 0xFFFF)
            sq_now = poll_hd_subq(drv, include_leadin=True)
            entered_hd = sq_now is None
            if entered_hd:
                if not enter_hd_over_ring(drv, bypass, include_leadin=True):
                    print(f"  [Lock {target_lba} try {attempt+1}] Could not enter HD")
                    break
                sq_now = poll_hd_subq(drv, polls=5, include_leadin=True)
                if sq_now:
                    hd_landings += 1
                    qst = drv.peek(0x40CA)
                    if qst == 0x0A:
                        seen_hd_subq_lock = True
                    print(f"  HD landed: trk={sq_now[1]:02X} LBA {msf_to_lba(*sq_now[3:])} (40CA={qst if qst is not None else -1:02X})", flush=True)
            if should_glide(sq_now):
                print(f"  [Lock {target_lba} try {attempt+1}] Gliding from the HD lead-in or pregap")
                locked = glide_to_start()
                if locked is not None:
                    return locked
                continue

            locked = read_near_start(sq_now)
            if locked is not None:
                return locked
            set_speed_checked(drv, speed_kbps if attempt % 2 == 0 else 0xFFFF)
            for step_lba in (70000, 55000, 48000, 45500):
                if sq_now and msf_to_lba(*sq_now[3:]) <= step_lba + 2000:
                    continue
                drv.seek(step_lba)
                time.sleep(0.03)
                sq_now = poll_hd_subq(drv, polls=5, include_leadin=True)
                if sq_now:
                    hd_landings += 1
                    qst = drv.peek(0x40CA)
                    if qst == 0x0A:
                        seen_hd_subq_lock = True
                    print(f"  HD approach SEEK {step_lba}: trk={sq_now[1]:02X} "
                          f"LBA {msf_to_lba(*sq_now[3:])} (40CA={qst if qst is not None else -1:02X})", flush=True)
                if not sq_now or should_glide(sq_now):
                    break
            if not sq_now:
                print(f"  [Lock {target_lba} try {attempt+1}] Lost HD while seeking inward")
                continue
            if should_glide(sq_now):
                locked = glide_to_start()
                if locked is not None:
                    return locked
                sq_now = poll_hd_subq(drv, polls=3, include_leadin=True)
                if not sq_now:
                    continue
            locked = read_near_start(sq_now)
            if locked is not None:
                return locked
            if sq_now[1] == 3:
                current = msf_to_lba(*sq_now[3:])
                for _ in range(6):
                    if not target_lba + 8 < current <= target_lba + 4000:
                        break
                    position = max(target_lba - 20, current - 650)
                    drv.seek(position)
                    sq_now = poll_hd_subq(drv, polls=1, include_leadin=True)
                    if should_glide(sq_now):
                        locked = glide_to_start()
                        if locked is not None:
                            return locked
                        break
                    if not sq_now or sq_now[1] != 3:
                        break
                    next_lba = msf_to_lba(*sq_now[3:])
                    print(f"  HD approach SEEK {position}: trk=03 LBA {next_lba}", flush=True)
                    locked = read_near_start(sq_now)
                    if locked is not None:
                        return locked
                    if next_lba >= current:
                        break
                    current = next_lba
            # Vary the final landing around the pregap on successive retries.
            position = (45000, 44980, 44995)[attempt % 3]
            drv.seek(position)
            time.sleep(0.03)
            sq = drv.read_subq_raw()
            if not sq or sq[4] >= 60 or sq[5] >= 75:
                continue
            cur_lba = msf_to_lba(*sq[3:])
            location = f"TOC point {sq[2]:02X}" if is_hd_leadin(sq) else f"LBA {cur_lba}"
            print(f"  [Lock {target_lba} try {attempt+1}] SEEK {position}: trk={sq[1]:02X} {location}")
            if sq[1] not in (0, 3) and sq[1:] == last_landing:
                print("  HD position did not update after a different seek")
                return None
            last_landing = sq[1:]
            if sq[1] == 0 or should_glide(sq):
                locked = glide_to_start()
            else:
                locked = read_near_start(sq)
            if locked is not None:
                drv.last_hd_landings = hd_landings
                drv.last_hd_lock_had_subq_lock = seen_hd_subq_lock
                return locked
        drv.last_hd_landings = hd_landings
        drv.last_hd_lock_had_subq_lock = seen_hd_subq_lock
        if hd_landings > 0 and not seen_hd_subq_lock:
            print(
                "  [Hint] HD area was reached, but live SubQ lock (0x40CA=0x0A) was never observed. "
                "Try opening the tray, rotating the disc ~90 degrees, closing it, and retrying.",
                flush=True,
            )
        return None

    # General HD target (> 45200): first check if head is already right before target_lba
    bypass.set_hd_track_mode(is_data=False)
    sq0 = poll_hd_subq(drv)
    if sq0:
        _, trk0, _, m0, s0, f0 = sq0
        cur0 = msf_to_lba(m0, s0, f0)
        diff0 = target_lba - cur0
        if 3 <= trk0 <= 99 and 1 <= diff0 <= 38:
            d0 = try_read_lock(target_lba, follow_subq=True)
            if d0 is not None:
                return d0
        elif 3 <= trk0 <= 99 and 38 < diff0 <= 500:
            drv.scsi([0x4B, 0, 0, 0, 0, 0, 0, 0, 1, 0], SCSI_IOCTL_DATA_UNSPECIFIED, 0)
            t_start = time.time()
            while time.time() - t_start < 3.0:
                sqg = drv.read_subq_raw()
                if sqg:
                    _, trkg, _, mg, sg, fg = sqg
                    lbag = msf_to_lba(mg, sg, fg)
                    if 3 <= trkg <= 99 and (target_lba - 38) <= lbag < target_lba:
                        d0 = try_read_lock(target_lba, follow_subq=True)
                        if d0 is not None:
                            return d0
                        break
                    elif 3 <= trkg <= 99 and lbag >= target_lba:
                        break
                time.sleep(0.005)

    # Otherwise: keep 0x86F8 at original (Audio) and speed at MAX (0xFFFF) during SEEK!
    set_speed_checked(drv, 0xFFFF)
    in_hd_now = bool(sq0 and 3 <= sq0[1] <= 99)
    if not in_hd_now:
        # Jump cleanly OVER the mirror ring onto HD Track 5 (SEEK 120k), then step inward!
        if not enter_hd_over_ring(drv, bypass):
            return None
        if target_lba < 65000:
            for step_lba in (70000, 55000):
                if step_lba > target_lba:
                    drv.seek(step_lba)
                    time.sleep(0.03)
    seek_max = 442000 if target_lba <= 449000 else 548000

    def initial_seek_est():
        if seek_state is not None and "bias" in seek_state:
            return max(45000, min(seek_max, target_lba - 1500 - int(seek_state["bias"])))
        if target_lba >= 420000:
            return 433000
        return max(45000, target_lba - 120)

    seek_est = initial_seek_est()

    for attempt in range(max_attempts):
        set_speed_checked(drv, 0xFFFF)
        drv.seek(seek_est)
        time.sleep(0.04)
        sq = drv.read_subq_raw()
        if not sq or sq[1] in (1, 2, 0xAA):
            sq = poll_hd_subq(drv, polls=4) or sq
        if not sq:
            seek_est = min(548000, seek_est + 1000)
            continue
        ctl, trk, idx, m, s, f = sq
        cur_lba = msf_to_lba(m, s, f)
        diff = target_lba - cur_lba
        print(
            f"\r  [Lock {target_lba} try {attempt+1:2d}] SEEK {seek_est} -> trk={trk:02X} LBA={cur_lba:6d} (diff={diff:+6d})   ",
            end="",
            flush=True,
        )

        if trk in (1, 2, 0xAA):
            # Dropped back to LD: jump cleanly OVER the mirror ring again!
            if not enter_hd_over_ring(drv, bypass):
                break
            if target_lba < 65000:
                for step_lba in (70000, 55000):
                    if step_lba > target_lba:
                        drv.seek(step_lba)
                        time.sleep(0.03)
            seek_est = initial_seek_est()
            continue
        if trk == 0x00:
            if target_lba < 55000:
                drv.scsi([0x4B, 0, 0, 0, 0, 0, 0, 0, 1, 0], SCSI_IOCTL_DATA_UNSPECIFIED, 0)
                t_start = time.time()
                while time.time() - t_start < 6.0:
                    sq2 = drv.read_subq_raw()
                    if sq2 and sq2[1] == 3:
                        lba2 = msf_to_lba(sq2[3], sq2[4], sq2[5])
                        if 44962 <= lba2 < 45000:
                            d1 = try_read_lock(45000)
                            if d1 is not None:
                                print(f"\n  [Lock {target_lba}] LOCKED ON via Lead-in glide at LBA 45000!")
                                return d1
                            break
                        elif lba2 >= 45000:
                            break
                    time.sleep(0.005)
            seek_est = min(548000, max(79500, seek_est + 1500))
            continue

        if seek_state is not None and 3 <= trk <= 99:
            obs = cur_lba - seek_est
            if 0 <= obs <= 40000:
                prev = seek_state.get("bias")
                seek_state["bias"] = obs if prev is None else int(prev * 0.5 + obs * 0.5)

        if max_window is not None:
            lock_window = max_window
        else:
            lock_window = 120000 if (not is_data and target_lba >= 350000) else 6000
        if 1 <= diff <= lock_window:
            d1 = try_read_lock(target_lba, follow_subq=True)
            if d1 is not None:
                print(f"\n  [Lock {target_lba}] LOCKED ON at LBA {d1[0]}!")
                return d1
            seek_est = min(548000, seek_est + max(100, diff // 3))
        elif diff < 1:
            if target_lba < 55000 and cur_lba > 70000:
                drv.seek(30000)
                time.sleep(0.03)
                seek_est = 78500 + (attempt % 5) * 500
            else:
                step = max(250, min(15000, (-diff) + 250))
                seek_est = max(45000, seek_est - step)
        else:
            step = max(1000, min(25000, diff // 2))
            seek_est = min(seek_max, seek_est + step)

    print()
    return None


# ---------------------------------------------------------------------------
# Mode 1 parity and sector validation
# ---------------------------------------------------------------------------

SECTOR_BYTES = 2352
SYNC = b"\x00" + b"\xff" * 10 + b"\x00"

ECC_DOUBLE = bytes((value << 1) ^ (0x11D if value & 0x80 else 0) for value in range(256))
ECC_DIVIDE_BY_THREE = bytes(sorted(range(256), key=lambda value: value ^ ECC_DOUBLE[value]))

REFERENCE_START = 65000


def compute_ecc(source, major_count, minor_count, major_stride, minor_stride):
    parity = bytearray(2 * major_count)
    for major in range(major_count):
        index = (major // 2) * major_stride + major % 2
        alpha_sum = byte_sum = 0
        for _ in range(minor_count):
            value = source[index]
            alpha_sum = ECC_DOUBLE[alpha_sum ^ value]
            byte_sum ^= value
            index = (index + minor_stride) % len(source)
        first = ECC_DIVIDE_BY_THREE[ECC_DOUBLE[alpha_sum] ^ byte_sum]
        parity[major] = first
        parity[major + major_count] = first ^ byte_sum
    return parity


def valid_mode1_ecc(raw):
    # ECMA-130 Annex A. Check the zero field and both sets of on-disc parity.
    return (
        len(raw) == SECTOR_BYTES
        and raw[2068:2076] == bytes(8)
        and raw[2076:2248] == compute_ecc(raw[12:2076], 86, 24, 2, 86)
        and raw[2248:2352] == compute_ecc(raw[12:2248], 52, 43, 86, 88)
    )

def mode1_header(lba):
    minute, frames = divmod(lba + 150, 4500)
    second, frame = divmod(frames, 75)
    address = bytes(value // 10 * 16 + value % 10 for value in (minute, second, frame))
    return SYNC + address + b"\x01"


def verify_data(raw, lba, count, reference):
    if len(raw) != count * SECTOR_BYTES:
        raise ValueError(f"Wrong transfer length at LBA {lba}")
    for offset in range(count):
        current = lba + offset
        index = offset * SECTOR_BYTES
        sector = raw[index:index + SECTOR_BYTES]
        expected = mode1_header(current)
        if sector[:16] != expected:
            raise ValueError(f"LBA {current}: header {sector[:16].hex()} expected {expected.hex()}")
        if cd_edc_fast(sector[:2064]) != int.from_bytes(sector[2064:2068], "little"):
            raise ValueError(f"LBA {current}: EDC mismatch")
        ref_index = (current - REFERENCE_START) * SECTOR_BYTES
        if 0 <= ref_index < len(reference) and sector != reference[ref_index:ref_index + SECTOR_BYTES]:
            raise ValueError(f"LBA {current}: reference bytes differ")


def check_or_rebuild_ecc(raw, lba):
    repaired = None
    for offset in range(0, len(raw), SECTOR_BYTES):
        sector = raw[offset:offset + SECTOR_BYTES]
        if valid_mode1_ecc(sector):
            continue
        # The header and user data already passed EDC. Rebuild only the fixed
        # zero field and parity, and require the full Redump hash before export.
        if repaired is None:
            repaired = bytearray(raw)
        rebuilt = bytearray(sector)
        rebuilt[2068:2076] = bytes(8)
        rebuilt[2076:2248] = compute_ecc(rebuilt[12:2076], 86, 24, 2, 86)
        rebuilt[2248:2352] = compute_ecc(rebuilt[12:2248], 52, 43, 86, 88)
        repaired[offset:offset + SECTOR_BYTES] = rebuilt
        print(f"Rebuilt Mode 1 parity at LBA {lba + offset // SECTOR_BYTES}")
    return raw if repaired is None else bytes(repaired)

def scramble_mask():
    lfsr = 1
    mask = bytearray(12)
    for _ in range(SECTOR_BYTES - 12):
        value = 0
        for bit in range(8):
            value |= (lfsr & 1) << bit
            lfsr = (lfsr >> 1) | (((lfsr ^ (lfsr >> 1)) & 1) << 14)
        mask.append(value)
    return int.from_bytes(mask, "little")


SCRAMBLE_MASK = scramble_mask()


# ---------------------------------------------------------------------------
# Raw reads
# ---------------------------------------------------------------------------

TRACK3_START = 45000
CHUNK = 25


class ReadFailure(RuntimeError):
    pass


class NativeDrive(DirectCaptureDrive):
    read_subq_raw = GDROMDrive.read_subq_raw
    read_cd_raw = GDROMDrive.read_cd_raw
    read_ld_toc = GDROMDrive.read_ld_toc


def read_raw(drive, pos, count, sec_type=0):
    ok, status, sense, raw = drive.read_cd_raw(pos, count, sec_type=sec_type)
    if not (ok and status == 0 and sense == "00/00/00" and len(raw) == count * SECTOR_BYTES):
        raise ReadFailure(f"READ CD LBA {pos}+{count}: status={status} sense={sense}")
    return raw


# 100-minute firmware boundary (LBA 449,850): initial READ CD locks must occur below
# this boundary and stream continuously across it in 8-sector chunks.
HUNDRED_MIN_LBA = 449850
OUTER_LOCK_ANCHOR = 448800
OUTER_CHUNK = 8
SPEED_CHOICES = (706, 1411, 1764, 2822)

# Volatile-only 20-byte Soft DPD register set for ASUS DRW-24D5MT FW 2.00.
SOFT_DPD_TARGETS = (
    (0x57BE, 0x00),
    (0x5954, 0x07),
    (0x5950, 0x11),
    (0x5721, 0x68),
    (0x57BD, 0x00),
    (0x5732, 0x93),
    (0x549B, 0x30),
    (0x86CE, 0x7A),
    (0x86C3, 0x7A),
    (0x5940, 0x7A),
    (0x594B, 0x7A),
    (0x4867, 0x01),
    (0x90D1, 0x6E),
    (0x9128, 0x10),
    (0x8B2A, 0xE9),
    (0x8B2B, 0xD9),
    (0x5733, 0x40),
    (0x577B, 0x40),
    (0x576A, 0x40),
    (0x8F90, 0x01),
)


# ---------------------------------------------------------------------------
# Basic I/O, drive identity, and safety helpers
# ---------------------------------------------------------------------------

def format_duration(seconds):
    total = max(0.0, float(seconds))
    hours, rem = divmod(total, 3600.0)
    minutes, secs = divmod(rem, 60.0)
    if hours >= 1:
        return f"{int(hours)}h {int(minutes):02d}m {secs:04.1f}s ({total:.1f}s)"
    if minutes >= 1:
        return f"{int(minutes)}m {secs:04.1f}s ({total:.1f}s)"
    return f"{total:.1f}s"


def publish(out, name, data):
    target = out / name
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=out) as temp:
            pending = Path(temp) / name
            pending.write_bytes(data)
            os.link(pending, target)
    if target.read_bytes() != data:
        raise RuntimeError(f"Existing output differs: {target}")


def read_range(drive, start, end, sec_type=0, chunk_size=CHUNK):
    result = bytearray()
    for pos in range(start, end, chunk_size):
        result.extend(read_raw(drive, pos, min(chunk_size, end - pos), sec_type))
    return bytes(result)


def drive_identity(drive):
    info, sense = drive.inquiry()
    identity = (info["vendor"], info["product"], info["rev"]) if info else None
    if identity != ("ASUS", "DRW-24D5MT", "2.00"):
        raise RuntimeError(f"Expected ASUS DRW-24D5MT firmware 2.00: {sense}")
    return " ".join(identity)


def print_tracking_mode(drive):
    dpd_flag = peek_required(drive, 0x8F90)
    trk_reg = peek_required(drive, 0x5950)
    mode_name = {0x00: "DPP", 0x01: "DPD"}.get(dpd_flag, "Unknown")
    print(f"Tracking mode: {mode_name} (0x8F90={dpd_flag:02X}, 0x5950={trk_reg:02X})")


def enable_soft_dpd(drive, original):
    if peek_required(drive, 0x8F90) == 0x01:
        print("Soft DPD: already active (0x8F90=01)")
        return False
    for addr, _ in SOFT_DPD_TARGETS:
        if addr not in original:
            original[addr] = peek_required(drive, addr)
    drive.writable = tuple(original)
    for addr, val in SOFT_DPD_TARGETS:
        if not drive.poke(addr, val):
            raise ReadFailure(f"Soft DPD POKE failed at 0x{addr:04X}")
    print(f"Soft DPD: applied {len(SOFT_DPD_TARGETS)} volatile bytes (0x8F90=00 -> 01, 0x5950=11)")
    return True


def retry(operation, attempts):
    for attempt in range(1, attempts + 1):
        try:
            return operation(attempt)
        except (ReadFailure, ValueError) as exc:
            if attempt == attempts:
                raise
            print(f"Attempt {attempt}/{attempts}: {exc}", flush=True)


@contextmanager
def exclusive_drive(letter):
    import msvcrt

    lockfile = Path(tempfile.gettempdir()) / f"gdrom-cli-{letter[0]}.lock"
    with lockfile.open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError(f"Another GD-ROM CLI process is using {letter}") from exc
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


# ---------------------------------------------------------------------------
# Low-Density (LD) area helpers
# ---------------------------------------------------------------------------

def probe_disc(drive):
    print(drive_identity(drive))
    tracks, leadout = drive.read_ld_toc()
    if not tracks or leadout is None:
        raise RuntimeError("Incomplete LD TOC: expected tracks and lead-out")
    print_tracking_mode(drive)
    print("=== Low-Density (LD) TOC ===")
    for track in tracks:
        kind = "DATA" if track["data"] else "AUDIO"
        print(f"  Track {track['num']:02d} ({kind}): LBA {track['start']}")
    print(f"  LD Lead-out: LBA {leadout}")


def read_ld_layout(drive):
    tracks, leadout = drive.read_ld_toc()
    if (len(tracks) != 2 or [(t["num"], t["data"]) for t in tracks] != [(1, True), (2, False)]
            or tracks[0]["start"] != 0 or leadout is None or not 100 < tracks[1]["start"] < leadout):
        raise ReadFailure("Expected an LD layout with Track 1 Mode 1 data and Track 2 audio")
    return tracks[1]["start"], leadout


def verify_mode1(raw, start, count):
    verify_data(raw, start, count, b"")
    for offset in range(0, len(raw), SECTOR_BYTES):
        if not valid_mode1_ecc(raw[offset:offset + SECTOR_BYTES]):
            raise ReadFailure(f"Mode 1 P/Q ECC mismatch at LBA {start + offset // SECTOR_BYTES}")


def confirms_audio_pregap(drive, lba):
    # READ CD with Q subchannel ties the index and MSF to the requested sector.
    cdb = [0xBE, 0, *lba.to_bytes(4, "big"), 0, 0, 1, 0xF8, 2, 0]
    ok, status, raw, _ = drive.scsi(cdb, SCSI_IOCTL_DATA_IN, SECTOR_BYTES + 16)
    q = raw[SECTOR_BYTES:SECTOR_BYTES + 12]
    return (ok and status == 0 and len(q) == 12 and (q[0] & 0x4F) == 1 and q[1:3] == b"\x02\x00"
            and q[7:10] == mode1_header(lba)[12:15]
            and (crc_hqx(q[:10], 0) ^ 0xFFFF) == int.from_bytes(q[10:12], "big"))


def read_ld_data(drive, audio_start):
    result = bytearray()
    for start in range(0, audio_start, CHUNK):
        count = min(CHUNK, audio_start - start)
        try:
            block = read_raw(drive, start, count)
        except ReadFailure:
            # Crossing from Track 1 Mode 1 into Track 2 audio pregap can return
            # 05/64/00 (Illegal Mode) on multi-sector reads; step 1 sector at a time.
            for lba in range(start, start + count):
                try:
                    sector = read_raw(drive, lba, 1)
                except ReadFailure:
                    if confirms_audio_pregap(drive, lba):
                        return bytes(result)
                    raise
                if sector[:16] != mode1_header(lba):
                    if not confirms_audio_pregap(drive, lba):
                        raise ReadFailure(f"Unexpected Mode 1 header at LBA {lba}; Track 2 INDEX 00 unconfirmed")
                    return bytes(result)
                result.extend(sector)
            continue
        for index in range(count):
            offset = index * SECTOR_BYTES
            lba = start + index
            if block[offset:offset + 16] == mode1_header(lba):
                continue
            # The TOC reports INDEX 01. Confirm INDEX 00 before using an
            # unexpected sector header as a track boundary.
            if not confirms_audio_pregap(drive, lba):
                raise ReadFailure(f"Unexpected Mode 1 header at LBA {lba}; Track 2 INDEX 00 unconfirmed")
            result.extend(block[:offset])
            return bytes(result)
        result.extend(block)
    return bytes(result)


def rip_ld(drive, out):
    print(drive_identity(drive))
    audio_start, leadout = read_ld_layout(drive)
    try:
        set_speed_checked(drive, 1764)
        data = read_ld_data(drive, audio_start)
        count = len(data) // SECTOR_BYTES
        if count <= 100:
            raise ReadFailure("LD data track does not include the recovery sector at LBA 100")
        verify_mode1(data, 0, count)
        print(f"Track 1: LBA 0..{count - 1}, Mode 1 header, EDC and P/Q ECC OK")
        out.mkdir(parents=True, exist_ok=True)
        publish(out, "track01.bin", data)
        print(f"Track 1 SHA-1: {hashlib.sha1(data).hexdigest()}")
        if count < audio_start:
            print(f"Track 2 INDEX 00: LBA {count}..{audio_start - 1}")

        passes = set()
        for _ in range(3):
            read_raw(drive, 100, 1)
            audio = read_range(drive, audio_start, leadout, sec_type=4)
            digest = hashlib.sha1(audio).hexdigest()
            print(f"Track 2 read SHA-1: {digest}")
            if digest in passes:
                publish(out, "track02.raw", audio)
                print(f"Track 2: LBA {audio_start}..{leadout - 1}, two matching reads")
                return
            passes.add(digest)
        raise ReadFailure("Track 2 did not produce two matching reads")
    finally:
        restore(drive, {}, recover_ld=lambda: GDROMDrive.stop_spindle(drive))


# ---------------------------------------------------------------------------
# HD TOC discovery and IP.BIN / sync_offset helpers
# ---------------------------------------------------------------------------

class HDProbeDrive(NativeDrive):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.lead_in = set()
        self.lead_in_polled = False

    def seek(self, lba):
        self.lead_in_polled = False
        return super().seek(lba)

    def read_subq_raw(self):
        position = super().read_subq_raw()
        if self.record_lead_in(position) and not self.lead_in_polled and not hd_toc_complete(self.lead_in):
            self.lead_in_polled = True
            position = self.poll_lead_in(position)
        return position

    def record_lead_in(self, position):
        if position is None:
            return False
        control, track, point, minute, second, frame = position
        if track != 0 or control >> 4 != 1 or not (
            (point == 0x64 and minute == 3)
            or (point == 0x65 and 3 <= minute <= 99)
            or ((3 <= point <= 99 or point == 0x66) and second < 60 and frame < 75
                and msf_to_lba(minute, second, frame) >= TRACK3_START)
        ):
            return False
        self.lead_in.add((point, minute, second, frame, bool(control & 0x04)))
        return True

    def poll_lead_in(self, position):
        start = time.monotonic()
        previous = len(self.lead_in)
        ready = 0
        while time.monotonic() - start < 3.0:
            if self.peek(0x40CA, retries=1) == 0x0A:
                ready += 1
                latest = super().read_subq_raw()
                if latest is not None:
                    position = latest
                    if latest[1] != 0:
                        break
                    self.record_lead_in(latest)
                    if hd_toc_complete(self.lead_in):
                        break
            time.sleep(0.01)
        print(f"HD Lead-in poll: {time.monotonic() - start:.2f}s, "
              f"0x40CA=0x0A {ready} time(s), {len(self.lead_in) - previous} new point value(s)")
        return position


def hd_toc_complete(lead_in, *, report=False):
    tracks = {}
    first = {m for p, m, _, _, _ in lead_in if p == 0x64}
    last = {m for p, m, _, _, _ in lead_in if p == 0x65}
    leadout = {msf_to_lba(m, s, f) for p, m, s, f, _ in lead_in if p == 0x66}
    for point, minute, second, frame, data in sorted(lead_in):
        if 3 <= point <= 99:
            tracks.setdefault(point, set()).add((msf_to_lba(minute, second, frame), data))
    if report:
        print(f"HD Lead-in: A0 first={sorted(first)}, A1 last={sorted(last)}, A2 lead-out={sorted(leadout)}")
        for number, entries in sorted(tracks.items()):
            for lba, data in sorted(entries):
                print(f"  Track {number:02d} ({'DATA' if data else 'AUDIO'}): LBA {lba}")
    if first != {3} or len(last) != 1 or len(leadout) != 1:
        return False
    if set(tracks) != set(range(3, next(iter(last)) + 1)) or any(len(entries) != 1 for entries in tracks.values()):
        return False
    starts = [next(iter(entries))[0] for entries in tracks.values()]
    return starts[0] == TRACK3_START and sorted(set(starts)) == starts and starts[-1] < next(iter(leadout))


def parse_hd_toc(lead_in):
    tracks = {}
    leadout = {msf_to_lba(m, s, f) for p, m, s, f, _ in lead_in if p == 0x66}
    for point, minute, second, frame, data in sorted(lead_in):
        if 3 <= point <= 99:
            tracks.setdefault(point, set()).add((msf_to_lba(minute, second, frame), data))
    parsed = []
    for num, entries in sorted(tracks.items()):
        start, is_data = next(iter(entries))
        parsed.append({"num": num, "start": start, "data": is_data})
    return parsed, next(iter(leadout))


def extract_ip_bin_raw_sectors(stream):
    count = 16
    length = count * SECTOR_BYTES
    mask = SCRAMBLE_MASK.to_bytes(SECTOR_BYTES, "little")
    scrambled_headers = [
        bytes(value ^ key for value, key in zip(mode1_header(TRACK3_START + idx), mask[:16]))
        for idx in range(count)
    ]
    candidate_offsets = []
    seen = set()
    for idx in range(min(4, count)):
        pos = stream.find(scrambled_headers[idx])
        while pos != -1:
            base = pos - idx * SECTOR_BYTES
            if 0 <= base <= len(stream) - length and base not in seen:
                seen.add(base)
                candidate_offsets.append(base)
            pos = stream.find(scrambled_headers[idx], pos + 1)

    best_offset = None
    best_sectors = {}
    last_error = "no Mode 1 Sync with a full 16-sector IP.BIN window"
    for base in candidate_offsets:
        sectors = {}
        for idx in range(count):
            pos = base + idx * SECTOR_BYTES
            sec = (int.from_bytes(stream[pos:pos + SECTOR_BYTES], "little") ^ SCRAMBLE_MASK).to_bytes(
                SECTOR_BYTES, "little"
            )
            try:
                verify_mode1(sec, TRACK3_START + idx, 1)
                sectors[idx] = sec
            except (ReadFailure, ValueError) as exc:
                last_error = str(exc)
        if len(sectors) > len(best_sectors):
            best_offset = base - SECTOR_BYTES
            best_sectors = sectors
        if len(best_sectors) == count:
            break
    return best_offset, best_sectors, last_error


def extract_ip_bin_sectors(stream):
    offset, raw_sectors, last_error = extract_ip_bin_raw_sectors(stream)
    return offset, {idx: sec[16:2064] for idx, sec in raw_sectors.items()}, last_error


def read_ip_bin_cdda(drive, bypass, speed_kbps, max_passes=5, collected=None, sync_offset=None):
    seed = TRACK3_START - 1
    if collected is None:
        collected = {}
    last_error = "IP.BIN CD-DA capture failed"
    for pass_no in range(1, max_passes + 1):
        locked = lock_on_hd(
            drive, bypass, seed, is_data=False,
            max_attempts=5 if pass_no == 1 else 3,
            prefetch=1, speed_kbps=speed_kbps,
        )
        if locked is None or locked[0] != seed:
            last_error = f"could not lock to LBA {seed} in CD-DA mode"
            if pass_no == 1:
                raise ReadFailure(last_error)
            break
        stream = read_raw(drive, seed, 18, sec_type=4)
        offset, sectors, err = extract_ip_bin_sectors(stream)
        if offset is not None:
            if sync_offset is None:
                sync_offset = offset
            for idx, data in sectors.items():
                if idx not in collected:
                    collected[idx] = data
        if err:
            last_error = err
        missing = [TRACK3_START + i for i in range(16) if i not in collected]
        print(f"CD-DA capture (pass {pass_no}): LBA {seed}..{seed + len(stream) // SECTOR_BYTES - 1}, "
              f"{len(stream)} bytes, pass_ok={len(sectors)}/16, total_ok={len(collected)}/16"
              + (f" (missing: {missing})" if missing else ""))
        if len(collected) == 16:
            ip_bin = b"".join(collected[i] for i in range(16))
            if not ip_bin.startswith(b"SEGA SEGAKATANA "):
                raise ReadFailure("missing Dreamcast IP.BIN header")
            samples = f" ({sync_offset // 4:+d} stereo samples)" if sync_offset % 4 == 0 else ""
            title = ip_bin[0x80:0x100].decode("ascii", "replace").strip(" \x00")
            product = ip_bin[0x40:0x4A].decode("ascii", "replace").strip()
            version = ip_bin[0x4A:0x50].decode("ascii", "replace").strip()
            print(f"CD-DA Sync offset relative to nominal LBA {TRACK3_START}: {sync_offset:+d} bytes{samples}")
            print(f"IP.BIN: {title} | {product} {version} | {len(ip_bin)} bytes | Mode 1 EDC and P/Q ECC OK (passes={pass_no})")
            return ip_bin, sync_offset
        if pass_no < max_passes:
            try:
                read_raw(drive, seed + 64, 16, sec_type=4)
            except ReadFailure:
                pass
    missing = [TRACK3_START + i for i in range(16) if i not in collected]
    raise ReadFailure(f"incomplete IP.BIN after {max_passes} CD-DA passes ({len(collected)}/16 OK, missing={missing}; {last_error})")


def capture_ip_bin_and_seed(drive, bypass, speed_kbps=2822, max_passes=6):
    seed = TRACK3_START - 1
    collected = {}
    sync_offset = None
    last_stream = b""
    last_error = "IP.BIN CD-DA capture failed"
    speed_candidates = [speed_kbps] + [s for s in (1764, 1411) if s < speed_kbps]
    for spd_idx, spd in enumerate(speed_candidates):
        if spd_idx > 0:
            print(f"IP.BIN CD-DA fallback: retrying at {spd} KB/s (collected={len(collected)}/16)", flush=True)
        for pass_no in range(1, max_passes + 1):
            locked = lock_on_hd(
                drive, bypass, seed, is_data=False,
                max_attempts=3 if pass_no == 1 else 2,
                prefetch=1, speed_kbps=spd,
            )
            if locked is None or locked[0] != seed:
                last_error = f"could not lock to LBA {seed} in CD-DA mode at {spd} KB/s"
                break
            try:
                stream = read_raw(drive, seed, 18, sec_type=4)
            except ReadFailure as exc:
                last_error = str(exc)
                break
            last_stream = stream
            offset, raw_sectors, err = extract_ip_bin_raw_sectors(stream)
            if offset is not None:
                if sync_offset is None:
                    sync_offset = offset
                for idx, sec in raw_sectors.items():
                    if idx not in collected:
                        collected[idx] = sec
            if err:
                last_error = err
            missing = [TRACK3_START + i for i in range(16) if i not in collected]
            print(f"IP.BIN seed (pass {pass_no}, {spd} KB/s): pass_ok={len(raw_sectors)}/16, total_ok={len(collected)}/16"
                  + (f" (missing: {missing})" if missing else ""), flush=True)
            if len(collected) == 16:
                raw_16 = b"".join(collected[i] for i in range(16))
                ip_bin = b"".join(collected[i][16:2064] for i in range(16))
                if not ip_bin.startswith(b"SEGA SEGAKATANA "):
                    raise ReadFailure("missing Dreamcast IP.BIN header")
                title = ip_bin[0x80:0x100].decode("ascii", "replace").strip(" \x00")
                product = ip_bin[0x40:0x4A].decode("ascii", "replace").strip()
                version = ip_bin[0x4A:0x50].decode("ascii", "replace").strip()
                print(f"IP.BIN verified: {title} | {product} {version} | Sync offset {sync_offset:+d} B", flush=True)
                return raw_16, sync_offset, last_stream
            if pass_no < max_passes:
                try:
                    read_raw(drive, seed + 64, 16, sec_type=4)
                except ReadFailure:
                    pass
    missing = [TRACK3_START + i for i in range(16) if i not in collected]
    raise ReadFailure(f"incomplete IP.BIN after trying {speed_candidates} KB/s ({len(collected)}/16 OK, missing={missing}; {last_error})")


def probe_hd(drive):
    print(drive_identity(drive))
    audio_start, _ = read_ld_layout(drive)
    print_tracking_mode(drive)
    original = {}
    try:
        set_speed_checked(drive, 2822)
        read_raw(drive, 100, 1)
        data_end = len(read_ld_data(drive, audio_start)) // SECTOR_BYTES
        if data_end <= 100:
            raise ReadFailure("LD data track does not include the recovery sector at LBA 100")
        read_range(drive, 100, min(data_end, 1100))

        bypass = VolatileBypass(drive)
        bypass.save_original()
        original = dict(bypass.orig)
        drive.writable = tuple(original)
        enable_soft_dpd(drive, original)
        bypass.apply(force_data_mode=False)
        ip_bin = None
        collected = {}
        sync_offset = None
        for speed_kbps in (2822, 1764):
            print(f"IP.BIN CD-DA speed cap: {speed_kbps} KB/s")
            try:
                ip_bin, sync_offset = read_ip_bin_cdda(
                    drive, bypass, speed_kbps, max_passes=5, collected=collected, sync_offset=sync_offset,
                )
                break
            except ReadFailure as exc:
                print(f"IP.BIN CD-DA read failed: {exc}")
                try:
                    read_raw(drive, TRACK3_START + 63, 16, sec_type=4)
                except ReadFailure:
                    pass

        bypass.set_hd_track_mode(is_data=False)
        set_speed_checked(drive, 2822)
        for lba in (55000, 44950, 44900):
            if hd_toc_complete(drive.lead_in):
                break
            ok, _, sense = drive.seek(lba)
            print(f"HD Lead-in SEEK {lba}: ok={ok} sense={sense}")
            if ok:
                print(f"  SubQ={drive.read_subq_raw()}")
        print(f"Final SubQ={drive.read_subq_raw()}; 0x40CA={peek_required(drive, 0x40CA):02X}")
        if hd_toc_complete(drive.lead_in, report=True):
            print("HD TOC complete")
            return ip_bin
        if ip_bin is not None:
            print("HD TOC incomplete")
            return ip_bin
        raise ReadFailure("Neither the complete HD TOC nor IP.BIN could be verified")
    finally:
        restore(drive, original, recover_ld=lambda: GDROMDrive.stop_spindle(drive))


# ---------------------------------------------------------------------------
# ECMA-130 RS(P/Q) software ECC and CD-DA descrambling
# ---------------------------------------------------------------------------

def decode_cdda_shifted(raw, carry, carry_len):
    if carry_len == 0:
        shifted = raw
        new_carry = b""
    else:
        shifted = carry + raw[:-carry_len]
        new_carry = raw[-carry_len:]
    decoded = bytearray()
    for index in range(0, len(shifted), SECTOR_BYTES):
        sector = int.from_bytes(shifted[index:index + SECTOR_BYTES], "little") ^ SCRAMBLE_MASK
        decoded.extend(sector.to_bytes(SECTOR_BYTES, "little"))
    return bytes(decoded), new_carry


_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_EXP[_i + 255] = _x
    _GF_LOG[_x] = _i
    _x = (_x << 1) ^ (0x11D if _x & 0x80 else 0)


def _ecc_correct_pass(buf, major_count, minor_count, major_stride, minor_stride, parity_offset, data_len):
    """Correct 1-byte errors per ECMA-130 P or Q codeword in-place (buf is sector[12:])."""
    n = minor_count + 2
    fixed = 0
    for major in range(major_count):
        idxs = []
        pos = (major // 2) * major_stride + (major % 2)
        for _ in range(minor_count):
            idxs.append(pos)
            pos = (pos + minor_stride) % data_len
        idxs.append(parity_offset + major)
        idxs.append(parity_offset + major + major_count)
        s0 = 0
        s1 = 0
        for i in idxs:
            v = buf[i]
            s0 ^= v
            s1 = ((s1 << 1) ^ (0x11D if s1 & 0x80 else 0)) ^ v
        if s0 == 0 or s1 == 0:
            continue
        k = (n - 1) - ((_GF_LOG[s1] - _GF_LOG[s0]) % 255)
        if 0 <= k < n:
            buf[idxs[k]] ^= s0
            fixed += 1
    return fixed


def repair_mode1_chunk_with_indices(raw, start_lba):
    """Apply iterative ECMA-130 P/Q RS decoding on any sector in chunk failing header/EDC."""
    repaired = None
    repaired_idxs = []
    count = len(raw) // SECTOR_BYTES
    for idx in range(count):
        off = idx * SECTOR_BYTES
        sec = raw[off:off + SECTOR_BYTES]
        lba = start_lba + idx
        expected_hdr = mode1_header(lba)
        if sec[:16] == expected_hdr and cd_edc_fast(sec[:2064]) == int.from_bytes(sec[2064:2068], "little"):
            continue
        buf = bytearray(sec[12:])
        for _ in range(3):
            f_p = _ecc_correct_pass(buf, 86, 24, 2, 86, 2064, 2064)
            f_q = _ecc_correct_pass(buf, 52, 43, 86, 88, 2236, 2236)
            if f_p == 0 and f_q == 0:
                break
        cand = SYNC + bytes(buf)
        if cand[:16] == expected_hdr and cd_edc_fast(cand[:2064]) == int.from_bytes(cand[2064:2068], "little"):
            if repaired is None:
                repaired = bytearray(raw)
            repaired[off:off + SECTOR_BYTES] = cand
            repaired_idxs.append(idx)
            print(f"RS(P/Q) software-corrected LBA {lba}", flush=True)
    return (raw if repaired is None else bytes(repaired)), repaired_idxs


# ---------------------------------------------------------------------------
# HD session management
# ---------------------------------------------------------------------------

def _recover_ld_spindle(drive):
    stopped, sense = GDROMDrive.stop_spindle(drive)
    if stopped:
        time.sleep(0.5)
        drive.seek(100)
        time.sleep(0.2)
    return stopped, sense


@contextmanager
def generic_hd_session(letter, spin_kbps=2822):
    with HDProbeDrive(letter) as drive:
        audio_start, ld_leadout = read_ld_layout(drive)
        original = {}
        try:
            set_speed_checked(drive, spin_kbps)
            read_raw(drive, 100, 1)
            safe_data_end = max(101, audio_start - 150)
            read_range(drive, 100, min(safe_data_end, 1100))
            speed_state = peek_required(drive, 0x90F4)
            if speed_state < 0x10 and ld_leadout > audio_start:
                read_range(drive, audio_start, min(ld_leadout, audio_start + 1500), sec_type=4)
                speed_state = peek_required(drive, 0x90F4)
            print(f"LD primed for generic HD entry (speed state {speed_state:02X})", flush=True)

            bypass = VolatileBypass(drive)
            bypass.save_original()
            original = dict(bypass.orig)
            drive.writable = tuple(original)
            enable_soft_dpd(drive, original)
            bypass.apply(force_data_mode=False)
            yield drive, bypass
        finally:
            restore(drive, original, recover_ld=lambda: _recover_ld_spindle(drive))


# ---------------------------------------------------------------------------
# HD DATA streaming: Mode 1 (hardware L-EC, 8-sector zero-CPU burst)
# ---------------------------------------------------------------------------

def reacquire_generic_mode1(drive, bypass, target, track_start, partial, speed_kbps=2822, seek_state=None):
    # Initial READ CD lock must stay below the 100-minute boundary (LBA 449,850).
    anchor = max(track_start, min(target, OUTER_LOCK_ANCHOR))
    # Preload the last <=100 verified sectors before locking so disk I/O never stalls streaming.
    checkpoint = b""
    tail_start = target
    if target > track_start and partial.exists() and partial.stat().st_size > 0:
        tail_start = max(track_start, target - 100)
        with partial.open("rb") as saved:
            saved.seek((tail_start - track_start) * SECTOR_BYTES)
            checkpoint = saved.read((target - tail_start) * SECTOR_BYTES)
        if len(checkpoint) != (target - tail_start) * SECTOR_BYTES:
            raise ReadFailure(f"Short Mode 1 checkpoint before LBA {target}")

    lock = lock_on_hd(
        drive, bypass, anchor, is_data=True,
        max_attempts=6, prefetch=0, speed_kbps=speed_kbps,
        max_window=15000, seek_state=seek_state,
    )
    if lock is None:
        raise ReadFailure(f"Could not lock Mode 1 stream at/before LBA {target}")
    locked_lba, raw = lock
    if len(raw) > SECTOR_BYTES:
        raw = raw[:SECTOR_BYTES]
    if locked_lba > target:
        raise ReadFailure(f"Mode 1 lock landed at LBA {locked_lba} > target {target}")
    if locked_lba < track_start:
        raise ReadFailure(f"Mode 1 lock landed before track start ({locked_lba} < {track_start}); cannot cross track boundary in Mode 1")
    if locked_lba == target:
        verify_data(raw, locked_lba, 1, b"")
        print(f"Locked Mode 1 directly at LBA {locked_lba} @ {speed_kbps} KB/s", flush=True)
        return raw

    print(f"Locked Mode 1 at LBA {locked_lba}; catching up to {target} @ {speed_kbps} KB/s (zero-CPU warmup)", flush=True)
    cur_lba = locked_lba + 1
    # Fast-forward without disk I/O or per-sector verification until the checkpoint tail.
    if cur_lba < tail_start:
        while cur_lba < tail_start:
            step = min(OUTER_CHUNK, tail_start - cur_lba)
            read_raw(drive, cur_lba, step, sec_type=0)
            cur_lba += step

    matched = 0
    last_match = cur_lba - 1
    if locked_lba >= tail_start:
        base = (locked_lba - tail_start) * SECTOR_BYTES
        expected = checkpoint[base:base + SECTOR_BYTES]
        if raw == expected or check_or_rebuild_ecc(raw, locked_lba) == expected:
            matched += 1
            last_match = locked_lba
    while cur_lba < target:
        step = min(OUTER_CHUNK, target - cur_lba)
        chunk_raw = read_raw(drive, cur_lba, step, sec_type=0)
        base = (cur_lba - tail_start) * SECTOR_BYTES
        for idx in range(step):
            off = idx * SECTOR_BYTES
            sec = chunk_raw[off:off + SECTOR_BYTES]
            expected = checkpoint[base + off:base + off + SECTOR_BYTES]
            if sec == expected or check_or_rebuild_ecc(sec, cur_lba + idx) == expected:
                matched += 1
                last_match = cur_lba + idx
            else:
                raise ReadFailure(f"Mode 1 warmup disagrees with checkpoint at LBA {cur_lba + idx}")
        cur_lba += step
    if checkpoint and (matched == 0 or last_match != target - 1):
        raise ReadFailure(f"Mode 1 warmup did not confirm checkpoint tail at LBA {target - 1}")
    return b""


def _flush_mode1_chunks(partial, pos, target_end, track_start, raw_chunks):
    cur_pos = pos
    bad_exc = None
    t_v = time.monotonic()
    next_report = pos + 50000
    with partial.open("ab") as output:
        for chunk_pos, count, raw in raw_chunks:
            out_buf = bytearray()
            for idx in range(count):
                off = idx * SECTOR_BYTES
                sec = raw[off:off + SECTOR_BYTES]
                try:
                    verify_data(sec, chunk_pos + idx, 1, b"")
                    if not valid_mode1_ecc(sec):
                        sec = check_or_rebuild_ecc(sec, chunk_pos + idx)
                        if not valid_mode1_ecc(sec):
                            raise ValueError(f"Mode 1 P/Q ECC invalid at LBA {chunk_pos + idx}")
                    out_buf.extend(sec)
                    cur_pos += 1
                except ValueError as exc:
                    bad_exc = exc
                    break
            if out_buf:
                output.write(out_buf)
            if cur_pos >= next_report and cur_pos < target_end:
                pct = (cur_pos - track_start) * 100.0 / (target_end - track_start)
                print(f"  Verifying Mode 1: LBA {cur_pos - 1} ({pct:5.1f}%, {time.monotonic() - t_v:.1f}s)", flush=True)
                next_report = cur_pos + 50000
            if bad_exc is not None:
                break
        output.flush()
    pct = (cur_pos - track_start) * 100.0 / (target_end - track_start)
    print(f"Verified & saved Mode 1 through LBA {cur_pos - 1} ({pct:5.1f}%, "
          f"+{cur_pos - pos} sectors in {time.monotonic() - t_v:.1f}s)", flush=True)
    if bad_exc is not None:
        raise bad_exc


def write_generic_mode1_stream(drive, partial, pos, target_end, track_start, seed=b"", defer_on_complete=False):
    print(f"Streaming Mode 1 (hardware L-EC) LBA {pos}..{target_end - 1} (8-sector zero-CPU burst)", flush=True)
    started = time.monotonic()
    start_pos = pos
    read_pos = pos
    report_at = read_pos + 10000
    raw_chunks = []
    if seed:
        raw_chunks.append((read_pos, 1, seed))
        read_pos += 1

    read_exc = None
    try:
        while read_pos < target_end:
            count = min(OUTER_CHUNK, target_end - read_pos)
            try:
                raw = read_raw(drive, read_pos, count, sec_type=0)
            except ReadFailure:
                if count == 1 or read_pos >= HUNDRED_MIN_LBA:
                    raise
                count = 1
                print(f"Retrying LBA {read_pos} with single-sector Mode 1 read", flush=True)
                raw = read_raw(drive, read_pos, count, sec_type=0)
            raw_chunks.append((read_pos, count, raw))
            read_pos += count
            if read_pos >= report_at or read_pos == target_end:
                elapsed = max(time.monotonic() - started, 0.001)
                kbps = (read_pos - start_pos) * SECTOR_BYTES / 1024.0 / elapsed
                pct = (read_pos - track_start) * 100.0 / (target_end - track_start)
                print(f"Buffered Mode 1 through LBA {read_pos - 1} ({pct:5.1f}%, +{read_pos - start_pos} sectors, "
                      f"{elapsed:.1f}s, {kbps:.0f} KB/s)", flush=True)
                report_at = read_pos + 10000
    except Exception as exc:
        read_exc = exc

    if defer_on_complete and read_exc is None and read_pos >= target_end:
        return (pos, raw_chunks)

    if raw_chunks:
        _flush_mode1_chunks(partial, pos, target_end, track_start, raw_chunks)
    if read_exc is not None:
        raise read_exc
    return None


# ---------------------------------------------------------------------------
# HD DATA streaming: CD-DA + software ECMA-130 RS(P/Q) ECC
# ---------------------------------------------------------------------------

def reacquire_generic_cdda(drive, bypass, target, track_start, partial, sync_offset, speed_kbps=1764, seek_state=None):
    delta, byte_off = divmod(sync_offset, SECTOR_BYTES)
    carry_len = (SECTOR_BYTES - byte_off) % SECTOR_BYTES
    anchor_lba = max(track_start, min(target - 1, OUTER_LOCK_ANCHOR))
    nominal_anchor = anchor_lba + delta
    if nominal_anchor < TRACK3_START - 1:
        nominal_anchor = TRACK3_START - 1

    checkpoint = b""
    tail_start = target
    if target > track_start and partial.exists() and partial.stat().st_size > 0:
        tail_start = max(track_start, target - 100)
        with partial.open("rb") as saved:
            saved.seek((tail_start - track_start) * SECTOR_BYTES)
            checkpoint = saved.read((target - tail_start) * SECTOR_BYTES)
        if len(checkpoint) != (target - tail_start) * SECTOR_BYTES:
            raise ReadFailure(f"Short CD-DA checkpoint before LBA {target}")

    lock = lock_on_hd(
        drive, bypass, nominal_anchor, is_data=False,
        max_attempts=6, prefetch=0, speed_kbps=speed_kbps,
        max_window=7500, seek_state=seek_state,
    )
    if lock is None:
        raise ReadFailure(f"Could not reacquire CD-DA stream before LBA {target}")
    locked_nom, raw = lock
    if len(raw) > SECTOR_BYTES:
        raw = raw[:SECTOR_BYTES]
    actual_lba = locked_nom - delta
    if actual_lba > target:
        raise ReadFailure(f"CD-DA reacquire landed at LBA {actual_lba} > target {target}")
    if actual_lba == target and carry_len == 0:
        # Rare exact-boundary lock with zero byte offset.
        header_mask = SCRAMBLE_MASK.to_bytes(SECTOR_BYTES, "little")[:16]
        header = bytes(v ^ m for v, m in zip(raw[:16], header_mask))
        if header != mode1_header(actual_lba):
            raise ReadFailure(f"CD-DA seed at nom={locked_nom} (LBA {actual_lba}): header {header.hex()} mismatch")
        return b"", locked_nom

    header_mask = SCRAMBLE_MASK.to_bytes(SECTOR_BYTES, "little")[:16]
    if carry_len == 0:
        header = bytes(v ^ m for v, m in zip(raw[:16], header_mask))
        if header != mode1_header(actual_lba):
            raise ReadFailure(f"CD-DA seed at nom={locked_nom} (LBA {actual_lba}): header {header.hex()} mismatch")
        carry = b""
        cur_lba = actual_lba + 1
        next_nom = locked_nom + 1
    else:
        carry = raw[byte_off:SECTOR_BYTES]
        header = bytes(v ^ m for v, m in zip(carry[:16], header_mask))
        if header != mode1_header(actual_lba):
            raise ReadFailure(f"CD-DA seed at nom={locked_nom} (LBA {actual_lba}): header {header.hex()} mismatch")
        cur_lba = actual_lba
        next_nom = locked_nom + 1

    print(f"Reacquired CD-DA at LBA {cur_lba} (nom {locked_nom}); catching up to {target} @ {speed_kbps} KB/s", flush=True)
    if cur_lba < tail_start:
        while cur_lba < tail_start:
            step = min(CHUNK, tail_start - cur_lba)
            chunk_raw = read_raw(drive, next_nom, step, sec_type=4)
            cur_lba += step
            next_nom += step
        if carry_len:
            carry = chunk_raw[-carry_len:]
    matched = 0
    noisy = 0
    last_match = cur_lba - 1
    while cur_lba < target:
        step = min(CHUNK, target - cur_lba)
        chunk_raw = read_raw(drive, next_nom, step, sec_type=4)
        decoded, carry = decode_cdda_shifted(chunk_raw, carry, carry_len)
        base = (cur_lba - tail_start) * SECTOR_BYTES
        for idx in range(step):
            off = idx * SECTOR_BYTES
            if decoded[off:off + SECTOR_BYTES] == checkpoint[base + off:base + off + SECTOR_BYTES]:
                matched += 1
                last_match = cur_lba + idx
            else:
                noisy += 1
        cur_lba += step
        next_nom += step
    if checkpoint and (matched == 0 or (target - 1 - last_match) > 25):
        raise ReadFailure(f"CD-DA warmup could not confirm sync near LBA {target - 1} (last_match={last_match})")
    if noisy:
        print(f"Warmup sync confirmed at LBA {last_match} (matched={matched}, skipped {noisy} noisy verified sectors)", flush=True)
    return carry, next_nom


def write_generic_cdda_stream(drive, partial, pos, target_end, track_start, sync_offset, carry, next_nom):
    _, byte_off = divmod(sync_offset, SECTOR_BYTES)
    carry_len = (SECTOR_BYTES - byte_off) % SECTOR_BYTES
    print(f"Streaming Mode 1 DATA via CD-DA LBA {pos}..{target_end - 1} (nom start {next_nom}, zero-CPU burst)", flush=True)
    started = time.monotonic()
    start_pos = pos
    read_pos = pos
    report_at = read_pos + 10000
    raw_chunks = []
    read_exc = None
    try:
        while read_pos < target_end:
            count = min(CHUNK, target_end - read_pos)
            try:
                raw = read_raw(drive, next_nom, count, sec_type=4)
            except ReadFailure:
                if count == 1:
                    raise
                count = 1
                print(f"Retrying LBA {read_pos} (nom {next_nom}) with single-sector CD-DA read", flush=True)
                raw = read_raw(drive, next_nom, count, sec_type=4)
            raw_chunks.append((read_pos, count, raw))
            read_pos += count
            next_nom += count
            if read_pos >= report_at or read_pos == target_end:
                elapsed = max(time.monotonic() - started, 0.001)
                kbps = (read_pos - start_pos) * SECTOR_BYTES / 1024.0 / elapsed
                pct = (read_pos - track_start) * 100.0 / (target_end - track_start)
                print(f"Buffered CD-DA through LBA {read_pos - 1} ({pct:5.1f}%, +{read_pos - start_pos} sectors, "
                      f"{elapsed:.1f}s, {kbps:.0f} KB/s)", flush=True)
                report_at = read_pos + 10000
    except Exception as exc:
        read_exc = exc

    if raw_chunks:
        cur_pos = pos
        bad_exc = None
        t_v = time.monotonic()
        with partial.open("ab") as output:
            for chunk_pos, count, raw in raw_chunks:
                decoded, carry = decode_cdda_shifted(raw, carry, carry_len)
                decoded, _ = repair_mode1_chunk_with_indices(decoded, chunk_pos)
                out_buf = bytearray()
                for idx in range(count):
                    off = idx * SECTOR_BYTES
                    sec = decoded[off:off + SECTOR_BYTES]
                    lba = chunk_pos + idx
                    try:
                        verify_data(sec, lba, 1, b"")
                        if not valid_mode1_ecc(sec):
                            sec = check_or_rebuild_ecc(sec, lba)
                            if not valid_mode1_ecc(sec):
                                raise ValueError(f"Mode 1 P/Q ECC invalid at LBA {lba}")
                        out_buf.extend(sec)
                        cur_pos += 1
                    except ValueError as exc:
                        bad_exc = exc
                        break
                if out_buf:
                    output.write(out_buf)
                if bad_exc is not None:
                    break
            output.flush()
        pct = (cur_pos - track_start) * 100.0 / (target_end - track_start)
        print(f"Verified & saved CD-DA through LBA {cur_pos - 1} ({pct:5.1f}%, "
              f"+{cur_pos - start_pos} sectors in {time.monotonic() - t_v:.1f}s)", flush=True)
        if bad_exc is not None:
            raise bad_exc
    if read_exc is not None:
        raise read_exc


# ---------------------------------------------------------------------------
# HD AUDIO track ripping (CD-DA with sync_offset alignment + multi-pass match)
# ---------------------------------------------------------------------------

def read_generic_hd_audio_pass(drive, bypass, start, end, sync_offset, speed_kbps=1764, seek_state=None):
    delta, byte_off = divmod(sync_offset, SECTOR_BYTES)
    extra = 1 if byte_off > 0 else 0
    nom_start = start + delta
    nom_end = end + delta + extra
    anchor_nom = min(nom_start, OUTER_LOCK_ANCHOR)

    lock = lock_on_hd(
        drive, bypass, anchor_nom, is_data=False,
        max_attempts=6, prefetch=0, speed_kbps=speed_kbps,
        max_window=7500, seek_state=seek_state,
    )
    if lock is None:
        raise ReadFailure(f"Could not lock CD-DA for HD AUDIO LBA {start}..{end - 1}")
    locked_nom, first_raw = lock
    if len(first_raw) > SECTOR_BYTES:
        first_raw = first_raw[:SECTOR_BYTES]
    if locked_nom > nom_start:
        raise ReadFailure(f"HD AUDIO lock landed at nom {locked_nom} > nom_start {nom_start}")

    print(f"Locked HD AUDIO at nom {locked_nom} (target nom {nom_start}..{nom_end - 1} @ {speed_kbps} KB/s)", flush=True)
    buf = bytearray()
    cur_nom = locked_nom
    if cur_nom == nom_start:
        buf.extend(first_raw)
        cur_nom += 1
    else:
        cur_nom += 1
        while cur_nom < nom_start:
            step = min(CHUNK, nom_start - cur_nom)
            read_raw(drive, cur_nom, step, sec_type=4)
            cur_nom += step

    started = time.monotonic()
    total_nom = nom_end - nom_start
    report_at = cur_nom + 10000
    while cur_nom < nom_end:
        step = min(CHUNK, nom_end - cur_nom)
        raw = read_raw(drive, cur_nom, step, sec_type=4)
        buf.extend(raw)
        cur_nom += step
        if cur_nom >= report_at or cur_nom == nom_end:
            elapsed = max(time.monotonic() - started, 0.001)
            done = cur_nom - nom_start
            kbps = done * SECTOR_BYTES / 1024.0 / elapsed
            print(f"  HD AUDIO progress: {done}/{total_nom} nominal sectors ({elapsed:.1f}s, {kbps:.0f} KB/s)", flush=True)
            report_at = cur_nom + 10000

    expected_bytes = (end - start) * SECTOR_BYTES
    aligned = bytes(buf[byte_off:byte_off + expected_bytes])
    if len(aligned) != expected_bytes:
        raise ReadFailure(f"HD AUDIO length mismatch: got {len(aligned)}, expected {expected_bytes}")
    return aligned


# ---------------------------------------------------------------------------
# Offline GDI verification
# ---------------------------------------------------------------------------

def verify_disc(out):
    gdi_path = out / "disc.gdi"
    if not gdi_path.exists():
        raise RuntimeError(f"Missing {gdi_path}")
    lines = [line.strip() for line in gdi_path.read_text(encoding="ascii").splitlines() if line.strip()]
    count = int(lines[0])
    entries = []
    for line in lines[1:1 + count]:
        parts = line.split()
        entries.append((int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3]), parts[4]))
    for num, start, kind, sec_size, name in entries:
        path = out / name
        if not path.exists():
            raise RuntimeError(f"Missing track file: {path}")
        size = path.stat().st_size
        if size == 0 or size % sec_size != 0:
            raise RuntimeError(f"Invalid size for {name}: {size}")
        sectors = size // sec_size
        digest = hashlib.sha1()
        if kind == 4:
            t_v = time.monotonic()
            next_report = start + 50000
            with path.open("rb") as fh:
                lba = start
                while chunk := fh.read(CHUNK * SECTOR_BYTES):
                    n = len(chunk) // SECTOR_BYTES
                    verify_mode1(chunk, lba, n)
                    digest.update(chunk)
                    lba += n
                    if sectors >= 50000 and lba >= next_report and lba < start + sectors:
                        pct = (lba - start) * 100.0 / sectors
                        print(f"  Verifying Track {num:02d} ({name}): {pct:5.1f}% "
                              f"({lba - start}/{sectors} sectors, {time.monotonic() - t_v:.1f}s)", flush=True)
                        next_report = lba + 50000
            print(f"Track {num:02d} DATA  ({name}): LBA {start}..{start + sectors - 1} ({sectors} sectors, "
                  f"Mode 1 EDC+P/Q ECC OK) SHA-1={digest.hexdigest()}", flush=True)
        else:
            with path.open("rb") as fh:
                while chunk := fh.read(1024 * 1024):
                    digest.update(chunk)
            print(f"Track {num:02d} AUDIO ({name}): LBA {start}..{start + sectors - 1} ({sectors} sectors) "
                  f"SHA-1={digest.hexdigest()}")


# ---------------------------------------------------------------------------
# Full generic GD-ROM ripper
# ---------------------------------------------------------------------------

def rip_disc(letter, out, attempts=10, hd_mode="auto", hd_speed=2822, cdda_speed=1764, audio_matches=2):
    out.mkdir(parents=True, exist_ok=True)

    # 1. LD tracks (Track 1 DATA + Track 2 AUDIO)
    with NativeDrive(letter) as drive:
        audio_start, ld_leadout = read_ld_layout(drive)
        t1_path = out / "track01.bin"
        t2_path = out / "track02.raw"
        if not (t1_path.exists() and t2_path.exists()):
            rip_ld(drive, out)
        else:
            t1_data = t1_path.read_bytes()
            t1_count = len(t1_data) // SECTOR_BYTES
            verify_mode1(t1_data, 0, t1_count)
            expected_t2 = (ld_leadout - audio_start) * SECTOR_BYTES
            if t2_path.stat().st_size != expected_t2:
                raise RuntimeError(f"Existing track02.raw size {t2_path.stat().st_size} != expected {expected_t2}")
            print(f"Reusing verified LD tracks: Track 1 (0..{t1_count - 1}), Track 2 ({audio_start}..{ld_leadout - 1})")

    # 2. Discover or load HD TOC metadata
    meta_path = out / "hd_toc.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}

    def save_meta():
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    if "hd_tracks" not in meta or "hd_leadout" not in meta:
        def discover_toc(_attempt):
            with generic_hd_session(letter, hd_speed) as (drive, bypass):
                # Enter HD once and step into the HD Lead-in area; stop immediately once TOC is complete.
                if not enter_hd_over_ring(drive, bypass, include_leadin=True):
                    raise ReadFailure("Could not enter HD area for TOC discovery")
                drive.read_subq_raw()
                for lba in (55000, 48000, 45500, 44950, 44900):
                    if hd_toc_complete(drive.lead_in):
                        break
                    drive.seek(lba)
                    time.sleep(0.03)
                    drive.read_subq_raw()
                if not hd_toc_complete(drive.lead_in, report=True):
                    raise ReadFailure("Could not complete HD TOC discovery")
                hd_tracks, hd_leadout = parse_hd_toc(drive.lead_in)
                meta["hd_tracks"] = hd_tracks
                meta["hd_leadout"] = hd_leadout
                save_meta()
                print("HD TOC discovered and saved to hd_toc.json", flush=True)

        retry(discover_toc, attempts)

    hd_tracks = meta["hd_tracks"]
    hd_leadout = meta["hd_leadout"]

    # Compute end LBA for each HD track (subtract 150-sector pregap on DATA <-> AUDIO transitions)
    track_ranges = []
    for idx, trk in enumerate(hd_tracks):
        start = trk["start"]
        if idx + 1 < len(hd_tracks):
            nxt = hd_tracks[idx + 1]
            end = nxt["start"] - (150 if nxt["data"] != trk["data"] else 0)
        else:
            end = hd_leadout
        track_ranges.append((trk["num"], start, end, trk["data"]))

    # 3. Rip each HD track (DATA and AUDIO)
    for num, start, end, is_data in track_ranges:
        ext = "bin" if is_data else "raw"
        out_name = f"track{num:02d}.{ext}"
        target_path = out / out_name
        expected_size = (end - start) * SECTOR_BYTES
        if target_path.exists():
            if target_path.stat().st_size == expected_size:
                print(f"Track {num:02d} already complete ({out_name}, {expected_size} bytes)")
                continue
            raise RuntimeError(f"Existing {out_name} has unexpected size {target_path.stat().st_size} != {expected_size}")

        track_started = time.monotonic()
        if not is_data:
            # HD AUDIO track: requires sync_offset calibration + multi-pass SHA-1 match
            def rip_audio_track(attempt):
                if attempt <= 2:
                    speed = hd_speed
                elif attempt <= 5:
                    speed = cdda_speed
                else:
                    speed = SPEED_CHOICES[max(0, SPEED_CHOICES.index(cdda_speed) - 1)]
                with generic_hd_session(letter, hd_speed) as (drive, bypass):
                    if "sync_offset" not in meta:
                        ip_speed = hd_speed if attempt == 1 else min(hd_speed, 1764)
                        _, sync_offset, _ = capture_ip_bin_and_seed(drive, bypass, speed_kbps=ip_speed, max_passes=6)
                        meta["sync_offset"] = sync_offset
                        save_meta()
                    sync_offset = meta["sync_offset"]
                    seek_state = {}
                    digest_counts = {}
                    max_passes = audio_matches + 2
                    for pass_no in range(1, max_passes + 1):
                        aligned = read_generic_hd_audio_pass(
                            drive, bypass, start, end, sync_offset,
                            speed_kbps=speed, seek_state=seek_state,
                        )
                        digest = hashlib.sha1(aligned).hexdigest()
                        digest_counts[digest] = digest_counts.get(digest, 0) + 1
                        print(f"Track {num:02d} AUDIO pass {pass_no}/{max_passes}: SHA-1={digest} "
                              f"(matches={digest_counts[digest]}/{audio_matches})", flush=True)
                        if digest_counts[digest] >= audio_matches:
                            publish(out, out_name, aligned)
                            print(f"Published {target_path} ({expected_size} bytes, {audio_matches} matching reads, "
                                  f"elapsed {format_duration(time.monotonic() - track_started)})")
                            return
                        # Light seek away before the next independent pass without jumping back to Track 3 lead-in.
                        if pass_no < max_passes:
                            drive.seek(min(end + 200, OUTER_LOCK_ANCHOR))
                            time.sleep(0.03)
                    raise ReadFailure(
                        f"Track {num:02d} AUDIO did not reach {audio_matches} matching reads in {max_passes} passes"
                    )

            retry(rip_audio_track, attempts)
            continue

        # HD DATA track
        partial = out / f".track{num:02d}.partial"

        def rip_data_track(attempt):
            existing = partial.stat().st_size if partial.exists() else 0
            if existing % SECTOR_BYTES or existing > expected_size:
                raise RuntimeError(f"Invalid checkpoint size for {partial}: {existing}")
            pos = start + existing // SECTOR_BYTES
            if pos >= end:
                return

            deferred_mode1 = None
            with generic_hd_session(letter, hd_speed) as (drive, bypass):
                # Seed IP.BIN and calibrate sync_offset at Track 3 start (needed for CD-DA & HD AUDIO).
                if "sync_offset" not in meta or (pos == start and start == TRACK3_START):
                    ip_speed = hd_speed if attempt == 1 else min(hd_speed, 1764)
                    raw_16, sync_offset, _ = capture_ip_bin_and_seed(drive, bypass, speed_kbps=ip_speed, max_passes=6)
                    meta["sync_offset"] = sync_offset
                    save_meta()
                    if pos == start and start == TRACK3_START:
                        with partial.open("wb") as fh:
                            fh.write(raw_16)
                            fh.flush()
                        pos = start + 16

                # For DATA tracks starting after another track (e.g. following an HD AUDIO track),
                # start with CD-DA near the boundary so we can safely cross AUDIO -> DATA,
                # then promote back to fast Mode 1 once well inside the DATA track.
                if hd_mode == "cdda":
                    active_mode = "cdda"
                elif hd_mode == "auto" and start > TRACK3_START and pos < start + 500:
                    active_mode = "cdda"
                else:
                    active_mode = "mode1"
                mode1_stalls = 0
                in_session_errors = 0
                seek_state = {}
                cdda_boundary_bridge = (hd_mode == "auto" and active_mode == "cdda" and start > TRACK3_START and pos < start + 500)

                while pos < end:
                    if cdda_boundary_bridge and pos >= start + 500:
                        print(f"Cleared track boundary (LBA {pos} >= {start + 500}); switching to fast Mode 1", flush=True)
                        active_mode = "mode1"
                        cdda_boundary_bridge = False
                        mode1_stalls = 0
                        in_session_errors = 0
                        seek_state.clear()
                    try:
                        if active_mode == "mode1":
                            bypass.set_hd_track_mode(is_data=True)
                            seed = reacquire_generic_mode1(
                                drive, bypass, pos, start, partial,
                                speed_kbps=hd_speed, seek_state=seek_state,
                            )
                            deferred_mode1 = write_generic_mode1_stream(
                                drive, partial, pos, end, start, seed=seed, defer_on_complete=True,
                            )
                            break
                        else:
                            sync_offset = meta["sync_offset"]
                            cdda_idx = SPEED_CHOICES.index(cdda_speed)
                            step_down = (1 if in_session_errors > 0 else 0) + (1 if attempt >= 3 else 0)
                            lock_speed = SPEED_CHOICES[max(0, cdda_idx - step_down)]
                            print(f"Reacquiring CD-DA at LBA {pos} ({lock_speed} KB/s)", flush=True)
                            bypass.set_hd_track_mode(is_data=False)
                            carry, next_nom = reacquire_generic_cdda(
                                drive, bypass, pos, start, partial, sync_offset,
                                speed_kbps=lock_speed, seek_state=seek_state,
                            )
                            stream_end = min(end, start + 500) if cdda_boundary_bridge else end
                            write_generic_cdda_stream(drive, partial, pos, stream_end, start, sync_offset, carry, next_nom)
                            pos = start + (partial.stat().st_size // SECTOR_BYTES if partial.exists() else 0)
                            if pos >= end:
                                break
                            continue
                    except (ReadFailure, ValueError) as exc:
                        new_pos = start + (partial.stat().st_size // SECTOR_BYTES if partial.exists() else 0)
                        delta_sectors = new_pos - pos
                        pos = new_pos
                        if delta_sectors >= 200:
                            in_session_errors = 0
                            mode1_stalls = 0
                            if hd_mode == "auto" and active_mode == "cdda" and pos >= start + 500:
                                print(f"CD-DA advanced +{delta_sectors} sectors to LBA {pos}; "
                                      f"promoting back to fast Mode 1", flush=True)
                                active_mode = "mode1"
                                cdda_boundary_bridge = False
                                seek_state.clear()
                                continue
                        else:
                            in_session_errors += 1
                            if active_mode == "mode1":
                                mode1_stalls += 1
                        if hd_mode == "auto" and active_mode == "mode1" and mode1_stalls >= 2:
                            print(f"Switching HD DATA mode1 -> cdda (software RS ECC) at LBA {pos} "
                                  f"(mode1 gained only +{delta_sectors} sectors) after: {exc}", flush=True)
                            active_mode = "cdda"
                            in_session_errors = 0
                            seek_state.clear()
                            continue
                        if in_session_errors >= 2:
                            raise
                        print(f"In-session {active_mode.upper()} re-lock at LBA {pos} after: {exc}", flush=True)
            if deferred_mode1 is not None:
                flush_pos, flush_chunks = deferred_mode1
                _flush_mode1_chunks(partial, flush_pos, end, start, flush_chunks)

        retry(rip_data_track, attempts)
        if partial.stat().st_size != expected_size:
            raise RuntimeError(f"Track {num:02d} incomplete: {partial.stat().st_size} != {expected_size}")
        partial.replace(target_path)
        print(f"Published {target_path} ({expected_size} bytes, elapsed {format_duration(time.monotonic() - track_started)})")

    # 4. Write disc.gdi and verify all tracks
    gdi_lines = [
        str(2 + len(hd_tracks)),
        f"1 0 4 {SECTOR_BYTES} track01.bin 0",
        f"2 {audio_start} 0 {SECTOR_BYTES} track02.raw 0",
    ]
    for num, start, _end, is_data in track_ranges:
        kind = 4 if is_data else 0
        ext = "bin" if is_data else "raw"
        gdi_lines.append(f"{num} {start} {kind} {SECTOR_BYTES} track{num:02d}.{ext} 0")
    gdi_text = "\r\n".join(gdi_lines) + "\r\n"
    publish(out, "disc.gdi", gdi_text.encode("ascii"))
    print(f"Published {out / 'disc.gdi'}")
    verify_disc(out)


# ---------------------------------------------------------------------------
# Redump conversion and verification
# ---------------------------------------------------------------------------

S = SECTOR_BYTES
DEFAULT_DAT = Path(__file__).resolve().parent / "docs" / "redump_sample.dat"
COMMANDS = ("convert-redump", "verify-redump", "rip-redump")


def check(condition, message):
    if not condition:
        raise ValueError(message)


def filename(name):
    check(name and name not in (".", "..") and not re.search(r'[\\/:*?"<>|\x00-\x1f]', name)
          and not name.endswith((" ", ".")) and not getattr(os.path, "isreserved", lambda _: False)(name),
          f"Invalid file name: {name!r}")
    return name


def digest(chunks):
    crc, size = 0, 0
    md5, sha = hashlib.md5(), hashlib.sha1()
    for chunk in chunks:
        size += len(chunk)
        crc = zlib.crc32(chunk, crc)
        md5.update(chunk)
        sha.update(chunk)
    return dict(size=size, crc=f"{crc:08x}", md5=md5.hexdigest(), sha1=sha.hexdigest())


def chunks(path):
    with path.open("rb") as f:
        while block := f.read(4 << 20):
            yield block


@dataclass
class Entry:
    name: str
    tracks: dict
    cue: dict | None

    def files(self):
        return list(self.tracks.values()) + ([self.cue] if self.cue else [])


def select_entry(dat, game, root, first=None, count=None):
    """Use GDI Track 1 or any surviving DAT-named BIN/CUE to identify a set."""
    candidates = []
    names = None
    if not first and not game:
        names = {p.name.casefold() for p in root.iterdir() if p.is_file()}
    title_found = False
    for _, node in ET.iterparse(dat):
        if node.tag not in ("game", "machine"):
            continue
        title = node.get("name")
        if game and title != game:
            node.clear()
            continue
        title_found = True
        tracks, cue = {}, None
        for rom in node.findall("rom"):
            name = rom.get("name", "")
            m = re.search(r"\(Track (\d+)\)\.bin$", name, re.I)
            if m or name.lower().endswith(".cue"):
                item = dict(rom.attrib)
                if m:
                    num = int(m[1])
                    check(num not in tracks, f"Duplicate Track {num} in {title}")
                    tracks[num] = item
                else:
                    check(cue is None, f"Multiple CUE files in {title}")
                    cue = item
        node.clear()
        if 1 not in tracks or (count and len(tracks) != count):
            continue
        if first and tracks[1].get("sha1", "").lower() != first:
            continue
        entry = Entry(title, tracks, cue)
        if names is not None and not any(item["name"].casefold() in names for item in entry.files()):
            continue
        candidates.append(entry)
    if game and not title_found:
        raise ValueError(f"No matching DAT title for --game {game!r} in {dat}. Use the exact title.")
    if not candidates:
        criteria = (f"Track 1 SHA-1 {first} and {count} tracks" if first
                    else f"the BIN/CUE filenames in {root}")
        raise ValueError(f"No matching DAT entry for {criteria} in {dat}.\n"
                         "Check the Dreamcast XML DAT, disc revision and filenames. "
                         "Use --game for an exact DAT title.")
    check(len(candidates) == 1, "Ambiguous DAT match, specify --game: " +
          ", ".join(e.name for e in candidates))
    entry = candidates[0]
    check(sorted(entry.tracks) == list(range(1, len(entry.tracks)+1)), "Non-contiguous DAT tracks")
    for item in entry.files():
        filename(item["name"])
        item["size"] = int(item.get("size", "0"))
        check(item["size"] > 0 and (item is entry.cue or item["size"] % S == 0),
              f"Bad DAT size for {item['name']}")
        for key, width in (("crc", 8), ("md5", 32), ("sha1", 40)):
            item[key] = item.get(key, "").lower()
            check(re.fullmatch(f"[0-9a-f]{{{width}}}", item[key]), f"Invalid DAT {key}: {item['name']}")
    print(f"DAT: {entry.name}", flush=True)
    return entry


def matches(item, result):
    return all(item[k] == result[k] for k in ("size", "crc", "md5", "sha1"))


def verify(root, entry):
    report = []
    for item in entry.files():
        path = root / item["name"]
        actual = digest(chunks(path)) if path.is_file() else {}
        failed = [k for k in ("size", "crc", "md5", "sha1") if actual.get(k) != item[k]]
        status = "OK" if not failed else ("MISSING" if not actual else "FAIL " + ",".join(failed))
        print(f"{status} {path.name} {actual.get('sha1', '')}", flush=True)
        if actual:
            if failed:
                print(f"Mismatch: {path.name}", file=sys.stderr)
            for key in failed:
                label = {"size": "Bytes", "crc": "CRC32", "md5": "MD5", "sha1": "SHA-1"}[key]
                print(f"  {label}: expected {item[key]}, actual {actual[key]}", file=sys.stderr)
        report.append(dict(name=path.name, actual=actual, failed=failed,
                           expected={k: item[k] for k in ("size", "crc", "md5", "sha1")}))
    missing = [r["name"] for r in report if not r["actual"]]
    different = [r["name"] for r in report if r["actual"] and r["failed"]]
    if missing or different:
        details = [f"DAT verification failed in {root}."]
        details.extend(f"Missing file: {name}" for name in missing)
        details.extend(f"Size or hash mismatch: {name}" for name in different)
        raise ValueError("\n".join(details))
    return dict(game=entry.name, files=report)


@dataclass
class Track:
    num: int
    start: int
    data: bool
    path: Path
    sectors: int
    gap: int = 0


def read_gdi(out):
    lines = (out / "disc.gdi").read_text(encoding="utf-8-sig").strip().splitlines()
    check(lines and len(lines) == int(lines[0])+1 and len(lines) >= 4, "Invalid GDI count")
    tracks = []
    for num, line in enumerate(lines[1:], 1):
        n, start, kind, size, name, off = shlex.split(line)
        path = out / filename(name)
        length = path.stat().st_size
        check(int(n) == num and kind in ("0", "4") and int(size) == S and int(off) == 0
              and length > 0 and length % S == 0, f"Unsupported GDI track: {line}")
        check(not tracks or int(start) >= tracks[-1].start + tracks[-1].sectors, "Overlapping tracks")
        tracks.append(Track(num, int(start), kind == "4", path, length // S))
    check(tracks[0].data and tracks[0].start == 0 and not tracks[1].data
          and tracks[2].start == 45000 and tracks[2].data, "Unexpected GD-ROM layout")
    return tracks


def layout(tracks, entry):
    # DAT BIN files are consecutive within each density area. INDEX 01 comes from GDI.
    for area in (tracks[:2], tracks[2:]):
        pos = area[0].start
        for t in area:
            length = entry.tracks[t.num]["size"] // S
            t.gap = t.start - pos
            check(0 <= t.gap < length, f"Invalid INDEX 01 at Track {t.num}")
            pos += length
        check(pos == area[-1].start + area[-1].sectors, "GDI and DAT lead-outs differ")


def cuesheet(tracks, entry):
    lines = []
    for t in tracks:
        if t.num in (1, 3):
            lines.append("REM SINGLE-DENSITY AREA" if t.num == 1 else "REM HIGH-DENSITY AREA")
        lines.append(f'FILE "{entry.tracks[t.num]["name"]}" BINARY')
        lines.append(f"  TRACK {t.num:02} " + ("MODE1/2352" if t.data else "AUDIO"))
        if t.gap:
            lines.append("    INDEX 00 00:00:00")
        lines.append(f"    INDEX 01 {t.gap//4500:02}:{t.gap//75%60:02}:{t.gap%75:02}")
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def blank_mode1(lba):
    raw = mode1_header(lba) + bytes(2048)
    raw += cd_edc_fast(raw).to_bytes(4, "little") + bytes(8)
    raw += compute_ecc(raw[12:], 86, 24, 2, 86)
    return raw + compute_ecc(raw[12:], 52, 43, 86, 88)


def align_audio(raw, item, gap, limit, hint=0):
    """Shift by whole stereo frames. Only accept a full DAT match."""
    size = item["size"]
    # Padding on each side permits both positive and negative shifts.
    pad = limit * 4
    start = gap*S + pad
    data = memoryview(bytes(start) + raw + bytes(max(0, size+pad-len(raw))))
    offsets = [0, hint, -hint]
    for i in range(1, limit+1):
        offsets.extend((i, -i))
    for shift in dict.fromkeys(offsets):
        if abs(shift) > limit:
            continue
        left = pad - shift*4
        candidate = data[left:left+size]
        if zlib.crc32(candidate) == int(item["crc"], 16) and matches(item, digest([candidate])):
            return candidate, shift
    return None


def check_disc(drive, tracks):
    drive_identity(drive)
    audio = tracks[1]
    check(read_ld_layout(drive) == (audio.start, audio.start + audio.sectors),
          "Inserted LD layout differs from GDI")
    check(read_ld_data(drive, audio.start) == tracks[0].path.read_bytes(),
          "Inserted Track 1 differs from GDI")


def acquire_ld(letter, tracks):
    t = tracks[1]
    with NativeDrive(letter) as drive:
        try:
            check_disc(drive, tracks)
            set_speed_checked(drive, 1764)
            seen = set()
            for i in range(3):
                read_raw(drive, 100, 1)
                raw = read_range(drive, t.start-t.gap, t.start+t.sectors, sec_type=4)
                key = hashlib.sha1(raw).hexdigest()
                print(f"Track 02 including INDEX 00 pass {i+1}: {key}", flush=True)
                if key in seen:
                    return raw
                seen.add(key)
            raise ReadFailure("No two matching LD audio reads")
        finally:
            restore(drive, {}, recover_ld=lambda: GDROMDrive.stop_spindle(drive))


def acquire_hd(args, tracks, t, end):
    with NativeDrive(args.drive) as drive:
        check_disc(drive, tracks)
    def attempt(_):
        with generic_hd_session(args.drive, args.hd_speed) as (drive, bypass):
            _, sync, _ = capture_ip_bin_and_seed(drive, bypass, speed_kbps=args.cdda_speed)
            bypass.set_hd_track_mode(is_data=False)
            return read_generic_hd_audio_pass(drive, bypass, t.start-t.gap, end, sync,
                                                 speed_kbps=args.cdda_speed)
    return retry(attempt, args.attempts)


def write_data(target, t, item, prefix):
    check(len(prefix) + t.sectors*S == item["size"], f"Unsupported data boundary on Track {t.num}")
    with target.open("xb") as f:
        f.write(prefix)
        for block in chunks(t.path):
            f.write(block)


def recovery_command(args, command):
    """Keep the user's paths literal in a PowerShell command."""
    def quote(value):
        return "'" + str(value).replace("'", "''") + "'"

    script = Path(__file__).resolve()
    if script.parent == Path.cwd():
        script = script.name
    cmd = f"python -u {quote(script)} {command} --out {quote(args.out)} --dat {quote(args.dat)}"
    if args.game:
        cmd += f" --game {quote(args.game)}"
    if getattr(args, "max_samples", 588) != 588:
        cmd += f" --max-samples {args.max_samples}"
    return cmd


def disc_hint(args):
    return ("To recover missing data, insert the original disc (default drive E:) and run in PowerShell:\n"
            f"  {recovery_command(args, 'rip-redump')}")


def verify_redump(args, dest):
    check(args.out.is_dir(), f"Output directory not found: {args.out}. Check --out.")
    root = dest if dest.is_dir() else args.out
    has_images = any(p.is_file() and (p.suffix.lower() == ".cue" or
                     re.search(r"\(Track \d+\)\.bin$", p.name, re.I)) for p in root.iterdir())
    if not has_images and (args.out / "disc.gdi").is_file():
        if dest.exists():
            raise ValueError(f"No Redump BIN/CUE files found. Move {dest} aside before conversion.\n"
                             f"Then run in PowerShell:\n  {recovery_command(args, 'convert-redump')}")
        raise ValueError(
            f"Found {args.out / 'disc.gdi'}. verify-redump requires converted Redump BIN/CUE files.\n"
            "To convert and verify offline, run in PowerShell:\n"
            f"  {recovery_command(args, 'convert-redump')}\n"
            + disc_hint(args))
    check(has_images or args.game, f"No Redump BIN/CUE files found in {root}. "
          "Check --out and use the original DAT filenames.")
    verify(root, select_entry(args.dat, args.game, root))


def convert_track(args, tracks, t, item, stage, hint):
    target = stage / item["name"]
    online = args.command == "rip-redump"
    fresh = online and args.refresh_track2 and t.num == 2
    record = dict(track=t.num, index01_lba=t.start, pregap_sectors=t.gap)
    cached = args.out / f"track{t.num:02}.redump.bin"
    if not fresh and cached.is_file() and matches(item, digest(chunks(cached))):
        with target.open("xb") as f:
            for block in chunks(cached):
                f.write(block)
        return dict(record, source=cached.name)
    if t.data:
        # The end of the preceding audio can belong to the data BIN.
        prev = tracks[t.num-2] if t.num > 1 else None
        overlap = max(0, prev.start+prev.sectors-(t.start-t.gap)) if t.gap else 0
        prefix = b""
        if overlap:
            with prev.path.open("rb") as f:
                f.seek(-overlap*S, 2)
                prefix = f.read()
        prefix += b"".join(blank_mode1(lba) for lba in range(t.start-t.gap+overlap, t.start))
        write_data(target, t, item, prefix)
        if t.gap and not matches(item, digest(chunks(target))):
            if not online:
                raise ValueError(f"Track {t.num} with synthesized pregap did not match DAT.\n" + disc_hint(args))
            raw = acquire_hd(args, tracks, t, t.start)
            decoded, _ = decode_cdda_shifted(raw[overlap*S:], b"", 0)
            verify_mode1(decoded, t.start-t.gap+overlap, t.gap-overlap)
            with target.open("r+b") as f:
                f.write(raw[:overlap*S] + decoded)
            return dict(record, source="GDI + drive pregap")
        return dict(record, source="GDI", previous_tail_sectors=overlap,
                    synthesized_mode1_sectors=t.gap-overlap)

    source = "GDI"
    result = None
    if not fresh:
        result = align_audio(t.path.read_bytes(), item, t.gap, args.max_samples if t.num == 2 else 0, hint)
    if result is None and online:
        source = "drive including INDEX 00"
        if t.num == 2:
            raw = acquire_ld(args.drive, tracks)
        else:
            raw = acquire_hd(args, tracks, t, t.start-t.gap+item["size"]//S)
        result = align_audio(raw, item, 0, args.max_samples, hint)
    if result is None:
        hint_text = "Check the disc and --max-samples." if online else disc_hint(args)
        raise ValueError(f"Track {t.num} audio did not match DAT.\n{hint_text}")
    data, shift = result
    print(f"  {source}, audio shift {shift:+d} stereo samples", flush=True)
    target.write_bytes(data)
    return dict(record, source=source, shift_samples=shift)


def save_json(path, obj):
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False)+"\n", encoding="utf-8")


def convert(args, dest):
    tracks = read_gdi(args.out)
    first = digest(chunks(tracks[0].path))["sha1"]
    entry = select_entry(args.dat, args.game, dest, first, len(tracks))
    layout(tracks, entry)
    meta = args.out / "hd_toc.json"
    hint = -int(json.loads(meta.read_text(encoding="utf-8")).get("sync_offset", 0))//4 if meta.exists() else 0
    with tempfile.TemporaryDirectory(dir=args.out, prefix=".redump-") as tmp:
        stage = Path(tmp) / "redump"
        stage.mkdir()
        cue = cuesheet(tracks, entry)
        if entry.cue:
            check(matches(entry.cue, digest([cue])), "Generated CUE differs from DAT")
        (stage / (entry.cue["name"] if entry.cue else "disc.cue")).write_bytes(cue)
        records = []
        for t in tracks:
            print(f"Track {t.num:02} INDEX 01 at +{t.gap} sectors", flush=True)
            records.append(convert_track(args, tracks, t, entry.tracks[t.num], stage, hint))
        report = verify(stage, entry)
        save_json(stage / "verification.json", report)
        save_json(stage / "offsets.json", records)
        if dest.exists():
            verify(dest, entry)
            print("Existing verified output retained.")
        else:
            stage.rename(dest)
            print(f"Published {dest}")


def run(args):
    check(args.dat.is_file(), f"DAT not found: {args.dat}. Supply --dat PATH to a Dreamcast XML DAT.")
    dest = args.out / "redump"
    if args.command == "verify-redump":
        verify_redump(args, dest)
        return
    check(0 <= args.max_samples <= 5880, "Expected --max-samples 0..5880")
    if dest.exists():
        tracks = read_gdi(args.out)
        entry = select_entry(args.dat, args.game, dest, digest(chunks(tracks[0].path))["sha1"], len(tracks))
        layout(tracks, entry)
        verify(dest, entry)
        if getattr(args, "refresh_track2", False):
            check(re.fullmatch("[A-Za-z]:", args.drive), "Expected a drive letter like E:")
            args.drive = args.drive.upper()
            with tempfile.TemporaryDirectory(dir=args.out) as tmp, exclusive_drive(args.drive):
                item = entry.tracks[2]
                record = convert_track(args, tracks, tracks[1], item, Path(tmp), 0)
                check(matches(item, digest(chunks(Path(tmp) / item["name"]))), "Track 2 re-read failed")
                save_json(Path(tmp) / "track02_read.json", record)
                (Path(tmp) / "track02_read.json").replace(dest / "track02_read.json")
        print("Existing verified output retained.")
        return
    if args.command == "convert-redump":
        convert(args, dest)
        return
    check(re.fullmatch("[A-Za-z]:", args.drive), "Expected a drive letter like E:")
    args.drive = args.drive.upper()
    check(args.attempts >= 1 and args.audio_matches >= 1, "Retry and audio counts must be positive")
    with exclusive_drive(args.drive):
        if not (args.out / "disc.gdi").exists():
            check(not args.refresh_track2, "--refresh-track2 requires a completed GDI")
            rip_disc(args.drive, args.out, args.attempts, args.hd_mode, args.hd_speed,
                        args.cdda_speed, args.audio_matches)
        convert(args, dest)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog="swirlrip.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Generic Sega Dreamcast GD-ROM ripper & verifier for ASUS DRW-24D5MT (FW 2.00).\n"
            "Uses volatile-only XDATA POKEs (20B Soft DPD + 22B TOC override); no Flash/EEPROM\n"
            "writes and no swap trick. Supports multi-track HD DATA & HD AUDIO layouts."
        ),
        epilog=(
            "Examples:\n"
            "  python -u swirlrip.py probe --drive E:\n"
            "  python -u swirlrip.py probe-hd --drive E: --out rip_game\n"
            "  python -u swirlrip.py rip-ld --drive E: --out rip_game\n"
            "  python -u swirlrip.py rip-disc --drive E: --out rip_game\n"
            "  python -u swirlrip.py rip-disc --drive E: --out rip_game --hd-mode cdda\n"
            "  python -u swirlrip.py verify-disc --out rip_game\n"
            "  python -u swirlrip.py rip-redump --out rip_game --dat dreamcast.dat\n"
            "  python -u swirlrip.py convert-redump --out rip_game --dat dreamcast.dat\n"
            "  python -u swirlrip.py verify-redump --out rip_game --dat dreamcast.dat\n"
        ),
    )
    commands = parser.add_subparsers(
        dest="command",
        required=True,
        title="subcommands",
        metavar="COMMAND",
    )

    p_probe = commands.add_parser(
        "probe",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help="Show drive identity, tracking mode (DPP/DPD), and LD TOC",
        description="Inspect the drive identity, current tracking mode (0x8F90/0x5950), and Low-Density TOC.",
    )
    p_probe.add_argument(
        "--drive", default="E:", metavar="X:",
        help="Windows optical drive letter (default: %(default)s)",
    )

    p_ld = commands.add_parser(
        "rip-ld",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help="Rip and verify Low-Density tracks (Track 1 DATA + Track 2 AUDIO)",
        description=(
            "Read and verify the Low-Density area (Track 1 Mode 1 DATA with EDC+P/Q ECC,\n"
            "Track 2 AUDIO with two matching reads) and save track01.bin / track02.raw."
        ),
    )
    p_ld.add_argument(
        "--drive", default="E:", metavar="X:",
        help="Windows optical drive letter (default: %(default)s)",
    )
    p_ld.add_argument(
        "--out", type=Path, required=True, metavar="DIR",
        help="Output directory for track01.bin and track02.raw",
    )

    p_hd = commands.add_parser(
        "probe-hd",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help="Probe High-Density TOC and verify Track 3 IP.BIN",
        description=(
            "Enter the High-Density area using volatile 20B Soft DPD + TOC override,\n"
            "discover the HD Lead-in TOC, and verify the 16-sector Dreamcast IP.BIN."
        ),
    )
    p_hd.add_argument(
        "--drive", default="E:", metavar="X:",
        help="Windows optical drive letter (default: %(default)s)",
    )
    p_hd.add_argument(
        "--out", type=Path, metavar="DIR",
        help="Optional directory to save the verified 32 KiB IP.BIN",
    )

    p_rip = commands.add_parser(
        "rip-disc",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help="Rip, resume, and verify any GD-ROM to a GDI image",
        description=(
            "Rip all Low-Density and High-Density tracks (both DATA and AUDIO) into a\n"
            "Dreamcast GDI directory, automatically resuming from .trackNN.partial checkpoints,\n"
            "writing disc.gdi, and verifying every Mode 1 sector (EDC + P/Q ECC)."
        ),
        epilog=(
            "HD DATA read modes (--hd-mode):\n"
            "  auto  : Start with fast Mode 1 (hardware L-EC, 8-sector burst), fall back to\n"
            "          CD-DA + software RS(P/Q) ECC if Mode 1 stalls twice, and automatically\n"
            "          promote back to Mode 1 once CD-DA clears the marginal spot. (default)\n"
            "  mode1 : Force Mode 1 hardware L-EC streaming (fastest on clean discs).\n"
            "  cdda  : Force CD-DA streaming + software ECMA-130 RS(P/Q) ECC (best for scratched discs).\n"
        ),
    )
    p_rip.add_argument(
        "--drive", default="E:", metavar="X:",
        help="Windows optical drive letter (default: %(default)s)",
    )
    p_rip.add_argument(
        "--out", type=Path, required=True, metavar="DIR",
        help="Output directory for track files, hd_toc.json, checkpoints, and disc.gdi",
    )
    p_rip.add_argument(
        "--attempts", type=int, default=10, metavar="N",
        help="Maximum outer retry attempts per HD stage/track (default: %(default)s)",
    )
    p_rip.add_argument(
        "--hd-mode", choices=("auto", "mode1", "cdda"), default="auto",
        help="HD DATA reading strategy: auto, mode1, or cdda (default: %(default)s)",
    )
    p_rip.add_argument(
        "--hd-speed", type=int, choices=SPEED_CHOICES, default=2822, metavar="KBPS",
        help="Speed cap in KB/s for Mode 1 HD streaming and initial entry; "
             "choices: 706, 1411, 1764, 2822 (default: %(default)s)",
    )
    p_rip.add_argument(
        "--cdda-speed", type=int, choices=SPEED_CHOICES, default=1764, metavar="KBPS",
        help="Speed cap in KB/s for CD-DA HD DATA fallback and HD AUDIO tracks; "
             "choices: 706, 1411, 1764, 2822 (default: %(default)s)",
    )
    p_rip.add_argument(
        "--audio-matches", type=int, default=2, metavar="N",
        help="Number of identical SHA-1 passes required to verify each HD AUDIO track (default: %(default)s)",
    )

    p_ver = commands.add_parser(
        "verify-disc",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help="Verify a ripped GDI image offline (no drive required)",
        description=(
            "Parse disc.gdi, verify every DATA track's Mode 1 sync/header/EDC/P-Q ECC,\n"
            "check all track file sizes, and print SHA-1 digests for every track."
        ),
    )
    p_ver.add_argument(
        "--out", type=Path, required=True, metavar="DIR",
        help="Directory containing disc.gdi and its track files",
    )

    for name, desc in zip(COMMANDS, ("Export GDI to DAT-verified BIN/CUE offline",
                                     "Check Redump files against an XML DAT offline",
                                     "Rip/resume GDI and export BIN/CUE, reading missing ranges")):
        if name == "rip-redump":
            cmd = commands.add_parser(name, parents=[commands.choices["rip-disc"]], add_help=False, help=desc)
            cmd.add_argument("--refresh-track2", action="store_true",
                             help="Read LD audio including INDEX 00 even if cached (requires disc.gdi)")
        else:
            cmd = commands.add_parser(name, help=desc)
            cmd.add_argument("--out", required=True, type=Path, help="GDI directory or verification folder")
        if name == "verify-redump":
            cmd.description = ("Read-only verification of existing Redump BIN/CUE files. "
                               "For GDI input, first run convert-redump or rip-redump.")
        cmd.add_argument("--dat", type=Path, default=DEFAULT_DAT, help="Logiqx XML DAT (default: docs/redump_sample.dat)")
        cmd.add_argument("--game", help="Exact DAT title for ambiguous matches")
        if name != "verify-redump":
            cmd.add_argument("--max-samples", type=int, default=588, help="Audio shift search radius (default 588)")
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    if args.command in COMMANDS:
        try:
            run(args)
            return 0
        except (OSError, RuntimeError, ValueError, ET.ParseError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("Interrupted", file=sys.stderr)
            return 130

    if args.command != "verify-disc" and (
        len(args.drive) != 2 or args.drive[0].upper() not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" or args.drive[1] != ":"
    ):
        parser.error("--drive must be a Windows drive letter, such as E:")
    if args.command == "rip-disc":
        if args.attempts < 1:
            parser.error("--attempts must be positive")
        if args.audio_matches < 1:
            parser.error("--audio-matches must be positive")

    started_wall = datetime.now()
    started_mono = time.monotonic()
    outcome = "completed"
    rc = 0
    if args.command in ("rip-ld", "probe-hd", "rip-disc", "verify-disc"):
        print(f"[{args.command}] Started at {started_wall.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)

    try:
        if args.command == "probe":
            with exclusive_drive(args.drive.upper()), NativeDrive(args.drive.upper()) as drive:
                probe_disc(drive)
        elif args.command == "rip-ld":
            with exclusive_drive(args.drive.upper()), NativeDrive(args.drive.upper()) as drive:
                rip_ld(drive, args.out)
        elif args.command == "probe-hd":
            with exclusive_drive(args.drive.upper()), HDProbeDrive(args.drive.upper()) as drive:
                ip_bin = probe_hd(drive)
            if args.out is not None and ip_bin is not None:
                args.out.mkdir(parents=True, exist_ok=True)
                publish(args.out, "IP.BIN", ip_bin)
        elif args.command == "rip-disc":
            with exclusive_drive(args.drive.upper()):
                rip_disc(
                    args.drive.upper(),
                    args.out,
                    attempts=args.attempts,
                    hd_mode=args.hd_mode,
                    hd_speed=args.hd_speed,
                    cdda_speed=args.cdda_speed,
                    audio_matches=args.audio_matches,
                )
        elif args.command == "verify-disc":
            verify_disc(args.out)
    except (OSError, RuntimeError, ValueError) as exc:
        outcome = "failed"
        rc = 1
        print(f"Error: {exc}", file=sys.stderr)
    except KeyboardInterrupt:
        outcome = "interrupted"
        rc = 130
        print("Interrupted", file=sys.stderr)
    finally:
        if args.command in ("rip-ld", "probe-hd", "rip-disc", "verify-disc"):
            ended_wall = datetime.now()
            elapsed = time.monotonic() - started_mono
            print(
                f"[{args.command}] {outcome.capitalize()} at {ended_wall.strftime('%Y-%m-%d %H:%M:%S')} "
                f"(elapsed: {format_duration(elapsed)})",
                flush=True,
            )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
