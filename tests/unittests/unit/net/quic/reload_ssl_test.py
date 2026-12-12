#!/usr/bin/env python3
# This file is part of Xpra.
# Copyright (C) 2026 Netflix, Inc.
# Xpra is released under the terms of the GNU GPL v2, or, at your option, any
# later version. See the file COPYING for details.

import asyncio
import datetime
import os
import shutil
import tempfile
import threading
import unittest

try:
    from xpra.net.quic import common
    HAVE_AIOQUIC = bool(common)
except ImportError:
    # aioquic is missing, or too old for the >=1.9 floor in quic/common.py
    HAVE_AIOQUIC = False


def make_session_ticket(label: bytes):
    from aioquic.tls import CipherSuite, SessionTicket
    now = datetime.datetime.now(datetime.timezone.utc)
    return SessionTicket(
        age_add=0,
        cipher_suite=CipherSuite.AES_128_GCM_SHA256,
        not_valid_before=now,
        not_valid_after=now + datetime.timedelta(days=1),
        resumption_secret=b"x" * 48,
        server_name="localhost",
        ticket=label,
    )


def generate_pair(directory: str, name: str, curve) -> tuple[str, str]:
    """Generate a throwaway self-signed EC certificate and key pair on disk."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(curve())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    cert_path = os.path.join(directory, name + "-cert.pem")
    key_path = os.path.join(directory, name + "-key.pem")
    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as f:
        f.write(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ))
    return cert_path, key_path


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class TestValidateCertificateFiles(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="xpra-reload-ssl-")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _matching_pair(self, curve):
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        from xpra.net.quic.listener import validate_certificate_files
        cert_path, key_path = generate_pair(self.tmpdir, curve.name, curve)
        certificate, certificate_chain, private_key = validate_certificate_files(cert_path, key_path)
        assert certificate is not None
        assert private_key is not None
        # the SPKI of the returned certificate and key agree:
        def spki(key):
            return key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        assert spki(certificate.public_key()) == spki(private_key.public_key())

    def test_matching_pair_p256(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        self._matching_pair(ec.SECP256R1)

    def test_matching_pair_p384(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        self._matching_pair(ec.SECP384R1)

    def test_mismatched_pair_raises(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        from xpra.net.quic.listener import validate_certificate_files
        cert_path, _ = generate_pair(self.tmpdir, "p256", ec.SECP256R1)
        _, other_key_path = generate_pair(self.tmpdir, "p384", ec.SECP384R1)
        with self.assertRaises(ValueError) as cm:
            validate_certificate_files(cert_path, other_key_path)
        assert "does not match" in str(cm.exception)


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class TestApplyQuicCertificate(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="xpra-reload-ssl-")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_live_swap_clears_tickets(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        from aioquic.quic.configuration import QuicConfiguration
        from xpra.net.quic.listener import (
            TicketGenerationGate,
            apply_quic_certificate,
            validate_certificate_files,
        )
        from xpra.net.quic.session_ticket_store import SessionTicketStore

        cert1_path, key1_path = generate_pair(self.tmpdir, "old-p256", ec.SECP256R1)
        cert2_path, key2_path = generate_pair(self.tmpdir, "new-p384", ec.SECP384R1)

        configuration = QuicConfiguration(is_client=False)
        configuration.load_cert_chain(cert1_path, key1_path)
        old_certificate = configuration.certificate

        ticket_store = TicketGenerationGate(SessionTicketStore())
        ticket_store.store.add(make_session_ticket(b"old-ticket"))
        assert ticket_store.store.tickets
        generation_before_swap = ticket_store.generation

        certificate, certificate_chain, private_key = validate_certificate_files(cert2_path, key2_path)

        # a real loop, running on a real thread, like the QUIC listener's loop:
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        try:
            message = apply_quic_certificate(
                configuration, certificate, certificate_chain, private_key,
                ticket_store, loop, cert2_path)
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join()
            loop.close()

        assert "reloaded" in message
        assert "notAfter" in message
        assert configuration.certificate is not old_certificate
        assert configuration.certificate is certificate
        assert configuration.certificate_chain == certificate_chain
        assert configuration.private_key is private_key
        # resumed handshakes skip certificate verification, so the tickets
        # minted under the old certificate must be gone after a reload:
        assert ticket_store.store.tickets == {}
        # a handshake that started before the swap can finish (and mint a
        # ticket) after it: that stale-generation mint must be dropped, or a
        # later connection could resume without ever seeing the new cert:
        ticket_store.admit(make_session_ticket(b"stale-mint"), generation_before_swap)
        assert ticket_store.store.tickets == {}
        # mints from handshakes started under the current generation are kept:
        ticket_store.admit(make_session_ticket(b"fresh-mint"), ticket_store.generation)
        assert set(ticket_store.store.tickets) == {b"fresh-mint"}


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class TestTicketGenerationGate(unittest.TestCase):
    """
    The store must never hold a ticket whose resumption secret was derived
    under a certificate generation that is no longer current.
    """

    def test_stale_generation_adds_dropped(self):
        from xpra.net.quic.listener import TicketGenerationGate
        from xpra.net.quic.session_ticket_store import SessionTicketStore
        gate = TicketGenerationGate(SessionTicketStore())
        gate.admit(make_session_ticket(b"first"), gate.generation)
        assert set(gate.store.tickets) == {b"first"}
        stale_generation = gate.generation
        # a reload: clear() both empties the store and advances the generation
        gate.clear()
        assert gate.store.tickets == {}
        assert gate.generation != stale_generation
        # a late mint from a handshake that started before the reload:
        gate.admit(make_session_ticket(b"stale"), stale_generation)
        assert gate.store.tickets == {}
        # a mint from a handshake started after the reload is kept:
        gate.admit(make_session_ticket(b"fresh"), gate.generation)
        assert set(gate.store.tickets) == {b"fresh"}


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class TestRefreshQuicCertificate(unittest.TestCase):
    """
    A listener that was still starting while reload-ssl ran must re-check the
    disk material before it serves: whatever is on disk wins.
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="xpra-reload-ssl-")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _configuration_from(self, cert_path, key_path):
        from aioquic.quic.configuration import QuicConfiguration
        configuration = QuicConfiguration(is_client=False)
        configuration.load_cert_chain(cert_path, key_path)
        return configuration

    def test_hot_swaps_drifted_material(self):
        from cryptography import x509
        from cryptography.hazmat.primitives.asymmetric import ec
        from xpra.net.quic.listener import TicketGenerationGate, refresh_quic_certificate
        from xpra.net.quic.session_ticket_store import SessionTicketStore
        cert1_path, key1_path = generate_pair(self.tmpdir, "old-p256", ec.SECP256R1)
        cert2_path, key2_path = generate_pair(self.tmpdir, "new-p384", ec.SECP384R1)
        with open(cert2_path, "rb") as f:
            new_cert = x509.load_pem_x509_certificate(f.read())
        configuration = self._configuration_from(cert1_path, key1_path)
        gate = TicketGenerationGate(SessionTicketStore())
        generation_before = gate.generation
        gate.store.add(make_session_ticket(b"pre-existing"))

        refresh_quic_certificate(configuration, gate, cert2_path, key2_path)

        assert configuration.certificate == new_cert
        # the swap advanced the generation and cleared the ticket store
        # through the gate:
        assert gate.generation == generation_before + 1
        assert gate.store.tickets == {}

        # re-checking unchanged files changes nothing:
        current = configuration.certificate
        refresh_quic_certificate(configuration, gate, cert2_path, key2_path)
        assert configuration.certificate is current

    def test_keeps_material_when_files_unreadable(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        from xpra.net.quic.listener import TicketGenerationGate, refresh_quic_certificate
        from xpra.net.quic.session_ticket_store import SessionTicketStore
        cert_path, key_path = generate_pair(self.tmpdir, "p256", ec.SECP256R1)
        configuration = self._configuration_from(cert_path, key_path)
        current = configuration.certificate
        gate = TicketGenerationGate(SessionTicketStore())

        # the files are gone: keep the (validated at startup) material served
        refresh_quic_certificate(configuration, gate, "/nonexistent/cert.pem", "/nonexistent/key.pem")

        assert configuration.certificate is current
        assert gate.store.tickets == {}


@unittest.skipUnless(HAVE_AIOQUIC, "aioquic not available")
class TestPromoteQuicConfiguration(unittest.TestCase):
    """
    The registry must never have a window where a listener that has loaded
    its material is in neither the pending nor the live state: promotion is
    one atomic registry transition, and reload-ssl must see (and be able to
    reload) a listener as soon as it is promoted.
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="xpra-reload-ssl-")
        from xpra.server.subsystem.network import NetworkServer
        self.ns = NetworkServer()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _live_listener(self, name="p256"):
        from cryptography.hazmat.primitives.asymmetric import ec
        from aioquic.quic.configuration import QuicConfiguration
        from xpra.net.quic.listener import TicketGenerationGate
        from xpra.net.quic.session_ticket_store import SessionTicketStore
        cert_path, key_path = generate_pair(self.tmpdir, name, ec.SECP256R1)
        configuration = QuicConfiguration(is_client=False)
        configuration.load_cert_chain(cert_path, key_path)
        gate = TicketGenerationGate(SessionTicketStore())
        pending = self.ns.add_pending_quic_configuration(cert_path, key_path)
        return pending, configuration, gate

    def test_promote_replaces_pending_atomically(self):
        pending, configuration, gate = self._live_listener()
        assert self.ns.quic_certificates == [pending]
        assert pending[2] is None

        self.ns.promote_quic_configuration(pending, configuration, gate, None)

        # exactly one entry, the live one, sharing the pending entry's paths:
        assert len(self.ns.quic_certificates) == 1
        live = self.ns.quic_certificates[0]
        assert live[0] == pending[0]
        assert live[1] == pending[1]
        assert live[2] is configuration
        assert live[3] is gate

    def test_reload_sees_promoted_listener(self):
        pending, configuration, gate = self._live_listener()

        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        try:
            # the promoted listener must be visible to reload-ssl, which
            # applies to it through its (real) loop:
            self.ns.promote_quic_configuration(pending, configuration, gate, loop)
            message = self.ns.control_command_reload_ssl()
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join()
            loop.close()
        assert "reloaded" in message
        assert pending[0] in message

    def test_reload_validates_pending_files_before_success(self):
        # a pending listener with unreadable files must not produce a
        # success message: surface the validation error instead
        self.ns.add_pending_quic_configuration("/nonexistent/cert.pem", "/nonexistent/key.pem")
        from xpra.net.control.common import ControlError
        with self.assertRaises(ControlError) as cm:
            self.ns.control_command_reload_ssl()
        assert "failed to load" in str(cm.exception)

    def test_reload_reports_still_starting(self):
        pending, _, _ = self._live_listener()
        assert pending[2] is None
        message = self.ns.control_command_reload_ssl()
        assert "no QUIC listeners with a cached SSL certificate" in message
        assert "still starting" in message


def main():
    unittest.main()


if __name__ == "__main__":
    main()
