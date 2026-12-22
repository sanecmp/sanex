"""Tests for explicit sanex registration and PKI promotion."""

import asyncio
import json
import os
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import time_machine
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from sanex.exceptions import RegistrationError, StorageError
from sanelib.protocol import DiscoveredAccount, decode_config

from sanex.storage.config import ConfigStore
from sanex.storage.pki import RegistrationPkiStore
from sanex.sync.discovery import DiscoveryMode
from sanex.sync.registration import (
    RegistrationConfirmRequest,
    RegistrationConfirmResponse,
    RegistrationHttpClient,
    RegistrationIssueResponse,
    RegistrationRequest,
    RegistrationService,
)

def issue_certificates(csr_pem: str) -> tuple[str, str]:
    """Issue a representative P-256 client certificate for one CSR."""
    csr = x509.load_pem_x509_csr(csr_pem.encode())
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test CA")])
    now = datetime.now(UTC)
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Client")]))
        .issuer_name(ca.subject)
        .public_key(csr.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    return (
        ca.public_bytes(serialization.Encoding.PEM).decode(),
        certificate.public_bytes(serialization.Encoding.PEM).decode(),
    )

def test_creates_validates_and_atomically_promotes_registration_pki(
    tmp_path: Path,
    protected_ancestors: None,
    time_machine: time_machine.TimeMachineFixture,
    config_payload: dict[str, Any],
) -> None:
    time_machine.move_to(datetime(2026, 10, 6, tzinfo=UTC), tick=False)
    permanent = tmp_path / "config" / "pki"
    pending = tmp_path / "config" / "tmp_pki"
    store = RegistrationPkiStore(permanent, pending, os.getuid())

    with store.prepare() as csr:
        ca_pem, certificate_pem = issue_certificates(csr)
        store.save_issued(ca_pem, certificate_pem)

        context = store.create_client_context()
        assert context.verify_mode is ssl.CERT_REQUIRED

        store.finalize(decode_config(config_payload))

    assert permanent.is_dir()
    assert not pending.exists()
    assert not (permanent / "client.csr").exists()
    assert (permanent / "client.key").stat().st_mode & 0o777 == 0o600

def test_resumes_pending_registration_with_same_key(tmp_path: Path, protected_ancestors: None) -> None:
    store = RegistrationPkiStore(tmp_path / "config" / "pki", tmp_path / "config" / "tmp_pki", os.getuid())

    with store.prepare():
        original_key = store.pending.key.read_bytes()
        unfinished = store.pending_root / ".ca.crt.random.tmp"
        unfinished.touch(mode=0o600)

    with store.prepare() as csr:
        assert csr is not None

    assert not unfinished.exists()
    assert store.pending.key.read_bytes() == original_key
    assert not store.permanent_root.exists()

@pytest.mark.parametrize("has_key", [False, True])
def test_preserves_existing_registration_directory(tmp_path: Path, protected_ancestors: None, has_key: bool) -> None:
    store = RegistrationPkiStore(tmp_path / "config" / "pki", tmp_path / "config" / "tmp_pki", os.getuid())
    store.permanent_root.parent.mkdir(mode=0o700)
    store.permanent_root.mkdir(mode=0o700)
    key_path = store.permanent_root / "client.key"

    if has_key:
        key_path.write_bytes(b"existing-private-key")

    with pytest.raises(RegistrationError, match="registration directory already exists"), store.prepare():
        pytest.fail("Unsafe registration")

    assert store.permanent_root.is_dir()

    if has_key:
        assert key_path.read_bytes() == b"existing-private-key"

    assert not store.pending_root.exists()

def test_does_not_remove_unprotected_empty_pki_directory(tmp_path: Path, protected_ancestors: None) -> None:
    store = RegistrationPkiStore(tmp_path / "config" / "pki", tmp_path / "config" / "tmp_pki", os.getuid())
    store.permanent_root.parent.mkdir(mode=0o700)
    store.permanent_root.mkdir(mode=0o700)
    store.permanent_root.chmod(0o755)

    with pytest.raises(RegistrationError, match="not protected"), store.prepare():
        pytest.fail("Unsafe registration")

    assert store.permanent_root.is_dir()
    assert not store.pending_root.exists()

def test_does_not_follow_permanent_pki_symlink(tmp_path: Path, protected_ancestors: None) -> None:
    store = RegistrationPkiStore(tmp_path / "config" / "pki", tmp_path / "config" / "tmp_pki", os.getuid())
    store.permanent_root.parent.mkdir(mode=0o700)
    target = tmp_path / "empty-target"
    target.mkdir(mode=0o700)
    store.permanent_root.symlink_to(target)

    with pytest.raises(RegistrationError, match="not protected"), store.prepare():
        pytest.fail("Unsafe registration")

    assert store.permanent_root.is_symlink()
    assert target.is_dir()
    assert not store.pending_root.exists()

def test_rejects_certificate_for_another_client_key(
    tmp_path: Path, protected_ancestors: None, time_machine: time_machine.TimeMachineFixture,
) -> None:
    time_machine.move_to(datetime(2026, 10, 6, tzinfo=UTC), tick=False)
    store = RegistrationPkiStore(
        tmp_path / "first" / "pki",
        tmp_path / "first" / "tmp_pki",
        os.getuid(),
    )
    another = RegistrationPkiStore(
        tmp_path / "second" / "pki",
        tmp_path / "second" / "tmp_pki",
        os.getuid(),
    )

    with store.prepare(), another.prepare() as csr:
        ca_pem, certificate_pem = issue_certificates(csr)

        with pytest.raises(RegistrationError, match="does not match"):
            store.save_issued(ca_pem, certificate_pem)

@pytest.mark.asyncio
async def test_concurrent_registration_cannot_clean_live_files(tmp_path: Path, protected_ancestors: None) -> None:
    store = RegistrationPkiStore(tmp_path / "registration", tmp_path / "pending")
    other = RegistrationPkiStore(store.permanent_root, store.pending_root)
    discovery = SimpleNamespace(discover=AsyncMock(return_value=None))
    second = RegistrationService(other, discovery=discovery)

    async def discover(mode: DiscoveryMode) -> None:
        temporary = store.pending_root / ".client.crt.live.tmp"
        temporary.touch(mode=0o600)

        with pytest.raises(RegistrationError, match="already in progress"):
            await second.run("ABCD-EFGH")

        assert temporary.exists()
        discovery.discover.assert_not_awaited()
        raise asyncio.CancelledError("cancel discovery")

    first = RegistrationService(store, discovery=SimpleNamespace(discover=discover))

    with pytest.raises(asyncio.CancelledError, match="cancel discovery"):
        await first.run("ABCD-EFGH")

    with pytest.raises(RegistrationError, match="not discovered"):
        await second.run("ABCD-EFGH")

    assert not (store.pending_root / ".client.crt.live.tmp").exists()

@pytest.mark.parametrize("interrupted_at", ["client.key", "ca.crt", "client.crt", "config.json", "registration"])
@pytest.mark.asyncio
async def test_resumes_interrupted_registration_without_publishing_partial_state(
    tmp_path: Path,
    config_payload: dict[str, Any],
    protected_ancestors: None,
    interrupted_at: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = decode_config(config_payload)
    pki = RegistrationPkiStore(tmp_path / "registration", tmp_path / "pending")
    issued = None

    async def issue(base_url: str, request: RegistrationRequest) -> RegistrationIssueResponse:
        nonlocal issued
        assert request.hostname == "test-laptop"

        if issued is None:
            ca, certificate = issue_certificates(request.csr)
            issued = RegistrationIssueResponse(ca=ca, certificate=certificate)

        return issued

    http = SimpleNamespace(
        issue=issue,
        confirm=AsyncMock(return_value=RegistrationConfirmResponse(config=config)),
    )
    accounts = (DiscoveredAccount(uid=1001, login="alex", name="Alex"),)
    discovery = SimpleNamespace(discover=AsyncMock(return_value=SimpleNamespace(base_url="https://192.0.2.10:8443")))
    service = RegistrationService(
        pki=pki,
        http=http,
        discovery=discovery,
        accounts=SimpleNamespace(discover=AsyncMock(return_value=accounts)),
        hostname=lambda: "test-laptop",
        version=lambda: "0.1.0",
    )
    replace = os.replace

    def interrupt(source: Path, target: Path) -> None:

        if target.name == interrupted_at:
            raise OSError("interrupted registration")

        replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt)

        with pytest.raises(StorageError, match="interrupted registration"):
            await service.run("ABCD-EFGH")

    assert not pki.permanent_root.exists()
    assert await service.run("ABCD-EFGH") == config
    assert ConfigStore(pki.permanent_root / "config.json").load() == config
    assert not pki.pending_root.exists()
    mode = DiscoveryMode.SYNC if interrupted_at in {"config.json", "registration"} else DiscoveryMode.REGISTRATION
    discovery.discover.assert_awaited_with(mode)
    assert http.confirm.await_args.args[1].accounts == accounts

def test_rejects_replacing_the_ca_after_an_interruption(tmp_path: Path, protected_ancestors: None) -> None:
    store = RegistrationPkiStore(tmp_path / "registration", tmp_path / "pending")

    with store.prepare() as request:
        ca, certificate = issue_certificates(request)
        store.save_issued(ca, certificate)
        store.pending.certificate.unlink()

    with store.prepare() as retry, pytest.raises(RegistrationError, match="CA changed"):
        store.save_issued(*issue_certificates(retry))

    assert store.pending.ca.read_text() == ca

@pytest.mark.asyncio
async def test_registration_http_client_posts_to_client_endpoint(
    config_payload: dict[str, Any],
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:

        if request.url.path == "/client/register":
            assert json.loads(request.content)["code"] == "ABCD-EFGH"
            return httpx.Response(
                201,
                json={"ca": "CA", "certificate": "CERT"},
            )

        assert request.url.path == "/client/register/confirm"
        return httpx.Response(200, json={"config": config_payload})

    client = RegistrationHttpClient(httpx.MockTransport(handler))

    response = await client.issue(
        "https://192.0.2.10:8443",
        RegistrationRequest(
            code="ABCD-EFGH",
            hostname="child-laptop",
            csr="CSR",
        ),
    )

    assert response.ca == "CA"
    assert response.certificate == "CERT"

    confirmation = await RegistrationHttpClient(
        httpx.MockTransport(handler)
    ).confirm(
        "https://192.0.2.10:8443",
        RegistrationConfirmRequest(version="0.2.0", accounts=()),
        ssl.create_default_context(),
    )

    assert confirmation.config == decode_config(config_payload)
