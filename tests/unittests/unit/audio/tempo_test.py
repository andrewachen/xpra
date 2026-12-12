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
from threading import Lock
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

    def test_load_error_names_registration_failure(self):
        # a loadable backend is useless without the registered element:
        # the reported error must say so instead of the vague "unknown"
        import xpra.audio.tempo as tempo_module
        with patch.object(tempo_module, "_element_registered", False), \
                patch.object(tempo_module, "_load_errors", []):
            assert "registration" in tempo_module.get_load_error(), \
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


class StoppingSonicLib(RecordingSonicLib):
    """ fake libsonic that yields inside the write call and rejects a
    destroyed (None) handle — on the real ctypes API a destroyed handle
    used mid-call is a native crash, not a polite exception """

    def __init__(self, yield_cb=None):
        super().__init__()
        self._yield_cb = yield_cb
        self.destroyed: set[int] = set()
        self.creates = 0

    def _check_handle(self, handle):
        if handle is None:
            raise ValueError("use after destroy: handle is None")
        if handle in self.destroyed:
            raise ValueError(f"use after destroy: handle {handle}")

    def sonicCreateStream(self, _rate, _channels):
        self.creates += 1
        if self.creates > 1:
            raise RuntimeError("no more streams")
        self._enter("create")
        self._exit()
        return 1

    def sonicDestroyStream(self, handle):
        self._check_handle(handle)
        self.destroyed.add(handle)
        self._enter("destroy")
        self._exit()

    def sonicSetSpeed(self, handle, _speed):
        self._check_handle(handle)
        self._enter("set-speed")
        self._exit()

    def sonicWriteShortToStream(self, handle, _data, _frames):
        self._check_handle(handle)
        self._enter("write")
        if self._yield_cb:
            self._yield_cb()
        self._exit()
        return 0

    def sonicReadShortFromStream(self, handle, _buf, _max):
        self._check_handle(handle)
        self._enter("read")
        self._exit()
        return 0

    def sonicSamplesAvailable(self, handle):
        self._check_handle(handle)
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


