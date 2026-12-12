# This file is part of Xpra.
# Copyright (C) 2022 Antoine Martin <antoine@xpra.org>
# Xpra is released under the terms of the GNU GPL v2, or, at your option, any
# later version. See the file COPYING for details.

import os
from random import random
from queue import Empty, SimpleQueue
from typing import Any
from collections.abc import Callable, Sequence

from aioquic.h3.connection import H3Connection
from aioquic.h3.events import DataReceived, DatagramReceived, H3Event
from aioquic.quic.exceptions import StreamStateError
from aioquic.quic.packet import QuicErrorCode

from xpra.exit_codes import ExitCode
from xpra.net.aio.thread import get_threaded_loop
from xpra.net.bytestreams import Connection
from xpra.net.quic.common import aioquic_version_info, binary_headers, override_aioquic_logger
from xpra.net.quic.congestion import get_congestion_control
from xpra.util.str_fn import Ellipsizer, memoryview_to_bytes
from xpra.util.version import vtrim
from xpra.util.env import envbool
from xpra.net.packet_type import AUDIO_DATA
from xpra.log import Logger

log = Logger("quic")

# the packet types we want to send as datagrams, if the peer accepts them:
DATAGRAM_PACKET_TYPES = tuple(x.strip() for x in os.environ.get(
    "XPRA_QUIC_DATAGRAM_PACKET_TYPES",
    AUDIO_DATA,
).split(",") if x.strip())

# for testing loss tolerance: the percentage of outgoing datagrams to discard
DATAGRAM_DROP_PCT = float(os.environ.get("XPRA_QUIC_DATAGRAM_DROP_PCT", "0"))

# all causally related interactive input shares ONE ordered substream:
# QUIC preserves order within a stream only, so keyboard, pointer and their
# dependent state changes must not be split across streams
INPUT_STREAM_TYPE = "input"

if envbool("XPRA_QUIC_LOGGER", True):
    override_aioquic_logger()


