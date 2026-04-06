#!/usr/bin/env python3
# This file is part of Xpra.
# Copyright (C) 2026 Netflix, Inc.
# Xpra is released under the terms of the GNU GPL v2, or, at your option, any
# later version. See the file COPYING for details.
# ABOUTME: Tempo backend guards: the backends (libsonic / SoundTouch) are
# ABOUTME: OPTIONAL and must degrade to a clean no-op when absent.
# ABOUTME: The tempo state machine itself is covered by
# ABOUTME: unit/client/test_audio_tempo.py.

import unittest
from unittest.mock import patch


def no_backends():
    """Patch the tempo module so neither libsonic nor SoundTouch can load."""
    import xpra.audio.tempo as tempo_module
    return patch.multiple(
        tempo_module,
        _sonic_lib=None, _sonic_checked=True,
        _st_lib=None, _st_checked=True,
    )


class TestTempoBackendDegradation(unittest.TestCase):
    """
    The tempo backends are OPTIONAL: when neither libsonic nor SoundTouch is
    available, tempo control must degrade to a no-op without errors.
    """

    def test_unavailable_without_backends(self):
        with no_backends():
            import xpra.audio.tempo as tempo_module
            assert not tempo_module.tempo_available()
            assert tempo_module.get_backend_name() == "none"

    def test_create_processor_raises_without_backends(self):
        with no_backends():
            import xpra.audio.tempo as tempo_module
            try:
                tempo_module.create_processor(48000, 2)
            except RuntimeError:
                pass
            else:
                self.fail("create_processor must fail cleanly without a backend")

    def test_disabled_backend_env(self):
        import xpra.audio.tempo as tempo_module
        with patch.object(tempo_module, "TEMPO_BACKEND", "none"):
            assert not tempo_module.tempo_available()
            assert tempo_module.get_backend_name() == "none"

    def test_passthrough_backend_always_available(self):
        import xpra.audio.tempo as tempo_module
        with patch.object(tempo_module, "TEMPO_BACKEND", "passthrough"):
            assert tempo_module.tempo_available()
            assert tempo_module.get_backend_name() == "passthrough"

    def test_load_error_reported(self):
        with no_backends():
            import xpra.audio.tempo as tempo_module
            # force a fresh load attempt so _load_errors is populated:
            tempo_module._load_sonic()
            assert tempo_module.get_load_error(), "a load failure must be reported"


def main():
    unittest.main()


if __name__ == '__main__':
    main()
