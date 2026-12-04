# SPDX-License-Identifier: GPL-3.0-or-later
"""Finder tests on a synthetic code blob: python3 -m unittest discover tests"""
import importlib.util
import pathlib
import struct
import unittest

_spec = importlib.util.spec_from_file_location(
    'flatstream', pathlib.Path(__file__).resolve().parent.parent / 'flatstream.py')
fs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fs)

NOP = 0xD503201F
OBJ, VRMODE, VRSTREAM, ISVRAPP = 19, 0x2A, 0x30, 0x2B
HWCHECK = 0x380


def ldrb(rt, rn, imm): return 0x39400000 | imm << 10 | rn << 5 | rt
def ldrx(rt, rn, imm): return 0xF9400000 | (imm // 8) << 10 | rn << 5 | rt
def cb(top, rt, src, dst): return top << 24 | (((dst - src) // 4) & 0x7FFFF) << 5 | rt
def bl(src, dst): return 0x94000000 | (((dst - src) // 4) & 0x3FFFFFF)


def blob(game_cbz_reg=8, desk_vrstream_target=0x80):
    words = {
        # game path at 0x100, forward branches to 0x200
        0x100: ldrb(8, OBJ, VRMODE), 0x104: cb(0x34, game_cbz_reg, 0x104, 0x200),
        0x108: ldrx(0, OBJ, VRSTREAM), 0x10C: cb(0xB4, 0, 0x10C, 0x200),
        0x110: ldrb(0, OBJ, ISVRAPP), 0x114: cb(0x35, 0, 0x114, 0x140),
        0x118: bl(0x118, HWCHECK), 0x11C: fs.MOVN_W2_MINUS_5000,
        # desktop path at 0x300, backward branches to 0x80, app-not-VR -> bl hwcheck
        0x300: ldrb(9, OBJ, VRMODE), 0x304: cb(0x34, 9, 0x304, 0x80),
        0x308: ldrx(1, OBJ, VRSTREAM), 0x30C: cb(0xB4, 1, 0x30C, desk_vrstream_target),
        0x310: ldrb(1, OBJ, ISVRAPP), 0x314: cb(0x34, 1, 0x314, 0x320),
        0x320: bl(0x320, HWCHECK),
    }
    return b''.join(struct.pack('<I', words.get(a, NOP)) for a in range(0, 0x400, 4))


class FindFlatSites(unittest.TestCase):
    def test_both_gates(self):
        self.assertEqual(fs.find_flat_sites(blob()), [
            (0x104, 0x340007E8, 0x1400003F),   # cbz w8, 0x200 -> b 0x200
            (0x304, 0x34FFEBE9, 0x17FFFF5F),   # cbz w9, 0x80 -> b 0x80 (backwards)
        ])

    def test_gate_on_other_register(self):
        with self.assertRaisesRegex(fs.NeedsPort, 'game-path gate found 0 times'):
            fs.find_flat_sites(blob(game_cbz_reg=7))

    def test_branches_to_different_targets(self):
        with self.assertRaisesRegex(fs.NeedsPort, 'desktop-path gate found 0 times'):
            fs.find_flat_sites(blob(desk_vrstream_target=0x84))


if __name__ == '__main__':
    unittest.main()
