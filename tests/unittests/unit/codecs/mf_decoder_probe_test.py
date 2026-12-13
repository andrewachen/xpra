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
        # unwind MediaFoundation/COM at teardown so a failed assertion cannot
        # leak a half-initialized session that would break the next test:
        self.addCleanup(decoder.cleanup_module)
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
        # snapshot the classification and the specs BEFORE creating any
        # Decoder, otherwise init_context() side effects could mask a
        # missing probe (this is what fixed the vacuous pass):
        at_init = list(decoder.HARDWARE_DECODERS)
        specs_at_init = decoder.get_specs()
        self.assertEqual(
            len(at_init), len(set(at_init)),
            "init_module() must not classify a codec twice",
        )
        expected = {
            encoding: self.probe_hardware(decoder, encoding)
            for encoding in decoder.CODECS
        }
        self.assertEqual(
            {encoding for encoding, hardware in expected.items() if hardware},
            set(at_init),
            "HARDWARE_DECODERS must list exactly the codecs whose probe "
            "decoder is hardware",
        )
        # creating decoders must not re-populate the list: the probe is the
        # single writer (would catch a reintroduced runtime append):
        self.assertEqual(
            at_init, decoder.HARDWARE_DECODERS,
            "creating decoders after init_module() must not change "
            "HARDWARE_DECODERS",
        )
        # the hardware-tier spec scoring must agree with the probe:
        for spec in specs_at_init:
            if spec.encoding in decoder.CODECS:
                self.assertEqual(
                    spec.gpu_cost > spec.cpu_cost,
                    spec.encoding in at_init,
                    "hardware-tier scoring for %s disagrees with the probe"
                    % spec.encoding,
                )

    def test_reinit_clears_stale_classification(self):
        decoder = self.get_decoder_module()
        decoder.init_module()
        first = list(decoder.HARDWARE_DECODERS)
        # seed a stale duplicate and a bogus codec so this test fails if the
        # clear at the start of init_module() is ever removed:
        if first:
            decoder.HARDWARE_DECODERS.append(first[0])
        decoder.HARDWARE_DECODERS.append("stale-codec")
        decoder.init_module()
        self.assertEqual(
            first, decoder.HARDWARE_DECODERS,
            "re-initializing must clear the old state and produce an "
            "identical classification",
        )
        self.assertEqual(
            len(decoder.HARDWARE_DECODERS), len(set(decoder.HARDWARE_DECODERS)),
            "HARDWARE_DECODERS must not accumulate duplicates across re-init",
        )

    def test_probe_failure_classifies_software(self):
        decoder = self.get_decoder_module()
        # an invalid codec id makes codec_to_subtype() return NULL, so
        # mf_decoder_create() fails deterministically with MF_DEC_NOT_AVAILABLE:
        original_codecs = dict(decoder.CODECS)
        try:
            decoder.CODECS["_invalid_probe_test"] = -1
            decoder.init_module()
            self.assertNotIn(
                "_invalid_probe_test", decoder.HARDWARE_DECODERS,
                "a codec whose probe fails must be classified as software",
            )
        finally:
            decoder.CODECS = original_codecs


def main():
    unittest.main()


if __name__ == "__main__":
    main()
