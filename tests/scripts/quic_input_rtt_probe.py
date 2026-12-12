#!/usr/bin/env python3
# This file is part of Xpra.
# Copyright (C) 2026 Netflix, Inc.
# Xpra is released under the terms of the GNU GPL v2, or, at your option, any
# later version. See the file COPYING for details.
# ABOUTME: Measures client->server packet round-trip time over QUIC with and
# ABOUTME: without input substreams, while the main stream is congested.

"""
QUIC input round-trip probe.

Connects a scripted UI-less client to an xpra server over QUIC and measures
the round-trip time of `ping` -> `ping-echo` exchanges while a bulk packet
flood keeps the client's main QUIC stream congested:

  1. substreams off : the probe packets share the main websocket stream with
                      the bulk packets, so each one queues behind megabytes of
                      ordered main-stream data (head-of-line blocking).
  2. substreams on  : the probe packets ride the dedicated input substream
                      (header `xpra:input\\n`), escaping that queue. The
                      replies always return on the main stream in both passes,
                      so the difference isolates the client->server path.

The probe packet is a `ping` routed through the input substream by setting
`XPRA_QUIC_CLIENT_SUBSTREAM_PACKET_TYPES=ping` for the substream pass: the
ping then exercises exactly the same stream allocation, write routing and
server-side parse path as keyboard/pointer input, with a measurable reply.
(The variable is read at import time, so each pass runs in a fresh
subprocess.)

Usage:
    tests/scripts/quic_input_rtt_probe.py quic://HOST:PORT/
        [--duration 10] [--bulk-size 2000000] [--bulk-interval 0.05]
        [--ping-interval 0.05] [--password PASS] [--single-only] [--multi-only]
"""

import os
import statistics
import subprocess
import sys
from time import monotonic

SCRIPT = os.path.abspath(__file__)
SRC_ROOT = os.path.abspath(os.path.join(os.path.dirname(SCRIPT), "..", ".."))


def run_pass(url: str, substreams: bool, args) -> dict:
    """Run one measurement pass in a fresh subprocess and return its stats."""
    env = os.environ.copy()
    if substreams:
        # route the probe packet type through the shared input substream:
        env["XPRA_QUIC_CLIENT_SUBSTREAM_PACKET_TYPES"] = "ping"
    cmd = [sys.executable, SCRIPT, "--worker", url,
           "--duration", str(args.duration),
           "--bulk-size", str(args.bulk_size),
           "--bulk-interval", str(args.bulk_interval),
           "--ping-interval", str(args.ping_interval)]
    if args.password:
        cmd += ["--password", args.password]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True,
                          timeout=args.duration * 4 + 120)
    sys.stdout.write(proc.stdout)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        raise SystemExit(f"pass failed (substreams={substreams}), exit code {proc.returncode}")
    for line in reversed(proc.stdout.splitlines()):
        # the worker prints "STATS <repr>" as its last output line
        if line.startswith("STATS "):
            import ast
            return ast.literal_eval(line[len("STATS "):])
    raise SystemExit(f"no stats from pass (substreams={substreams})")


