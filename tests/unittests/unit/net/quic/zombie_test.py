#!/usr/bin/env python3
# This file is part of Xpra.
# Copyright (C) 2026 Netflix, Inc.
# Xpra is released under the terms of the GNU GPL v2, or, at your option, any
# later version. See the file COPYING for details.

"""
Unit tests for QUIC zombie-connection cleanup:

- a terminated QUIC connection (or a lost transport) closes every handler,
  unblocks the blocked readers with EOF and clears the substream demux state,
- a healthy quiet connection is NOT closed by the bounded read loop
  (the read timeout lets a blocked reader observe closure, it is not an
  idle kill),
- a write failure marks the connection dead and unblocks the reader,
- connection establishment is bounded by CONNECT_TIMEOUT against a
  nonresponsive endpoint, with and without fast-open.

The nonresponsive endpoint is a loopback UDP socket that is bound but never
answered: fully local and deterministic, datagrams are counted and
discarded (nothing is ever sent back), so post-failure silence can be
asserted to prove an abandoned endpoint stopped sending.
"""

import asyncio
import socket
import unittest
from threading import Thread
from time import monotonic, sleep
from unittest.mock import MagicMock, patch

from xpra.exit_codes import ExitCode
from xpra.config import InitExit
from xpra.net import compression, packet_encoding


try:
    from xpra.net.quic import common
    HAVE_AIOQUIC = bool(common)
except ImportError:
    HAVE_AIOQUIC = False

if HAVE_AIOQUIC:
    from aioquic.h3.connection import H3_ALPN
    from aioquic.quic.configuration import QuicConfiguration
    from aioquic.quic.connection import QuicConnection
    from aioquic.quic.events import (
        ConnectionTerminated,
        ProtocolNegotiated,
        StreamDataReceived,
    )


def self_signed_certificate():
    """an ephemeral self-signed certificate, for server-side QuicConfigurations"""
    import datetime
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(
        key.public_key()).serial_number(x509.random_serial_number()).not_valid_before(
        now).not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256())
    return cert, key


class ImmediateLoop:
    """ runs scheduled calls synchronously, in the calling thread """
    def call(self, f, *args):
        return f(*args)

    def sync(self, f, *args):
        return f(*args)


