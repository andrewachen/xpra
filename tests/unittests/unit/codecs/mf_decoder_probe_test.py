#!/usr/bin/env python3
# This file is part of Xpra.
# Copyright (C) 2026 Netflix, Inc.
# Xpra is released under the terms of the GNU GPL v2, or, at your option, any
# later version. See the file COPYING for details.

import unittest

from xpra.os_util import WIN32
from xpra.util.objects import typedict


@unittest.skipUnless(WIN32, "the mf codec is only available on MS Windows")
class MFHardwareProbeTest(unittest.TestCase):

    def get_decoder_module(self):
        try:
            from xpra.codecs.mf import decoder
        except ImportError as e:
            self.skipTest("mf decoder module is not available: %s" % e)
        return decoder

    def probe_hardware(self, decoder, encoding):
        """ create a 64x64 decoder for this codec, as init_module() does,
            and report whether it accepted a D3D manager """
        dec = decoder.Decoder()
        try:
            dec.init_context(encoding, 64, 64, "YUV420P", typedict({}))
            return bool(dec.get_info()["hardware"])
        except Exception:
            # mirror the probe: a codec we cannot create is not hardware
            return False
        finally:
            dec.clean()

    def test_probe_classifies_each_codec_at_init(self):
        decoder = self.get_decoder_module()
        decoder.init_module()
        expected = {
            encoding: self.probe_hardware(decoder, encoding)
            for encoding in decoder.CODECS
        }
        self.assertEqual(
            {encoding for encoding, hardware in expected.items() if hardware},
            set(decoder.HARDWARE_DECODERS),
            "HARDWARE_DECODERS must list exactly the codecs whose probe "
            "decoder is hardware",
        )

    def test_reinit_clears_stale_classification(self):
        decoder = self.get_decoder_module()
        decoder.init_module()
        first = list(decoder.HARDWARE_DECODERS)
        try:
            decoder.init_module()
            self.assertEqual(
                first, decoder.HARDWARE_DECODERS,
                "re-initializing must produce an identical classification",
            )
            self.assertEqual(
                len(first), len(set(first)),
                "HARDWARE_DECODERS must not accumulate duplicates across re-init",
            )
        finally:
            # leave the module in a clean, initialized state:
            decoder.cleanup_module()
            decoder.init_module()


def main():
    unittest.main()


if __name__ == "__main__":
    main()