class XpraQuicConnection(Connection):
    # packets of these types are sent as datagrams, if they fit,
    # empty until negotiated with the peer (see `set_remote_datagram_packet_types`):
    datagram_packet_types: tuple[str, ...] = ()

    def __init__(self, connection: H3Connection, stream_id: int, transmit: Callable[[], None],
                 host: str, port: int, socktype="wss", info=None, options=None):
        Connection.__init__(self, (host, port), socktype, info=info, options=options)
        self.socktype_wrapped = "quic"
        self.datagram = True
        self.connection: H3Connection = connection
        # HTTP streams on the same QUIC connection share this controller and its statistics.
        self.congestion_control = get_congestion_control(connection.quic_connection)
        self.read_queue: SimpleQueue[bytes] = SimpleQueue()
        # datagrams are independent records, they must never be mixed with the stream data,
        # until something handles them (see `datagram_received`), they are dropped:
        self.datagrams_dropped: int = 0
        # datagram packets too big to be sent as datagrams, sent on the stream instead:
        self.datagram_fallbacks: int = 0
        # datagram packets sent on the stream because no datagram can be sent,
        # ie: the peer's aioquic does not enable HTTP/3 datagrams:
        self.datagrams_unavailable: int = 0
        # outgoing datagrams we have discarded on purpose (see `DATAGRAM_DROP_PCT`):
        self.datagrams_discarded: int = 0
        self.stream_id: int = stream_id
        self.transmit: Callable[[], None] = transmit
        self.accepted: bool = False
        self.closed: bool = False
        # client->server substream send state (configured by the client subclass):
        self._packet_type_streams: dict[str, int] = {}
        self._substream_ids: set[int] = set()
        self._use_substreams: bool = False
        self._substream_packet_types: tuple[str, ...] = ()
        self._register_substream: Callable | None = None
        # delivers raw substream data to the packet parser,
        # wired by `WebSocketProtocol` (see `substream_read_queue_put`):
        self._raw_read_cb: Callable[[bytes, int], None] | None = None
        # tells the packet parser to forget a reset substream's state,
        # wired by `WebSocketProtocol` (see `drop_substream_state`):
        self._substream_drop_cb: Callable[[int], None] | None = None
        log("QUIC congestion controller for %s: %s", self, self.congestion_control)

    def __repr__(self):
        return f"XpraQuicConnection<{self.socktype}:{self.stream_id}>"

    def get_info(self) -> dict[str, Any]:
        info = super().get_info()
        qinfo = {
            "read-queue": self.read_queue.qsize(),
            "datagrams-dropped": self.datagrams_dropped,
            "datagram-fallbacks": self.datagram_fallbacks,
            "datagrams-unavailable": self.datagrams_unavailable,
            "datagrams-discarded": self.datagrams_discarded,
            "stream-id": self.stream_id,
            "datagram-packet-types": self.datagram_packet_types,
            "accepted": self.accepted,
            "closed": self.closed,
            "aioquic": vtrim(aioquic_version_info),
        }
        config = self.connection.quic_connection.configuration
        qinfo |= {
            "alpn-protocols": config.alpn_protocols,
            "idle-timeout": config.idle_timeout,
            "client": config.is_client,
            "max-data": config.max_data,
            "max-stream-data": config.max_stream_data,
            "server-name": config.server_name or "",
        }
        if self.congestion_control:
            qinfo["congestion"] = self.congestion_control.get_info()
        if self._substream_ids:
            qinfo["substreams"] = sorted(self._substream_ids)
        info["quic"] = qinfo
        return info

    def http_event_received(self, event: H3Event) -> None:
        log("quic:http_event_received(%s)", Ellipsizer(event))
        if self.closed:
            return
        if isinstance(event, DataReceived):
            self.read_queue.put(event.data)
        elif isinstance(event, DatagramReceived):
            self.datagram_received(event.data)
        else:
            log.warn(f"Warning: unhandled websocket http event {event}")

    def datagram_received(self, data: bytes) -> None:
        # called from the asyncio loop thread
        self.datagrams_dropped += 1
        log("datagram_received(%i bytes) dropped", len(data))

    def close(self, code=QuicErrorCode.NO_ERROR, reason="closing") -> None:
        log(f"quic.close({code}, {reason})")
        if not self.closed:
            try:
                self.send_close(code, reason)
            finally:
                self.closed = True
        Connection.close(self)

    def _close_dead_connection(self, reason: str = "write failed") -> None:
        """Mark connection closed and unblock the read thread.

        Called when a write to the QUIC stream fails, indicating the peer
        is gone (e.g., SIGKILL). Putting empty bytes in the read queue
        unblocks SocketProtocol's read thread, which triggers the full
        xpra disconnect chain (stops audio sources, cleans up state).

        The underlying QUIC connection is closed too, scheduled on the
        asyncio loop: the disconnect chain's close() skips send_close()
        once `closed` is already True, and without this the peer would
        only notice when its own transport times out. Skipped when QUIC
        closed underneath us (nothing left to close).
        """
        if self.closed:
            return
        log.info("QUIC connection dead (%s): %s", reason, self)
        self.closed = True
        self.read_queue.put(b"")
        # also tear down the underlying QUIC connection: the disconnect
        # chain's close() skips send_close() now that `closed` is already
        # True, and without this the peer only notices when its own
        # transport times out. Nothing to do when QUIC closed underneath
        # us (that is how we got here); aioquic ignores a redundant close.
        def close_underlying() -> None:
            try:
                if not self.connection.quic_connection.is_closing():
                    log(f"closing the underlying QUIC connection: {reason}")
                    self.connection.quic_connection.close()
                    self.transmit()
            except Exception:
                log("error closing the underlying QUIC connection", exc_info=True)
        get_threaded_loop().call(close_underlying)

    def send_close(self, code=QuicErrorCode.NO_ERROR, reason="") -> None:
        # we just close the quic connection here
        # subclasses may also override this method to send close messages specific to the protocol
        # ie: WebSocket and WebTransport 'close' frames
        self.connection.quic_connection.close(code)

    def send_headers(self, stream_id: int, headers: dict) -> None:
        self.connection.send_headers(
            stream_id=stream_id,
            headers=binary_headers(headers),
            end_stream=self.closed)

    def write(self, buf, packet_type: str = "") -> int:
        log("quic.write(%s, %r)", Ellipsizer(buf), packet_type)
        return self.stream_write(buf, packet_type)

    def stream_write(self, buf, packet_type: str) -> int:
        """
        Write to the main websocket stream (HTTP/3 DATA framing, or a datagram
        when the packet type qualifies and one fits).
        Substream routing is never evaluated here: the protocol's format thread
        decides once per packet (see `is_substream_packet`) and carries that
        decision with the queued buffers, so the write thread cannot disagree
        with the framing it queued (a packet must never end up WS-framed on a
        substream, or raw on the main stream).
        """
        data = memoryview_to_bytes(buf)
        if not packet_type:
            log.warn(f"Warning: missing packet type for {data}")
        log("quic.stream_write(%s, %s) using stream id %s", Ellipsizer(buf), packet_type, self.stream_id)

        def do_write_main() -> None:
            # aioquic is not thread safe, this runs in the asyncio loop thread
            if self.closed:
                log(f"connection is already closed, packet {packet_type} dropped")
                return
            try:
                # decide here, so the datagram capacity cannot change before it is used:
                if self.use_datagram(data, packet_type):
                    self.do_write_datagram(data)
                else:
                    self.do_write(self.stream_id, data)
                self.transmit()
            except Exception:
                if self.closed:
                    log(f"connection is already closed, packet {packet_type} dropped")
                    return
                if self.connection.quic_connection.is_closing():
                    # the QUIC connection closed underneath (peer
                    # CONNECTION_CLOSE, idle timeout, H3 protocol error):
                    # no write failure to diagnose, the connection is dead
                    # regardless, so surface it without a traceback
                    log(f"quic connection is closing, packet {packet_type} dropped")
                    self._close_dead_connection("quic connection closed underneath")
                    return
                log(f"write failed for {packet_type} on stream {self.stream_id}", exc_info=True)
                self._close_dead_connection(f"write failed: {packet_type}")

        get_threaded_loop().call(do_write_main)
        return len(buf)

    def is_substream_packet(self, packet_type: str) -> bool:
        """
        True when `packet_type` is routed to a dedicated raw QUIC substream.
        Called once by the protocol's format thread, which then queues the
        packet without websocket framing and with the routing decision attached;
        the write thread sends such buffers via `write_substream` and everything
        else via `stream_write`, so framing and routing always agree.
        """
        if not self._use_substreams or not packet_type:
            return False
        if not any(packet_type.startswith(x) for x in self._substream_packet_types):
            return False
        return self._packet_type_streams.get(INPUT_STREAM_TYPE) in self._substream_ids

    def write_substream(self, buf, packet_type: str = "") -> int:
        """
        Raw write of a buffer to the dedicated input substream.
        The routing decision was already made by the format thread
        (`is_substream_packet`): here we only resolve the allocated stream id.
        """
        data = memoryview_to_bytes(buf)
        log("quic.write_substream(%s, %s) on stream %s", Ellipsizer(buf), packet_type,
            self._packet_type_streams.get(INPUT_STREAM_TYPE))
        stream_id = self._packet_type_streams.get(INPUT_STREAM_TYPE)
        if self.closed or stream_id is None or stream_id not in self._substream_ids:
            # cannot happen when the format thread decided correctly:
            # the substream is allocated before `is_substream_packet` turns True.
            # Dropping the packet is the only safe fallback: writing these
            # unframed bytes to the main stream would corrupt its framing.
            log.error(f"Error: no allocated substream for {packet_type!r}, dropping {len(data)} bytes")
            return len(data)

        def do_write() -> None:
            # aioquic is not thread safe, this runs in the asyncio loop thread.
            # The substream may have been disabled since this write was queued
            # (the peer reset it or sent stop-sending): drop rather than send
            # on a dead stream.
            if self.closed or stream_id not in self._substream_ids:
                log(f"substream {stream_id} is gone, packet {packet_type} dropped")
                return
            if self.connection.quic_connection.is_closing():
                # QuicConnection.send_stream_data does not raise on a closing
                # connection (unlike the H3 layer's send_data): without this
                # check the write would be silently buffered into the dead
                # stream and the wrapper would stay open with its reader
                # blocked
                log(f"quic connection is closing, packet {packet_type} dropped")
                self._close_dead_connection("quic connection closed underneath")
                return
            try:
                self.do_write_substream(stream_id, data)
                self.transmit()
            except StreamStateError:
                # the raw QUIC stream cannot carry data anymore (never
                # opened, reset or stop-sent): retrying cannot help
                log(f"substream {stream_id} cannot send, packet {packet_type} dropped")
                return
            except Exception:
                if self.closed or stream_id not in self._substream_ids:
                    log(f"substream {stream_id} is gone, packet {packet_type} dropped")
                    return
                if self.connection.quic_connection.is_closing():
                    # the QUIC connection closed underneath (peer
                    # CONNECTION_CLOSE, idle timeout, H3 protocol error):
                    # surface it without a write-failure traceback
                    log(f"quic connection is closing, packet {packet_type} dropped")
                    self._close_dead_connection("quic connection closed underneath")
                    return
                log(f"write failed for {packet_type} on substream {stream_id}", exc_info=True)
                self._close_dead_connection(f"write failed: {packet_type} on substream {stream_id}")

        get_threaded_loop().call(do_write)
        return len(data)

    def _allocate_substream(self, stream_type: str) -> bool:
        """
        Allocate a raw QUIC stream for `stream_type` and write the type header.
        Must run on the asyncio loop. Returns False if the allocation failed,
        in which case substreams are disabled and everything uses the main stream.
        """
        log(f"_allocate_substream({stream_type!r})")
        quic = self.connection.quic_connection
        try:
            stream_id = quic.get_next_available_stream_id()
        except Exception:
            log(f"unable to allocate a new stream id for {stream_type!r}", exc_info=True)
            log.warn(f"Warning: unable to allocate a new stream id for {stream_type!r}")
            self._use_substreams = False
            return False
        # the type header must be the first bytes on this stream,
        # the peer demuxes on it (QUIC preserves order within a stream):
        header = f"xpra:{stream_type}\n".encode()
        log(f"sending substream header on stream {stream_id}: {header!r}")
        quic.send_stream_data(stream_id, header)
        # aioquic only emits queued frames on transmit, make sure the header
        # goes out promptly (the peer demuxes on it being the first bytes):
        self.transmit()
        self._substream_ids.add(stream_id)
        self._packet_type_streams[stream_type] = stream_id
        log.info(f"new substream {stream_id} for {stream_type!r} packets")
        if self._register_substream:
            self._register_substream(stream_id, self)
        return True

    def do_write_substream(self, stream_id: int, data: bytes) -> None:
        """ raw write on a QUIC substream, bypassing HTTP/3 framing """
        self.connection.quic_connection.send_stream_data(stream_id=stream_id, data=data, end_stream=self.closed)
        self.output_bytecount += len(data)
        self.output_writecount += 1

    def disable_substream(self, stream_id: int, reason: str) -> None:
        """
        The peer reset our substream (or sent stop-sending): it can no longer
        carry packets, so routing falls back to the main stream.
        Packets already queued with the substream decision are dropped by
        `write_substream` (writing them unframed to the main stream would
        corrupt its framing).
        """
        self._substream_ids.discard(stream_id)
        for stream_type, sid in list(self._packet_type_streams.items()):
            if sid == stream_id:
                del self._packet_type_streams[stream_type]
        self._use_substreams = False
        log.warn(f"Warning: substream {stream_id} {reason}, routing falls back to the main stream")

    def put_raw_substream_data(self, data: bytes, stream_id: int = 1) -> None:
        """ deliver substream data directly to the packet parser, bypassing websocket framing """
        log(f"put_raw_substream_data: {len(data)} bytes on stream {stream_id}")
        self.input_bytecount += len(data)
        if self._raw_read_cb:
            self._raw_read_cb(data, stream_id)
        else:
            log.warn("Warning: raw substream data received but no parser callback set")

    def drop_substream_parse_state(self, stream_id: int) -> None:
        """ the peer reset this client substream: the parser can forget its state """
        if cb := self._substream_drop_cb:
            cb(stream_id)

    def use_datagram(self, data: bytes, packet_type: str) -> bool:
        """ called from the asyncio loop thread """
        if packet_type not in self.datagram_packet_types:
            return False
        max_size = self.get_max_datagram_size()
        if not max_size:
            self.datagrams_unavailable += 1
            log("%r packet sent on the stream, no datagram can be sent", packet_type)
            if self.datagrams_unavailable == 1:
                log.info(f"datagrams cannot be sent on this connection, using the stream for {packet_type!r} packets")
            return False
        if len(data) > max_size:
            self.datagram_fallbacks += 1
            log("%r packet too big for a datagram: %i bytes, maximum is %i", packet_type, len(data), max_size)
            if self.datagram_fallbacks == 1:
                log.warn(f"Warning: {packet_type!r} packet is too big to be sent as a datagram")
                log.warn(f" {len(data)} bytes, the maximum is {max_size}, using the stream instead")
            return False
        log("%r packet sent as a datagram for stream id %s", packet_type, self.stream_id)
        return True

    def do_write(self, stream_id: int, data: bytes) -> None:
        self.connection.send_data(stream_id=stream_id, data=data, end_stream=self.closed)
        self.output_bytecount += len(data)
        self.output_writecount += 1

    def set_remote_datagram_packet_types(self, remote_types: Sequence[str]) -> None:
        """ only send the packet types the peer accepts as datagrams """
        self.datagram_packet_types = tuple(x for x in DATAGRAM_PACKET_TYPES if x in remote_types)
        log("set_remote_datagram_packet_types(%s) local=%s, using %s",
            remote_types, DATAGRAM_PACKET_TYPES, self.datagram_packet_types)

    def do_write_datagram(self, data: bytes) -> None:
        if DATAGRAM_DROP_PCT > 0 and random() * 100 < DATAGRAM_DROP_PCT:
            self.datagrams_discarded += 1
            log("datagram discarded: %i bytes", len(data))
            return
        self.connection.send_datagram(self.stream_id, data=data)
        self.output_bytecount += len(data)
        self.output_writecount += 1

    def get_max_datagram_size(self) -> int:
        """
        The largest payload we can send as a single datagram, 0 if datagrams cannot be used.
        aioquic does not fragment datagrams, and refuses the ones which do not fit in a packet.
        """
        # `None` when no datagram can be sent for the stream: until both endpoints have enabled datagrams
        # and the headers were sent, and once the stream or the connection is closing:
        return self.connection.get_datagram_capacity(self.stream_id) or 0

    # check for closed connection every READ_TIMEOUT seconds
    READ_TIMEOUT = 60
    def read(self, n: int) -> bytes:
        log("quic.read(%s)", n)
        while not self.closed:
            try:
                data = self.read_queue.get(timeout=self.READ_TIMEOUT)
                self.input_bytecount += len(data)
                self.input_readcount += 1
                return data
            except Empty:
                continue
        # drain any remaining data before signaling EOF
        try:
            data = self.read_queue.get_nowait()
            self.input_bytecount += len(data)
            self.input_readcount += 1
            return data
        except Empty:
            return b""

    def handshake_failed(self, exit_code: ExitCode, message: str) -> None:
        # Called by the client-side handshake watcher when the QUIC/TLS handshake
        # fails after a fast-open transmit. Records the exit code on the connection
        # (consumed by the client's connection-lost handler) and unblocks any
        # pending read() with EOF so the existing close path runs.
        log(f"quic.handshake_failed({exit_code}, {message!r})")
        if self.error == ExitCode.OK:
            self.error = exit_code
        self.closed = True
        self.read_queue.put(b"")
