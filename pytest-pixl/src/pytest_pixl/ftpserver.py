#  Copyright (c) 2022 University College London Hospitals NHS Foundation Trust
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
"""A ligthweight FTPS server supporting implicit (or explicit) TLS for use in PIXL tests."""

from pathlib import Path

import trustme
from decouple import config
from loguru import logger
from pyftpdlib.authorizers import DummyAuthorizer
from pyftpdlib.handlers import TLS_FTPHandler
from pyftpdlib.ioloop import IOLoop
from pyftpdlib.servers import FTPServer

# User permission
# from https://pyftpdlib.readthedocs.io/en/latest/api.html#pyftpdlib.authorizers.DummyAuthorizer.add_user
# "e" = change directory (CWD, CDUP commands)
# "l" = list files (LIST, NLST, STAT, MLSD, MLST, SIZE commands)
# "r" = retrieve file from the server (RETR command)
# "a" = append data to an existing file (APPE command)
# "d" = delete file or directory (DELE, RMD commands)
# "f" = rename file or directory (RNFR, RNTO commands)
# "m" = create directory (MKD command)
# "w" = store a file to the server (STOR, STOU commands)
# "M" = change file mode / permission (SITE CHMOD command) New in 0.7.0
# "T" = change file modification time (SITE MFMT command) New in 1.5.3

USER_PERMISSIONS = "elradfmwMT"


class SSLImplicitFTPHandler(TLS_FTPHandler):
    """FTP handler class to support implicit SSL."""

    def handle(self) -> None:
        """Secure the connection with SSL."""
        self.secure_connection(self.ssl_context)

    def handle_ssl_established(self) -> None:
        """Handle the SSL established event."""
        TLS_FTPHandler.handle(self)

    def ftp_AUTH(self, arg: None) -> None:  # noqa: ARG002 Unused method argument
        """Handle the AUTH command."""
        self.respond("550 not supposed to be used with implicit SSL.")


# Names the test server certificate is valid for: tests on the host connect via localhost,
# while containers in the system test connect via host.docker.internal
SERVER_CERT_HOSTNAMES = ("localhost", "127.0.0.1", "host.docker.internal")


class PixlFTPServer:
    """
    Mock FTPS server for PIXL tests. The server is configured to use SSL authentication.

    A throwaway certificate authority is generated for each server instance, and a server
    certificate is issued from it. Clients must trust the CA (see `ca_cert_path`) to connect.

    :param host: The hostname of the FTP server. Configurable with the 'FTP_HOST' environment
        variable, defaults to 'localhost'."
    :type host: str
    :param port: The port number of the FTP server. Configurable with the 'FTP_PORT' environment
        variable, defaults to 20021."
    :type port: int
    :param user_name: The username for the FTP server. Configurable with the 'FTP_USER_NAME'
        environment variable, defaults to 'pixl_user'."
    :type user_name: str
    :param user_password: The password for the FTP server. Configurable with the 'FTP_USER_PASSWORD'
        environment variable, defaults to 'longpassword'."
    :type user_password: str
    :param home_dir: The home directory for the FTP server. This is the directory where the
        user will be placed after login.
    :type home_dir: str
    :param ca_cert_path: PEM file of the CA that issued the server's certificate.
    :type ca_cert_path: Path
    """

    def __init__(
        self,
        home_root: Path,
        host_address: str,
        *,
        implicit_tls: bool = True,
        port: int | None = None,
        cert_hostnames: tuple[str, ...] = SERVER_CERT_HOSTNAMES,
    ) -> None:
        """
        Initialise the FTPS server. Sets the hostname, port, username and password
        from the corresponding environment variables.
        :param home_root: The directory where the user's home directory will be created.
        The home dir is the directory where the user will be placed after login.
        :param host_address: IP address to bind the server to.
        :param implicit_tls: use implicit TLS (FTPS) if True, otherwise explicit TLS (FTPES).
        :param port: port to listen on, overriding `FTP_PORT`. Use 0 for any free port.
        :param cert_hostnames: hostnames/IPs the server certificate is issued for.
        """
        self.host = host_address
        self.port = int(config("FTP_PORT", default=20021)) if port is None else port

        self.user_name = config("FTP_USER_NAME", default="pixl_user")
        self.user_password = config("FTP_USER_PASSWORD", default="longpassword")
        self.home_dir: Path = home_root / self.user_name
        self.home_dir.mkdir()

        self._create_certificates(home_root / "ssl", cert_hostnames)

        self.authorizer = DummyAuthorizer()
        # pyftpdlib caches the SSL context (and stores config) on the handler class,
        # so use a fresh subclass per server instance to avoid leaking state between servers
        base_handler = SSLImplicitFTPHandler if implicit_tls else TLS_FTPHandler
        self.handler: type[TLS_FTPHandler] = type(
            "PixlTLSFTPHandler", (base_handler,), {"ssl_context": None}
        )
        self._add_user()
        self._setup_TLS_handler()
        self._create_server()

    def _create_certificates(self, ssl_dir: Path, cert_hostnames: tuple[str, ...]) -> None:
        """Create a test CA and issue a server certificate from it."""
        ssl_dir.mkdir(parents=True, exist_ok=True)
        self.ca = trustme.CA()
        server_cert = self.ca.issue_cert(*cert_hostnames)

        self.ca_cert_path = ssl_dir / "ca.pem"
        self.certfile = ssl_dir / "server.crt"
        self.keyfile = ssl_dir / "server.key"
        self.ca.cert_pem.write_to_path(str(self.ca_cert_path))
        self.certfile.write_bytes(b"".join(pem.bytes() for pem in server_cert.cert_chain_pems))
        server_cert.private_key_pem.write_to_path(str(self.keyfile))

    def _add_user(self) -> None:
        """
        Add user to the FTP server and create its homedirectory. Note that the home directory
        will be a directory on the local filesystem!
        """
        self.authorizer.add_user(
            self.user_name, self.user_password, str(self.home_dir), perm=USER_PERMISSIONS
        )

    def _setup_TLS_handler(self) -> None:
        self._check_ssl_files()
        self.handler.certfile = str(self.certfile)
        self.handler.keyfile = str(self.keyfile)
        self.handler.authorizer = self.authorizer

    def _check_ssl_files(self) -> None:
        # Make sure we have access to the SSL certificates
        certfile_path = self.certfile
        keyfile_path = self.keyfile
        assert certfile_path.exists(), f"Could not find certfile at {certfile_path.absolute()}"
        assert keyfile_path.exists(), f"Could not find keyfile at {keyfile_path.absolute()}"

    def _create_server(self) -> FTPServer:
        """
        Creates the FTPS server and returns it. The server can be started with the `serve_forever`
        method.
        """
        address = (self.host, self.port)
        logger.info("Starting FTP server on {}:{}", self.host, self.port)
        # Use a dedicated IOLoop rather than pyftpdlib's global singleton, so that shutting down
        # one server (close_all closes its IOLoop) doesn't break other servers in the same process
        self.server = FTPServer(address, self.handler, ioloop=IOLoop())
        # Record the actual port, in case an ephemeral port (0) was requested
        self.port = self.server.address[1]
        return self.server
