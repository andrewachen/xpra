#!/usr/bin/env python3
# This file is part of Xpra.
# Copyright (C) 2026 Netflix, Inc.
# Xpra is released under the terms of the GNU GPL v2, or, at your option, any
# later version. See the file COPYING for details.

"""
Unit tests for client->server QUIC input substreams:

- the server-side demux in `HttpServerProtocol` (claim only streams whose
  first bytes are "xpra:" or a strict prefix of it, replay everything else
  to HTTP/3 untouched),
- the client-side routing and allocation on `XpraQuicConnection`,
- the WS-framing decision for substream packets,
- record integrity through the full parser path when packets are
  interleaved on the main stream and several substreams.
"""

import asyncio
import unittest
from threading import Thread
from time import monotonic, sleep
from unittest.mock import MagicMock, call, patch

from xpra.net import compression, packet_encoding
from xpra.net.common import Packet
from xpra.net.protocol.header import pack_header
from xpra.net.protocol.socket_handler import PACKET_JOIN_SIZE
from xpra.net.websockets.header import decode_hybi, encode_hybi_header
from xpra.net.websockets.common import OPCODE
from xpra.util.str_fn import memoryview_to_bytes


try:
    from xpra.net.quic import common
    HAVE_AIOQUIC = bool(common)
except ImportError:
    HAVE_AIOQUIC = False

if HAVE_AIOQUIC:
    from aioquic.h3.connection import H3_ALPN
    from aioquic.h3.events import HeadersReceived
    from aioquic.quic.configuration import QuicConfiguration
    from aioquic.quic.connection import QuicConnection
    from aioquic.quic.events import ProtocolNegotiated, StreamDataReceived, StreamReset, StopSendingReceived
    from aioquic.quic.exceptions import StreamStateError

INPUT_STREAM_HEADER = b"xpra:input\n"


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


class DeferredLoop:
    """ queues scheduled calls until run() is called, simulating a busy asyncio loop """
    def __init__(self):
        self.pending: list = []

    def call(self, f, *args):
        self.pending.append((f, args))

    def sync(self, f, *args):
        return f(*args)

    def run(self):
        while self.pending:
            f, args = self.pending.pop(0)
            f(*args)


def data_sent_on(quic_mock, stream_id: int) -> list[bytes]:
    """the payloads a mocked QuicConnection was asked to send on a stream"""
    out = []
    for c in quic_mock.send_stream_data.call_args_list:
        sid = c.args[0] if c.args else c.kwargs.get("stream_id")
        if sid == stream_id:
            out.append(c.args[1] if len(c.args) > 1 else c.kwargs.get("data"))
    return out


def make_record(encoder, packet, level=0):
    """ one xpra wire record: packet header + encoded payload, no websocket framing """
    data, flags = encoder(list(packet))
    return pack_header(flags, level, 0, len(data)) + bytes(data)


def make_chunked_records(encoder, packet, index, raw_data):
    """ two records: a raw chunk record followed by the main record referencing it """
    packet = list(packet)
    packet[index] = ""
    data, flags = encoder(packet)
    return (
        pack_header(0, 0, index, len(raw_data)) + raw_data,
        pack_header(flags, 0, 0, len(data)) + data,
    )