def run_worker(url: str, args) -> None:
    os.chdir(SRC_ROOT)
    sys.path.insert(0, SRC_ROOT)
    substreams = os.environ.get("XPRA_QUIC_CLIENT_SUBSTREAM_PACKET_TYPES", "").strip() == "ping"
    from xpra.net.packet_encoding import init_all as init_encoders
    from xpra.net.compression import init_all as init_compressors
    init_encoders()
    init_compressors()

    if not substreams:
        # the client enables substreams whenever the server advertises them;
        # for the single-stream pass, make that a no-op:
        from xpra.net.quic.client import ClientWebSocketConnection
        ClientWebSocketConnection.enable_substreams = lambda self: None

    from gi.repository import GLib
    from xpra.client.base.command import MonitorXpraClient
    from xpra.util.objects import typedict
    from xpra.scripts.config import make_defaults_struct
    from xpra.scripts.picker import do_pick_display
    from xpra.scripts.clients import connect_to_server

    opts = make_defaults_struct()
    opts.ssl_server_verify_mode = "none"
    if args.password:
        opts.password = args.password

    rtts: list[float] = []
    sent: dict[int, float] = {}     # ping echo timestamp (ms) -> monotonic send time
    state = {"done": False, "bulk": 0}
    import uuid as _uuid
    import time as _time
    probe_uuid = _uuid.uuid4().hex

    class TimingClient(MonitorXpraClient):

        def __init__(self, opts):
            super().__init__(opts)
            self.hello_extra["quic.substreams"] = substreams
            self.hello_extra["share"] = True
            # the monitor client has no ping subsystem: advertise the
            # capability so the server still echoes our probe pings
            # (the replies are timed by the `process_packet` hook below):
            self.hello_extra["ping"] = True

        def server_connection_established(self, caps: typedict) -> bool:
            # monitor-style clients skip the network caps parse
            # (see CommandConnectClient.server_connection_established),
            # so enable the input substreams here instead:
            if caps.boolget("quic.substreams"):
                conn = getattr(self._protocol, "_conn", None)
                if conn and hasattr(conn, "enable_substreams"):
                    conn.enable_substreams()
            return super().server_connection_established(caps)

        def process_packet(self, proto, packet) -> None:
            # time our probe pings and swallow the echoes: the monitor client
            # has no handler for `ping-echo` and an unknown packet type makes
            # the dispatcher close the protocol (see handle_invalid_packet)
            if packet.get_type() == "ping-echo":
                echotime = packet.get_u64(1)
                started = sent.pop(echotime, None)
                if started is not None:
                    rtts.append(monotonic() - started)
                return
            return super().process_packet(proto, packet)

        def do_command(self, caps: typedict) -> None:
            negotiated = caps.boolget("quic.substreams")
            conn = getattr(self._protocol, "_conn", None)
            if substreams and negotiated:
                # the substream allocation is queued on the asyncio loop,
                # which runs independently: give it a moment
                import time as _t
                deadline = _t.monotonic() + 5
                while not getattr(conn, "_substream_ids", None) and _t.monotonic() < deadline:
                    _t.sleep(0.05)
            sids = sorted(getattr(conn, "_substream_ids", ()) or ())
            print(f"  connected: server quic.substreams={negotiated}, "
                  f"client substream ids={sids}, probe pass substreams={substreams}")
            if substreams and not negotiated:
                raise SystemExit("server did not negotiate quic.substreams")
            if substreams and not sids:
                raise SystemExit("client did not allocate an input substream")
            if negotiated and not substreams and sids:
                raise SystemExit("client allocated substreams although the pass disabled them")
            super().do_command(caps)
            self.start_timers()

        def start_timers(self) -> None:
            GLib.timeout_add(int(args.bulk_interval * 1000), self.send_bulk)
            GLib.timeout_add(int(args.ping_interval * 1000), self.send_probe_ping)
            GLib.timeout_add(int(args.duration * 1000), self.finish)

        def send_bulk(self) -> bool:
            # keep the main stream congested with bulk packets:
            if state["done"]:
                return False
            state["bulkfires"] = state.get("bulkfires", 0) + 1
            try:
                self.send("probe-bulk", b"x" * args.bulk_size)
                state["bulk"] += args.bulk_size
            except Exception as e:
                print(f"  bulk send stopped: {e}")
                return False
            return True

        def send_probe_ping(self) -> bool:
            if state["done"]:
                return False
            echotime = int(1000.0 * monotonic())
            sent[echotime] = monotonic()
            # same wire format as the ping subsystem: (time, wall-clock, uuid)
            try:
                self.send("ping", echotime, int(1000.0 * _time.time()), probe_uuid)
            except Exception:
                # keep the timer alive: a transient send failure is not fatal,
                # the lost-probes counter reports it at the end
                return True
            return True

        def finish(self) -> bool:
            state["done"] = True
            self.quit(0)
            return False

    def _wall_time() -> float:
        import time
        return time.time()

    print(f"connecting to {url} (substreams={substreams})...")
    app = TimingClient(opts)
    display_desc = do_pick_display(opts, [url])
    app.display_desc = display_desc
    try:
        connect_to_server(app, display_desc, opts)
        app.run()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        try:
            app.cleanup()
        except Exception:
            pass

    if len(rtts) < 10:
        raise SystemExit(f"only {len(rtts)} round trips recorded, results not meaningful")
    srtt = sorted(1000.0 * t for t in rtts)
    n = len(srtt)
    stats = {
        "substreams": substreams,
        "count": n,
        "mean-ms": round(statistics.mean(srtt), 2),
        "p50-ms": round(srtt[n // 2], 2),
        "p95-ms": round(srtt[min(int(n * 0.95), n - 1)], 2),
        "max-ms": round(srtt[-1], 2),
        "bulk-mb": round(state["bulk"] / 1e6, 1),
        "bulk-fires": state.get("bulkfires", 0),
        "lost-probes": len(sent),
    }
    print("STATS " + repr(stats))


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(
        description="QUIC input round-trip probe (substreams vs main stream)",
        epilog="The bulk flood keeps the client's main stream congested during both passes.")
    parser.add_argument("url", nargs="?", default=None, help="xpra server (ie: quic://127.0.0.1:14500/)")
    parser.add_argument("--duration", type=float, default=10, help="seconds per pass")
    parser.add_argument("--bulk-size", type=int, default=2000000, help="bulk packet payload size in bytes")
    parser.add_argument("--bulk-interval", type=float, default=0.05, help="seconds between bulk packets")
    parser.add_argument("--ping-interval", type=float, default=0.05, help="seconds between probe pings")
    parser.add_argument("--password", default="", help="authentication password")
    parser.add_argument("--single-only", action="store_true", help="only run the substreams-off pass")
    parser.add_argument("--multi-only", action="store_true", help="only run the substreams-on pass")
    parser.add_argument("--worker", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.worker:
        run_worker(args.worker, args)
        return 0

    if not args.url:
        parser.error("the url is required (ie: quic://127.0.0.1:14500/)")
    url = args.url if "://" in args.url else f"quic://{args.url}/"
    results = {}
    if not args.multi_only:
        results["substreams-off"] = run_pass(url, False, args)
    if not args.single_only:
        results["substreams-on"] = run_pass(url, True, args)

    print("\n" + "=" * 64)
    print("QUIC input round-trip summary (lower is better)")
    print("=" * 64)
    for label, stats in results.items():
        print(f"  {label:16} n={stats['count']:4}  "
              f"mean={stats['mean-ms']:8.2f}ms  p50={stats['p50-ms']:8.2f}ms  "
              f"p95={stats['p95-ms']:8.2f}ms  max={stats['max-ms']:8.2f}ms  "
              f"bulk={stats['bulk-mb']:.0f}MB  probes-lost={stats['lost-probes']}")
    if len(results) == 2:
        off, on = results["substreams-off"], results["substreams-on"]
        print(f"  mean improvement: {off['mean-ms']:.2f}ms -> {on['mean-ms']:.2f}ms")
    return 0


if __name__ == "__main__":
    sys.exit(main())
