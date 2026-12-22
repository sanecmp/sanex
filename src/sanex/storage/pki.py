"""Pinned sanea PKI and pending registration material."""

import fcntl
import os
import ssl
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID
from sanelib.protocol import Config

from ..exceptions import RegistrationError, StorageError, TlsConfigError
from .atomic import atomic_move, atomic_write_bytes, ensure_private_directory
from .config import ConfigStore
from .paths import PRIVATE_ROOT, REGISTRATION_ROOT

DEFAULT_PENDING_PKI_ROOT = PRIVATE_ROOT / "pending-registration"
_ALLOWED_PENDING_FILES = frozenset({"client.key", "ca.crt", "client.crt", "config.json"})

@dataclass(frozen=True, slots=True)
class PkiPaths:
    """One complete CA and client-certificate directory."""

    root: Path = REGISTRATION_ROOT

    @property
    def ca(self) -> Path:
        return self.root / "ca.crt"

    @property
    def certificate(self) -> Path:
        return self.root / "client.crt"

    @property
    def key(self) -> Path:
        return self.root / "client.key"

    def create_client_context(self) -> ssl.SSLContext:
        """Build an mTLS context pinned to the registered sanea CA."""
        try:
            context = ssl.create_default_context(
                purpose=ssl.Purpose.SERVER_AUTH,
                cafile=self.ca,
            )
            context.check_hostname = False
            context.verify_mode = ssl.CERT_REQUIRED
            context.load_cert_chain(
                certfile=self.certificate,
                keyfile=self.key,
            )

        except (OSError, ssl.SSLError) as error:
            raise TlsConfigError(
                f"unable to load sanex PKI from {self.root}: {error}"
            ) from error

        return context