def make_ws_frames(payload, fragment_at=None):
    """ websocket binary frame(s) carrying `payload`, optionally fragmented """
    if fragment_at is None:
        return [encode_hybi_header(OPCODE.BINARY, len(payload), False) + bytes(payload)]
    first, rest = payload[:fragment_at], payload[fragment_at:]
    return [
        encode_hybi_header(OPCODE.BINARY, len(first), False, fin=False) + bytes(first),
        encode_hybi_header(OPCODE.CONTINUE, len(rest), False, fin=True) + bytes(rest),
    ]


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class ClientSubstreamTest(unittest.TestCase):
    """ client-side allocation, routing and the WS-framing decision """

    @classmethod
    def setUpClass(cls):
        unittest.TestCase.setUpClass()
        packet_encoding.init_all()
        compression.init_all()

    def make_client_connection(self, next_stream_id=8):
        from xpra.net.quic.client import ClientWebSocketConnection
        conn = MagicMock()
        conn.quic_connection.get_next_available_stream_id.return_value = next_stream_id
        # a MagicMock quic connection would otherwise claim to be closing:
        conn.quic_connection.is_closing.return_value = False
        wsc = ClientWebSocketConnection(conn, 0, lambda: None, "localhost", 14500)
        return wsc, conn

    def test_no_substreams_before_enable(self):
        wsc, _conn = self.make_client_connection()
        # before the server hello enables them, everything rides the main stream:
        for packet_type in ("keyboard-event", "keyboard-config", "pointer-motion",
                            "pointer-button", "window-focus"):
            with self.subTest(packet_type=packet_type):
                assert not wsc.is_substream_packet(packet_type)

    def test_enable_allocates_one_shared_input_stream(self):
        wsc, conn = self.make_client_connection()
        with patch("xpra.net.quic.client.get_threaded_loop", lambda: ImmediateLoop()):
            wsc.enable_substreams()
        assert wsc._use_substreams
        # all causally related input shares ONE ordered substream
        # (QUIC only preserves order within a stream):
        # these are the packet types the client actually sends:
        for packet_type in ("keyboard-event", "keyboard-config", "pointer-motion",
                            "pointer-button", "window-focus"):
            with self.subTest(packet_type=packet_type):
                assert wsc.is_substream_packet(packet_type)
        # everything else stays on the main stream:
        for packet_type in ("ping", "hello", "draw", "sound-data", "window-map", "window-ack"):
            with self.subTest(packet_type=packet_type):
                assert not wsc.is_substream_packet(packet_type)
        # the type header went out as the first bytes on the substream:
        assert call(8, INPUT_STREAM_HEADER) in conn.quic_connection.send_stream_data.call_args_list

    def test_enable_substreams_is_idempotent(self):
        wsc, conn = self.make_client_connection()
        with patch("xpra.net.quic.client.get_threaded_loop", lambda: ImmediateLoop()):
            wsc.enable_substreams()
            wsc.enable_substreams()
        # a second call (scheduled but not run yet, or already done)
        # must not allocate a second substream:
        assert conn.quic_connection.get_next_available_stream_id.call_count == 1
        assert data_sent_on(conn.quic_connection, 8) == [INPUT_STREAM_HEADER]

    def test_write_substream_routes_raw_records(self):
        wsc, conn = self.make_client_connection()
        with patch("xpra.net.quic.client.get_threaded_loop", lambda: ImmediateLoop()):
            wsc.enable_substreams()
        encoder = packet_encoding.get_encoder(packet_encoding.get_enabled_encoders()[0])
        record = make_record(encoder, Packet("keyboard-event", 0, "A", True, {"keyval": 65, "string": "A"}))
        with patch("xpra.net.quic.connection.get_threaded_loop", lambda: ImmediateLoop()):
            assert wsc.write_substream(record, "keyboard-event") == len(record)
        # the raw record went to the substream, the main stream got nothing:
        assert data_sent_on(conn.quic_connection, 8) == [INPUT_STREAM_HEADER, record]
        conn.send_data.assert_not_called()

    def test_write_substream_without_allocation_drops(self):
        wsc, conn = self.make_client_connection()
        encoder = packet_encoding.get_encoder(packet_encoding.get_enabled_encoders()[0])
        record = make_record(encoder, Packet("keyboard-event", 0, "A", True, {}))
        # no substream allocated: the buffer must be dropped, never written
        # unframed to the main stream:
        with patch("xpra.net.quic.connection.get_threaded_loop", lambda: ImmediateLoop()):
            assert wsc.write_substream(record, "keyboard-event") == len(record)
        conn.quic_connection.send_stream_data.assert_not_called()
        conn.send_data.assert_not_called()

    def test_write_is_main_stream_only(self):
        # the plain write path must never re-evaluate substream routing:
        # after the flip, a buffer handed to write() by the protocol's write
        # thread (queued before the flip, WS-framed) must stay on the main
        # stream, otherwise the server sees gibberish on the substream
        wsc, conn = self.make_client_connection()
        with patch("xpra.net.quic.client.get_threaded_loop", lambda: ImmediateLoop()):
            wsc.enable_substreams()
        wsc.flush_writes()
        encoder = packet_encoding.get_encoder(packet_encoding.get_enabled_encoders()[0])
        record = make_record(encoder, Packet("keyboard-event", 0, "A", True, {}))
        with patch("xpra.net.quic.connection.get_threaded_loop", lambda: ImmediateLoop()):
            assert wsc.write(record, "keyboard-event") == len(record)
        # the substream got nothing but the type header, the record went to
        # the main stream via the HTTP/3 layer:
        assert data_sent_on(conn.quic_connection, 8) == [INPUT_STREAM_HEADER]
        assert conn.send_data.call_args.kwargs.get("stream_id") == wsc.stream_id

    def test_stream_write_main_stream_for_other_packets(self):
        wsc, conn = self.make_client_connection()
        with patch("xpra.net.quic.client.get_threaded_loop", lambda: ImmediateLoop()):
            wsc.enable_substreams()
        encoder = packet_encoding.get_encoder(packet_encoding.get_enabled_encoders()[0])
        record = make_record(encoder, Packet("ping", 1234))
        with patch("xpra.net.quic.connection.get_threaded_loop", lambda: ImmediateLoop()):
            assert wsc.stream_write(record, "ping") == len(record)
        # nothing but the substream header went to the substream, and the
        # ping record went to the main stream via the HTTP/3 layer:
        assert data_sent_on(conn.quic_connection, 8) == [INPUT_STREAM_HEADER]
        assert conn.send_data.call_args.kwargs.get("stream_id") == wsc.stream_id

    def test_framing_decision_follows_routing(self):
        wsc, _conn = self.make_client_connection()
        # before enable: is_substream_packet is False, so the websocket
        # framing must be added (packets ride the main websocket stream):
        assert not wsc.is_substream_packet("keyboard-event")
        with patch("xpra.net.quic.client.get_threaded_loop", lambda: ImmediateLoop()):
            wsc.enable_substreams()
        assert wsc.is_substream_packet("keyboard-event")
        assert not wsc.is_substream_packet("ping")


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class WebsocketFramingTest(unittest.TestCase):
    """ the explicit per-stream send flag replaces the 0x82 byte heuristic """

    @staticmethod
    def make_protocol(ws_mask=False):
        from xpra.net.websockets.protocol import WebSocketProtocol
        proto = WebSocketProtocol(MagicMock(), MagicMock())
        proto.ws_mask = ws_mask
        return proto

    def test_substream_packets_skip_ws_framing(self):
        proto = self.make_protocol()
        items = [b"payload"]
        # a connection without substreams (or a plain tcp websocket) keeps
        # the websocket binary frame header for every packet:
        header = proto.make_frame_header("ping", items, False)
        assert header[:1] == bytes((0x80 | OPCODE.BINARY, ))
        # once the format thread routes a packet type to a substream,
        # the payload must be a raw xpra record:
        assert proto.make_frame_header("keyboard-event", items, True) == b""
        # other packet types keep their websocket framing:
        assert proto.make_frame_header("ping", items, False)[:1] == bytes((0x80 | OPCODE.BINARY, ))

    def test_masked_substream_packets_skip_ws_framing(self):
        # with ws_mask enabled, masking rotates over the concatenated payload:
        # substream packets must skip BOTH the header and the masking
        proto = self.make_protocol(ws_mask=True)
        items = [b"payload"]
        assert proto.make_frame_header("keyboard-event", items, True) == b""
        # the items must not have been masked in place:
        assert items == [b"payload"]
        header = proto.make_frame_header("ping", items, False)
        assert header[:1] == bytes((0x80 | OPCODE.BINARY, ))
        assert items != [b"payload"]  # masked now


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class ClientResetTest(unittest.TestCase):
    """ the client consumes events on its own substreams and falls back to the main stream """

    @staticmethod
    def make_client():
        from xpra.net.quic.client import WebSocketClient
        config = QuicConfiguration(is_client=True, alpn_protocols=list(H3_ALPN))
        quic = QuicConnection(configuration=config)
        # initialize the connection state so transmit()/get_timer() work offline:
        quic.connect(("127.0.0.1", 14500), now=0)
        client = WebSocketClient(quic)
        # no network transport in the test: stub the packet flush out
        client.transmit = lambda: None
        wsc = client.open("localhost", 14500, "/")
        with patch("xpra.net.quic.client.get_threaded_loop", lambda: ImmediateLoop()):
            wsc.enable_substreams()
        sid = next(iter(wsc._substream_ids))
        return quic, client, wsc, sid

    def test_own_substream_events_intercepted(self):
        async def scenario():
            quic, client, wsc, sid = self.make_client()
            assert client._substream_map.get(sid) is wsc
            # data on our own substream is consumed, H3 never sees it:
            with patch.object(client._http, "handle_event") as handle_event:
                client.quic_event_received(StreamDataReceived(stream_id=sid, data=b"junk", end_stream=False))
                handle_event.assert_not_called()
            # reset: consumed, registration dropped, routing falls back to
            # the main stream, and the paired stop-sending is swallowed too:
            with patch.object(client._http, "handle_event") as handle_event:
                client.quic_event_received(StreamReset(stream_id=sid, error_code=3))
                client.quic_event_received(StopSendingReceived(stream_id=sid, error_code=0))
                handle_event.assert_not_called()
            assert sid not in client._substream_map
            assert sid in client._substream_closed
            assert not wsc._use_substreams
            assert sid not in wsc._substream_ids
            assert not wsc.is_substream_packet("keyboard-event")
        asyncio.run(scenario())

    def test_empty_fin_does_not_disable_substream(self):
        async def scenario():
            quic, client, wsc, sid = self.make_client()
            # the peer closes the unused server->client half of the
            # bidirectional substream with an empty FIN:
            with patch.object(client._http, "handle_event") as handle_event:
                client.quic_event_received(StreamDataReceived(stream_id=sid, data=b"", end_stream=True))
                handle_event.assert_not_called()
            # the client->server direction is still writable:
            assert wsc._use_substreams
            assert sid in wsc._substream_ids
            assert wsc.is_substream_packet("keyboard-event")
            assert sid in client._substream_map
        asyncio.run(scenario())

    def test_pending_write_dropped_after_stop_sending(self):
        async def scenario():
            quic, client, wsc, sid = self.make_client()
            loop = DeferredLoop()
            record = b"\x50\x00\x00\x00\x00fake-record"
            # queue a substream write, but the asyncio loop has not run it yet:
            with patch("xpra.net.quic.connection.get_threaded_loop", lambda: loop):
                assert wsc.write_substream(record, "keyboard-event") == len(record)
            # before the write runs, the peer sends stop-sending:
            # the sid is unregistered while the write is still pending
            client.quic_event_received(StopSendingReceived(stream_id=sid, error_code=0))
            assert sid not in wsc._substream_ids
            # the queued write now executes: it must be dropped quietly,
            # no exception may escape on the asyncio loop
            with patch.object(quic, "send_stream_data") as send_stream_data:
                loop.run()
            assert send_stream_data.call_count == 0, send_stream_data.call_args_list
        asyncio.run(scenario())

    def test_stream_state_error_dropped_while_sid_registered(self):
        async def scenario():
            quic, client, wsc, sid = self.make_client()
            loop = DeferredLoop()
            # queue a substream write; the raw QUIC layer raises
            # StreamStateError when the write runs (e.g. the transport
            # already processed a reset before our event handler saw it),
            # while the sid is STILL registered:
            with patch("xpra.net.quic.connection.get_threaded_loop", lambda: loop):
                assert wsc.write_substream(b"\x50\x00\x00\x00\x00fake-record", "keyboard-event") == 16
            assert sid in wsc._substream_ids

            def raise_stream_state(*args, **kwargs):
                raise StreamStateError("Cannot send on a stream which is not open")
            with patch.object(quic, "send_stream_data", side_effect=raise_stream_state) as send_stream_data:
                loop.run()  # must not raise
            assert send_stream_data.call_count == 1, send_stream_data.call_args_list
        asyncio.run(scenario())


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class FramingRoutingTest(unittest.TestCase):
    """ the routing decision is made once on the format thread and carried
    with the queued buffers: framing and stream can never disagree """

    @classmethod
    def setUpClass(cls):
        unittest.TestCase.setUpClass()
        packet_encoding.init_all()
        compression.init_all()

    def make_protocol(self, next_stream_id=8):
        from xpra.net.quic.client import ClientWebSocketConnection
        from xpra.net.websockets.protocol import WebSocketProtocol
        conn = MagicMock()
        conn.quic_connection.get_next_available_stream_id.return_value = next_stream_id
        # a MagicMock quic connection would otherwise claim to be closing:
        conn.quic_connection.is_closing.return_value = False
        wsc = ClientWebSocketConnection(conn, 0, lambda: None, "localhost", 14500)
        proto = WebSocketProtocol(wsc, MagicMock())
        proto.enable_default_encoder()
        return proto, wsc, conn, proto._encoder

    def queue_packet(self, proto, packet_type, payload):
        captured = []

        def capture(items, capture_packet_type="", synchronous=True, more=False, is_substream=False):
            captured.append((items, capture_packet_type, is_substream))
        with patch.object(proto, "raw_write", capture):
            with proto._write_lock:
                proto._add_chunks_to_queue(packet_type, [(0, 0, 0, payload)], True, False)
        assert captured, "nothing queued"
        return captured[0]

    @staticmethod
    def joined(items):
        return b"".join(memoryview_to_bytes(i) for i in items)

    def test_multi_buffer_packet_stays_main_stream_across_the_flip(self):
        proto, wsc, conn, encoder = self.make_protocol()
        # a big input packet: the format thread splits it into several buffers:
        payload = make_record(encoder, Packet("keyboard-config", "K", b"\x01" * (PACKET_JOIN_SIZE + 64)))
        items, ptype, is_substream = self.queue_packet(proto, "keyboard-config", payload)
        assert len(items) == 2, len(items)
        assert is_substream is False
        parsed = decode_hybi(self.joined(items))
        assert parsed is not None and parsed[0] == OPCODE.BINARY, parsed
        # NOW the allocation completes on the asyncio thread:
        with patch("xpra.net.quic.client.get_threaded_loop", lambda: ImmediateLoop()):
            wsc.enable_substreams()
        assert wsc.is_substream_packet("keyboard-config")
        # the write thread runs the queued buffers: the packet must stay
        # whole on the main stream, WS-framed, and never touch the substream:
        wsc.flush_writes()
        with patch("xpra.net.quic.connection.get_threaded_loop", lambda: ImmediateLoop()):
            proto.write_items(items, ptype, True, False, is_substream)
        assert data_sent_on(conn.quic_connection, 8) == [INPUT_STREAM_HEADER]
        assert conn.send_data.call_count == 2, conn.send_data.call_args_list
        assert all(c.kwargs.get("stream_id") == 0 for c in conn.send_data.call_args_list)

    def test_multi_buffer_packet_raw_on_substream(self):
        proto, wsc, conn, encoder = self.make_protocol()
        with patch("xpra.net.quic.client.get_threaded_loop", lambda: ImmediateLoop()):
            wsc.enable_substreams()
        payload = make_record(encoder, Packet("keyboard-event", 0, b"\x02" * (PACKET_JOIN_SIZE + 64)))
        items, ptype, is_substream = self.queue_packet(proto, "keyboard-event", payload)
        assert len(items) == 2, len(items)
        assert is_substream is True
        # no websocket framing anywhere:
        assert not self.joined(items).startswith(b"\x82")
        wsc.flush_writes()
        with patch("xpra.net.quic.connection.get_threaded_loop", lambda: ImmediateLoop()):
            proto.write_items(items, ptype, True, False, is_substream)
        # every buffer went raw to the substream, in order:
        assert data_sent_on(conn.quic_connection, 8) == [INPUT_STREAM_HEADER] + [
            memoryview_to_bytes(i) for i in items
        ]
        conn.send_data.assert_not_called()


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class SubstreamParseStateTest(unittest.TestCase):
    """ the substream parse loop: eviction marker and fatal-error exit """

    @classmethod
    def setUpClass(cls):
        unittest.TestCase.setUpClass()
        packet_encoding.init_all()
        compression.init_all()

    def make_proto(self):
        from xpra.net.websockets.protocol import WebSocketProtocol
        received: list = []
        proto = WebSocketProtocol(MagicMock(), lambda p, packet: received.append(packet))
        proto.enable_default_encoder()
        return proto, received, proto._encoder

    def test_drop_substream_state_evicts_pending(self):
        proto, received, encoder = self.make_proto()
        complete = make_record(encoder, Packet("ping", 7))
        partial = complete[:10]  # an incomplete record, its rest never arrives
        queue = proto._substream_read_queue
        thread = Thread(target=proto.do_substream_parse_loop, daemon=True)
        thread.start()
        queue.put((4, partial))
        proto.drop_substream_state(4)  # the eviction marker
        queue.put((4, complete))
        queue.put(None)
        thread.join(timeout=5)
        assert not thread.is_alive()
        # the complete record must parse from a FRESH state: without the
        # eviction, the parser would try to complete the stale partial
        # record with it and the packet would be lost
        assert [p.get_type() for p in received] == ["ping"], received

    def test_fatal_error_exits_parse_loop(self):
        proto, received, encoder = self.make_proto()
        queue = proto._substream_read_queue
        good = make_record(encoder, Packet("ping", 8))
        thread = Thread(target=proto.do_substream_parse_loop, daemon=True)
        thread.start()
        # an invalid packet header byte is a fatal protocol error:
        queue.put((4, b"X" + b"\x00" * 16))
        queue.put((4, good))  # must never be parsed: the loop exited
        queue.put(None)       # (would be consumed by a still-running loop)
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert received == [], received

    def test_parse_substream_record_returns(self):
        proto, _received, encoder = self.make_proto()
        from xpra.net.protocol.socket_handler import HEADER_SIZE, SubstreamParseState
        state = SubstreamParseState()
        # empty: need more data
        assert proto.parse_substream_record(state) is False
        # a valid header (from a real record) but no payload yet: need more data
        record = make_record(encoder, Packet("ping", 1))
        state.pending += record[:HEADER_SIZE]
        assert proto.parse_substream_record(state) is False
        # an invalid header char is fatal:
        state2 = SubstreamParseState()
        state2.pending += b"X" + b"\x00" * 15
        assert proto.parse_substream_record(state2) is None
        # a valid header char with invalid flags is fatal too:
        state3 = SubstreamParseState()
        state3.pending += pack_header(0xff, 0, 0, 10) + b"\x00" * 10
        assert proto.parse_substream_record(state3) is None


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class NetworkCapsTest(unittest.TestCase):

    def test_quic_substreams_advertised(self):
        from xpra.net.net_util import get_network_caps
        caps = get_network_caps(0)
        assert caps.get("quic.substreams") is True


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class ServerDemuxTest(unittest.TestCase):
    """ the server-side demux in HttpServerProtocol """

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

    def enable(self, protocol, received=None):
        """enable interception with a target whose substream data is recorded"""
        from xpra.net.quic.websocket import ServerWebSocketConnection
        wsc = ServerWebSocketConnection(protocol._http, {}, 0, protocol.transmit,
                                        substream_target_cb=protocol.enable_substream_interception)
        wsc.enable_substreams()
        if received is not None:
            wsc._raw_read_cb = lambda data, sid: received.append((sid, data))
        return wsc

    def test_complete_header_claims_stream(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            payload = b"\x00" * 16
            protocol.quic_event_received(StreamDataReceived(
                stream_id=4, data=INPUT_STREAM_HEADER + payload, end_stream=False))
            assert received == [(4, payload)], received
            assert 4 in protocol._substream_handlers
            # subsequent data on the same stream is routed too:
            protocol.quic_event_received(StreamDataReceived(stream_id=4, data=b"more", end_stream=False))
            assert received == [(4, payload), (4, b"more")]
        asyncio.run(scenario())

    def test_fragmented_header(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            # the header arrives in pieces:
            protocol.quic_event_received(StreamDataReceived(stream_id=4, data=b"xp", end_stream=False))
            assert received == [], received
            assert protocol._pending_substreams.get(4) == b"xp"
            protocol.quic_event_received(StreamDataReceived(
                stream_id=4, data=b"ra:input\npayload", end_stream=False))
            assert received == [(4, b"payload")], received
        asyncio.run(scenario())

    def test_not_xpra_single_chunk_replayed(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            with patch.object(protocol._http, "handle_event", wraps=protocol._http.handle_event) as handle_event:
                protocol.quic_event_received(StreamDataReceived(
                    stream_id=8, data=b"GET /x HTTP/3.0", end_stream=False))
                # not an xpra substream: replayed to the HTTP/3 layer immediately,
                # and never intercepted again:
                assert received == [], received
                assert handle_event.call_count == 1
                event = handle_event.call_args.args[0]
                assert isinstance(event, StreamDataReceived)
                assert event.stream_id == 8
                assert event.data == b"GET /x HTTP/3.0"
                assert 8 in protocol._substream_passthrough
                protocol.quic_event_received(StreamDataReceived(stream_id=8, data=b"more", end_stream=False))
                assert handle_event.call_count == 2
                assert handle_event.call_args.args[0].data == b"more"
        asyncio.run(scenario())

    def test_not_xpra_after_buffering_replayed(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            # starts like a substream header prefix:
            protocol.quic_event_received(StreamDataReceived(stream_id=8, data=b"xp", end_stream=False))
            assert received == []
            # ... but the next chunk betrays it: replay both chunks
            with patch.object(protocol._http, "handle_event", wraps=protocol._http.handle_event) as handle_event:
                protocol.quic_event_received(StreamDataReceived(
                    stream_id=8, data=b"ost data", end_stream=False))
                assert received == [], received
                assert handle_event.call_count == 1
                event = handle_event.call_args.args[0]
                assert event.data == b"xpost data"
                assert event.stream_id == 8
                # permanent passthrough:
                protocol.quic_event_received(StreamDataReceived(stream_id=8, data=b"even more", end_stream=False))
                assert handle_event.call_count == 2
        asyncio.run(scenario())

    def test_h3_connect_request_stream_untouched(self):
        async def scenario():
            from aioquic.h3.connection import FrameType, encode_frame
            import pylsqpack
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            # a real HTTP/3 HEADERS-only CONNECT request (a WebTransport
            # session opener) on a stream the demux has never seen:
            encoder = pylsqpack.Encoder()
            _, block = encoder.encode(12, [
                (b":method", b"CONNECT"),
                (b":scheme", b"https"),
                (b":path", b"/"),
                (b":authority", b"localhost:14500"),
                (b":protocol", b"webtransport"),
            ])
            assert _ == b""  # literal encoding, no decoder-stream updates needed
            frame = encode_frame(FrameType.HEADERS, block)
            http_events: list = []
            protocol.http_event_received = http_events.append
            # this offline QUIC connection cannot send (no handshake ran):
            # H3 would treat the request stream as already ended by the
            # client and reject it instead of decoding it
            with patch.object(protocol.quic_connection, "can_send_stream_data", lambda stream_id: True):
                protocol.quic_event_received(StreamDataReceived(
                    stream_id=12, data=frame, end_stream=False))
            # the demux must not consume or buffer it: H3 handles the stream
            assert received == [], received
            headers = [e for e in http_events if isinstance(e, HeadersReceived)]
            assert len(headers) == 1, http_events
            assert dict(headers[0].headers)[b":method"] == b"CONNECT"
            assert 12 not in protocol._substream_handlers
            assert 12 not in protocol._pending_substreams
            # ... and the stream is now managed by H3, later frames too:
            with patch.object(protocol._http, "handle_event", wraps=protocol._http.handle_event) as handle_event:
                protocol.quic_event_received(StreamDataReceived(
                    stream_id=12, data=encode_frame(FrameType.DATA, b"wt payload"), end_stream=False))
                assert handle_event.call_count == 1
            assert 12 not in protocol._substream_handlers
        asyncio.run(scenario())

    def test_reset_on_registered_substream(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            protocol.quic_event_received(StreamDataReceived(
                stream_id=4, data=INPUT_STREAM_HEADER + b"abc", end_stream=False))
            assert len(received) == 1
            handled = []
            protocol.http_event_received = handled.append
            with patch.object(protocol._http, "handle_event") as handle_event:
                protocol.quic_event_received(StreamReset(stream_id=4, error_code=3))
            # consumed before the HTTP/3 layer, which knows nothing about this stream:
            handle_event.assert_not_called()
            assert not handled
            assert 4 not in protocol._substream_handlers
        asyncio.run(scenario())

    def test_stop_sending_on_registered_substream(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            protocol.quic_event_received(StreamDataReceived(
                stream_id=4, data=INPUT_STREAM_HEADER + b"abc", end_stream=False))
            with patch.object(protocol._http, "handle_event") as handle_event:
                protocol.quic_event_received(StopSendingReceived(stream_id=4, error_code=0))
            # stop-sending only stops our (unused) sending direction:
            # it must not reach the HTTP/3 layer and must keep the handler,
            # so later data on this stream is still routed here
            handle_event.assert_not_called()
            assert 4 in protocol._substream_handlers
            protocol.quic_event_received(StreamDataReceived(stream_id=4, data=b"def", end_stream=False))
            assert received == [(4, b"abc"), (4, b"def")], received
        asyncio.run(scenario())

    def test_stop_sending_then_data_does_not_reenter_probe(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            protocol.quic_event_received(StreamDataReceived(
                stream_id=4, data=INPUT_STREAM_HEADER + b"abc", end_stream=False))
            assert 4 in protocol._substream_handlers
            with patch.object(protocol._http, "handle_event") as handle_event:
                # the peer sends stop-sending, then keeps sending data:
                protocol.quic_event_received(StopSendingReceived(stream_id=4, error_code=0))
                protocol.quic_event_received(StreamDataReceived(stream_id=4, data=b"def", end_stream=False))
                # the data must be routed to the handler, NOT re-probed and
                # replayed to the HTTP/3 layer (which would kill the connection
                # with a ProtocolError on this unknown stream):
                handle_event.assert_not_called()
            assert received == [(4, b"abc"), (4, b"def")], received
        asyncio.run(scenario())

    def test_reset_then_stop_sending_both_swallowed(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            protocol.quic_event_received(StreamDataReceived(
                stream_id=4, data=INPUT_STREAM_HEADER + b"abc", end_stream=False))
            with patch.object(protocol._http, "handle_event") as handle_event:
                protocol.quic_event_received(StreamReset(stream_id=4, error_code=3))
                # the stop-sending paired with the reset must be swallowed:
                # the HTTP/3 layer knows nothing about this stream
                protocol.quic_event_received(StopSendingReceived(stream_id=4, error_code=0))
                handle_event.assert_not_called()
            assert 4 not in protocol._substream_handlers
            assert 4 in protocol._substream_closed
            assert received == [(4, b"abc")], received
        asyncio.run(scenario())

    def test_stop_sending_on_pending_stream_preserves_bytes(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            # a probe is buffering a possible header prefix:
            protocol.quic_event_received(StreamDataReceived(stream_id=8, data=b"xp", end_stream=False))
            assert protocol._pending_substreams.get(8) == b"xp"
            # stop-sending does not abort the probe: the buffered bytes stay
            protocol.quic_event_received(StopSendingReceived(stream_id=8, error_code=0))
            assert protocol._pending_substreams.get(8) == b"xp"
            # and the probe continues:
            protocol.quic_event_received(StreamDataReceived(
                stream_id=8, data=b"ra:input\npayload", end_stream=False))
            assert received == [(8, b"payload")], received
        asyncio.run(scenario())

    def test_reset_on_unregistered_stream_reaches_h3(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            with patch.object(protocol._http, "handle_event") as handle_event:
                protocol.quic_event_received(StreamReset(stream_id=12, error_code=0))
            handle_event.assert_called_once()
            event = handle_event.call_args.args[0]
            assert isinstance(event, StreamReset)
            assert event.stream_id == 12
        asyncio.run(scenario())

    def test_reset_on_pending_stream_reaches_h3(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            protocol.quic_event_received(StreamDataReceived(stream_id=8, data=b"xp", end_stream=False))
            assert protocol._pending_substreams.get(8) == b"xp"
            with patch.object(protocol._http, "handle_event") as handle_event:
                protocol.quic_event_received(StreamReset(stream_id=8, error_code=0))
            # only registered substream sids are intercepted: the reset goes
            # to the HTTP/3 layer (the buffered data is dropped, the peer
            # aborted the stream so it can never complete a header)
            handle_event.assert_called_once()
            assert 8 not in protocol._pending_substreams
        asyncio.run(scenario())

    def test_header_too_long_is_passthrough(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            with patch.object(protocol._http, "handle_event", wraps=protocol._http.handle_event) as handle_event:
                # "xpra:" but the type line never terminates within the cap:
                protocol.quic_event_received(StreamDataReceived(
                    stream_id=8, data=b"xpra:" + b"x" * 64, end_stream=False))
                assert received == []
                assert handle_event.call_count == 1
                assert handle_event.call_args.args[0].data == b"xpra:" + b"x" * 64
                assert 8 in protocol._substream_passthrough
        asyncio.run(scenario())

    def test_invalid_header_type_line_is_passthrough(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            with patch.object(protocol._http, "handle_event", wraps=protocol._http.handle_event) as handle_event:
                # non-ascii type line:
                protocol.quic_event_received(StreamDataReceived(
                    stream_id=8, data=b"xpra:\xff\xfe\npayload", end_stream=False))
                assert received == []
                assert handle_event.call_count == 1
                assert handle_event.call_args.args[0].data == b"xpra:\xff\xfe\npayload"
                assert 8 in protocol._substream_passthrough
        asyncio.run(scenario())

    def test_oversized_header_in_single_chunk_is_passthrough(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            with patch.object(protocol._http, "handle_event", wraps=protocol._http.handle_event) as handle_event:
                # a single chunk whose newline lands beyond the header cap:
                data = b"xpra:" + b"x" * 40 + b"\npayload"
                protocol.quic_event_received(StreamDataReceived(
                    stream_id=8, data=data, end_stream=False))
                assert received == []
                assert handle_event.call_count == 1
                assert handle_event.call_args.args[0].data == data
                assert 8 in protocol._substream_passthrough
        asyncio.run(scenario())

    def test_header_completed_past_cap_across_chunks_is_passthrough(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            # accumulate a prefix that is still within the cap
            # (31 bytes without a newline can still complete a 32-byte header):
            protocol.quic_event_received(StreamDataReceived(
                stream_id=8, data=b"xpra:" + b"x" * 26, end_stream=False))
            assert protocol._pending_substreams.get(8) == b"xpra:" + b"x" * 26
            with patch.object(protocol._http, "handle_event", wraps=protocol._http.handle_event) as handle_event:
                # the newline only arrives past the cap:
                data = b"x" * 13 + b"\npayload"
                protocol.quic_event_received(StreamDataReceived(
                    stream_id=8, data=data, end_stream=False))
                assert received == []
                assert handle_event.call_count == 1
                assert handle_event.call_args.args[0].data == b"xpra:" + b"x" * 26 + data
                assert 8 in protocol._substream_passthrough
        asyncio.run(scenario())

    def test_interception_disabled_streams_pass_through(self):
        async def scenario():
            protocol = self.build()
            # no enable(): nothing negotiated, no target registered
            assert protocol._substream_target is None
            with patch.object(protocol._http, "handle_event", wraps=protocol._http.handle_event) as handle_event:
                # an "xpra:input\n" stream must NOT be claimed, it is plain
                # HTTP/3 data as far as this connection is concerned:
                data = INPUT_STREAM_HEADER + b"payload"
                protocol.quic_event_received(StreamDataReceived(stream_id=4, data=data, end_stream=False))
                assert handle_event.call_count == 1
                assert handle_event.call_args.args[0].data == data
                assert 4 not in protocol._substream_handlers
                assert 4 not in protocol._pending_substreams
        asyncio.run(scenario())

    def test_multiple_handlers_route_to_negotiated_owner(self):
        async def scenario():
            from xpra.net.quic.websocket import ServerWebSocketConnection
            protocol = self.build()
            received_a: list = []
            received_b: list = []
            # two websocket handlers on the same QUIC connection, only the
            # second one negotiated substreams (the xpra session owner):
            wsc_a = ServerWebSocketConnection(protocol._http, {}, 0, protocol.transmit)
            wsc_b = ServerWebSocketConnection(protocol._http, {}, 0, protocol.transmit,
                                              substream_target_cb=protocol.enable_substream_interception)
            wsc_b.enable_substreams()
            wsc_a._raw_read_cb = lambda data, sid: received_a.append((sid, data))
            wsc_b._raw_read_cb = lambda data, sid: received_b.append((sid, data))
            protocol.quic_event_received(StreamDataReceived(
                stream_id=4, data=INPUT_STREAM_HEADER + b"payload", end_stream=False))
            assert received_a == [], received_a
            assert received_b == [(4, b"payload")], received_b
        asyncio.run(scenario())

    def test_interleaved_records_full_parser_path(self):
        async def scenario():
            from xpra.net.websockets.protocol import WebSocketProtocol
            protocol = self.build()
            wsc = self.enable(protocol)
            received: list = []
            proto = WebSocketProtocol(wsc, lambda p, packet: received.append(packet))
            proto.enable_default_encoder()
            proto.enable_default_compressor()
            encoder = proto._encoder

            # main stream: three pings, one of them fragmented across two WS frames:
            main_records = [make_record(encoder, Packet("ping", i)) for i in (1, 2, 3)]
            frames = []
            frames += make_ws_frames(main_records[0])
            frames += make_ws_frames(main_records[1], fragment_at=3)
            frames += make_ws_frames(main_records[2])
            for frame in frames:
                wsc.read_queue.put(frame)
            wsc.read_queue.put(b"")  # eof marker for the main parse thread
            parse_thread = Thread(target=proto._read_parse_thread_loop, daemon=True)
            parse_thread.start()

            # substream 4: key packets, one record split mid-record, one
            # chunked, and a focus change ordered after the keys:
            key_records = [make_record(encoder, Packet("keyboard-event", i, "A", True, {})) for i in range(2)]
            focus_record = make_record(encoder, Packet("window-focus", 1, ()))
            raw_record, key_main = make_chunked_records(
                encoder, Packet("keyboard-event", "", 3), 1, b"\x01" * 32)
            # substream 8: pointer packets, header split mid-header:
            pointer_records = [make_record(encoder, Packet("pointer-position", i, i + 1)) for i in range(3)]

            # feed the two substreams strictly interleaved: QUIC preserves
            # order within a stream only, the parser must keep per-stream
            # sequence despite chunks from stream 8 landing between the
            # chunks of stream 4:
            chunks4 = [
                INPUT_STREAM_HEADER + key_records[0][:5],
                key_records[0][5:] + key_records[1],
                raw_record,
                key_main,
                focus_record,
            ]
            chunks8 = [
                b"xpra:in",
                b"put\n" + pointer_records[0],
                pointer_records[1],
                pointer_records[2],
            ]
            for i in range(max(len(chunks4), len(chunks8))):
                if i < len(chunks4):
                    protocol.quic_event_received(StreamDataReceived(
                        stream_id=4, data=chunks4[i], end_stream=False))
                if i < len(chunks8):
                    protocol.quic_event_received(StreamDataReceived(
                        stream_id=8, data=chunks8[i], end_stream=False))

            expected = 3 + 2 + 1 + 1 + 3
            deadline = monotonic() + 10
            while len(received) < expected and monotonic() < deadline:
                sleep(0.05)
            assert len(received) == expected, [p.get_type() for p in received]

            pings = [p for p in received if p.get_type() == "ping"]
            assert [p[1] for p in pings] == [1, 2, 3], pings
            keys = [p for p in received if p.get_type() == "keyboard-event"]
            assert len(keys) == 3, keys
            assert list(keys[0][1:]) == [0, "A", True, {}], repr(keys[0])
            assert list(keys[1][1:]) == [1, "A", True, {}], repr(keys[1])
            # the chunked packet: raw chunk reassembled into item 1:
            assert keys[2][1] == b"\x01" * 32, keys[2]
            assert keys[2][2] == 3, keys[2]
            # focus came after the keys it must be ordered against:
            focuses = [p for p in received if p.get_type() == "window-focus"]
            assert len(focuses) == 1, focuses
            assert received.index(focuses[0]) > received.index(keys[1]), (received, focuses, keys)
            pointers = [p for p in received if p.get_type() == "pointer-position"]
            assert len(pointers) == 3, pointers
            assert [p[1] for p in pointers] == [0, 1, 2], pointers

            # clean shutdown: this QUIC connection never completed a
            # handshake, nothing can send on it and both close paths send
            # (the ws close frame, the H3 :status trailer): the H3 layer
            # raises InvalidStreamStateError before the transport is even
            # reached, so stub the send path for the teardown:
            quic_connection = wsc.connection.quic_connection
            with patch.object(quic_connection, "can_send_stream_data", lambda stream_id: True), \
                    patch.object(quic_connection, "send_stream_data"):
                wsc.close()
                proto.close()
                assert proto.wait_for_io_threads_exit(timeout=5)
            parse_thread.join(timeout=5)
            assert not parse_thread.is_alive()
        asyncio.run(scenario())


def main():
    unittest.main()


if __name__ == "__main__":
    main()
