# SwirlRip

A standalone Sega Dreamcast GD-ROM ripper and verifier for Windows (Python 3.10+).  
Built as a single file (`swirlrip.py`) using only the Python standard library, SwirlRip handles disc ripping, GDI verification, and Redump (BIN/CUE) conversion and verification.

## Key Features

- **No Swap Trick, Non-Destructive Operation**
  - Accesses the High-Density (HD) area using volatile-only XDATA writes (Soft DPD + TOC override).
  - **No Flash or EEPROM writes.** Original XDATA values are restored and verified via readback on exit.
- **Full GD-ROM Layout Support**
  - Rips all Low-Density (LD) and High-Density (HD) tracks, including multi-track HD DATA and HD AUDIO layouts.
  - Supports automatic resuming from `.trackNN.partial` checkpoints.
- **Strict Verification & Scratched-Disc Recovery**
  - Verifies Sync, Header, EDC, and P/Q ECC on every Mode 1 data sector.
  - In `auto` mode, streams with fast Mode 1 hardware L-EC and automatically falls back to CD-DA streaming with software ECMA-130 RS(P/Q) ECC if reading stalls.
- **Redump (BIN/CUE) Conversion & Verification**
  - Uses an external Logiqx XML DAT to convert GDI images offline (`convert-redump`), verify existing BIN/CUE sets (`verify-redump`), or rip/fill missing ranges directly from the physical disc (`rip-redump`).
- **Zero External Dependencies**
  - Runs on the Python standard library alone—no third-party packages required.

## Supported Drives

- Development and testing are performed on an **ASUS DRW-24D5MT (firmware 2.00)**.
- **Other drives from the same hardware/firmware family (including OEM or rebadged drives from other vendors) may also work.**
- For safety, the current code strictly checks the SCSI INQUIRY identity (`ASUS DRW-24D5MT`, FW `2.00`) and uses firmware-specific XDATA addresses. If you plan to experiment with another model or firmware version, verify the identity check and XDATA register addresses first.

## Requirements

- **OS**: Windows (uses SCSI Pass-Through Direct)
- **Python**: 3.10 or later (standard library only)
- **Optical Drive**: ASUS DRW-24D5MT (FW 2.00) or a compatible drive from the same family
- **Optional**: An extracted Sega Dreamcast Logiqx XML DAT file for Redump commands

## Quick Start

Replace `E:` with your optical drive letter.

```powershell
# Show help
python swirlrip.py --help

# Inspect drive identity, tracking mode, and LD TOC
python -u swirlrip.py probe --drive E:

# Rip the entire GD-ROM and verify the resulting GDI
python -u swirlrip.py rip-disc --drive E: --out rip_game

# Verify an existing GDI image offline (no drive required)
python -u swirlrip.py verify-disc --out rip_game
```

### Redump (BIN/CUE) Conversion & Verification

```powershell
# Convert an existing GDI to DAT-verified BIN/CUE offline
python -u swirlrip.py convert-redump --out rip_game --dat "Sega - Dreamcast.dat"

# Verify existing Redump BIN/CUE files offline
python swirlrip.py verify-redump --out rip_game --dat "Sega - Dreamcast.dat"

# Rip/resume GDI and export BIN/CUE, reading any missing ranges from disc
python -u swirlrip.py rip-redump --drive E: --out rip_game --dat "Sega - Dreamcast.dat"
```

## Subcommands

| Command | Description | Drive Required |
| --- | --- | --- |
| `probe` | Show drive identity, tracking mode, and LD TOC | Yes |
| `rip-ld` | Rip and verify Low-Density tracks (Track 1 DATA / Track 2 AUDIO) | Yes |
| `probe-hd` | Probe High-Density TOC and verify Track 3 `IP.BIN` | Yes |
| `rip-disc` | Rip/resume all LD & HD tracks, write `disc.gdi`, and verify | Yes |
| `verify-disc` | Verify all tracks of a ripped GDI image offline | No |
| `convert-redump` | Export an existing GDI to DAT-verified BIN/CUE offline | No |
| `verify-redump` | Read-only offline verification of existing Redump BIN/CUE files | No |
| `rip-redump` | Rip/resume GDI and export BIN/CUE, reading missing ranges from disc | Yes |

For detailed usage, options, troubleshooting, and supported scope, see [docs/SWIRLRIP.md](docs/SWIRLRIP.md) (or [docs/SWIRLRIP_JA.md](docs/SWIRLRIP_JA.md) in Japanese).

## Ripping Tips

- If ripping stalls or fails to make progress, try ejecting the tray, rotating the disc slightly by hand before closing it again, and resuming (progress is saved in `.trackNN.partial` checkpoints), or gently cleaning the disc surface.
- Likely due to the optical characteristics of GD-ROM media, reading is more sensitive than with standard CD-ROM or DVD-ROM discs. Depending on the condition of the disc, some discs may not be readable.

## Tests

Automated tests run without an optical drive:

```powershell
python -m unittest discover -s tests -b
```

## Disclaimer

- This tool is intended for personal backup and preservation of discs you own. Please comply with applicable local laws and regulations.
- Although SwirlRip only performs volatile XDATA writes and never writes to Flash or EEPROM, it performs low-level hardware operations—use at your own risk.

## License

[GNU General Public License v3.0 (GPLv3)](LICENSE)
