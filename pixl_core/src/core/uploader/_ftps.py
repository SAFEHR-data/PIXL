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

"""Uploader subclass for FTPS."""

from __future__ import annotations

import ftplib
import ssl
from ftplib import FTP_TLS
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from core.uploader.base import Uploader

from ._orthanc import get_study_zip_archive

if TYPE_CHECKING:
    from socket import socket

    from core.exports import ParquetExport
    from core.uploader._orthanc import StudyTags

from loguru import logger


class ImplicitFtpTls(ftplib.FTP_TLS):
    """
    FTP_TLS subclass that automatically wraps sockets in SSL to support implicit FTPS.
    Use explicit TLS where possible.

    https://stackoverflow.com/questions/12164470/python-ftp-implicit-tls-connection-issue
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Create instance from parent class."""
        super().__init__(*args, **kwargs)
        self._sock: socket | None = None

    @property
    def sock(self) -> socket | None:
        """Return the socket."""
        return self._sock

    @sock.setter
    def sock(self, value: socket | None) -> None:
        """When modifying the socket, ensure that it is ssl wrapped."""
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value, server_hostname=self.host)
        self._sock = value


class FTPSUploader(Uploader):
    """Upload strategy for an FTPS server."""

    ftp_tls_class: type[ftplib.FTP_TLS] = ImplicitFtpTls

    def __init__(self, project_slug: str, keyvault_alias: str | None) -> None:
        """Create instance of parent class"""
        super().__init__(project_slug, keyvault_alias)

    def _set_config(self) -> None:
        # Use the Azure KV alias as prefix if it exists, otherwise use the project name
        az_prefix = self.keyvault_alias
        az_prefix = az_prefix or self.project_slug

        self.host = self.keyvault.fetch_secret(f"{az_prefix}--ftp--host")
        self.user = self.keyvault.fetch_secret(f"{az_prefix}--ftp--username")
        self.password = self.keyvault.fetch_secret(f"{az_prefix}--ftp--password")
        self.port = int(self.keyvault.fetch_secret(f"{az_prefix}--ftp--port"))
        # Optional PEM certificate(s) of a CA to trust for this server, e.g. a private CA
        self.ca_certificate = self.keyvault.fetch_optional_secret(
            f"{az_prefix}--ftp--ca-certificate"
        )

    def _upload_dicom_image(
        self,
        study_id: str,
        study_tags: StudyTags,
    ) -> None:
        """Upload a DICOM image to the FTPS server."""
        zip_content = get_study_zip_archive(study_id)
        self.send_via_ftps(
            zip_content,
            study_tags.pseudo_anon_image_id,
            remote_directory=self.project_slug,
        )

    def send_via_ftps(
        self, zip_content: BinaryIO, pseudo_anon_image_id: str, remote_directory: str
    ) -> None:
        """Send the zip content to the FTPS server."""
        # Create the remote directory if it doesn't exist
        ftp = _connect_to_ftp(
            self.host,
            self.port,
            self.user,
            self.password,
            self.ftp_tls_class,
            ca_certificate=self.ca_certificate,
        )
        _create_and_set_as_cwd(ftp, remote_directory)
        command = f"STOR {pseudo_anon_image_id}.zip"
        logger.debug("Running {}", command)

        # Store the file using a binary handler
        try:
            ftp.storbinary(command, zip_content)
        except ftplib.all_errors as ftp_error:
            ftp.quit()
            error_msg = "Failed to run STOR command '{}': '{}'"
            raise ConnectionError(error_msg, command, ftp_error) from ftp_error

        # Close the FTP connection
        ftp.quit()

    def upload_parquet_files(self, parquet_export: ParquetExport) -> None:
        """
        Upload parquet to FTPS under <project name>/<extract datetime>/parquet.
        :param parquet_export: instance of the ParquetExport class
        The final directory structure will look like this for un unbatched extract:
        <project-slug>
        ├── <extract_datetime_slug>
        │   └── parquet
        │       ├── omop
        │       │   └── public
        │       │       └── omop
        │       │           └── PROCEDURE_OCCURRENCE.parquet
        │       └── radiology
        │           └── IMAGE_LINKER.parquet
        ├── <pseudonymised_ID_DICOM_dataset_1>.zip
        └── <pseudonymised_ID_DICOM_dataset_2>.zip
        ...
        """
        logger.info("Starting FTPS upload of files for '{}'", parquet_export.project_slug)

        source_root_dir = parquet_export.current_extract_base
        # Create the remote directory if it doesn't exist
        ftp = _connect_to_ftp(
            self.host,
            self.port,
            self.user,
            self.password,
            self.ftp_tls_class,
            ca_certificate=self.ca_certificate,
        )
        _create_and_set_as_cwd(ftp, parquet_export.project_slug)
        _create_and_set_as_cwd(ftp, parquet_export.extract_time_slug)
        _create_and_set_as_cwd(ftp, "parquet")

        # get the upload root directory before we do anything as we'll need
        # to return to it (will it always be absolute?)
        upload_root_dir = Path(ftp.pwd())
        if not upload_root_dir.is_absolute():
            logger.error("server remote path is not absolute, what are we going to do?")

        # absolute paths of the source
        source_files = [x for x in source_root_dir.rglob("*.parquet") if x.is_file()]
        if not source_files:
            msg = f"No files found in {source_root_dir}"
            raise FileNotFoundError(msg)

        # throw exception if empty dir
        for source_path in source_files:
            _create_and_set_as_cwd(ftp, str(upload_root_dir))
            source_rel_path = source_path.relative_to(source_root_dir)
            source_rel_dir = source_rel_path.parent
            source_filename_only = source_rel_path.relative_to(source_rel_dir)
            _create_and_set_as_cwd_multi_path(ftp, source_rel_dir)
            with source_path.open("rb") as handle:
                command = f"STOR {source_filename_only}"

                # Store the file using a binary handler
                ftp.storbinary(command, handle)

        # Close the FTP connection
        ftp.quit()
        logger.info("Finished FTPS upload of files for '{}'", parquet_export.project_slug)


