#!/usr/bin/env python3
# This file is part of Xpra.
# Copyright (C) 2026 Netflix, Inc.
# Xpra is released under the terms of the GNU GPL v2, or, at your option, any
# later version. See the file COPYING for details.

"""
Regression test for focus packets overtaking their window's map packet.

Client->server `window-focus` packets share the QUIC input substream with
keyboard and pointer input, while `window-map` rides the main stream: a
focus for a still-hidden window can therefore arrive before its map.
Focusing a hidden window silently fails (XSetInputFocus on an unviewable
xid), but used to set `_has_focus` anyway, poisoning the focus state:
the later map showed the window without giving it focus, and a repeated
focus packet could not recover (early-return on `_has_focus == wid`).
"""

import unittest
from types import SimpleNamespace

from xpra.net.common import Packet
from xpra.net.packet_type import WINDOW_MAP
from xpra.x11.subsystem.window import SeamlessWindowServer


class FakeWindow:

    def __init__(self, shown=False):
        self.props = {"client-geometry": None, "shown": shown}
        # whether give_client_focus ran, and with the window hidden or shown:
        self.focus_calls: list[bool] = []

    def is_tray(self) -> bool:
        return False

    def is_OR(self) -> bool:
        return False

    def is_managed(self) -> bool:
        return True

    def get_property(self, name: str):
        return self.props.get(name)

    def set_property(self, name: str, value) -> None:
        self.props[name] = value

    def get(self, name: str, default=None):
        # the window model has no focused/attention-requested state here
        return default

    def _update_client_geometry(self) -> None:
        pass

    def show(self) -> None:
        self.props["shown"] = True

    def raise_window(self) -> None:
        pass

    def give_client_focus(self) -> None:
        self.focus_calls.append(self.props["shown"])


class TestWindowServer(SeamlessWindowServer):

    def __init__(self):  # pylint: disable=super-init-not-called
        self._id_to_window = {}
        self._has_focus = 0
        self._focus_history = []
        self.last_raised = 0
        self._wm = SimpleNamespace(reset_x_focus=lambda: None)
        self.server = SimpleNamespace(ui_driver=1, set_ui_driver=lambda ss: None)

    def get_window(self, wid: int):
        return self._id_to_window.get(wid)

    def is_readonly(self, _proto) -> bool:
        return False

    def get_server_source(self, _proto):
        return self.ss

    def resolve_monitor_geometry(self, _proto, geometry, _monitor):
        return geometry

    def client_clamp_window(self, _proto, _wid, _window, x, y, w, h):
        return (x, y, w, h)

    def get_window_geometry(self, _window):
        return (0, 0, 800, 600)

    def _window_mapped_at(self, _proto, _wid, _window, _geometry) -> None:
        pass

    def _set_client_properties(self, _proto, _wid, _window, _cp) -> None:
        pass

    def _set_window_state(self, _wid, _window, _state) -> None:
        pass

    def refresh_window_area(self, _window, _x, _y, _w, _h) -> None:
        pass


def fake_source() -> SimpleNamespace:
    return SimpleNamespace(
        uuid="test-client",
        is_window_hidden=lambda window: False,
        record_client_size=lambda *args: None,
    )


class FocusOvertakeTest(unittest.TestCase):

    def setUp(self) -> None:
        self.server = TestWindowServer()
        self.server.ss = fake_source()
        self.wid = 4
        self.window = FakeWindow(shown=False)
        self.server._id_to_window[self.wid] = self.window

    def do_map(self) -> None:
        # ["window-map", wid, x, y, w, h, client_properties, state, monitor]
        packet = Packet(WINDOW_MAP, self.wid, 0, 0, 800, 600, {}, {}, {})
        self.server._process_map(None, packet)

    def test_focus_overtaking_map_is_applied_when_shown(self):
        # drive the real chain: the focus packet arrives while the window
        # is still hidden (its map has not been processed yet)
        self.server._focus(None, self.wid, None)
        # focusing a hidden window silently fails on X11, but `_has_focus`
        # was set anyway - the poisoned state:
        assert self.server._has_focus == self.wid
        assert self.window.focus_calls == [False], self.window.focus_calls
        # the map shows the window and gives it the focus it was denied:
        self.do_map()
        assert self.window.get_property("shown") is True
        assert self.window.focus_calls == [False, True], self.window.focus_calls
        # a repeated focus packet takes the early return: the focus was
        # really given, no second XSetInputFocus
        self.server._focus(None, self.wid, None)
        assert self.window.focus_calls == [False, True], self.window.focus_calls

    def test_map_does_not_focus_other_windows(self):
        # a map of a window nobody focused must not steal the focus:
        self.server._has_focus = 99
        self.do_map()
        assert self.window.get_property("shown") is True
        assert self.window.focus_calls == [], self.window.focus_calls

    def test_map_of_already_shown_window_does_not_refocus(self):
        # the window was already shown: a map must not re-give focus
        self.window.props["shown"] = True
        self.server._has_focus = self.wid
        self.do_map()
        assert self.window.focus_calls == [], self.window.focus_calls


def main():
    unittest.main()


if __name__ == "__main__":
    main()
