#!/usr/bin/env python3
"""300.12 LVM 触发链：AMD / Atom 两套芯片的 pe 调参与 CRC 重算。

Atom（Intel MCU2）的 lvm2 与 AMD 同一版本但堆布局不同，元数据里 4 个
stripe extent 必须调参（pe49/pe55/pe59/pe61，见社区 issue #24）。这里锁住：
  - AMD 原厂 blob 不变（sha 2c04da17…）
  - Atom blob = AMD blob 改 4 个数 + 重算 mda_header 与 raw_locn 两处 CRC
  - 复算出的 Atom blob 与社区调参候选同构（只动文本数字与 CRC）
"""
import hashlib
import os
import re
import struct
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC_DIR = os.path.join(ROOT, "mac")
if MAC_DIR not in sys.path:
    sys.path.insert(0, MAC_DIR)

import lvm_usb as L  # noqa: E402

ATOM_SHA = "5ea143f9b3ea60c5cdd25c66beaa4e2100bbf46bb337037cbd25649452775e2e"


class TestLvmChip(unittest.TestCase):
    def test_amd_blob_untouched(self):
        b = L.blob_for_chip("amd")
        self.assertEqual(len(b), L.BLOB_BYTES)
        self.assertEqual(hashlib.sha256(b).hexdigest(), L.BLOB_SHA256)
        self.assertEqual(L.chip_of_blob(b), "amd")

    def test_atom_blob_only_changes_pe_and_crc(self):
        amd, atom = L.blob_for_chip("amd"), L.blob_for_chip("atom")
        self.assertEqual(len(atom), L.BLOB_BYTES)
        # LBA0 加载器与 LBA1 标签原样
        self.assertEqual(amd[:512], atom[:512])
        self.assertEqual(amd[512:4096], atom[512:4096])
        # 只允许动 mda_header（4 字节自身 crc + 4 字节 raw_locn crc）与文本里的 pe 数字
        t0, tlen = L._vg_text_span(amd)
        diffs = [i for i in range(L.BLOB_BYTES) if amd[i] != atom[i]]
        for i in diffs:
            self.assertTrue((4096 <= i < 4100) or (4152 <= i < 4156)
                            or (t0 <= i < t0 + tlen),
                            "unexpected diff at %d" % i)
        # pe 数字处只应该有 4 处数字变化（其余是 CRC 两处 4 字节）
        self.assertLessEqual(len(diffs), 16 + 12)

    def test_atom_pe_values_match_community(self):
        atom = L.blob_for_chip("atom")
        t0, tlen = L._vg_text_span(atom)
        text = atom[t0:t0 + tlen].decode("latin1")
        i = text.index("stripes = [")
        j = text.index("]", i)
        ents = re.findall(r'"(pv\d+)",\s*(\d+)', text[i:j])
        got = tuple(int(ents[k][1]) for k in L.PE59_SLOTS)
        # pe49 = 0x69c77 + 0x1a0 = 0x69e17 = 433687（社区实测 Atom 值）
        self.assertEqual(got[0], 0x69C77 + 0x1A0)
        self.assertEqual(got[0], 433687)
        self.assertEqual(got[1], 0xFFEE4F4)
        self.assertEqual(got[2], 0xFFB6204)
        self.assertEqual(got[3], 0xFE3CB29)
        self.assertEqual(got, L.PE_ATOM)
        # 其余 stripe 项与 AMD 相同
        for k, (pv, ext) in enumerate(ents):
            if k not in L.PE59_SLOTS:
                self.assertIn(ext, ("0", "1", "57408", "65520", "57240", "64640",
                                    "320319", "319975", "319967", "319959"))

    def test_atom_crcs_recomputed_and_valid(self):
        atom = L.blob_for_chip("atom")
        t0, tlen = L._vg_text_span(atom)
        text = atom[t0:t0 + tlen]
        self.assertEqual(struct.unpack_from("<I", atom, L.MDA_OFFSET + 56)[0], L._lvm_crc(text))
        mda = atom[L.MDA_OFFSET:L.MDA_OFFSET + L.MDA_HDR_BYTES]
        self.assertEqual(struct.unpack_from("<I", atom, L.MDA_OFFSET)[0], L._lvm_crc(mda[4:]))
        # 文本里 other fields 未动：seqno 还是 2
        self.assertIn(b"seqno = 2", text)

    def test_atom_sha_and_chip_detect(self):
        self.assertEqual(L.blob_sha256("atom"), ATOM_SHA)
        self.assertEqual(L.chip_of_blob(L.blob_for_chip("atom")), "atom")
        self.assertEqual(L.chip_of_blob(b"\0" * 10752), "")

    def test_build_image_uses_chip_blob(self):
        raw_a, ag = L.build_image("10.0.0.5", 2222, "amd")
        raw_t, _ = L.build_image("10.0.0.5", 2222, "atom")
        self.assertEqual(len(raw_a), L.IMG_SIZE)
        self.assertEqual(raw_a[:L.BLOB_BYTES], L.blob_for_chip("amd"))
        self.assertEqual(raw_t[:L.BLOB_BYTES], L.blob_for_chip("atom"))
        self.assertEqual(raw_a[L.AGENT_LBA * 512:L.AGENT_LBA * 512 + len(ag)], ag)
        self.assertIn(b'REV_HOSTS="10.0.0.5"', ag)
        with self.assertRaises(ValueError):
            L.build_image("10.0.0.5", 2222, "riscv")

    def test_retune_rejects_wrong_base_or_width(self):
        good = L.load_blob()
        with self.assertRaises(ValueError):
            L.retune_blob(good, (1, 2, 3, 4))          # 位数不同
        with self.assertRaises(ValueError):
            L.retune_blob(L.blob_for_chip("atom"), L.PE_ATOM)  # 非 AMD 原厂值
        with self.assertRaises(ValueError):
            L.retune_blob(good, (433687, 268362996))

    def test_parity_mac_win(self):
        for rel in ("lvm_usb.py", "lvm/B_66030_blob.bin", "lvm/ssh_agent.sh"):
            with open(os.path.join(MAC_DIR, rel), "rb") as a, \
                    open(os.path.join(ROOT, "win", "scripts", rel), "rb") as b:
                self.assertEqual(a.read(), b.read(), "mismatch in " + rel)


if __name__ == "__main__":
    unittest.main()
