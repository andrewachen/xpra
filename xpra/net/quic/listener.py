# This file is part of Xpra.
# Copyright (C) 2022 Antoine Martin <antoine@xpra.org>
# Xpra is released under the terms of the GNU GPL v2, or, at your option, any
# later version. See the file COPYING for details.

import asyncio
import os
from collections.abc import Callable
from typing import Any

from aioquic.asyncio.server import QuicServer
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.logger import QuicLogger
from aioquic.h3.connection import H3_ALPN, H3Connection
from aioquic.h3.events import (
    H3Event,
    HeadersReceived,
    WebTransportStreamDataReceived,
)
from aioquic.quic.connection import stream_is_client_initiated, stream_is_unidirectional
from aioquic.quic.events import (
    ConnectionTerminated,
    ProtocolNegotiated,
    QuicEvent,
    StopSendingReceived,
    StreamDataReceived,
    StreamReset,
)

from xpra.net.http.common import check_origin
from xpra.net.quic.common import MAX_DATAGRAM_FRAME_SIZE
from xpra.net.quic.congestion import CONGESTION_CONTROL_ALGORITHM
from xpra.net.quic.protocol import XpraQuicConnectionProtocol
from xpra.net.quic.http import HttpRequestHandler
from xpra.net.quic.websocket import ServerWebSocketConnection
from xpra.net.quic.webtransport import ServerWebTransportConnection
from xpra.net.quic.session_ticket_store import SessionTicketStore
from xpra.net.aio.thread import get_threaded_loop
from xpra.net.websockets.protocol import WebSocketProtocol
from xpra.net.protocol.socket_handler import SocketProtocol
from xpra.config import InitExit
from xpra.exit_codes import ExitCode
from xpra.util.str_fn import Ellipsizer, std
from xpra.log import Logger

log = Logger("quic")

quic_logger = QuicLogger()

Handler = HttpRequestHandler | ServerWebSocketConnection | ServerWebTransportConnection

# client->server substream identification: the header "xpra:<type>\n" must be
# the first bytes on the stream, accumulated up to this cap while probing:
SUBSTREAM_PREFIX = b"xpra:"
MAX_SUBSTREAM_HEADER_SIZE = 32