@dataclass(frozen=True, slots=True)
class RegistrationPkiStore:
    """Create, validate and atomically promote registration PKI."""

    permanent_root: Path = REGISTRATION_ROOT
    pending_root: Path = DEFAULT_PENDING_PKI_ROOT
    required_uid: int = field(default_factory=os.geteuid)

    @property
    def pending(self) -> PkiPaths:
        return PkiPaths(self.pending_root)

    @contextmanager
    def prepare(self) -> Iterator[str | None]:
        """Keep registration exclusive from pending-file recovery through publication."""
        # The pending directory itself is renamed during publication.
        parent = self.pending_root.parent
        try:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._validate_directory_chain(parent)
            descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)

        except OSError as error:
            raise StorageError("open registration directory", parent, error) from error

        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

            except BlockingIOError as error:
                raise RegistrationError("registration already in progress") from error

            except OSError as error:
                raise StorageError("lock registration directory", parent, error) from error

            yield self._prepare_request()

        finally:
            os.close(descriptor)

    def _prepare_request(self) -> str | None:
        """Reuse the pending key. A complete certificate pair needs no new CSR."""

        if self.permanent_root.exists() or self.permanent_root.is_symlink():
            self._validate_directory_chain(self.permanent_root.parent)
            self._validate_protected_path(self.permanent_root, directory=True)
            raise RegistrationError("registration directory already exists")

        if not self.pending_root.exists() and not self.pending_root.is_symlink():
            ensure_private_directory(self.pending_root)

        files = self._validate_pending_layout()

        if self.pending.key.name not in files:

            if files:
                raise RegistrationError("pending registration key is missing")

            private_key = ec.generate_private_key(ec.SECP256R1())
            atomic_write_bytes(self.pending.key, private_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ))

        if self.pending.certificate.name in files:

            if self.pending.ca.name not in files:
                raise RegistrationError("pending registration CA is missing")

            return None

        # Sanea identifies a repeated request by public key, not by CSR signature.
        csr = (
            x509.CertificateSigningRequestBuilder()
            .subject_name(x509.Name([]))
            .sign(self._load_private_key(), hashes.SHA256())
        )
        return csr.public_bytes(serialization.Encoding.PEM).decode()

    def save_issued(self, ca_pem: str, certificate_pem: str) -> None:
        """Validate and durably save a CA and matching client certificate."""
        private_key = self._load_private_key()
        ca, certificate = self._validate_certificates(
            ca_pem.encode(),
            certificate_pem.encode(),
            private_key,
        )
        encoded_ca = ca.public_bytes(serialization.Encoding.PEM)

        if self.pending.ca.exists():

            # A retry after interruption must not replace the first trusted CA.
            if self._read(self.pending.ca) != encoded_ca:
                raise RegistrationError("registration CA changed during retry")

        else:
            atomic_write_bytes(self.pending.ca, encoded_ca)

        atomic_write_bytes(
            self.pending.certificate,
            certificate.public_bytes(serialization.Encoding.PEM),
        )

    def create_client_context(self) -> ssl.SSLContext:
        """Return an mTLS context after revalidating pending materials."""
        private_key = self._load_private_key()
        self._validate_certificates(
            self._read(self.pending.ca),
            self._read(self.pending.certificate),
            private_key,
        )
        return self.pending.create_client_context()

    def finalize(self, config: Config) -> None:
        """Publish the confirmed configuration and its credentials in one rename."""

        if self.permanent_root.exists() or self.permanent_root.is_symlink():
            raise RegistrationError("permanent PKI appeared during registration")

        self.create_client_context()
        ConfigStore(self.pending_root / "config.json").save(config.model_dump_json())
        atomic_move(self.pending_root, self.permanent_root)

    def _validate_directory_chain(self, directory: Path) -> None:
        current = directory

        while True:
            try:
                metadata = current.stat()

            except OSError as error:
                raise StorageError("inspect", current, error) from error

            allowed_uids = {0, self.required_uid}
            writable_by_others = metadata.st_mode & 0o022
            sticky_world_directory = (
                stat.S_ISDIR(metadata.st_mode)
                and metadata.st_mode & stat.S_ISVTX
            )

            if (
                not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid not in allowed_uids
                or (writable_by_others
                and not sticky_world_directory)
            ):
                raise RegistrationError(
                    f"registration directory is not protected: {current}"
                )

            if current.parent == current:
                return

            current = current.parent

    def _validate_pending_layout(self) -> set[str]:
        self._validate_protected_path(self.pending_root, directory=True)
        files = set()
        try:

            for entry in self.pending_root.iterdir():
                self._validate_protected_path(entry, directory=False)

                if entry.name in _ALLOWED_PENDING_FILES:
                    files.add(entry.name)

                elif any(entry.match(f".{name}.*.tmp") for name in _ALLOWED_PENDING_FILES):
                    # Only an uncommitted temporary sibling can remain after a forced stop.
                    entry.unlink()

                else:
                    raise RegistrationError(f"pending PKI contains unexpected entry: {entry.name}")

        except OSError as error:
            raise StorageError("inspect", self.pending_root, error) from error

        return files

    def _validate_protected_path(self, path: Path, *, directory: bool) -> None:
        try:
            metadata = path.lstat()

        except OSError as error:
            raise StorageError("inspect", path, error) from error

        expected = stat.S_ISDIR if directory else stat.S_ISREG

        if (
            not expected(metadata.st_mode)
            or metadata.st_uid != self.required_uid
            or metadata.st_mode & 0o077
        ):
            raise RegistrationError(f"registration path is not protected: {path}")

    def _load_private_key(self) -> ec.EllipticCurvePrivateKey:
        try:
            key = serialization.load_pem_private_key(
                self._read(self.pending.key),
                password=None,
            )

        except (TypeError, ValueError) as error:
            raise RegistrationError("pending client key is invalid") from error

        if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(
            key.curve,
            ec.SECP256R1,
        ):
            raise RegistrationError("pending client key must use ECDSA P-256")

        return key

    @staticmethod
    def _validate_certificates(
        ca_pem: bytes,
        certificate_pem: bytes,
        private_key: ec.EllipticCurvePrivateKey,
    ) -> tuple[x509.Certificate, x509.Certificate]:
        try:
            ca = x509.load_pem_x509_certificate(ca_pem)
            certificate = x509.load_pem_x509_certificate(certificate_pem)
            ca_constraints = ca.extensions.get_extension_for_class(
                x509.BasicConstraints
            ).value
            constraints = certificate.extensions.get_extension_for_class(
                x509.BasicConstraints
            ).value
            usages = certificate.extensions.get_extension_for_class(
                x509.ExtendedKeyUsage
            ).value
            certificate.verify_directly_issued_by(ca)

        except (InvalidSignature, ValueError, x509.ExtensionNotFound) as error:
            raise RegistrationError("issued registration certificates are invalid") from error

        ca_public_key = ca.public_key()

        if not isinstance(ca_public_key, ec.EllipticCurvePublicKey) or not isinstance(
            ca_public_key.curve,
            ec.SECP256R1,
        ):
            raise RegistrationError("registration CA must use ECDSA P-256")

        if not ca_constraints.ca or constraints.ca:
            raise RegistrationError("issued registration certificate roles are invalid")

        if ExtendedKeyUsageOID.CLIENT_AUTH not in usages:
            raise RegistrationError("issued certificate does not permit clientAuth")

        if _public_bytes(certificate.public_key()) != _public_bytes(
            private_key.public_key()
        ):
            raise RegistrationError("issued certificate does not match the client key")

        return ca, certificate

    @staticmethod
    def _read(path: Path) -> bytes:
        try:
            return path.read_bytes()

        except OSError as error:
            raise StorageError("read", path, error) from error

def _public_bytes(key: object) -> bytes:
    try:
        return key.public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )

    except (AttributeError, TypeError, ValueError) as error:
        raise RegistrationError("unsupported registration public key") from error
