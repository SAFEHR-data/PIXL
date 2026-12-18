#  Copyright (c) University College London Hospitals NHS Foundation Trust
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
"""
Test that the FTPS uploader verifies the server's TLS certificate.

These simulate a man-in-the-middle presenting a certificate that isn't trusted, or that is
trusted but issued for a different hostname, and check the connection is refused.
"""

from __future__ import annotations

import ftplib
import ssl
import threading
from typing import TYPE_CHECKING

import pytest
import trustme
from pytest_pixl.ftpserver import PixlFTPServer

from core.uploader._ftps import (
    FTPSUploader,
    ImplicitFtpTls,
    _connect_to_ftp,
    _create_ssl_context,
)

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

TLS_CLASSES = pytest.mark.parametrize(
    ("ftp_tls_class", "implicit_tls"),
    [(ImplicitFtpTls, True), (ftplib.FTP_TLS, False)],
    ids=["implicit-ftps", "explicit-ftpes"],
)


def _start_server(server: PixlFTPServer) -> Generator[PixlFTPServer]:
    thread = threading.Thread(target=server.server.serve_forever, kwargs={"timeout": 0.5})
    thread.start()
    yield server
    server.server.ioloop.call_later(0, server.server.close_all)
    thread.join(timeout=2.0)
    assert not thread.is_alive(), "FTPS server thread did not stop"


@pytest.fixture
def make_server(tmp_path: Path) -> Generator:
    """Factory for FTPS servers on an ephemeral localhost port, shut down after the test."""
    running: list[Generator[PixlFTPServer]] = []

    def _make(
        *, implicit_tls: bool, cert_hostnames: tuple[str, ...] = ("localhost",)
    ) -> PixlFTPServer:
        home_root = tmp_path / f"server{len(running)}"
        home_root.mkdir()
        server = PixlFTPServer(
            home_root,
            "127.0.0.1",
            implicit_tls=implicit_tls,
            port=0,
            cert_hostnames=cert_hostnames,
        )
        gen = _start_server(server)
        running.append(gen)
        return next(gen)

    yield _make
    for gen in running:
        next(gen, None)


def _connect(
    server: PixlFTPServer, ftp_tls_class: type[ftplib.FTP_TLS], ca_certificate: str | None
) -> ftplib.FTP_TLS:
    return _connect_to_ftp(
        "localhost",
        server.port,
        server.user_name,
        server.user_password,
        ftp_tls_class,
        ca_certificate=ca_certificate,
    )


def test_ssl_context_verifies_certificates() -> None:
    """The context must require a valid certificate chain and matching hostname."""
    context = _create_ssl_context()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_ssl_context_rejects_invalid_ca_certificate() -> None:
    """A CA certificate secret that isn't valid PEM gives a clear error."""
    with pytest.raises(ValueError, match="--ftp--ca-certificate"):
        _create_ssl_context("not a certificate")


@TLS_CLASSES
def test_connects_to_trusted_server(make_server, ftp_tls_class, implicit_tls, tmp_path) -> None:
    """A server whose certificate is trusted and matches the hostname is accepted."""
    server = make_server(implicit_tls=implicit_tls)

    ftp = _connect(server, ftp_tls_class, server.ca_cert_path.read_text())
    # exercise the TLS-protected data channel too
    upload = tmp_path / "upload.txt"
    upload.write_text("hello")
    with upload.open("rb") as handle:
        ftp.storbinary("STOR upload.txt", handle)
    ftp.quit()

    assert (server.home_dir / "upload.txt").read_text() == "hello"


@TLS_CLASSES
def test_rejects_untrusted_certificate(make_server, ftp_tls_class, implicit_tls) -> None:
    """A server presenting a certificate from an untrusted CA (e.g. a MitM) is rejected."""
    server = make_server(implicit_tls=implicit_tls)
    other_ca = trustme.CA().cert_pem.bytes().decode()

    with pytest.raises(ConnectionError) as exc_info:
        _connect(server, ftp_tls_class, other_ca)

    assert isinstance(exc_info.value.__cause__, ssl.SSLCertVerificationError)
    assert "certificate verify failed" in str(exc_info.value.__cause__)


@TLS_CLASSES
def test_rejects_system_trust_store_for_self_signed(
    make_server, ftp_tls_class, implicit_tls
) -> None:
    """Without a CA certificate secret only the system trust store is used, so a test CA fails."""
    server = make_server(implicit_tls=implicit_tls)

    with pytest.raises(ConnectionError) as exc_info:
        _connect(server, ftp_tls_class, None)

    assert isinstance(exc_info.value.__cause__, ssl.SSLCertVerificationError)


@TLS_CLASSES
def test_rejects_hostname_mismatch(make_server, ftp_tls_class, implicit_tls) -> None:
    """A trusted certificate issued for a different hostname is rejected."""
    server = make_server(implicit_tls=implicit_tls, cert_hostnames=("dsh.example.org",))

    with pytest.raises(ConnectionError) as exc_info:
        _connect(server, ftp_tls_class, server.ca_cert_path.read_text())

    assert isinstance(exc_info.value.__cause__, ssl.SSLCertVerificationError)
    assert "Hostname mismatch" in str(exc_info.value.__cause__)


class _FakeKeyVault:
    def __init__(self, secrets: dict[str, str]) -> None:
        self.secrets = secrets

    def fetch_secret(self, name: str) -> str:
        return self.secrets[name]

    def fetch_optional_secret(self, name: str) -> str | None:
        return self.secrets.get(name)


_FTP_SECRETS = {
    "proj--ftp--host": "ftp.example.org",
    "proj--ftp--username": "user",
    "proj--ftp--password": "password",
    "proj--ftp--port": "21",
}


@pytest.mark.parametrize("ca_certificate", [None, "-----BEGIN CERTIFICATE-----..."])
def test_uploader_reads_optional_ca_certificate_secret(ca_certificate) -> None:
    """The uploader reads the CA certificate from the keyvault, if the secret exists."""
    secrets = dict(_FTP_SECRETS)
    if ca_certificate is not None:
        secrets["proj--ftp--ca-certificate"] = ca_certificate
    uploader = FTPSUploader.__new__(FTPSUploader)
    uploader.project_slug = "proj"
    uploader.keyvault_alias = None
    uploader.keyvault = _FakeKeyVault(secrets)

    uploader._set_config()

    assert uploader.host == "ftp.example.org"
    assert uploader.ca_certificate == ca_certificate
