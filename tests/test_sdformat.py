"""Tests for the FAT32 writer and the drive safety policy (no real disk is touched).

Run with:  python -m unittest discover -s tests   (from the repository root)
"""
import json
import os
import struct
import tempfile
import unittest

from custominstall import config, sdformat as s


class MemoryTarget:
    """Sparse in-memory volume: only non-zero sectors are stored."""

    def __init__(self, size_bytes, bytes_per_sector=512, hidden_sectors=2048):
        self.size_bytes = size_bytes
        self.bytes_per_sector = bytes_per_sector
        self.hidden_sectors, self.sectors_per_track, self.heads = hidden_sectors, 63, 255
        self.sectors = {}

    def write_sectors(self, sector, data):
        bps = self.bytes_per_sector
        assert len(data) % bps == 0
        assert (sector + len(data) // bps) * bps <= self.size_bytes, 'write past end of volume'
        for i in range(len(data) // bps):
            chunk = bytes(data[i * bps:(i + 1) * bps])
            if chunk.count(0) == bps:
                self.sectors.pop(sector + i, None)
            else:
                self.sectors[sector + i] = chunk

    def read(self, sector):
        return self.sectors.get(sector, bytes(self.bytes_per_sector))

    def flush(self):
        pass


SIZES_GB = (4, 32, 64, 128, 256, 1024)


class Fat32WriterTest(unittest.TestCase):

    def format(self, gb, bps=512, label='3DS'):
        target = MemoryTarget(gb * 1000 ** 3, bps)
        layout = s.write_fat32(target, label, log=lambda m: None)
        return target, layout

    def test_boot_sector_follows_fat32_spec(self):
        for bps in (512, 4096):
            for gb in SIZES_GB:
                with self.subTest(gb=gb, bps=bps):
                    t, layout = self.format(gb, bps)
                    boot = t.read(0)
                    (bytes_per_sec, spc, reserved, nfats, root_ent, totsec16, media, fatsz16) = \
                        struct.unpack_from('<HBHBHHBH', boot, 11)
                    hidden, totsec32, fatsz32 = struct.unpack_from('<LLL', boot, 28)
                    root_clus, fsinfo, bkboot = struct.unpack_from('<LHH', boot, 44)
                    self.assertEqual(boot[0], 0xEB)
                    self.assertEqual(boot[2], 0x90)
                    self.assertEqual(bytes_per_sec, bps)
                    self.assertEqual(spc * bps, s.CLUSTER_SIZE)
                    self.assertEqual((nfats, root_ent, totsec16, fatsz16, media), (2, 0, 0, 0, 0xF8))
                    self.assertEqual(totsec32, t.size_bytes // bps)
                    self.assertEqual(hidden, t.hidden_sectors)
                    self.assertEqual((root_clus, fsinfo, bkboot), (2, 1, 6))
                    self.assertEqual(boot[66], 0x29)
                    self.assertEqual(boot[82:90], b'FAT32   ')
                    self.assertEqual(boot[510:512], b'\x55\xAA')

                    # Microsoft's FAT type determination must say FAT32
                    data_sec = totsec32 - (reserved + nfats * fatsz32)
                    clusters = data_sec // spc
                    self.assertGreaterEqual(clusters, 65525)
                    self.assertLessEqual(clusters, 0x0FFFFFF5)
                    self.assertEqual(clusters, layout.cluster_count)
                    # the FAT must hold an entry for every cluster (+2 reserved entries)
                    self.assertGreaterEqual(fatsz32 * bps // 4, clusters + 2)
                    # the data area fits inside the volume
                    self.assertLessEqual(layout.data_start + clusters * spc, totsec32)

                    # backup boot sector and FSInfo
                    for base in (0, 6):
                        self.assertEqual(t.read(base), boot)
                        fsi = t.read(base + 1)
                        self.assertEqual(struct.unpack_from('<L', fsi, 0)[0], 0x41615252)
                        self.assertEqual(struct.unpack_from('<LLL', fsi, 484),
                                         (0x61417272, clusters - 1, 3))
                        self.assertEqual(struct.unpack_from('<L', fsi, 508)[0], 0xAA550000)

                    # both FATs: media, EOC, root directory cluster marked end-of-chain
                    for i in range(nfats):
                        fat = t.read(reserved + i * fatsz32)
                        self.assertEqual(struct.unpack_from('<LLL', fat, 0),
                                         (0x0FFFFFF8, 0x0FFFFFFF, 0x0FFFFFFF))
                        self.assertEqual(fat[12:].count(0), bps - 12)

    def test_volume_label_in_root_directory(self):
        t, layout = self.format(32, label='my sd!')
        self.assertEqual(t.read(0)[71:82], b'MY SD!     ')
        entry = t.read(layout.data_start)
        self.assertEqual(entry[0:11], b'MY SD!     ')
        self.assertEqual(entry[11], 0x08)  # ATTR_VOLUME_ID

    def test_old_structures_are_wiped(self):
        target = MemoryTarget(64 * 1000 ** 3)
        layout = s.compute_layout(target.size_bytes)
        dirty = (3, 12, layout.reserved + 5, layout.reserved + layout.fat_size + 9,
                 layout.data_start + 1, layout.total_sectors - 1)
        for sector in dirty:
            target.sectors[sector] = b'\xFF' * 512
        s.write_fat32(target, '3DS', log=lambda m: None)
        for sector in dirty:
            self.assertNotIn(sector, target.sectors, f'sector {sector} not wiped')

    def test_too_small_and_bad_sector_size(self):
        with self.assertRaises(s.SDFormatError):
            s.compute_layout(1 * 1000 ** 3)
        with self.assertRaises(s.SDFormatError):
            s.compute_layout(32 * 1000 ** 3, bytes_per_sector=520)

    def test_image_target_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'img.bin')
            t = s.ImageTarget(path, size_bytes=4 * 1024 ** 2)
            try:
                t.write_sectors(6, b'\x01' * 1024)
                t.flush()
            finally:
                t.close()
            with open(path, 'rb') as f:
                f.seek(6 * 512)
                self.assertEqual(f.read(1024), b'\x01' * 1024)

    def test_sanitize_label(self):
        self.assertEqual(s.sanitize_label('3ds'), '3DS')
        self.assertEqual(s.sanitize_label('Carte \u00e9t\u00e9 2026 longue'), 'CARTE _T_ 2')
        self.assertEqual(s.sanitize_label(''), '')


GB = 1000 ** 3


def vol(**kw):
    base = {'label': 'SD', 'fs': 'FAT32', 'cluster': 32768, 'size': 64 * GB,
            'device': '\\Device\\HarddiskVolume9', 'drive_type': s.DRIVE_REMOVABLE}
    base.update(kw)
    return base


class DrivePolicyTest(unittest.TestCase):
    LIMIT = 1100 * GB
    FORBIDDEN = {'\\Device\\HarddiskVolume3', '\\Device\\HarddiskVolume4'}

    def check(self, letter='E', **kw):
        return s.evaluate_drive(letter, vol(**kw), self.LIMIT, self.FORBIDDEN)

    def test_removable_card_is_offered(self):
        self.assertTrue(self.check().safe)

    def test_built_in_reader_on_sd_bus_is_offered(self):
        for bus in (s.BUS_TYPE_SD, s.BUS_TYPE_MMC):
            self.assertTrue(self.check(drive_type=s.DRIVE_FIXED, bus_type=bus).safe)

    def test_fixed_disks_are_refused(self):
        for bus in (7, 11, 17, None):  # USB, SATA, NVMe, unknown
            info = self.check(drive_type=s.DRIVE_FIXED, bus_type=bus, size=500 * GB)
            self.assertFalse(info.safe, bus)
            self.assertIn('disque fixe', info.reason)

    def test_network_cd_ram_unknown_are_refused(self):
        for drive_type in (s.DRIVE_REMOTE, s.DRIVE_CDROM, s.DRIVE_RAMDISK, 0, 1, None):
            self.assertFalse(self.check(drive_type=drive_type).safe, drive_type)

    def test_system_letters_and_aliases_are_refused(self):
        self.assertFalse(self.check('C').safe)
        self.assertFalse(self.check('D').safe)
        self.assertFalse(self.check(device='\\Device\\HarddiskVolume3').safe)
        info = self.check(device='\\??\\D:\\jeux')
        self.assertFalse(info.safe)
        self.assertIn('virtuel', info.reason)

    def test_size_limits(self):
        self.assertFalse(self.check(size=0).safe)
        self.assertFalse(self.check(size=self.LIMIT + 1).safe)
        self.assertTrue(self.check(size=self.LIMIT).safe)

    def test_max_bytes_from_config(self):
        self.assertEqual(s.max_bytes_from_config({'max_drive_size_gb': '1,5'}), int(1.5 * GB))
        self.assertEqual(s.max_bytes_from_config({'max_drive_size_gb': 'abc'}), 1100 * GB)
        self.assertEqual(s.max_bytes_from_config({'max_drive_size_gb': -3}), 1100 * GB)
        self.assertEqual(s.max_bytes_from_config(None), 1100 * GB)


class ConfigWriteTest(unittest.TestCase):

    def test_write_json_creates_dir_and_replaces_atomically(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'sub', 'config.json')
            config._write_json(path, {'a': '\u00e9'})
            config._write_json(path, {'a': 2})
            with open(path, encoding='utf-8') as f:
                self.assertEqual(json.load(f), {'a': 2})
            self.assertEqual(os.listdir(os.path.dirname(path)), ['config.json'])


if __name__ == '__main__':
    unittest.main()