class HttpServerProtocol(XpraQuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        self._xpra_server = kwargs.pop("xpra_server", None)
        log(f"HttpServerProtocol({args}, {kwargs}) xpra-server={self._xpra_server}")
        self.http_origin: str = getattr(self._xpra_server, "http_origin", "auto")
        super().__init__(*args, **kwargs)
        self._handlers: dict[int, Handler] = {}
        # client->server substream demux state:
        # the websocket handler that owns the negotiated session, registered
        # explicitly when the client's hello advertises `quic.substreams`:
        self._substream_target: ServerWebSocketConnection | None = None
        self._substream_handlers: dict[int, ServerWebSocketConnection] = {}
        self._pending_substreams: dict[int, bytes] = {}
        self._substream_passthrough: set[int] = set()
        # substreams the peer already reset: swallow any further events for them
        # (a stop-sending paired with a reset must not reach the HTTP/3 layer)
        self._substream_closed: set[int] = set()
        self._http: H3Connection | None = None
        self.transport: asyncio.BaseTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        super().connection_made(transport)
        self.transport = transport

    def enable_substream_interception(self, handler: ServerWebSocketConnection) -> None:
        """Register the handler that owns the negotiated session, so client
        substreams are routed to it explicitly (never by scanning handlers)."""
        log(f"enable_substream_interception({handler})")
        self._substream_target = handler

    def _cleanup_handlers(self, reason: str = "") -> None:
        """Close all handlers and unblock their read threads.

        Ensures the xpra protocol detects the disconnect and cleans up
        audio sources, client state, etc.
        """
        if not self._handlers:
            return
        log.info("cleaning up %d QUIC handlers: %s", len(self._handlers), reason)
        for handler in self._handlers.values():
            log.info("closing handler %s", handler)
            try:
                if not getattr(handler, "closed", True):
                    handler.close()
            except Exception:
                log("error closing handler %s", handler, exc_info=True)
            # unblock the SocketProtocol read thread so it detects EOF,
            # even when closing the handler raised (a dead connection
            # cannot carry the close frame):
            rq = getattr(handler, "read_queue", None)
            if rq:
                rq.put(b"")
        self._handlers.clear()
        # the connection is gone: drop the substream demux state with it,
        # and stop intercepting so a trailing event cannot register handlers
        # on a dead connection
        self._substream_handlers.clear()
        self._pending_substreams.clear()
        self._substream_closed.clear()
        self._substream_passthrough.clear()
        self._substream_target = None

    def connection_lost(self, exc) -> None:
        self._cleanup_handlers(f"transport lost: {exc}")
        super().connection_lost(exc)

    def _handle_substream_event(self, event: QuicEvent) -> bool:
        """
        Client->server substream demux, runs before the HTTP/3 layer.
        Returns True when the event has been consumed.

        A stream is claimed only when its first data starts with the
        "xpra:" prefix (or is a strict prefix of it, accumulated up to
        `MAX_SUBSTREAM_HEADER_SIZE` bytes). Anything else is permanently
        marked as HTTP/3 passthrough and the buffered chunks are replayed
        to `_http.handle_event` unmodified.
        """
        stream_id = event.stream_id
        if stream_id in self._substream_passthrough:
            return False
        if stream_id in self._handlers:
            # a stream managed by H3 (the main websocket request, HTTP or WebTransport):
            return False
        handler = self._substream_handlers.get(stream_id)
        if handler is None and stream_id in self._substream_closed:
            # the peer already reset this substream: swallow everything it may
            # still send for it (a stop-sending paired with the reset must
            # not reach the HTTP/3 layer, which knows nothing about this stream)
            log(f"substream {stream_id}: ignoring {type(event).__name__} for a reset stream")
            return True
        if handler is not None:
            if isinstance(event, StreamDataReceived):
                log(f"substream {stream_id}: received {len(event.data)} bytes")
                handler.put_raw_substream_data(event.data, stream_id)
                return True
            if isinstance(event, StreamReset):
                # the peer aborted a registered substream: stop routing it,
                # forget its parse state, and swallow any further events for it
                # (a stop-sending paired with the reset must not reach HTTP/3)
                log.warn(f"Warning: client substream {stream_id} reset by the peer "
                         f"(error {getattr(event, 'error_code', 0)})")
                del self._substream_handlers[stream_id]
                self._substream_closed.add(stream_id)
                handler.drop_substream_parse_state(stream_id)
                return True
            # stop-sending only asks us to stop SENDING on the stream,
            # which we never do: keep the handler so later data on it is
            # still routed here (deleting it would re-enter the probe and
            # replay the substream's data to the HTTP/3 layer)
            log(f"substream {stream_id}: stop-sending received, handler kept")
            return True
        if not isinstance(event, StreamDataReceived):
            if isinstance(event, StreamReset):
                # a probe aborted by the peer: its buffered bytes are gone
                self._pending_substreams.pop(stream_id, None)
            # stop-sending does not abort a probe: preserve any buffered bytes.
            # Either way the HTTP/3 layer keeps these events (it may need them
            # for its own streams)
            return False
        if not stream_is_client_initiated(stream_id) or stream_is_unidirectional(stream_id):
            return False
        data = self._pending_substreams.pop(stream_id, b"") + event.data
        if not data.startswith(SUBSTREAM_PREFIX):
            if SUBSTREAM_PREFIX.startswith(data) and not event.end_stream:
                # still a possible prefix of the substream header, keep accumulating:
                self._pending_substreams[stream_id] = data
                return True
            # not a substream: permanent HTTP/3 passthrough, replay what we buffered
            self._substream_passthrough.add(stream_id)
            self._replay_substream_data(stream_id, data, event.end_stream)
            return True
        if b"\n" not in data:
            if not event.end_stream and len(data) < MAX_SUBSTREAM_HEADER_SIZE:
                # wait for the newline-terminated header line:
                self._pending_substreams[stream_id] = data
                return True
            self._substream_passthrough.add(stream_id)
            self._replay_substream_data(stream_id, data, event.end_stream)
            return True
        header, remainder = data.split(b"\n", 1)
        if len(header) + 1 > MAX_SUBSTREAM_HEADER_SIZE:
            # a single chunk can carry the newline beyond the cap,
            # the size limit applies to the complete header line:
            log.warn(f"Warning: client substream header too long on stream {stream_id} "
                     f"({len(header)} bytes)")
            self._substream_passthrough.add(stream_id)
            self._replay_substream_data(stream_id, data, event.end_stream)
            return True
        try:
            stream_type = header[len(SUBSTREAM_PREFIX):].decode("ascii")
        except UnicodeDecodeError:
            log.warn(f"Warning: invalid client substream header on stream {stream_id}")
            self._substream_passthrough.add(stream_id)
            self._replay_substream_data(stream_id, data, event.end_stream)
            return True
        handler = self._substream_target
        assert handler is not None, "substream demux engaged without a target handler"
        self._substream_handlers[stream_id] = handler
        log.info(f"new client substream {stream_id} for {stream_type!r} packets")
        if remainder:
            log(f"substream {stream_id}: delivering {len(remainder)} bytes after the header")
            handler.put_raw_substream_data(remainder, stream_id)
        return True

    def _replay_substream_data(self, stream_id: int, data: bytes, end_stream: bool) -> None:
        """feed buffered data back to the HTTP/3 layer: this sid is not a substream"""
        log(f"substream {stream_id}: not an xpra substream, replaying {len(data)} bytes to HTTP/3")
        if self._http is None:
            # cannot happen: interception only engages after the HTTP/3 layer exists
            log.error("Error: no HTTP/3 connection to replay substream data on stream %i", stream_id)
            return
        http_events = self._http.handle_event(StreamDataReceived(
            stream_id=stream_id, data=data, end_stream=end_stream))
        for http_event in http_events:
            self.http_event_received(http_event)

    def quic_event_received(self, event: QuicEvent) -> None:
        log("hsp:quic_event_received(%s)", Ellipsizer(event))
        super().quic_event_received(event)
        if isinstance(event, ConnectionTerminated):
            # the peer is gone: close the handlers so their blocked readers
            # see EOF and the xpra protocol can clean up, then stop processing
            self._cleanup_handlers(f"QUIC terminated: {event.reason_phrase}")
            return
        if isinstance(event, ProtocolNegotiated) and event.alpn_protocol in H3_ALPN:
            # WebTransport needs datagrams, which QUIC only accepts with a `MAX_DATAGRAM_FRAME_SIZE`:
            enable_webtransport = bool(self.quic_connection.configuration.max_datagram_frame_size)
            self._http = H3Connection(self.quic_connection, enable_webtransport=enable_webtransport)
        # client->server substream demux, before the HTTP/3 layer:
        if isinstance(event, (StreamDataReceived, StreamReset, StopSendingReceived)) \
                and self._substream_target is not None \
                and self._handle_substream_event(event):
            return
        #  pass event to the HTTP layer
        log(f"hsp:quic_event_received(..) http={self._http}")
        if self._http is not None:
            for http_event in self._http.handle_event(event):
                self.http_event_received(http_event)

    def http_event_received(self, event: H3Event) -> None:
        hid = event.stream_id
        handler = self._handlers.get(hid)
        log(f"hsp:http_event_received(%s) handler {hid}: {handler}", Ellipsizer(event))
        if isinstance(event, HeadersReceived) and not handler:
            handler = self.new_http_handler(event)
            self._handlers[event.stream_id] = handler
        elif isinstance(event, WebTransportStreamDataReceived):
            handler = self._handlers[event.session_id]
        log(f"handler for {event} = {handler}")
        if handler:
            handler.http_event_received(event)

    def new_http_handler(self, event) -> Handler | None:
        authority = None
        headers = []
        raw_path = b""
        method = ""
        protocol = None
        for header, value in event.headers:
            if header == b":authority":
                authority = value
                headers.append((b"host", value))
            elif header == b":method":
                method = value.decode()
            elif header == b":path":
                raw_path = value
            elif header == b":protocol":
                protocol = value.decode()
            elif header and not header.startswith(b":"):
                headers.append((header, value))
        if b"?" in raw_path:
            path_bytes, query_string = raw_path.split(b"?", maxsplit=1)
        else:
            path_bytes, query_string = raw_path, b""
        path = path_bytes.decode()

        log(f"new_http_handler({event}) {path=}, {query_string=}")
        log(f" {protocol=}, {method=}, {authority=}, {headers=}")

        client_addr = self.quic_connection.get_peer_address() or ("", 0)
        client = (client_addr[0], client_addr[1])

        einfo = {}
        for k in ("peername", "sockname", "compression", "cipher", "peercert", "sslcontext"):
            if v := self.transport.get_extra_info(k):
                einfo[k] = v

        scope = {
            "client": client,
            "headers": headers,
            "http_version": "3",
            "method": method,
            "path": path,
            "query_string": query_string,
            "raw_path": raw_path,
            "transport-info": einfo,
        }
        if method == "CONNECT" and protocol == "websocket":
            subprotocols: list[str] = []
            origin = ""
            for header, value in event.headers:
                if header == b"sec-websocket-protocol":
                    subprotocols = [x.strip() for x in value.decode().split(",")]
                elif header == b"origin":
                    origin = value.decode("latin1")
            host = (authority or b"").decode("latin1")
            if not check_origin(origin, host, self.http_origin):
                log.warn("Warning: rejected websocket connection")
                log.warn(" from origin %r", std(origin))
                log.warn(" the 'http-origin' option is set to %r", std(self.http_origin))
                log.warn(" add this origin to the 'http-origin' option to allow it")
                self._http.send_headers(stream_id=event.stream_id,
                                        headers=[(b":status", b"403")], end_stream=True)
                self.transmit()
                return None
            scope |= {
                "subprotocols": subprotocols,
                "type": "websocket",
                "scheme": "wss",
            }
            wsc = ServerWebSocketConnection(connection=self._http, scope=scope,
                                            stream_id=event.stream_id,
                                            transmit=self.transmit,
                                            substream_target_cb=self.enable_substream_interception)
            socket_options = {}
            self._xpra_server.make_protocol("quic", wsc, socket_options, protocol_class=WebSocketProtocol)
            return wsc

        if method == "CONNECT" and protocol == "webtransport":
            scope |= {
                "scheme": "https",
                "type": "webtransport",
            }
            log.info("WebTransport request at %s", path)
            wtc = ServerWebTransportConnection(connection=self._http, scope=scope,
                                               stream_id=event.stream_id,
                                               transmit=self.transmit)
            socket_options = {}
            self._xpra_server.make_protocol("webtransport", wtc, socket_options, protocol_class=SocketProtocol)
            return wtc
        scope |= {
            "scheme": "https",
            "type": "http",
        }
        return HttpRequestHandler(xpra_server=self._xpra_server,
                                  authority=authority, connection=self._http,
                                  protocol=self,
                                  scope=scope,
                                  stream_id=event.stream_id,
                                  transmit=self.transmit)


class TicketGenerationGate:
    """
    Session ticket admission gate keyed by certificate generation.

    A server-side TLS handshake mints its session ticket when the client's
    FINISHED arrives, which can be long after the handshake started. If a
    reload swaps the certificate in between, apply_quic_certificate() clears
    the store — but that late mint would still land in it, and the ticket's
    resumption secret was derived under the pre-reload certificate: a client
    holding it could resume without ever seeing the renewed certificate.

    So every connection is tagged, when it is created, with the generation
    that was current then, and only mints from the current generation are
    admitted. Everything runs on the listener's asyncio loop (handshake
    processing and the reload swap alike), so the generation needs no lock.
    """

    def __init__(self, store: SessionTicketStore) -> None:
        self.store = store
        self.generation = 0

    def clear(self) -> None:
        """Called by apply_quic_certificate when new material is applied."""
        self.generation += 1
        self.store.clear()

    def admit(self, ticket, generation: int) -> None:
        if generation == self.generation:
            self.store.add(ticket)

    def pop(self, label: bytes):
        return self.store.pop(label)


def swap_certificate_material(configuration: QuicConfiguration,
                              certificate, certificate_chain, private_key,
                              ticket_store) -> None:
    """
    Assign a validated certificate/key to a live QuicConfiguration and empty
    the ticket store. Must run on the listener's asyncio loop: connection
    initialization reads the same attributes on that loop, so the swap is
    atomic with respect to handshake processing and ticket minting.
    """
    configuration.certificate = certificate
    configuration.certificate_chain = certificate_chain
    configuration.private_key = private_key
    if ticket_store:
        ticket_store.clear()


def refresh_quic_certificate(configuration: QuicConfiguration,
                             ticket_store, cert: str, key: str) -> None:
    """
    Re-read the certificate and key from disk and swap them into a live
    QuicConfiguration if the disk material no longer matches what the
    listener was started with.

    Called when a listener finishes starting, before it promotes itself into
    the server's registry: it may have been loading the old files while a
    reload-ssl ran, or the files may have been renewed out-of-band, and the
    fresh endpoint must not serve stale material. Runs on the listener loop
    before it yields, so no handshake can have started yet and the swap (or
    the untouched startup material, when the files are unreadable) is in
    place before any client handshake completes.
    """
    try:
        certificate, certificate_chain, private_key = validate_certificate_files(cert, key)
    except ValueError as e:
        # the files are unreadable or mismatched now; keep serving the
        # material that was validated at startup and let reload-ssl report it
        log.warn("Warning: cannot re-check the QUIC certificate before serving:")
        log.warn(" %s", e)
        return
    if configuration.certificate == certificate \
            and list(configuration.certificate_chain or []) == list(certificate_chain or []):
        return
    swap_certificate_material(configuration, certificate, certificate_chain,
                              private_key, ticket_store)
    log.info("QUIC listener started with stale certificate material,"
             " applied the current certificate from %r", cert)


async def do_listen(sock, xpra_server, cert: str, key: str | None, retry: bool):
    log(f"do_listen({sock}, {xpra_server}, {cert}, {key}, {retry})")

    ticket_gate: TicketGenerationGate | None = None

    def create_protocol(connection, *args, **kwargs):
        protocol = HttpServerProtocol(connection, *args, xpra_server=xpra_server, **kwargs)
        # tag the tickets this connection will mint with the certificate
        # generation it started under, so a handshake that began before a
        # reload cannot mint a usable ticket after the store was cleared
        # (aioquic has no public per-connection hook; the attribute is
        # stable in the pinned 1.9.x line):
        if ticket_gate is not None:
            generation = ticket_gate.generation
            connection._session_ticket_handler = \
                lambda ticket: ticket_gate.admit(ticket, generation)
        return protocol

    configuration = QuicConfiguration(
        alpn_protocols=H3_ALPN,
        is_client=False,
        congestion_control_algorithm=CONGESTION_CONTROL_ALGORITHM,
        max_datagram_frame_size=MAX_DATAGRAM_FRAME_SIZE,
        quic_logger=quic_logger,
    )
    try:
        configuration.load_cert_chain(cert, key)
    except FileNotFoundError as e:
        log(f"load_cert_chain({cert!r}, {key!r}")
        log.error("Error: cannot create QUIC protocol")
        log.estr(e)
        return None
    try:
        log(f"quic {configuration=}")
        session_ticket_store = SessionTicketStore()
        ticket_gate = TicketGenerationGate(session_ticket_store)

        def drop_untracked_ticket(ticket) -> None:
            # fail-closed: if a connection ever mints a ticket without having
            # been tagged with a generation, dropping is safer than storing a
            # ticket whose generation we cannot vouch for
            log.warn("Warning: dropping session ticket from an untagged connection")

        def create_server() -> QuicServer:
            return QuicServer(
                configuration=configuration,
                create_protocol=create_protocol,
                session_ticket_fetcher=ticket_gate.pop,
                session_ticket_handler=drop_untracked_ticket,
                retry=retry,
            )

        loop = asyncio.get_event_loop()
        r = await loop.create_datagram_endpoint(create_server, sock=sock)
        log(f"create_datagram_endpoint({create_server}, {sock})={r}")
        return r, configuration, ticket_gate
    except Exception:
        log.error(f"Error: listening on {sock}", exc_info=True)
        raise


def validate_certificate_files(cert: str, key: str) -> tuple[Any, Any, Any]:
    """
    Load the certificate and key from disk into a throwaway QuicConfiguration
    and check they are a matching pair, so a corrupt or half-written file can
    never be applied to a live configuration.

    The SPKI comparison is the actual key-match check: aioquic does not
    cross-check, and its load_cert_chain() assigns the certificate before
    reading the key file, so loading straight into the live configuration
    could leave it with a mismatched pair on a mid-failure.

    Returns (certificate, certificate_chain, private_key); raises ValueError.
    """
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    scratch = QuicConfiguration(is_client=False)
    try:
        scratch.load_cert_chain(cert, key)
    except Exception as e:
        raise ValueError(f"failed to load {cert!r} / {key!r}: {e}") from e
    cert_spki = scratch.certificate.public_key().public_bytes(
        Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    key_spki = scratch.private_key.public_key().public_bytes(
        Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    if cert_spki != key_spki:
        raise ValueError(f"SSL private key {key!r} does not match certificate {cert!r}")
    return scratch.certificate, scratch.certificate_chain, scratch.private_key


def apply_quic_certificate(configuration: QuicConfiguration,
                           certificate, certificate_chain, private_key,
                           ticket_store, loop, cert: str,
                           timeout: float = 10) -> str:
    """
    Swap a validated certificate/key into a live QuicConfiguration, on the
    listener's asyncio loop: connection initialization reads the same three
    attributes on that loop, so running the swap there prevents a concurrent
    connection from pairing a new certificate with an old key.

    Also clears the session ticket store: resumed handshakes skip
    certificate verification entirely, so tickets minted under the old
    certificate would otherwise bypass the renewed one.

    If the loop does not confirm the swap within `timeout` seconds, this
    raises ValueError; the swap itself still applies whenever the loop
    eventually runs it (the material was validated), and the error message
    says so — this is specified behavior, not a race: a cancellation gate
    would itself race the callback.

    Raises ValueError if the loop is dead or does not confirm in time.
    """
    from threading import Event
    done = Event()

    def swap() -> None:
        swap_certificate_material(configuration, certificate, certificate_chain,
                                  private_key, ticket_store)
        done.set()

    try:
        loop.call_soon_threadsafe(swap)
    except RuntimeError as e:
        raise ValueError(f"cannot reload {cert!r}: listener loop is closed") from e
    if not done.wait(timeout=timeout):
        raise ValueError(
            f"cannot reload {cert!r}: listener loop did not confirm the swap"
            f" within {timeout}s (it may still be applied)")
    expiry = getattr(certificate, "not_valid_after_utc", None) \
        or certificate.not_valid_after
    return f"reloaded {cert!r} (notAfter {expiry})"


def listen_quic(sock, xpra_server, socket_options: dict) -> Callable[[], None]:
    from xpra.net.tls.file import find_ssl_cert
    from xpra.net.tls.common import CERT_FILENAME, KEY_FILENAME
    log(f"listen_quic({sock}, {xpra_server}, {socket_options})")
    ssl_socket_options = xpra_server.get_ssl_socket_options(socket_options)
    cert = ssl_socket_options.get("cert", "") or find_ssl_cert(CERT_FILENAME)
    key = ssl_socket_options.get("key", "") or find_ssl_cert(KEY_FILENAME)
    if not cert:
        raise InitExit(ExitCode.SSL_FAILURE, "missing ssl certificate")
    if not key:
        raise InitExit(ExitCode.SSL_FAILURE, "missing ssl key")
    # register absolute paths: the process subsystem may chdir later, and a
    # relative --ssl-cert would then resolve elsewhere at reload time
    cert = os.path.abspath(cert)
    key = os.path.abspath(key)
    retry = socket_options.get("retry", False)
    t = get_threaded_loop()
    endpoint = None
    configuration: QuicConfiguration | None = None
    ticket_store = None
    registered = False
    pending_entry = None
    closing = False

    def close_endpoint() -> None:
        nonlocal endpoint, configuration, registered, closing, pending_entry
        closing = True
        if pending_entry is not None:
            xpra_server.remove_pending_quic_configuration(pending_entry)
            pending_entry = None
        if registered and configuration:
            xpra_server.remove_quic_configuration(configuration)
            registered = False
            configuration = None
        if not endpoint:
            return
        transport, protocol = endpoint
        endpoint = None
        log(f"closing QUIC listener {protocol}")
        with log.trap_error(f"Error closing QUIC listener {protocol}"):
            protocol.close()
        if not transport.is_closing():
            transport.close()

    async def start_listener() -> None:
        nonlocal endpoint, configuration, ticket_store, registered, pending_entry
        # make the starting listener visible to reload-ssl before the endpoint
        # exists: the registry must account for listeners that are starting,
        # and the listener below must never promote stale material
        pending_entry = xpra_server.add_pending_quic_configuration(cert, key)
        try:
            r = await do_listen(sock, xpra_server, cert, key, retry)
        except Exception:
            if pending_entry is not None:
                xpra_server.remove_pending_quic_configuration(pending_entry)
                pending_entry = None
            raise
        if r is None:
            if pending_entry is not None:
                xpra_server.remove_pending_quic_configuration(pending_entry)
                pending_entry = None
            return
        endpoint, configuration, ticket_store = r
        if closing:
            # cleanup already ran: close the fresh endpoint, never register
            close_endpoint()
            return
        # promote FIRST, so there is no window where the loaded material is
        # invisible to the registry: a reload-ssl that snapshots after the
        # promotion sees the live entry and queues its swap through this
        # loop — behind this startup, which has not yielded yet — while a
        # reload that snapshots before it sees the pending entry (a listener
        # that is still starting) instead of a false "nothing to reload"
        xpra_server.promote_quic_configuration(pending_entry, configuration, ticket_store, t.loop)
        pending_entry = None
        registered = True
        # the endpoint is live and we are still on the listener loop without
        # having yielded: no handshake can have started, so re-checking the
        # disk material here (hot-swapping it if it drifted while we were
        # starting) means no client ever completes a handshake under stale
        # material, whatever reload-ssl overlapped this startup
        refresh_quic_certificate(configuration, ticket_store, cert, key)

    def cleanup() -> None:
        t.call(close_endpoint)

    t.call(start_listener())
    return cleanup
