"""Drive-free regression tests for swirlrip.py."""
from contextlib import redirect_stderr
from io import StringIO
import tempfile
import unittest
from pathlib import Path
import xml.etree.ElementTree as ET
from unittest.mock import patch

import swirlrip as cli


class RedumpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.dat = self.out / "test.dat"
        self.dest = self.out / "redump"
        self.xml = ET.Element("datafile")
        self.game = ET.SubElement(self.xml, "game", name="Test")
        self.audio = bytes(range(256))*9 + bytes(48)
        parts = [cli.blank_mode1(0), self.audio, cli.blank_mode1(45000)]
        gdi = ["3"]
        for i, (lba, data) in enumerate(zip((0, 151, 45000), parts), 1):
            path = self.out / f"file{i}.bin"
            path.write_bytes(data)
            gdi.append(f'{i} {lba} {0 if i == 2 else 4} 2352 "{path.name}" 0')
            if i == 2:
                data = bytes(150*cli.S) + data
            hashes = cli.digest([data])
            ET.SubElement(self.game, "rom", name=f"Test (Track {i}).bin",
                          **{k: str(v) for k,v in hashes.items()})
        (self.out / "disc.gdi").write_text("\n".join(gdi))
        ET.ElementTree(self.xml).write(self.dat)

    def execute(self, command="convert-redump", *extra):
        args = cli.build_parser().parse_args([command, "--out", str(self.out), "--dat", str(self.dat), *extra])
        cli.run(args)

    def test_roundtrip_and_corruption(self):
        with patch.object(cli, "NativeDrive", side_effect=AssertionError):
            self.execute()
            self.execute("verify-redump")
            track = self.dest / "Test (Track 2).bin"
            track.write_bytes(b"bad")
            with self.assertRaisesRegex(ValueError, "verification failed"):
                self.execute("verify-redump")
            with self.assertRaises(ValueError):
                self.execute()
            self.assertEqual(track.read_bytes(), b"bad")

    def test_bad_source_not_published(self):
        (self.out / "file3.bin").write_bytes(bytes(cli.S))
        with self.assertRaisesRegex(ValueError, "verification failed"):
            self.execute()
        self.assertFalse(self.dest.exists())

    def test_gdi_only_suggests_commands_without_writes(self):
        self.dat = self.dat.rename(self.out / "It's $my (test).dat")
        before = {p.name: p.read_bytes() for p in self.out.iterdir()}
        with patch.object(cli, "NativeDrive", side_effect=AssertionError), \
                patch.object(cli, "convert", side_effect=AssertionError), \
                self.assertRaisesRegex(ValueError, "disc.gdi") as exc:
            self.execute("verify-redump", "--game", "Test")
        message = str(exc.exception)
        for command in ("convert-redump", "rip-redump"):
            self.assertIn(f"{command} --out '{self.out}'", message)
        self.assertIn("It''s $my (test).dat'", message)
        self.assertIn("--game 'Test'", message)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.out.iterdir()})

    def test_missing_first_track_and_bad_second(self):
        self.execute()
        (self.dest / "Test (Track 1).bin").unlink()
        (self.dest / "Test (Track 2).bin").write_bytes(b"bad")
        with redirect_stderr(StringIO()) as errors, self.assertRaises(ValueError) as exc:
            self.execute("verify-redump")
        self.assertIn("Missing file: Test (Track 1).bin", str(exc.exception))
        self.assertIn("Size or hash mismatch: Test (Track 2).bin", str(exc.exception))
        for label in ("Bytes", "CRC32", "MD5", "SHA-1"):
            self.assertIn(f"{label}: expected ", errors.getvalue())
        self.assertIn("actual 3", errors.getvalue())

    def test_unlisted_set(self):
        self.execute()
        self.xml.remove(self.game)
        ET.ElementTree(self.xml).write(self.dat)
        with self.assertRaisesRegex(ValueError, "No matching DAT entry"):
            self.execute("verify-redump")

    def test_audio_recovery_hint(self):
        (self.out / "file2.bin").write_bytes(bytes(cli.S))
        with self.assertRaisesRegex(ValueError, "Track 2 audio") as exc:
            self.execute("convert-redump", "--max-samples", "10")
        self.assertIn("rip-redump --out", str(exc.exception))
        self.assertIn("--max-samples 10", str(exc.exception))
        self.assertFalse(self.dest.exists())

    def test_wrong_game(self):
        with self.assertRaisesRegex(ValueError, "No matching"):
            self.execute("convert-redump", "--game", "Wrong")

    def test_shift(self):
        for n in (-30, 0, 31):
            expected = (bytes(max(0,4*n)) + self.audio[max(0,-4*n):]).ljust(cli.S,b"\0")[:cli.S]
            data, shift = cli.align_audio(self.audio, cli.digest([expected]), 0, 32)
            self.assertEqual((bytes(data), shift), (expected, n))

    def test_pregap_ecc(self):
        cli.verify_mode1(cli.blank_mode1(54773), 54773, 1)

    def test_unsafe_name(self):
        self.game[1].set("name", "../Test (Track 2).bin")
        ET.ElementTree(self.xml).write(self.dat)
        with self.assertRaisesRegex(ValueError, "Invalid file name"):
            self.execute()

    def test_existing_commands(self):
        p = cli.build_parser()
        self.assertEqual(p.parse_args(["rip-disc", "--out", "."]).hd_mode, "auto")
        self.assertEqual(p.parse_args(["rip-redump", "--out", "."]).hd_mode, "auto")

    def test_mode1_deferred_verification(self):
        raw = b"".join(cli.blank_mode1(i) for i in range(17))
        reads = []
        def read(drive, pos, count, sec_type):
            reads.append((pos, count))
            return raw[pos*cli.S:(pos+count)*cli.S]
        partial = self.out / "test.partial"
        with patch.object(cli, "read_raw", side_effect=read):
            with patch.object(cli, "_flush_mode1_chunks", side_effect=AssertionError):
                pos, parts = cli.write_generic_mode1_stream(None, partial, 0, 17, 0, defer_on_complete=True)
        self.assertEqual(reads, [(0, 8), (8, 8), (16, 1)])
        self.assertFalse(partial.exists())
        cli._flush_mode1_chunks(partial, pos, 17, 0, parts)
        self.assertEqual(partial.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()