class FTPESUploader(FTPSUploader):
    """Upload strategy for an FTPES server (explicit rather than implicit TLS)."""

    ftp_tls_class = ftplib.FTP_TLS


def _create_ssl_context(ca_certificate: str | None = None) -> ssl.SSLContext:
    """
    Create an SSL context that verifies the server's certificate chain and hostname.

    The system trust store is always used. If `ca_certificate` is given (PEM text of one or more
    CA certificates, e.g. from the `<project>--ftp--ca-certificate` Key Vault secret), those
    certificates are trusted as well.

    Note: ftplib.FTP_TLS defaults to an *unverified* context if none is given, so the
    context must always be passed in explicitly.
    """
    try:
        context = ssl.create_default_context(
            purpose=ssl.Purpose.SERVER_AUTH, cadata=ca_certificate or None
        )
    except ssl.SSLError as e:
        msg = "The '--ftp--ca-certificate' secret is not a valid PEM CA certificate"
        raise ValueError(msg) from e
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _connect_to_ftp(  # noqa: PLR0913 Too many arguments
    ftp_host: str,
    ftp_port: int,
    ftp_user: str,
    ftp_password: str,
    ftp_tls_class: type[ftplib.FTP_TLS],
    ca_certificate: str | None = None,
) -> FTP_TLS:
    context = _create_ssl_context(ca_certificate)
    # Connect to the server and login
    try:
        ftp = ftp_tls_class(context=context)
        ftp.connect(ftp_host, int(ftp_port))
        ftp.login(ftp_user, ftp_password)
        ftp.prot_p()
    except ftplib.all_errors as ftp_error:
        error_msg = "Failed to connect to FTPS server"
        raise ConnectionError(error_msg, ftp_error) from ftp_error
    return ftp


def _create_and_set_as_cwd_multi_path(ftp: FTP_TLS, remote_multi_dir: Path) -> None:
    """Create (and cwd into) a multi dir path, analogously to mkdir -p"""
    if remote_multi_dir.is_absolute():
        # would require some special handling and we don't need it
        err = "must be relative path"
        raise ValueError(err)
    logger.info("_create_and_set_as_cwd_multi_path {}", remote_multi_dir)
    # path should be pretty normalised, so assume split is safe
    sub_dirs = str(remote_multi_dir).split("/")
    for sd in sub_dirs:
        _create_and_set_as_cwd(ftp, sd)


def _create_and_set_as_cwd(ftp: FTP_TLS, project_dir: str) -> None:
    try:
        ftp.mkd(project_dir)
    except ftplib.error_perm:
        logger.debug("'{}' exists on remote ftp, so moving into it", project_dir)
    else:
        logger.info("created '{}' on remote ftp and moving into it", project_dir)

    ftp.cwd(project_dir)
