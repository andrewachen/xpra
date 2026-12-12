#!/usr/bin/env python3
# QUIC scratch-rig probe: exercise a QUIC + TLS handshake against an xpra
# QUIC listener using aioquic 1.9.x directly (master advertises H3_ALPN only,
# the legacy `siduck`/H0 ALPNs are gone).
#
# Two passes:
#   1. verify_mode=CERT_NONE  - handshake must complete; dump the peer chain.
#   2. verify_mode=CERT_REQUIRED - handshake must complete against the system
#      trust store (hostname taken from --server-name, default: host).
#
# Prints `VERIFY OK` and exits 0 when both passes complete, otherwise prints
# the exact failure (including the QUIC CONNECTION_CLOSE reason, when the
# server sent one) and exits 1.
#
# Usage: quic_rig_probe.py <host> <port> [--server-name NAME] [--timeout SECONDS]
# Run with the rig venv interpreter: /tmp/quic-rig/venv/bin/python quic_rig_probe.py ...

import argparse
import asyncio
import ssl
import sys

from aioquic.asyncio.client import connect
from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.h3.connection import H3_ALPN
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.events import ConnectionTerminated


class ProbeClientProtocol(QuicConnectionProtocol):
    # remember why the connection came down, so handshake failures can be
    # reported with the server's reason phrase instead of a bare ConnectionError
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.terminated: ConnectionTerminated | None = None

    def quic_event_received(self, event) -> None:
        if isinstance(event, ConnectionTerminated):
            self.terminated = event
        super().quic_event_received(event)


def termination_detail(protocols: list[ProbeClientProtocol]) -> str:
    for protocol in protocols:
        event = protocol.terminated
        if event is not None:
            return (
                f"connection terminated by peer: error_code={event.error_code} "
                f"frame_type={event.frame_type} reason={event.reason_phrase!r}"
            )
    return ""


async def try_handshake(host: str, port: int, server_name: str, verify_mode: int, timeout: float):
    """Attempt one handshake. Returns (protocol, "") on success or (None, detail)."""
    configuration = QuicConfiguration(
        is_client=True,
        alpn_protocols=list(H3_ALPN),
        server_name=server_name,
        verify_mode=verify_mode,
        idle_timeout=timeout,
    )
    protocols: list[ProbeClientProtocol] = []

    def create_protocol(*args, **kwargs) -> ProbeClientProtocol:
        protocol = ProbeClientProtocol(*args, **kwargs)
        protocols.append(protocol)
        return protocol

    try:
        async with connect(
            host, port, configuration=configuration,
            create_protocol=create_protocol, wait_connected=True,
        ) as protocol:
            return protocol, ""
    except Exception as e:
        detail = f"{type(e).__name__}: {e}"
        extra = termination_detail(protocols)
        if extra:
            detail = f"{detail} ({extra})"
        return None, detail


async def run(args) -> int:
    label = f"{args.host}:{args.port} (server_name={args.server_name!r})"
    # pass 1: no verification, dump the chain we were offered
    print(f"pass 1: CERT_NONE handshake to {label}")
    protocol, failure = await try_handshake(
        args.host, args.port, args.server_name, ssl.CERT_NONE, args.timeout)
    if protocol is None:
        print(f"PASS1 FAILED: {failure}")
        return 1
    print("peer certificate chain:")
    for i, cert in enumerate(protocol.quic_connection.tls.peer_certificates):
        print(
            f"  cert[{i}]: subject={cert.subject.rfc4514_string()!r} "
            f"issuer={cert.issuer.rfc4514_string()!r} "
            f"sigalg={cert.signature_algorithm_oid._name} "
            f"notAfter={cert.not_valid_after_utc.isoformat()}"
        )
    print("pass 2: CERT_REQUIRED handshake (system trust store)")
    protocol, failure = await try_handshake(
        args.host, args.port, args.server_name, ssl.CERT_REQUIRED, args.timeout)
    if protocol is None:
        print(f"PASS2 FAILED: {failure}")
        return 1
    print("VERIFY OK")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="aioquic h3 handshake probe (scratch rig)")
    parser.add_argument("host")
    parser.add_argument("port", type=int)
    parser.add_argument("--server-name", default=None, help="SNI/hostname to verify (default: host)")
    parser.add_argument("--timeout", type=float, default=10.0, help="per-pass handshake timeout (seconds)")
    args = parser.parse_args()
    if args.server_name is None:
        args.server_name = args.host
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
