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
from xpra.net.websockets.header import encode_hybi_header
from xpra.net.websockets.common import OPCODE
from xpra.util.str_fn import memoryview_to_bytes


try:
    from xpra.net.quic import common
    HAVE_AIOQUIC = bool(common)
except ImportError:
    HAVE_AIOQUIC = False

if HAVE_AIOQUIC:
    from aioquic.h3.connection import H3_ALPN
    from aioquic.quic.configuration import QuicConfiguration
    from aioquic.quic.connection import QuicConnection
    from aioquic.quic.events import ProtocolNegotiated, StreamDataReceived, StreamReset, StopSendingReceived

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
        wsc = ClientWebSocketConnection(conn, 0, lambda: None, "localhost", 14500)
        return wsc, conn

    def test_no_substreams_before_enable(self):
        wsc, _conn = self.make_client_connection()
        # before the server hello enables them, everything rides the main stream:
        for packet_type in ("keyboard-event", "keyboard-config", "pointer-motion", "pointer-button"):
            with self.subTest(packet_type=packet_type):
                assert wsc.get_packet_stream_id(packet_type) == wsc.stream_id
                assert not wsc.is_substream_packet(packet_type)

    def test_enable_allocates_one_shared_input_stream(self):
        wsc, conn = self.make_client_connection()
        with patch("xpra.net.quic.client.get_threaded_loop", lambda: ImmediateLoop()):
            wsc.enable_substreams()
        assert wsc._use_substreams
        # all causally related input shares ONE ordered substream
        # (QUIC only preserves order within a stream):
        # these are the packet types the client actually sends:
        for packet_type in ("keyboard-event", "keyboard-config", "pointer-motion", "pointer-button"):
            with self.subTest(packet_type=packet_type):
                assert wsc.get_packet_stream_id(packet_type) == 8
                assert wsc.is_substream_packet(packet_type)
        # everything else stays on the main stream:
        for packet_type in ("ping", "hello", "draw", "sound-data"):
            with self.subTest(packet_type=packet_type):
                assert wsc.get_packet_stream_id(packet_type) == wsc.stream_id
                assert not wsc.is_substream_packet(packet_type)
        # the type header went out as the first bytes on the substream:
        assert call(8, INPUT_STREAM_HEADER) in conn.quic_connection.send_stream_data.call_args_list

    def test_stream_write_routes_raw_records(self):
        wsc, conn = self.make_client_connection()
        with patch("xpra.net.quic.client.get_threaded_loop", lambda: ImmediateLoop()):
            wsc.enable_substreams()
        encoder = packet_encoding.get_encoder(packet_encoding.get_enabled_encoders()[0])
        record = make_record(encoder, Packet("keyboard-event", 0, "A", True, {"keyval": 65, "string": "A"}))
        with patch("xpra.net.quic.connection.get_threaded_loop", lambda: ImmediateLoop()):
            assert wsc.stream_write(record, "keyboard-event") == len(record)
        # the raw record went to the substream, the main stream got nothing:
        assert data_sent_on(conn.quic_connection, 8) == [INPUT_STREAM_HEADER, record]
        conn.send_data.assert_not_called()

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

    def test_substream_packets_skip_ws_framing(self):
        from xpra.net.websockets.protocol import WebSocketProtocol
        proto = WebSocketProtocol(MagicMock(), MagicMock())
        proto.ws_mask = False
        items = [b"payload"]
        # a connection without substreams (or a plain tcp websocket) keeps
        # the websocket binary frame header for every packet:
        proto._conn.is_substream_packet = lambda packet_type: False
        header = proto.make_frame_header("ping", items)
        assert header[:1] == bytes((0x80 | OPCODE.BINARY, ))
        # once the connection routes a packet type to a substream,
        # the payload must be a raw xpra record:
        proto._conn.is_substream_packet = lambda packet_type: packet_type.startswith("keyboard")
        assert proto.make_frame_header("keyboard-event", items) == b""
        # other packet types keep their websocket framing:
        assert proto.make_frame_header("ping", items)[:1] == bytes((0x80 | OPCODE.BINARY, ))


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

    def test_webtransport_stream_untouched(self):
        async def scenario():
            protocol = self.build()
            received = []
            self.enable(protocol, received)
            # a stream already managed by the HTTP/3 layer
            # (a WebTransport session or HTTP request):
            handler = MagicMock()
            protocol._handlers[4] = handler
            with patch.object(protocol._http, "handle_event", wraps=protocol._http.handle_event) as handle_event:
                protocol.quic_event_received(StreamDataReceived(
                    stream_id=4, data=b"webtransport payload", end_stream=False))
                # the demux must not consume or buffer it: H3 handles it
                assert received == [], received
                assert handle_event.call_count == 1
                assert handle_event.call_args.args[0].data == b"webtransport payload"
            assert 4 not in protocol._substream_handlers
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
            handle_event.assert_not_called()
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

            def records(packet):
                out = []
                for flags, index, level, data in proto.encode(packet):
                    out.append(pack_header(flags, level, index, len(data)) + memoryview_to_bytes(data))
                return out

            # main stream: three pings, one of them fragmented across two WS frames:
            main_records = [make_record(encoder, Packet("ping", i)) for i in (1, 2, 3)]
            frames = []
            frames += make_ws_frames(main_records[0])
            frames += make_ws_frames(main_records[1], fragment_at=3)
            frames += make_ws_frames(main_records[2])
            for frame in frames:
                wsc.read_queue.put(frame)
            wsc.read_queue.put(b"")  # eof marker for the main parse thread

            # substream 4: key packets, one record split mid-record, one chunked:
            key_records = [make_record(encoder, Packet("keyboard-event", i, "A", True, {})) for i in range(2)]
            raw_record, key_main = make_chunked_records(
                encoder, Packet("keyboard-event", "", 3), 1, b"\x01" * 32)
            protocol.quic_event_received(StreamDataReceived(
                stream_id=4, data=INPUT_STREAM_HEADER + key_records[0][:5], end_stream=False))
            protocol.quic_event_received(StreamDataReceived(
                stream_id=4, data=key_records[0][5:] + key_records[1], end_stream=False))
            protocol.quic_event_received(StreamDataReceived(
                stream_id=4, data=raw_record, end_stream=False))
            protocol.quic_event_received(StreamDataReceived(
                stream_id=4, data=key_main, end_stream=False))

            # substream 8: pointer packets, header split mid-header:
            pointer_records = [make_record(encoder, Packet("pointer-position", i, i + 1)) for i in range(3)]
            protocol.quic_event_received(StreamDataReceived(
                stream_id=8, data=b"xpra:in", end_stream=False))
            protocol.quic_event_received(StreamDataReceived(
                stream_id=8, data=b"put\n" + pointer_records[0], end_stream=False))
            protocol.quic_event_received(StreamDataReceived(
                stream_id=8, data=pointer_records[1], end_stream=False))
            protocol.quic_event_received(StreamDataReceived(
                stream_id=8, data=pointer_records[2], end_stream=False))

            expected = 3 + 2 + 1 + 3
            parse_thread = Thread(target=proto._read_parse_thread_loop, daemon=True)
            parse_thread.start()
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
            pointers = [p for p in received if p.get_type() == "pointer-position"]
            assert len(pointers) == 3, pointers
            assert [p[1] for p in pointers] == [0, 1, 2], pointers
        asyncio.run(scenario())


def main():
    unittest.main()


if __name__ == "__main__":
    main()
