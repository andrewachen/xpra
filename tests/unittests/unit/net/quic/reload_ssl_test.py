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
        from aioquic.tls import CipherSuite, SessionTicket
        from xpra.net.quic.listener import apply_quic_certificate, validate_certificate_files
        from xpra.net.quic.session_ticket_store import SessionTicketStore

        cert1_path, key1_path = generate_pair(self.tmpdir, "old-p256", ec.SECP256R1)
        cert2_path, key2_path = generate_pair(self.tmpdir, "new-p384", ec.SECP384R1)

        configuration = QuicConfiguration(is_client=False)
        configuration.load_cert_chain(cert1_path, key1_path)
        old_certificate = configuration.certificate

        ticket_store = SessionTicketStore()
        now = datetime.datetime.now(datetime.timezone.utc)
        ticket_store.add(SessionTicket(
            age_add=0,
            cipher_suite=CipherSuite.AES_128_GCM_SHA256,
            not_valid_before=now,
            not_valid_after=now + datetime.timedelta(days=1),
            resumption_secret=b"x" * 48,
            server_name="localhost",
            ticket=b"old-ticket",
        ))
        assert ticket_store.tickets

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

        assert "reloaded" in message
        assert "notAfter" in message
        assert configuration.certificate is not old_certificate
        assert configuration.certificate is certificate
        assert configuration.certificate_chain == certificate_chain
        assert configuration.private_key is private_key
        # resumed handshakes skip certificate verification, so the tickets
        # minted under the old certificate must be gone after a reload:
        assert ticket_store.tickets == {}


def main():
    unittest.main()


if __name__ == "__main__":
    main()