class TestProcessorLifecycle(unittest.TestCase):
    """ do_stop can destroy the processor at any moment: every entry point
    must serialize against destroy and be inert once it has happened """

    def make_processor(self, lib):
        import xpra.audio.tempo as tempo_module
        with patch.object(tempo_module, "_sonic_lib", lib), \
                patch.object(tempo_module, "_sonic_checked", True):
            return tempo_module.SonicProcessor(48000, 2)

    def test_calls_after_destroy_are_inert(self):
        lib = StoppingSonicLib()
        proc = self.make_processor(lib)
        proc.destroy()
        # every call must be a clean no-op / passthrough, not a ctypes crash:
        assert proc.process_fixed_size(b"\0" * 1920) == b"\0" * 1920
        proc.set_tempo(1.025)
        proc.clear()
        proc.destroy()  # double destroy is fine

    def test_clear_failure_leaves_processor_inert(self):
        """ sonic's clear() is destroy + recreate: if the recreate fails,
        the handle must be dropped (None) rather than left pointing at the
        stream that was just destroyed """
        lib = StoppingSonicLib()
        proc = self.make_processor(lib)
        try:
            proc.clear()
        except RuntimeError:
            pass  # the backend failure itself may surface; that is fine
        else:
            self.fail("expected the backend recreate failure to surface")
        assert proc.process_fixed_size(b"\0" * 1920) == b"\0" * 1920, \
            "processor used the destroyed handle after a failed recreate"
        proc.set_tempo(1.025)
        proc.destroy()  # cleanup must be safe

    def test_destroy_during_process_is_serialized(self):
        import threading
        import xpra.audio.tempo as tempo_module
        entered = threading.Event()

        def yield_once():
            # park inside the write call (lock held) so the destroyer
            # thread provably races with an in-flight native call:
            if not entered.is_set():
                entered.set()
                import time
                time.sleep(0.05)

        lib = StoppingSonicLib(yield_once)
        with patch.object(tempo_module, "_sonic_lib", lib), \
                patch.object(tempo_module, "_sonic_checked", True):
            proc = tempo_module.SonicProcessor(48000, 2)
            errors: list[Exception] = []
            results: list[bytes] = []

            def stretch():
                try:
                    for _ in range(50):
                        results.append(proc.process_fixed_size(b"\0" * 1920))
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

            def stopper():
                try:
                    entered.wait(1.0)
                    proc.destroy()
                except Exception as e:  # noqa: BLE001
                    errors.append(e)

            threads = [threading.Thread(target=stretch), threading.Thread(target=stopper)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert not errors, f"destroy raced with process: {errors}"
            assert lib.max_depth == 1, f"unsynchronized native calls: max_depth={lib.max_depth}"
            # after destroy the processor is inert, not crashing:
            assert proc.process_fixed_size(b"\0" * 1920) == b"\0" * 1920


class TestTempoTransformLifecycle(unittest.TestCase):
    """ the transform must bind its processor reference ONCE per call and
    tolerate the streaming thread setting _processor=None (do_stop) mid-call """

    @classmethod
    def setUpClass(cls):
        try:
            import xpra.audio.tempo as tempo_module
            transform = tempo_module.TempoTransform
        except Exception as e:  # noqa: BLE001
            raise unittest.SkipTest(f"GStreamer bindings not available: {e}")
        if transform is None:
            raise unittest.SkipTest("TempoTransform not available")
        cls.tempo_module = tempo_module

        # an instance-less harness: the real method bodies, bound to a plain
        # object (GstBase.BaseTransform cannot be instantiated before Gst.init)
        class Harness:
            set_tempo = transform.set_tempo
            _prime_processor = transform._prime_processor
            do_transform_ip = transform.do_transform_ip
            _ensure_processor = transform._ensure_processor
            do_stop = transform.do_stop

            tempo_count = 0
            probe_errors = 0
            tempo_status = ""
            _last_pcm: list = []
            _skip_next = False
            _tempo = 1.0
            _tempo_lock = Lock()

        cls.harness = Harness

    def test_set_tempo_survives_stop_midcall(self):
        class StoppingProcessor:
            def __init__(self, owner):
                self._owner = owner

            def set_tempo(self, tempo):
                # simulate the streaming thread running do_stop concurrently:
                self._owner._processor = None

            def clear(self):
                self._owner._processor = None

            def process_fixed_size(self, data):
                return data

        harness = self.harness()
        harness._tempo = 1.0
        harness._processor = StoppingProcessor(harness)
        harness._last_pcm = [b"\0" * 4]
        harness._skip_next = False
        harness.set_tempo(1.025)  # was_normal path primes the processor
        assert harness._skip_next is True

    def vanishing_harness(self, proc):
        """ a harness whose _processor answers exactly one access with the
        live processor and None afterwards (concurrent do_stop) """
        reads = 0

        def processor_property(_inst):
            nonlocal reads
            reads += 1
            return proc if reads == 1 else None

        # fresh subclass so the property does not leak between tests:
        cls = type("VanishingHarness", (self.harness,),
                   {"_processor": property(processor_property)})
        return cls()

    def test_transform_ip_survives_stop_midcall(self):
        class VanishingProcessor:
            def __init__(self):
                self.calls = 0

            def process_fixed_size(self, data):
                self.calls += 1
                return data

        proc = VanishingProcessor()
        harness = self.vanishing_harness(proc)
        harness._tempo = 1.025
        harness._last_pcm = []
        harness._skip_next = False
        buf = FakeTransformBuffer(b"\0" * 4)
        # pin the backend: XPRA_TEMPO_BACKEND=passthrough must not change
        # what this race test asserts
        with patch.object(self.tempo_module, "TEMPO_BACKEND", "sonic"):
            flow = harness.do_transform_ip(buf)
        assert flow == self.tempo_module.Gst.FlowReturn.OK, f"unexpected flow return: {flow}"
        assert proc.calls == 1, "processor never used"
        assert harness.probe_errors == 0, \
            f"stop race counted as a processing error: {harness.tempo_status!r}"
        assert harness.tempo_count == 1, "output not written"
        assert bytes(buf.mapped.data) == b"\0" * 4

    def test_skip_next_survives_stop_midcall(self):
        class VanishingProcessor:
            def process_fixed_size(self, data):
                return data

        proc = VanishingProcessor()
        harness = self.vanishing_harness(proc)
        harness._tempo = 1.025
        harness._skip_next = True
        buf = FakeTransformBuffer(b"\0" * 4)
        with patch.object(self.tempo_module, "TEMPO_BACKEND", "sonic"):
            flow = harness.do_transform_ip(buf)
        assert flow == self.tempo_module.Gst.FlowReturn.OK, f"unexpected flow return: {flow}"

    def test_do_stop_destroys_via_bound_reference(self):
        class RecordableProcessor:
            def __init__(self):
                self.destroy_calls = 0

            def destroy(self):
                self.destroy_calls += 1

        harness = self.harness()
        proc = RecordableProcessor()
        harness._processor = proc
        assert harness.do_stop() is True
        assert harness._processor is None
        assert proc.destroy_calls == 1
        # a second stop is a no-op, not a double destroy:
        assert harness.do_stop() is True
        assert proc.destroy_calls == 1

    def test_set_tempo_during_priming_is_not_lost(self):
        """ set_tempo runs on the GLib thread while priming runs native
        calls on the streaming thread: a tempo change landing between
        create and publish must not be lost — the published processor must
        end up at the LATEST requested tempo (the tick only re-sends when
        the desired tempo changes, so a stale speed persists forever) """
        import threading

        primed = threading.Event()
        proceed = threading.Event()

        class PrimingProcessor:
            def __init__(self):
                self.tempos: list[float] = []
                self._overflow = b""

            def set_tempo(self, tempo):
                self.tempos.append(tempo)

            def process_fixed_size(self, data):
                # yield inside priming so the concurrent set_tempo lands
                # between create and publish:
                if not primed.is_set():
                    primed.set()
                    proceed.wait(1.0)
                return data

            def clear(self):
                pass

            def destroy(self):
                pass

        harness = self.harness()
        harness._tempo = 1.0
        harness._processor = None
        harness._rate = 48000
        harness._channels = 2
        harness._last_pcm = [b"\0" * 4]
        harness._skip_next = False
        fake = PrimingProcessor()

        def ensure():
            with patch.object(self.tempo_module, "create_processor", lambda _r, _c: fake):
                harness._ensure_processor()

        ensure_thread = threading.Thread(target=ensure)

        def glib_thread():
            # the sink's av-sync timer calls set_tempo from the GLib thread:
            primed.wait(1.0)
            harness.set_tempo(1.025)

        tempo_thread = threading.Thread(target=glib_thread)
        ensure_thread.start()
        tempo_thread.start()
        proceed.set()  # let priming finish
        ensure_thread.join()
        tempo_thread.join()
        assert harness._processor is fake, "processor was never published"
        # the published processor must run at the latest requested tempo:
        assert fake.tempos[-1] == 1.025, \
            f"published processor kept a stale speed: {fake.tempos}"
        assert harness._tempo == 1.025


class FakeTransformBuffer:
    """ enough of a Gst.Buffer for do_transform_ip: map/unmap with data """

    class MapInfo:
        def __init__(self, data: bytes):
            self.data = bytearray(data)

    def __init__(self, data: bytes):
        self.mapped = self.MapInfo(data)

    def map(self, _flags):
        return True, self.mapped

    def unmap(self, _info):
        pass


def main():
    unittest.main()


if __name__ == '__main__':
    main()
