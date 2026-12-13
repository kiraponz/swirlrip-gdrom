# How to Use SwirlRip

> [日本語版 (Japanese)](SWIRLRIP_JA.md)

SwirlRip runs on Windows with Python 3.10 or later. `swirlrip.py` alone is sufficient for ripping discs and verifying GDI images. The three Redump-related commands require an XML DAT file. Run the commands below from the folder containing `swirlrip.py`.

## Ripping and Verifying a Disc

The target drive is ASUS DRW-24D5MT (FW 2.00). Replace `E:` with your actual drive letter.

```powershell
python swirlrip.py --help
python -u swirlrip.py rip-disc --drive E: --out rip_game
python -u swirlrip.py verify-disc --out rip_game
```

## Converting an Existing GDI

```powershell
python -u swirlrip.py convert-redump --out rip_mizuiro
python -u swirlrip.py convert-redump --out last_test_sakatsuku
python swirlrip.py verify-redump --out last_test_sakatsuku
```

Conversion and verification run offline. `--out` is the folder containing `disc.gdi`. For verification only, you can also specify a `redump` folder containing BIN/CUE files. Output is written to `<out>/redump/`. BIN/CUE files are saved using the filenames from the DAT, along with `offsets.json` (conversion details) and `verification.json` (verification results). Free disk space roughly equal to the GDI size is required.

Conversion is performed in a temporary folder and published only when size, CRC32, MD5, and SHA-1 all match. If the DAT does not include a CUE entry, `disc.cue` is generated and only BIN files are verified. If a `redump` folder already exists, its contents are re-verified. To reconvert a GDI from scratch, rename or back up the existing `redump` folder first. Exit codes: `0` (success), `1` (verification or I/O error), `2` (argument error), `130` (interrupted).

## Troubleshooting `verify-redump` Errors

`verify-redump` reads and checks existing BIN/CUE files only. It does not perform automatic conversion, access the physical drive, or generate files.

- **Found ... disc.gdi** — Only a GDI image is present. From the displayed PowerShell commands, choose `convert-redump` for offline conversion, or `rip-redump` to read missing ranges from the physical disc. Both commands also verify the output after conversion.
- **No matching DAT entry** — Check that you are using a Sega Dreamcast XML DAT and verify the disc edition. Track 1 SHA-1 and track count are used as clues during conversion, and DAT filenames are used during verification.
- **Missing file** — Check whether the listed file exists and verify its filename. If multiple titles share the same location, specify the exact DAT title with `--game`.
- **Size or hash mismatch** — `expected` is the value in the DAT and `actual` is the measured value. Rename or back up the existing `redump` folder before reconverting.

## Reading Missing Data from the Physical Disc

```powershell
python -u swirlrip.py rip-redump --drive E: --out rip_game --dat "Sega - Dreamcast.dat"
python -u swirlrip.py rip-redump --drive E: --out last_test_sakatsuku --refresh-track2
```

- Use a dedicated output folder for each new title. If `disc.gdi` does not exist, SwirlRip creates or resumes the GDI using the same process as v3 `rip-disc` before converting. GDI creation runs before DAT matching. Do not mix partial data from different discs.
- If a completed GDI already exists, conversion starts from the existing data. Cached `trackNN.redump.bin` files are reused only when they match the DAT. If an audio track does not match, the track is re-read from `INDEX 00`. If a synthesized HD DATA pregap does not match, SwirlRip also attempts to read it from the drive.
- `--refresh-track2` requires a completed GDI. It verifies the disc using the LD TOC and Track 1, then reads Track 2 including its pregap up to 3 times, requiring 2 identical reads. If output already exists, it verifies all outputs first, re-reads Track 2, and records the alignment result in `redump/track02_read.json`. Existing BIN, RAW, and GDI files are never modified.
- The default audio shift search radius is ±588 stereo samples, which can be expanded with options such as `--max-samples 1176`. Positive values prepend silence and shift the audio later. HD audio tracks in a v3 GDI are already sync-aligned, so no additional offline shift is applied.

## DAT and Supported Scope

When `--dat` is omitted, SwirlRip uses the [2-title sample DAT](redump_sample.dat). Its values come from the Redump DAT mirror entries for [Mizuiro](https://data.spludlow.co.uk/redump/redump/Sega%20-%20Dreamcast/Mizuiro%20%28Japan%29) and [J.League Pro Soccer Club o Tsukurou!](https://data.spludlow.co.uk/redump/redump/Sega%20-%20Dreamcast/J.League%20Pro%20Soccer%20Club%20o%20Tsukurou%21%20%28Japan%29). For other titles, pass an extracted Logiqx XML DAT. SwirlRip handles `(Track N).bin` and `.cue` entries inside `game` or `machine` nodes, requiring `size`, `crc`, `md5`, and `sha1` for each file. Candidates are selected using Track 1's SHA-1 and track count; if multiple candidates match, specify `--game "Exact DAT title"`.

Pregaps are calculated from the difference between cumulative DAT sizes within each density area and the `INDEX 01` positions in the GDI. SwirlRip assumes 2352-byte Mode 1 / AUDIO sectors, file offset 0, 2 LD tracks, and HD DATA starting at LBA 45000. Missing audio ranges are tried with zero-padding, and missing data ranges are filled with empty Mode 1 sectors generated with valid EDC/ECC. Discs with unusual `INDEX` layouts, non-standard CUE sheets, or unlisted releases may not convert.

## Verified Scope

Offline conversion and DAT verification for both sample titles have been verified on the single-file version. The physical re-read results below are from the split-file version:

- **Mizuiro**: Track 2 shifted by −30 samples from the GDI. All 3 BIN files and the CUE file matched.
- **J.League Pro Soccer Club o Tsukurou!**: Verified both conversion using the saved Track 2 and physical re-read (+562 samples). Before Track 5, the last 75 sectors of Track 4 and 150 synthesized Mode 1 sectors were prepended. All 5 BIN files and the CUE file matched.
- Full end-to-end ripping of a new GDI and physical re-reading of missing HD ranges have not yet been hardware-tested on the single-file version.
- Run automated tests with `python -m unittest discover -s tests -b` (no drive required).