class SilentEndpoint:
    """ a loopback UDP socket that is bound but never answered:
    datagrams are counted and discarded, nothing is ever sent back """
    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.setblocking(False)
        self.addr = self.sock.getsockname()
        self.datagrams = 0

    def received(self) -> int:
        while True:
            try:
                self.sock.recv(4096)
            except BlockingIOError:
                return self.datagrams
            except OSError:
                return self.datagrams
            self.datagrams += 1

    def close(self):
        self.sock.close()


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class ServerCleanupTest(unittest.TestCase):
    """ ConnectionTerminated / transport loss closes handlers and unblocks readers """

    @classmethod
    def setUpClass(cls):
        unittest.TestCase.setUpClass()
        packet_encoding.init_all()
        compression.init_all()

    def build(self):
        from xpra.net.quic.common import MAX_DATAGRAM_FRAME_SIZE
        from xpra.net.quic.listener import HttpServerProtocol
        configuration = QuicConfiguration(is_client=False, alpn_protocols=list(H3_ALPN),
                                          max_datagram_frame_size=MAX_DATAGRAM_FRAME_SIZE)
        configuration.certificate, configuration.private_key = self_signed_certificate()
        protocol = HttpServerProtocol(QuicConnection(configuration=configuration,
                                                     original_destination_connection_id=b"\x00" * 8),
                                      xpra_server=MagicMock())
        protocol.quic_event_received(ProtocolNegotiated(alpn_protocol=H3_ALPN[0]))
        return protocol

    def add_handler(self, protocol, stream_id=0):
        from xpra.net.quic.websocket import ServerWebSocketConnection
        wsc = ServerWebSocketConnection(protocol._http, {}, stream_id, protocol.transmit)
        protocol._handlers[stream_id] = wsc
        return wsc

    def read_in_thread(self, conn, result):
        thread = Thread(target=lambda: result.append(conn.read(1)), daemon=True)
        thread.start()
        return thread

    def test_terminated_connection_unblocks_blocked_reader(self):
        async def scenario():
            protocol = self.build()
            wsc = self.add_handler(protocol)
            result: list = []
            reader = self.read_in_thread(wsc, result)
            await asyncio.sleep(1)
            assert reader.is_alive(), "reader should be blocked in read()"
            assert wsc.read_queue.qsize() == 0
            protocol.quic_event_received(ConnectionTerminated(
                error_code=0, frame_type=0, reason_phrase="peer is gone"))
            reader.join(timeout=10)
            assert not reader.is_alive(), "reader still blocked after ConnectionTerminated"
            assert result == [b""], result
            # the handler was closed and forgotten:
            assert wsc.closed
            assert not protocol._handlers
        asyncio.run(scenario())

    def test_transport_lost_unblocks_blocked_reader(self):
        async def scenario():
            protocol = self.build()
            wsc = self.add_handler(protocol)
            result: list = []
            reader = self.read_in_thread(wsc, result)
            await asyncio.sleep(1)
            assert reader.is_alive()
            protocol.connection_lost(OSError("network is down"))
            reader.join(timeout=10)
            assert not reader.is_alive(), "reader still blocked after connection_lost"
            assert result == [b""], result
            assert wsc.closed
            assert not protocol._handlers
        asyncio.run(scenario())

    def test_terminated_connection_clears_substream_state(self):
        from xpra.net.quic.websocket import ServerWebSocketConnection
        async def scenario():
            protocol = self.build()
            received: list = []
            wsc = ServerWebSocketConnection(protocol._http, {}, 0, protocol.transmit,
                                            substream_target_cb=protocol.enable_substream_interception)
            wsc.enable_substreams()
            wsc._raw_read_cb = lambda data, sid: received.append((sid, data))
            protocol._handlers[0] = wsc
            protocol.quic_event_received(StreamDataReceived(
                stream_id=4, data=b"xpra:input\npayload", end_stream=False))
            assert received == [(4, b"payload")], received
            # other demux states that must not survive the connection:
            protocol._pending_substreams[8] = b"xp"
            protocol._substream_closed.add(12)
            protocol._substream_passthrough.add(16)
            assert protocol._substream_target is wsc
            protocol.quic_event_received(ConnectionTerminated(
                error_code=0, frame_type=0, reason_phrase="idle timeout"))
            assert not protocol._handlers, protocol._handlers
            assert not protocol._substream_handlers, protocol._substream_handlers
            assert not protocol._pending_substreams, protocol._pending_substreams
            assert not protocol._substream_closed, protocol._substream_closed
            assert not protocol._substream_passthrough, protocol._substream_passthrough
            assert protocol._substream_target is None, protocol._substream_target
        asyncio.run(scenario())

    def test_healthy_quiet_connection_stays_open(self):
        # the read timeout is NOT an idle kill: a quiet connection whose peer
        # is still alive must stay open well past the timeout
        async def scenario():
            protocol = self.build()
            wsc = self.add_handler(protocol)
            result: list = []
            with patch.object(type(wsc), "READ_TIMEOUT", 1, create=True):
                reader = self.read_in_thread(wsc, result)
                # more than two read-timeout periods of silence:
                await asyncio.sleep(2.5)
                assert reader.is_alive(), "read() returned on a healthy quiet connection"
                assert result == [], result
                # the connection is still open, data can still arrive:
                wsc.read_queue.put(b"data")
                reader.join(timeout=5)
                assert not reader.is_alive()
                assert result == [b"data"], result
        asyncio.run(scenario())


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class ReadTimeoutTest(unittest.TestCase):
    """ the bounded read loop: a blocked reader observes closure """

    @classmethod
    def setUpClass(cls):
        unittest.TestCase.setUpClass()
        packet_encoding.init_all()
        compression.init_all()

    @staticmethod
    def make_connection():
        from xpra.net.quic.connection import XpraQuicConnection
        return XpraQuicConnection(MagicMock(), 0, lambda: None, "localhost", 14500)

    def test_closed_connection_unblocks_reader_without_eof(self):
        # a closure path that marks the connection closed without pushing an
        # EOF into the queue: the bounded read loop must observe it
        wsc = self.make_connection()
        result: list = []
        with patch.object(type(wsc), "READ_TIMEOUT", 1, create=True):
            reader = Thread(target=lambda: result.append(wsc.read(1)), daemon=True)
            reader.start()
            sleep(0.5)
            assert reader.is_alive()
            wsc.closed = True  # closed, but nothing is pushed into the queue
            reader.join(timeout=10)
            assert not reader.is_alive(), "reader never observed the closed flag"
            assert result == [b""], result

    def test_queued_data_is_drained_before_eof(self):
        # data queued before the connection was closed must not be lost:
        # it is drained before the EOF marker
        wsc = self.make_connection()
        wsc.read_queue.put(b"data")
        wsc.closed = True
        assert wsc.read(1) == b"data"
        result: list = []
        reader = Thread(target=lambda: result.append(wsc.read(1)), daemon=True)
        reader.start()
        reader.join(timeout=5)
        assert not reader.is_alive(), "reader never saw the EOF after the drain"
        assert result == [b""], result


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class WriteFailureTest(unittest.TestCase):
    """ a write failure means the peer is gone: close and unblock the reader """

    @classmethod
    def setUpClass(cls):
        unittest.TestCase.setUpClass()
        packet_encoding.init_all()
        compression.init_all()

    @staticmethod
    def make_failing_connection(is_closing=False):
        from xpra.net.quic.connection import XpraQuicConnection
        conn = MagicMock()
        conn.quic_connection.get_next_available_stream_id.return_value = 8
        conn.quic_connection.is_closing.return_value = is_closing

        def raise_write(*_args, **_kwargs):
            raise Exception("simulated write failure")
        conn.send_data.side_effect = raise_write
        return XpraQuicConnection(conn, 0, lambda: None, "localhost", 14500), conn

    def test_write_failure_closes_and_unblocks_reader(self):
        wsc, _conn = self.make_failing_connection()
        result: list = []
        reader = Thread(target=lambda: result.append(wsc.read(1)), daemon=True)
        reader.start()
        sleep(0.5)
        assert reader.is_alive()
        with patch("xpra.net.quic.connection.get_threaded_loop", lambda: ImmediateLoop()):
            # must not raise, even though the underlying write did:
            assert wsc.stream_write(b"payload", "ping") == len(b"payload")
        assert wsc.closed, "write failure did not close the connection"
        reader.join(timeout=10)
        assert not reader.is_alive(), "reader still blocked after the write failure"
        assert result == [b""], result

    def test_write_after_death_drops_quietly(self):
        wsc, _conn = self.make_failing_connection()
        with patch("xpra.net.quic.connection.get_threaded_loop", lambda: ImmediateLoop()):
            assert wsc.stream_write(b"payload", "ping") == len(b"payload")
            assert wsc.closed
            # further writes on the dead connection are dropped, not raised:
            assert wsc.stream_write(b"more", "ping") == len(b"more")

    def test_quic_closing_underneath_closes_and_unblocks_reader(self):
        # the QUIC connection closed underneath (peer CONNECTION_CLOSE, idle
        # timeout, H3 protocol error) while the wrapper is still open: the
        # write must not be dropped silently, the wrapper must close and
        # unblock its reader (nothing else would: the client side has no
        # ConnectionTerminated cleanup handler)
        wsc, conn = self.make_failing_connection(is_closing=True)
        result: list = []
        reader = Thread(target=lambda: result.append(wsc.read(1)), daemon=True)
        reader.start()
        sleep(0.5)
        assert reader.is_alive()
        with patch("xpra.net.quic.connection.get_threaded_loop", lambda: ImmediateLoop()):
            assert wsc.stream_write(b"payload", "ping") == len(b"payload")
        assert wsc.closed, "QUIC closing underneath did not close the wrapper"
        # there is nothing left to close underneath:
        assert conn.quic_connection.close.call_count == 0, conn.mock_calls
        reader.join(timeout=5)
        assert not reader.is_alive(), "reader still blocked after QUIC closed underneath"
        assert result == [b""], result

    def test_fatal_write_closes_underlying_quic_connection(self):
        # once `closed` is True, the disconnect chain's close() skips
        # send_close(): the fatal-write path must initiate the underlying
        # QUIC closure itself, or the peer only notices on its own timeout
        wsc, conn = self.make_failing_connection()
        with patch("xpra.net.quic.connection.get_threaded_loop", lambda: ImmediateLoop()):
            assert wsc.stream_write(b"payload", "ping") == len(b"payload")
            assert wsc.closed
            assert conn.quic_connection.close.call_count == 1, conn.mock_calls
            # a further write on the dead connection must not close it again:
            assert wsc.stream_write(b"more", "ping") == len(b"more")
            assert conn.quic_connection.close.call_count == 1, conn.mock_calls

    def test_substream_write_failure_closes_and_unblocks_reader(self):
        from xpra.net.quic.connection import XpraQuicConnection
        conn = MagicMock()
        conn.quic_connection.get_next_available_stream_id.return_value = 8
        conn.quic_connection.is_closing.return_value = False
        wsc = XpraQuicConnection(conn, 0, lambda: None, "localhost", 14500)
        with patch("xpra.net.quic.connection.get_threaded_loop", lambda: ImmediateLoop()):
            assert wsc._allocate_substream("input")

            def raise_substream_write(*_args, **_kwargs):
                raise Exception("simulated substream write failure")
            conn.quic_connection.send_stream_data.side_effect = raise_substream_write
            result: list = []
            reader = Thread(target=lambda: result.append(wsc.read(1)), daemon=True)
            reader.start()
            sleep(0.5)
            assert reader.is_alive()
            # must not raise, even though the underlying write did:
            assert wsc.write_substream(b"payload", "keyboard-event") == len(b"payload")
        assert wsc.closed, "substream write failure did not close the connection"
        reader.join(timeout=5)
        assert not reader.is_alive(), "reader still blocked after the substream write failure"
        assert result == [b""], result

    def test_write_substream_after_quic_close_closes_wrapper(self):
        # QuicConnection.send_stream_data does NOT raise on a closing or
        # closed connection (unlike the H3 layer's send_data): without an
        # is_closing() pre-check the write is silently buffered into the
        # dead stream and the wrapper stays open with its reader blocked
        async def scenario():
            from xpra.net.quic.client import WebSocketClient
            config = QuicConfiguration(is_client=True, alpn_protocols=list(H3_ALPN))
            quic = QuicConnection(configuration=config)
            quic.connect(("127.0.0.1", 14500), now=0)
            client = WebSocketClient(quic)
            client.transmit = lambda: None
            wsc = client.open("localhost", 14500, "/")
            with patch("xpra.net.quic.connection.get_threaded_loop", lambda: ImmediateLoop()):
                wsc.enable_substreams()
            result: list = []
            reader = Thread(target=lambda: result.append(wsc.read(1)), daemon=True)
            reader.start()
            sleep(0.5)
            assert reader.is_alive()
            writes = wsc.output_writecount
            quic.close()
            with patch("xpra.net.quic.connection.get_threaded_loop", lambda: ImmediateLoop()):
                # must not raise, and must not buffer into the dead stream:
                assert wsc.write_substream(b"payload", "keyboard-event") == len(b"payload")
            assert wsc.closed, "write on a closing QUIC connection did not close the wrapper"
            assert wsc.output_writecount == writes, "bytes were written to the dead stream"
            reader.join(timeout=5)
            assert not reader.is_alive(), "reader still blocked after QUIC closed underneath"
            assert result == [b""], result
        asyncio.run(scenario())


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class ConnectTimeoutTest(unittest.TestCase):
    """ connection establishment is bounded by CONNECT_TIMEOUT """

    @staticmethod
    def attempt_connect(silent: SilentEndpoint, fast_open: bool, outcome: list):
        from xpra.net.quic.client import quic_connect
        try:
            outcome.append(quic_connect("127.0.0.1", silent.addr[1], "/", fast_open,
                                        "", "", "", "", "none", ""))
        except Exception as e:
            outcome.append(e)

    def test_non_fast_open_connect_times_out(self):
        silent = SilentEndpoint()
        outcome: list = []
        thread = Thread(target=self.attempt_connect, args=(silent, False, outcome), daemon=True)
        try:
            with patch("xpra.scripts.picker.CONNECT_TIMEOUT", 2):
                start = monotonic()
                thread.start()
                thread.join(timeout=15)
                elapsed = monotonic() - start
            assert not thread.is_alive(), \
                f"non-fast-open connect did not respect CONNECT_TIMEOUT (still running after {elapsed:.1f}s)"
            assert elapsed < 10, f"connect took {elapsed:.1f}s, unbounded?"
            assert len(outcome) == 1, outcome
            error = outcome[0]
            assert isinstance(error, InitExit), error
            assert error.status == ExitCode.CONNECTION_FAILED, error
            assert "timed out" in str(error), error
            # the handshake was actually being attempted:
            sent = silent.received()
            assert sent > 1, f"no connection attempts seen ({sent} datagrams)"
            # and the failed attempt is abandoned: nothing keeps sending
            # once the connect gave up
            sleep(3)
            assert silent.received() == sent, \
                f"{silent.received() - sent} datagrams sent after the connect failed"
        finally:
            silent.close()

    def test_fast_open_connect_times_out(self):
        # fast-open returns a connection immediately (the first write rides
        # the ClientHello flight), the handshake watcher must close it
        # within CONNECT_TIMEOUT against a nonresponsive endpoint
        silent = SilentEndpoint()
        outcome: list = []
        thread = Thread(target=self.attempt_connect, args=(silent, True, outcome), daemon=True)
        try:
            with patch("xpra.scripts.picker.CONNECT_TIMEOUT", 2):
                thread.start()
                thread.join(timeout=15)
            assert not thread.is_alive()
            assert len(outcome) == 1, outcome
            conn = outcome[0]
            assert not isinstance(conn, Exception), conn
            deadline = monotonic() + 15
            while not conn.closed and monotonic() < deadline:
                sleep(0.1)
            assert conn.closed, "handshake watcher never closed the fast-open connection"
            assert conn.error == ExitCode.CONNECTION_FAILED, conn.error
            # the abandoned endpoint must stop sending once the handshake
            # watcher closed the connection (the retransmit timer kept
            # retransmitting the ClientHello otherwise):
            sent = silent.received()
            sleep(3)
            assert silent.received() == sent, \
                f"{silent.received() - sent} datagrams sent after the handshake timed out"
        finally:
            silent.close()


def main():
    unittest.main()


if __name__ == "__main__":
    main()
