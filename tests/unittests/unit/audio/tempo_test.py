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
        with patch.object(tempo_module, "TEMPO_BACKEND", "passthrough"), \
                patch.object(tempo_module, "_element_registered", True):
            assert tempo_module.tempo_available()
            assert tempo_module.get_backend_name() == "passthrough"

    def test_not_available_when_element_registration_failed(self):
        # a loadable backend is useless if the Gst element could not register:
        import xpra.audio.tempo as tempo_module
        with patch.object(tempo_module, "_element_registered", False), \
                patch.object(tempo_module, "TEMPO_BACKEND", "passthrough"):
            assert not tempo_module.tempo_available()

    def test_load_error_reported(self):
        import ctypes
        import xpra.audio.tempo as tempo_module

        def failing_cdll(_name):
            raise OSError("simulated: no such library")

        with no_backends(), \
                patch.object(tempo_module, "_sonic_checked", False), \
                patch.object(ctypes, "CDLL", failing_cdll):
            assert tempo_module._load_sonic() is None
            assert "simulated: no such library" in tempo_module.get_load_error(), \
                f"unexpected error text: {tempo_module.get_load_error()!r}"


class RecordingSonicLib:
    """ fake libsonic: records calls and detects unsynchronized concurrent entry """

    def __init__(self):
        self.depth = 0
        self.max_depth = 0
        self.calls: list[str] = []

    def _enter(self, name):
        self.depth += 1
        self.max_depth = max(self.max_depth, self.depth)
        self.calls.append(name)

    def _exit(self):
        self.depth -= 1

    def sonicCreateStream(self, _rate, _channels):
        self._enter("create")
        self._exit()
        return 1

    def sonicDestroyStream(self, _handle):
        self._enter("destroy")
        self._exit()

    def sonicSetSpeed(self, _handle, _speed):
        self._enter("set-speed")
        self._exit()

    def sonicWriteShortToStream(self, _handle, _data, _frames):
        self._enter("write")
        self._exit()
        return 0

    def sonicReadShortFromStream(self, _handle, _buf, _max):
        self._enter("read")
        self._exit()
        return 0

    def sonicFlushStream(self, _handle):
        self._enter("flush")
        self._exit()
        return 0

    def sonicSamplesAvailable(self, _handle):
        self._enter("available")
        self._exit()
        return 0


class TestProcessorSerialization(unittest.TestCase):
    """
    set_tempo runs on the GLib thread while do_transform_ip runs on the
    streaming thread: the processor's native calls must never interleave
    (ctypes releases the GIL, so a handle destroyed mid-call is a real
    use-after-free).
    """

    def test_sonic_operations_are_serialized(self):
        import threading
        import xpra.audio.tempo as tempo_module
        lib = RecordingSonicLib()
        with patch.object(tempo_module, "_sonic_lib", lib), \
                patch.object(tempo_module, "_sonic_checked", True):
            proc = tempo_module.SonicProcessor(48000, 2)
            errors: list[Exception] = []

            def stretch():
                try:
                    for _ in range(50):
                        proc.process_fixed_size(b"\0" * 1920)
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

            def retune():
                try:
                    for tempo in (1.025, 0.975, 1.0) * 10:
                        proc.set_tempo(tempo)
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

            threads = [threading.Thread(target=stretch), threading.Thread(target=retune)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            proc.destroy()
            assert not errors, f"concurrent access raised: {errors}"
            assert lib.max_depth == 1, f"unsynchronized native calls: max_depth={lib.max_depth}"


def main():
    unittest.main()


if __name__ == '__main__':
    main()
