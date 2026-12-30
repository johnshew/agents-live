# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "cryptography>=42.0",
# ]
# ///
"""Per-machine X25519 + Ed25519 fleet secret distribution and sender verification.

Distributes fleet secrets (starting with ``AGENT_BUS_WEBHOOK_KEY`` and
``AGENT_BUS_KEY_FILE``) as encrypted, Ed25519-signed bundles safe to commit to
Git, while storing each host's private keys solely in OS-native protection:

- Windows: Windows DPAPI (``System.Security.Cryptography.ProtectedData``,
  ``CurrentUser`` scope) + Windows User-scope environment persistence via
  ``winreg`` and strict ``icacls`` file ACLs.
- macOS: macOS Keychain (``security`` CLI via stdin, never CLI args).
- WSL: Host Windows DPAPI interop via ``powershell.exe``.
- Linux: ``systemd-creds`` (when available) or ``chmod 600`` fallback.

Security invariants:
- Secret values and private keys are never printed, logged, or passed on
  subprocess command lines.
- Bundles are authenticated with AES-256-GCM (per-secret DEK wrapped per
  authorized recipient via X25519 + HKDF-SHA256 + AES-256-GCM) and signed with
  the sealing host's Ed25519 private key.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import dataclasses
import datetime
import getpass
import hashlib
import hmac
import json
import os
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Sequence

SCHEMA_VERSION = 1
KEY_BYTES = 32
NONCE_BYTES = 12
SIG_BYTES = 64

HOST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
ROLE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SECRET_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
FP_HEX_RE = re.compile(r"^[0-9a-f]{16}$")

BUNDLE_SIG_DOMAIN = b"fleet-bundle-sig-v1\n"
ENTRY_SIG_DOMAIN = b"fleet-entry-sig-v1\n"
PAYLOAD_SIG_DOMAIN = b"fleet-payload-sig-v1\n"
DEK_WRAP_INFO_PREFIX = b"fleet-dek-wrap-v1|"
SECRET_AAD_PREFIX = "fleet-secret-v1|"
WRAP_AAD_PREFIX = b"fleet-wrap-v1|"

KEYCHAIN_SERVICE = "agent-standards.fleet-host-identity"
KEYCHAIN_ACCOUNT = "fleet-host-identity"
SYSTEMD_CRED_NAME = "agent-standards-fleet-host-identity"

DPAPI_FILENAME = "host-identity.dpapi"
SYSTEMD_CRED_FILENAME = "host-identity.cred"
POSIX_SECRET_FILENAME = "host-identity.secret"
VERSION_STATE_FILENAME = "version-state.json"

BUS_KEY_FILENAME = "bus.key"
BUS_TOKEN_FILENAME = "bus.token"
FLEET_ENV_FILENAME = "fleet.env"

DEFAULT_REQUIRED_SECRETS = ("AGENT_BUS_WEBHOOK_KEY", "AGENT_BUS_KEY_FILE")
ALLOWED_SECRET_PREFIXES = ("AGENT_BUS_", "FLEET_")
RESTRICTED_SECRET_PREFIXES = ("AGENT_BUS_",)
RESTRICTED_SECRET_EXACT = frozenset({"FLEET_HOST_ALIAS"})
PRIVILEGED_SIGNER_ROLES = frozenset({"sealer", "admin"})
MAX_VERSION = 1_000_000_000
NON_SEALER_MAX_ENTRY_STEP = 100
DANGEROUS_ENV_EXACT = frozenset(
    {
        "APPDATA",
        "BASH_ENV",
        "CDPATH",
        "COMSPEC",
        "ENV",
        "GLOBIGNORE",
        "HOME",
        "IFS",
        "JAVA_TOOL_OPTIONS",
        "LOCALAPPDATA",
        "NODE_OPTIONS",
        "PATH",
        "PATHEXT",
        "PERL5OPT",
        "PROMPT_COMMAND",
        "PSMODULEPATH",
        "RUBYOPT",
        "SHELL",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "WINDIR",
    }
)
DANGEROUS_ENV_PREFIXES = ("LD_", "DYLD_", "PYTHON", "BASH_FUNC_", "FLEET_SECRETS_CA_")


class FleetSecretsError(RuntimeError):
    """Base error for fleet secret management, crypto, ACL, and I/O failures."""


class SignatureError(FleetSecretsError):
    """Raised when an Ed25519 signature or sender identity check fails."""


class AuthorizationError(FleetSecretsError):
    """Raised when the local host is not authorized to decrypt a secret."""


def _import_crypto():
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
            Ed25519PublicKey,
        )
        from cryptography.hazmat.primitives.asymmetric.x25519 import (
            X25519PrivateKey,
            X25519PublicKey,
        )
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    except ImportError as exc:
        raise FleetSecretsError(
            "The 'cryptography' package (>=42.0) is required. "
            "Run via: uv run tools/fleet_secrets/fleet_secrets.py ..."
        ) from exc
    return (
        InvalidSignature,
        hashes,
        serialization,
        Ed25519PrivateKey,
        Ed25519PublicKey,
        X25519PrivateKey,
        X25519PublicKey,
        AESGCM,
        HKDF,
    )


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(text: str, *, label: str = "value") -> bytes:
    if not isinstance(text, str) or not text:
        raise FleetSecretsError(f"Expected non-empty base64url {label}")
    padded = text + "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception as exc:
        raise FleetSecretsError(f"Invalid base64url encoding for {label}") from exc


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def key_fingerprint(pub_bytes: bytes) -> str:
    if len(pub_bytes) != KEY_BYTES:
        raise FleetSecretsError(f"Expected {KEY_BYTES}-byte public key")
    return hashlib.sha256(pub_bytes).hexdigest()[:16]


def validate_host_id(host_id: str) -> str:
    cleaned = (host_id or "").strip()
    if not HOST_ID_RE.fullmatch(cleaned):
        raise FleetSecretsError(
            "Invalid host_id: must be 1-128 characters matching [A-Za-z0-9._-]"
        )
    return cleaned


def validate_secret_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not SECRET_NAME_RE.fullmatch(cleaned):
        raise FleetSecretsError(
            "Invalid secret name: must match [A-Za-z_][A-Za-z0-9_]{0,127}"
        )
    return cleaned


def validate_target_secret_name(name: str) -> str:
    """Validate secret name syntax, denylist dangerous OS/runtime vars, and enforce allowed prefixes."""
    cleaned = validate_secret_name(name)
    upper = cleaned.upper()
    if upper in DANGEROUS_ENV_EXACT or any(
        upper.startswith(prefix) for prefix in DANGEROUS_ENV_PREFIXES
    ):
        raise FleetSecretsError(
            f"Refusing to manage dangerous OS/runtime environment variable: {cleaned!r}"
        )
    if not any(cleaned.startswith(prefix) for prefix in ALLOWED_SECRET_PREFIXES):
        raise FleetSecretsError(
            f"Secret name {cleaned!r} is not in allowed prefixes {ALLOWED_SECRET_PREFIXES}"
        )
    return cleaned


def normalize_roles(roles: Sequence[str] | str | None) -> list[str]:
    if roles is None:
        return []
    raw_items: list[str] = []
    if isinstance(roles, str):
        raw_items = [part.strip() for part in roles.split(",")]
    else:
        for item in roles:
            for part in str(item).split(","):
                raw_items.append(part.strip())
    result: list[str] = []
    seen: set[str] = set()
    for role in raw_items:
        if not role:
            continue
        if not ROLE_RE.fullmatch(role):
            raise FleetSecretsError(
                f"Invalid role {role!r}: must be 1-64 characters matching [A-Za-z0-9._-]"
            )
        if role not in seen:
            seen.add(role)
            result.append(role)
    return sorted(result)


def detect_platform() -> str:
    """Return one of: 'windows', 'macos', 'wsl', 'linux'."""
    if sys.platform == "win32" or os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return "wsl"
    try:
        proc_version = Path("/proc/version").read_text(encoding="utf-8", errors="ignore")
        if "microsoft" in proc_version.lower():
            return "wsl"
    except OSError:
        pass
    return "linux"


def default_state_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("USERPROFILE") or str(Path.home())
        return Path(base) / ".config" / "agent-secrets"
    return Path.home() / ".config" / "agent-secrets"


def default_bus_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("USERPROFILE") or str(Path.home())
        return Path(base) / ".config" / "agent-bus"
    return Path.home() / ".config" / "agent-bus"


def _windows_username() -> str:
    user = (os.environ.get("USERNAME") or "").strip()
    if not user:
        user = getpass.getuser()
    if not user:
        raise FleetSecretsError("Unable to determine current Windows username for icacls")
    return user


def _run_icacls(path: Path, grant_spec: str) -> None:
    proc = subprocess.run(
        ["icacls", str(path), "/inheritance:r", "/grant:r", grant_spec],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise FleetSecretsError(
            f"Failed to set user-only ACL on {path} (icacls exit {proc.returncode})"
        )


def harden_dir_acl(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        user = _windows_username()
        _run_icacls(path, f"{user}:(OI)(CI)F")
    else:
        os.chmod(path, 0o700)


def harden_file_acl(path: Path) -> None:
    if os.name == "nt":
        user = _windows_username()
        _run_icacls(path, f"{user}:F")
    else:
        os.chmod(path, 0o600)


def wipe_and_delete(path: Path) -> None:
    if not path.exists():
        return
    try:
        size = path.stat().st_size
        with open(path, "r+b") as fh:
            fh.seek(0)
            fh.write(b"\x00" * max(size, 64))
            fh.flush()
            os.fsync(fh.fileno())
    finally:
        path.unlink(missing_ok=True)


def write_protected_file(path: Path, text: str) -> None:
    """Write a file atomically with strict user-only permissions."""
    harden_dir_acl(path.parent)
    data = text.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        try:
            if os.name != "nt":
                os.fchmod(fd, 0o600)
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        harden_file_acl(tmp_path)
        os.replace(tmp_path, path)
        harden_file_acl(path)
    except Exception:
        try:
            if tmp_path.exists():
                wipe_and_delete(tmp_path)
        except OSError:
            pass
        raise


@dataclasses.dataclass(frozen=True)
class HostPublicRecord:
    """Public host identity record safe to commit to Git."""

    host_id: str
    hostname: str
    x25519_pub: str
    ed25519_pub: str
    roles: tuple[str, ...]
    created_at: str
    v: int = SCHEMA_VERSION

    @property
    def x25519_pub_bytes(self) -> bytes:
        raw = _b64url_decode(self.x25519_pub, label="x25519_pub")
        if len(raw) != KEY_BYTES:
            raise FleetSecretsError(f"Expected {KEY_BYTES}-byte x25519_pub")
        return raw

    @property
    def ed25519_pub_bytes(self) -> bytes:
        raw = _b64url_decode(self.ed25519_pub, label="ed25519_pub")
        if len(raw) != KEY_BYTES:
            raise FleetSecretsError(f"Expected {KEY_BYTES}-byte ed25519_pub")
        return raw

    @property
    def x25519_fp(self) -> str:
        return key_fingerprint(self.x25519_pub_bytes)

    @property
    def ed25519_fp(self) -> str:
        return key_fingerprint(self.ed25519_pub_bytes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": self.v,
            "host_id": self.host_id,
            "hostname": self.hostname,
            "x25519_pub": self.x25519_pub,
            "ed25519_pub": self.ed25519_pub,
            "x25519_fp": self.x25519_fp,
            "ed25519_fp": self.ed25519_fp,
            "roles": list(self.roles),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HostPublicRecord:
        if not isinstance(data, dict) or data.get("v") != SCHEMA_VERSION:
            raise FleetSecretsError("Invalid or unsupported host public record schema")
        host_id = validate_host_id(str(data.get("host_id", "")))
        hostname = str(data.get("hostname") or host_id).strip()
        x25519_pub = str(data.get("x25519_pub", "")).strip()
        ed25519_pub = str(data.get("ed25519_pub", "")).strip()
        roles = tuple(normalize_roles(data.get("roles") or []))
        created_at = str(data.get("created_at") or "").strip()
        rec = cls(
            host_id=host_id,
            hostname=hostname,
            x25519_pub=x25519_pub,
            ed25519_pub=ed25519_pub,
            roles=roles,
            created_at=created_at,
            v=SCHEMA_VERSION,
        )
        # Validate key lengths and optional fingerprint consistency
        expected_xfp = rec.x25519_fp
        expected_efp = rec.ed25519_fp
        if "x25519_fp" in data and not hmac.compare_digest(str(data["x25519_fp"]), expected_xfp):
            raise FleetSecretsError(f"Host {host_id}: x25519_fp mismatch")
        if "ed25519_fp" in data and not hmac.compare_digest(str(data["ed25519_fp"]), expected_efp):
            raise FleetSecretsError(f"Host {host_id}: ed25519_fp mismatch")
        return rec


@dataclasses.dataclass(frozen=True)
class HostIdentity:
    """Private + public host keypair stored solely in OS-native protection."""

    host_id: str
    hostname: str
    x25519_priv: str
    x25519_pub: str
    ed25519_priv: str
    ed25519_pub: str
    roles: tuple[str, ...]
    created_at: str
    v: int = SCHEMA_VERSION

    @property
    def x25519_priv_bytes(self) -> bytes:
        raw = _b64url_decode(self.x25519_priv, label="x25519_priv")
        if len(raw) != KEY_BYTES:
            raise FleetSecretsError(f"Expected {KEY_BYTES}-byte x25519_priv")
        return raw

    @property
    def ed25519_priv_bytes(self) -> bytes:
        raw = _b64url_decode(self.ed25519_priv, label="ed25519_priv")
        if len(raw) != KEY_BYTES:
            raise FleetSecretsError(f"Expected {KEY_BYTES}-byte ed25519_priv")
        return raw

    def public_record(self) -> HostPublicRecord:
        return HostPublicRecord(
            host_id=self.host_id,
            hostname=self.hostname,
            x25519_pub=self.x25519_pub,
            ed25519_pub=self.ed25519_pub,
            roles=self.roles,
            created_at=self.created_at,
            v=self.v,
        )

    def to_secret_json(self) -> str:
        return json.dumps(
            {
                "v": self.v,
                "host_id": self.host_id,
                "hostname": self.hostname,
                "x25519_priv": self.x25519_priv,
                "x25519_pub": self.x25519_pub,
                "ed25519_priv": self.ed25519_priv,
                "ed25519_pub": self.ed25519_pub,
                "roles": list(self.roles),
                "created_at": self.created_at,
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    @classmethod
    def from_secret_json(cls, text: str) -> HostIdentity:
        try:
            data = json.loads(text)
        except Exception as exc:
            raise FleetSecretsError("Corrupted host identity payload in OS key store") from exc
        if not isinstance(data, dict) or data.get("v") != SCHEMA_VERSION:
            raise FleetSecretsError("Invalid or unsupported host identity schema")
        ident = cls(
            host_id=validate_host_id(str(data.get("host_id", ""))),
            hostname=str(data.get("hostname") or data.get("host_id", "")).strip(),
            x25519_priv=str(data.get("x25519_priv", "")).strip(),
            x25519_pub=str(data.get("x25519_pub", "")).strip(),
            ed25519_priv=str(data.get("ed25519_priv", "")).strip(),
            ed25519_pub=str(data.get("ed25519_pub", "")).strip(),
            roles=tuple(normalize_roles(data.get("roles") or [])),
            created_at=str(data.get("created_at") or "").strip(),
            v=SCHEMA_VERSION,
        )
        # Validate key lengths
        _ = ident.x25519_priv_bytes
        _ = ident.ed25519_priv_bytes
        _ = ident.public_record()
        return ident


def generate_host_identity(
    host_id: str,
    *,
    hostname: str | None = None,
    roles: Sequence[str] | str | None = None,
) -> HostIdentity:
    """Generate a fresh per-machine X25519 + Ed25519 keypair."""
    validated_id = validate_host_id(host_id)
    resolved_hostname = (hostname or socket.gethostname() or validated_id).strip()
    norm_roles = tuple(normalize_roles(roles))

    (
        _,
        _,
        serialization,
        Ed25519PrivateKey,
        _,
        X25519PrivateKey,
        _,
        _,
        _,
    ) = _import_crypto()

    x_priv = X25519PrivateKey.generate()
    x_priv_raw = x_priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    x_pub_raw = x_priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )

    e_priv = Ed25519PrivateKey.generate()
    e_priv_raw = e_priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    e_pub_raw = e_priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )

    return HostIdentity(
        host_id=validated_id,
        hostname=resolved_hostname,
        x25519_priv=_b64url_encode(x_priv_raw),
        x25519_pub=_b64url_encode(x_pub_raw),
        ed25519_priv=_b64url_encode(e_priv_raw),
        ed25519_pub=_b64url_encode(e_pub_raw),
        roles=norm_roles,
        created_at=_utc_now_iso(),
        v=SCHEMA_VERSION,
    )


# ---------------------------------------------------------------------------
# OS-native private key storage backends
# ---------------------------------------------------------------------------


class PrivateKeyStore:
    """Abstract OS-native store for a host's private key bundle."""

    backend_name: str = "abstract"

    def exists(self) -> bool:
        raise NotImplementedError

    def save(self, identity: HostIdentity) -> None:
        raise NotImplementedError

    def load(self) -> HostIdentity:
        raise NotImplementedError

    def location_hint(self) -> str:
        return self.backend_name


_PS_PROTECT_SCRIPT = (
    "Add-Type -AssemblyName System.Security; "
    "[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false); "
    "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
    "$plain = [Console]::In.ReadToEnd(); "
    "$bytes = [System.Text.Encoding]::UTF8.GetBytes($plain); "
    "$enc = [System.Security.Cryptography.ProtectedData]::Protect("
    "$bytes, $null, [System.Security.Cryptography.DataProtectionScope]::CurrentUser); "
    "[Console]::Out.Write([Convert]::ToBase64String($enc))"
)

_PS_UNPROTECT_SCRIPT = (
    "Add-Type -AssemblyName System.Security; "
    "[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false); "
    "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
    "$b64 = [Console]::In.ReadToEnd().Trim(); "
    "$enc = [Convert]::FromBase64String($b64); "
    "$plain = [System.Security.Cryptography.ProtectedData]::Unprotect("
    "$enc, $null, [System.Security.Cryptography.DataProtectionScope]::CurrentUser); "
    "[Console]::Out.Write([System.Text.Encoding]::UTF8.GetString($plain))"
)


class WindowsDpapiKeyStore(PrivateKeyStore):
    """Stores encrypted host identity using Windows DPAPI (CurrentUser scope).

    Works on native Windows and on WSL via ``powershell.exe`` interop.
    Secrets are passed strictly via stdin/stdout pipes, never CLI arguments.
    """

    def __init__(
        self,
        state_dir: Path,
        *,
        is_wsl: bool = False,
        powershell_exe: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.state_dir = state_dir
        self.path = state_dir / DPAPI_FILENAME
        self.is_wsl = is_wsl
        self.backend_name = "wsl-windows-dpapi" if is_wsl else "windows-dpapi"
        self._powershell_exe = powershell_exe
        self._runner = runner

    def _resolve_powershell(self) -> str:
        if self._powershell_exe:
            return self._powershell_exe
        for candidate in ("powershell.exe", "pwsh"):
            found = shutil.which(candidate)
            if found:
                return found
        raise FleetSecretsError(
            "powershell.exe is required for Windows DPAPI private key protection"
        )

    def exists(self) -> bool:
        return self.path.is_file() and self.path.stat().st_size > 0

    def location_hint(self) -> str:
        return f"{self.backend_name} ({self.path})"

    def save(self, identity: HostIdentity) -> None:
        write_protected_file(self.path, self.protect(identity.to_secret_json()) + "\n")

    def protect(self, plaintext: str) -> str:
        ps_exe = self._resolve_powershell()
        proc = self._runner(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", _PS_PROTECT_SCRIPT],
            input=plaintext,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            raise FleetSecretsError(
                f"Windows DPAPI Protect failed (exit {proc.returncode})"
            )
        return proc.stdout.strip()

    def load(self) -> HostIdentity:
        if not self.exists():
            raise FleetSecretsError(
                f"No host identity found in {self.location_hint()}; run --init-host first"
            )
        b64_blob = self.path.read_text(encoding="utf-8").strip()
        return HostIdentity.from_secret_json(self.unprotect(b64_blob))

    def unprotect(self, b64_blob: str) -> str:
        ps_exe = self._resolve_powershell()
        proc = self._runner(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", _PS_UNPROTECT_SCRIPT],
            input=b64_blob,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            raise FleetSecretsError(
                f"Windows DPAPI Unprotect failed (exit {proc.returncode})"
            )
        return proc.stdout


class MacOsKeychainKeyStore(PrivateKeyStore):
    """Stores host identity in macOS Keychain via ``security`` CLI (stdin mode)."""

    backend_name = "macos-keychain"

    def __init__(
        self,
        *,
        service: str = KEYCHAIN_SERVICE,
        account: str = KEYCHAIN_ACCOUNT,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.service = service
        self.account = account
        self._runner = runner

    def location_hint(self) -> str:
        return f"macos-keychain (service={self.service}, account={self.account})"

    def exists(self) -> bool:
        proc = self._runner(
            ["security", "find-generic-password", "-a", self.account, "-s", self.service],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0

    def save(self, identity: HostIdentity) -> None:
        payload = identity.to_secret_json()
        # Use `security -i` so the secret JSON is passed on stdin, never argv.
        cmd_line = (
            f"add-generic-password -U -a {shlex.quote(self.account)} "
            f"-s {shlex.quote(self.service)} -w {shlex.quote(payload)}\n"
        )
        proc = self._runner(
            ["security", "-i"],
            input=cmd_line,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode != 0:
            raise FleetSecretsError(
                f"macOS Keychain store failed (security exit {proc.returncode})"
            )

    def load(self) -> HostIdentity:
        proc = self._runner(
            [
                "security",
                "find-generic-password",
                "-a",
                self.account,
                "-s",
                self.service,
                "-w",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            raise FleetSecretsError(
                f"No host identity found in {self.location_hint()}; run --init-host first"
            )
        return HostIdentity.from_secret_json(proc.stdout.strip())


class SystemdCredsKeyStore(PrivateKeyStore):
    """Stores host identity encrypted with ``systemd-creds`` on Linux."""

    backend_name = "linux-systemd-creds"

    def __init__(
        self,
        state_dir: Path,
        *,
        cred_name: str = SYSTEMD_CRED_NAME,
        runner: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
    ) -> None:
        self.state_dir = state_dir
        self.path = state_dir / SYSTEMD_CRED_FILENAME
        self.cred_name = cred_name
        self._runner = runner

    def location_hint(self) -> str:
        return f"linux-systemd-creds ({self.path})"

    def exists(self) -> bool:
        return self.path.is_file() and self.path.stat().st_size > 0

    def save(self, identity: HostIdentity) -> None:
        harden_dir_acl(self.state_dir)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".host-identity.", suffix=".cred.tmp", dir=str(self.state_dir)
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            proc = self._runner(
                [
                    "systemd-creds",
                    "encrypt",
                    "--user",
                    f"--name={self.cred_name}",
                    "-",
                    str(tmp_path),
                ],
                input=identity.to_secret_json().encode("utf-8"),
                capture_output=True,
                check=False,
            )
            if proc.returncode != 0:
                raise FleetSecretsError(
                    f"systemd-creds encrypt failed (exit {proc.returncode})"
                )
            harden_file_acl(tmp_path)
            os.replace(tmp_path, self.path)
            harden_file_acl(self.path)
        except Exception:
            if tmp_path.exists():
                wipe_and_delete(tmp_path)
            raise

    def load(self) -> HostIdentity:
        if not self.exists():
            raise FleetSecretsError(
                f"No host identity found in {self.location_hint()}; run --init-host first"
            )
        proc = self._runner(
            [
                "systemd-creds",
                "decrypt",
                "--user",
                f"--name={self.cred_name}",
                str(self.path),
                "-",
            ],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            raise FleetSecretsError(
                f"systemd-creds decrypt failed (exit {proc.returncode})"
            )
        return HostIdentity.from_secret_json(proc.stdout.decode("utf-8"))


class PosixFileKeyStore(PrivateKeyStore):
    """Fallback chmod 600 file store for Linux environments without systemd-creds."""

    backend_name = "linux-chmod600"

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.path = state_dir / POSIX_SECRET_FILENAME

    def location_hint(self) -> str:
        return f"linux-chmod600 ({self.path})"

    def exists(self) -> bool:
        return self.path.is_file() and self.path.stat().st_size > 0

    def save(self, identity: HostIdentity) -> None:
        write_protected_file(self.path, identity.to_secret_json() + "\n")

    def load(self) -> HostIdentity:
        if not self.exists():
            raise FleetSecretsError(
                f"No host identity found in {self.location_hint()}; run --init-host first"
            )
        return HostIdentity.from_secret_json(self.path.read_text(encoding="utf-8").strip())


class LinuxAutoKeyStore(PrivateKeyStore):
    """Prefers ``systemd-creds`` on Linux and falls back to ``chmod 600``."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self._systemd = SystemdCredsKeyStore(state_dir)
        self._posix = PosixFileKeyStore(state_dir)

    @property
    def backend_name(self) -> str:  # type: ignore[override]
        if self._systemd.exists():
            return self._systemd.backend_name
        if self._posix.exists():
            return self._posix.backend_name
        return (
            self._systemd.backend_name
            if shutil.which("systemd-creds")
            else self._posix.backend_name
        )

    def location_hint(self) -> str:
        if self._systemd.exists():
            return self._systemd.location_hint()
        if self._posix.exists():
            return self._posix.location_hint()
        return (
            self._systemd.location_hint()
            if shutil.which("systemd-creds")
            else self._posix.location_hint()
        )

    def exists(self) -> bool:
        return self._systemd.exists() or self._posix.exists()

    def save(self, identity: HostIdentity) -> None:
        if shutil.which("systemd-creds"):
            try:
                self._systemd.save(identity)
                if self._posix.exists():
                    wipe_and_delete(self._posix.path)
                return
            except FleetSecretsError:
                pass
        self._posix.save(identity)
        if self._systemd.exists():
            wipe_and_delete(self._systemd.path)

    def load(self) -> HostIdentity:
        if self._systemd.exists():
            return self._systemd.load()
        if self._posix.exists():
            return self._posix.load()
        raise FleetSecretsError(
            f"No host identity found in {self.state_dir}; run --init-host first"
        )


def select_key_store(
    state_dir: Path | None = None,
    *,
    platform_name: str | None = None,
) -> PrivateKeyStore:
    plat = platform_name or detect_platform()
    resolved_dir = state_dir or default_state_dir()
    if plat == "windows":
        return WindowsDpapiKeyStore(resolved_dir, is_wsl=False)
    if plat == "wsl":
        return WindowsDpapiKeyStore(resolved_dir, is_wsl=True)
    if plat == "macos":
        return MacOsKeychainKeyStore()
    return LinuxAutoKeyStore(resolved_dir)


# ---------------------------------------------------------------------------
# Host public-key registry I/O
# ---------------------------------------------------------------------------


def write_registry_record(registry_dir: Path, record: HostPublicRecord) -> Path:
    registry_dir.mkdir(parents=True, exist_ok=True)
    out_path = registry_dir / f"{record.host_id}.json"
    out_path.write_text(
        json.dumps(record.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return out_path


@dataclasses.dataclass(frozen=True)
class RegistryTrust:
    ca_host_id: str | None = None
    ca_pubkey: str | None = None
    manifest: Path | None = None
    require_signed: bool = False

    @property
    def is_pinned(self) -> bool:
        return bool(
            self.ca_host_id or self.ca_pubkey or self.manifest or self.require_signed
        )

    def path(self, directory: Path) -> Path:
        if self.manifest is not None:
            return self.manifest
        primary = directory.parent / "fleet.registry.json"
        if primary.exists():
            return primary
        alt = directory.parent / "registry.manifest.json"
        if alt.exists():
            return alt
        return primary

    def root(self, records: dict[str, HostPublicRecord]) -> HostPublicRecord:
        root = records.get(self.ca_host_id or "")
        if not root or not self.ca_pubkey or root.ed25519_pub != self.ca_pubkey:
            raise SignatureError("Registry requires a matching pinned --ca-host-id and --ca-pubkey")
        return root


def _default_registry_trust() -> RegistryTrust:
    return RegistryTrust(
        ca_host_id=os.getenv("FLEET_SECRETS_CA_HOST_ID") or None,
        ca_pubkey=os.getenv("FLEET_SECRETS_CA_PUBKEY") or None,
    )


class MonotonicVersionStore:
    """Persists last-seen manifest, bundle, and per-entry versions/owners in local protected state."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.path = state_dir / VERSION_STATE_FILENAME

    def _load_state(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"manifests": {}, "bundles": {}, "entries": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise FleetSecretsError(
                f"Corrupted monotonic version state file: {self.path}"
            ) from exc
        if not isinstance(data, dict):
            raise FleetSecretsError(
                f"Invalid monotonic version state structure in {self.path}"
            )
        # Support structured v2 state (manifests/bundles/entries)
        if any(k in data for k in ("manifests", "bundles", "entries")):
            manifests = data.get("manifests", {})
            bundles = data.get("bundles", {})
            entries = data.get("entries", {})
            if (
                not isinstance(manifests, dict)
                or not isinstance(bundles, dict)
                or not isinstance(entries, dict)
            ):
                raise FleetSecretsError(
                    f"Invalid monotonic version state sections in {self.path}"
                )
            for section_name, section in (("manifests", manifests), ("bundles", bundles)):
                for k, v in section.items():
                    if not isinstance(k, str) or type(v) is not int or v < 1:
                        raise FleetSecretsError(
                            f"Invalid {section_name} version entry for {k!r} in {self.path}"
                        )
            for scope, scope_map in entries.items():
                if not isinstance(scope, str) or not isinstance(scope_map, dict):
                    raise FleetSecretsError(
                        f"Invalid entries scope {scope!r} in {self.path}"
                    )
                for name, meta in scope_map.items():
                    if (
                        not isinstance(name, str)
                        or not isinstance(meta, dict)
                        or type(meta.get("last_entry_version")) is not int
                        or meta["last_entry_version"] < 1
                        or (
                            meta.get("owner_host_id") is not None
                            and not isinstance(meta.get("owner_host_id"), str)
                        )
                    ):
                        raise FleetSecretsError(
                            f"Invalid entry state for {name!r} in {self.path}"
                        )
            return {"manifests": dict(manifests), "bundles": dict(bundles), "entries": dict(entries)}
        # Legacy flat format fallback (manifest:* keys)
        manifests_legacy: dict[str, int] = {}
        for k, v in data.items():
            if not isinstance(k, str) or type(v) is not int or v < 1:
                raise FleetSecretsError(
                    f"Invalid monotonic version entry for {k!r} in {self.path}"
                )
            manifests_legacy[k] = v
        return {"manifests": manifests_legacy, "bundles": {}, "entries": {}}

    def _save_state(self, state: dict[str, Any]) -> None:
        write_protected_file(
            self.path,
            json.dumps(state, indent=2, sort_keys=True) + "\n",
        )

    def check_manifest(self, key: str, version: int) -> None:
        if type(version) is not int or version < 1 or version > MAX_VERSION:
            raise SignatureError(
                f"Invalid monotonic version for registry manifest: {version!r} (must be 1..{MAX_VERSION})"
            )
        state = self._load_state()
        last_seen = state["manifests"].get(key)
        if last_seen is not None and version < last_seen:
            raise SignatureError(
                f"Rollback detected for registry manifest: version {version} < last seen {last_seen}"
            )

    def record_manifest(self, key: str, version: int) -> None:
        self.check_manifest(key, version)
        state = self._load_state()
        last_seen = state["manifests"].get(key)
        if last_seen is None or version > last_seen:
            state["manifests"][key] = version
            self._save_state(state)

    def check_bundle_and_entries(
        self,
        scope_key: str,
        bundle: dict[str, Any],
        bundle_signer: HostPublicRecord,
        registry: dict[str, HostPublicRecord],
    ) -> None:
        """Verify monotonic bundle_version, bounded per-entry entry_version, and receiver-side ownership."""
        bundle_version = bundle.get("bundle_version")
        if type(bundle_version) is not int or bundle_version < 1 or bundle_version > MAX_VERSION:
            raise SignatureError(
                f"Invalid monotonic bundle_version: {bundle_version!r} (must be 1..{MAX_VERSION})"
            )

        state = self._load_state()
        last_bundle = state["bundles"].get(scope_key)
        if last_bundle is not None and bundle_version < last_bundle:
            raise SignatureError(
                f"Rollback detected for secret bundle: version {bundle_version} < last seen {last_bundle}"
            )

        known_entries: dict[str, dict[str, Any]] = state["entries"].get(scope_key, {})
        secrets_map = bundle.get("secrets") or {}

        # 1. Check every entry in the bundle against persisted last_entry_version, step bounds, & owner_host_id
        for name, entry in secrets_map.items():
            entry_version = entry.get("entry_version")
            if type(entry_version) is not int or entry_version < 1 or entry_version > MAX_VERSION:
                raise SignatureError(
                    f"Secret entry {name!r} has invalid monotonic entry_version: "
                    f"{entry_version!r} (must be 1..{MAX_VERSION})"
                )
            entry_signer_id = str(entry.get("sealed_by", ""))
            entry_signer = registry[entry_signer_id]
            prev = known_entries.get(name)
            if prev is not None:
                last_ev = prev["last_entry_version"]
                if entry_version < last_ev:
                    raise SignatureError(
                        f"Rollback detected for secret {name!r}: entry_version {entry_version} "
                        f"< last seen {last_ev}"
                    )
                if (
                    not _is_privileged_signer(entry_signer)
                    and entry_version > last_ev + NON_SEALER_MAX_ENTRY_STEP
                ):
                    raise SignatureError(
                        f"Non-sealer signer {entry_signer_id!r} exceeded max entry_version step "
                        f"for {name!r}: got {entry_version}, max allowed {last_ev + NON_SEALER_MAX_ENTRY_STEP}"
                    )
                prev_owner = prev.get("owner_host_id")
                if (
                    prev_owner is not None
                    and entry_signer_id != prev_owner
                    and not _is_privileged_signer(entry_signer)
                ):
                    raise SignatureError(
                        f"Secret {name!r} is owned by {prev_owner!r}; "
                        f"non-sealer {entry_signer_id!r} cannot replace or supersede it"
                    )

        # 2. Reject silent omission/deletion of any previously owned secret without a tombstone
        for known_name, prev in known_entries.items():
            if prev.get("owner_host_id") is not None and known_name not in secrets_map:
                raise SignatureError(
                    f"Secret {known_name!r} (owned by {prev['owner_host_id']!r}) was omitted "
                    "from bundle without a sealer/admin-signed tombstone"
                )

    def record_bundle_and_entries(
        self,
        scope_key: str,
        bundle: dict[str, Any],
        bundle_signer: HostPublicRecord,
        registry: dict[str, HostPublicRecord],
    ) -> None:
        self.check_bundle_and_entries(scope_key, bundle, bundle_signer, registry)
        state = self._load_state()
        changed = False

        # Only sealer/admin-signed bundles advance the receiver's bundle_version floor.
        # This prevents non-sealer bundle_version griefing without stalling honest hosts on missed merges.
        if _is_privileged_signer(bundle_signer):
            bundle_version = int(bundle["bundle_version"])
            last_bundle = state["bundles"].get(scope_key)
            if last_bundle is None or bundle_version > last_bundle:
                state["bundles"][scope_key] = bundle_version
                changed = True

        scope_entries = dict(state["entries"].get(scope_key, {}))
        secrets_map = bundle.get("secrets") or {}
        for name, entry in secrets_map.items():
            ev = int(entry["entry_version"])
            is_tombstone = entry.get("deleted") is True
            new_owner = None if is_tombstone else str(entry["sealed_by"])
            prev = scope_entries.get(name)
            if (
                prev is None
                or ev > prev["last_entry_version"]
                or (ev == prev["last_entry_version"] and prev.get("owner_host_id") != new_owner)
            ):
                scope_entries[name] = {
                    "owner_host_id": new_owner,
                    "last_entry_version": ev,
                }
                changed = True

        if changed:
            state["entries"][scope_key] = scope_entries
            self._save_state(state)

    # Backwards-compatible aliases
    def check(self, key: str, version: int, *, label: str) -> None:
        self.check_manifest(key, version)

    def record(self, key: str, version: int, *, label: str) -> None:
        self.record_manifest(key, version)


def _manifest_version_key(root: HostPublicRecord) -> str:
    return f"manifest:{root.host_id}:{root.ed25519_fp}"


def _bundle_scope_key(
    registry: dict[str, HostPublicRecord],
    trust: RegistryTrust,
    *,
    signed_registry: bool,
) -> str:
    """Logical scope key independent of bundle filesystem path."""
    if signed_registry:
        root = trust.root(registry)
        return f"ca:{root.host_id}:{root.ed25519_fp}"
    reg_digest = hashlib.sha256(
        _canonical_json_bytes(
            [(host_id, rec.ed25519_pub) for host_id, rec in sorted(registry.items())]
        )
    ).hexdigest()[:16]
    return f"legacy-reg:{reg_digest}"


def _is_privileged_signer(record: HostPublicRecord) -> bool:
    return bool(PRIVILEGED_SIGNER_ROLES.intersection(record.roles))


def authorize_secret_signer(
    secret_name: str,
    signer: HostPublicRecord,
    *,
    signed_registry: bool,
    error_cls: type[FleetSecretsError] = SignatureError,
) -> None:
    """Enforce per-secret signer limits and no-pin fail-safe."""
    name = validate_target_secret_name(secret_name)
    is_restricted = name in RESTRICTED_SECRET_EXACT or any(
        name.startswith(prefix) for prefix in RESTRICTED_SECRET_PREFIXES
    )
    if is_restricted:
        if not _is_privileged_signer(signer):
            raise error_cls(
                f"Signer {signer.host_id!r} (roles={list(signer.roles)}) is not authorized "
                f"to sign restricted secret {name!r}; requires role 'sealer' or 'admin'"
            )
        return
    if not signed_registry and not _is_privileged_signer(signer):
        raise error_cls(
            f"Signer {signer.host_id!r} (roles={list(signer.roles)}) is not authorized "
            f"to sign {name!r} without a pinned CA-signed registry; requires role 'sealer' or 'admin'"
        )


def _read_records(registry_dir: Path) -> tuple[dict[str, HostPublicRecord], dict[str, str]]:
    if not registry_dir.is_dir():
        raise FleetSecretsError(f"Host registry directory not found: {registry_dir}")
    records: dict[str, HostPublicRecord] = {}
    digests = {}
    for path in sorted(registry_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise FleetSecretsError(f"Failed to parse host registry file {path}") from exc
        rec = HostPublicRecord.from_dict(data)
        if rec.host_id != path.stem:
            raise FleetSecretsError(
                f"Registry filename mismatch: {path.name} contains host_id {rec.host_id!r}"
            )
        records[rec.host_id] = rec
        digests[rec.host_id] = hashlib.sha256(_canonical_json_bytes(data)).hexdigest()
    return records, digests


def _signed(body: dict, identity: HostIdentity) -> dict:
    _, _, _, private, *_ = _import_crypto()
    key = private.from_private_bytes(identity.ed25519_priv_bytes)
    signature = key.sign(b"fleet-control-v1\n" + _canonical_json_bytes(body))
    return {**body, "signature": _b64url_encode(signature)}


def _verify_control(envelope: dict, kind: str, signer: HostPublicRecord) -> dict:
    invalid, _, _, _, public, *_ = _import_crypto()
    body = dict(envelope)
    signature = _b64url_decode(body.pop("signature", None), label="signature")
    if body.get("kind") != kind or body.get("from_host") != signer.host_id:
        raise SignatureError("Unexpected envelope type or signer")
    try:
        public.from_public_bytes(signer.ed25519_pub_bytes).verify(
            signature, b"fleet-control-v1\n" + _canonical_json_bytes(body)
        )
    except invalid as exc:
        raise SignatureError("Invalid control envelope signature") from exc
    return body


def _json_object(raw: bytes) -> dict:
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise FleetSecretsError("Invalid JSON envelope") from exc
    if not isinstance(value, dict):
        raise FleetSecretsError("Expected a JSON object")
    return value


def load_registry(
    registry_dir: Path,
    trust: RegistryTrust | None = None,
    *,
    version_store: MonotonicVersionStore | None = None,
    dry_run: bool = False,
) -> dict[str, HostPublicRecord]:
    trust = trust or _default_registry_trust()
    records, _, _, _ = _load_registry_snapshot(
        registry_dir, trust, version_store=version_store, dry_run=dry_run
    )
    return records


def _load_registry_snapshot(
    registry_dir: Path,
    trust: RegistryTrust,
    *,
    version_store: MonotonicVersionStore | None = None,
    dry_run: bool = False,
) -> tuple[dict[str, HostPublicRecord], dict[str, str], bool, int | None]:
    records, digests = _read_records(registry_dir)
    path = trust.path(registry_dir)
    if trust.is_pinned or path.exists():
        root = trust.root(records)
        if not path.is_file():
            raise SignatureError("Missing signed registry manifest")
        manifest = _verify_control(_json_object(path.read_bytes()), "registry-v1", root)
        manifest_version = manifest.get("manifest_version")
        if type(manifest_version) is not int or manifest_version < 1:
            raise SignatureError("Registry manifest missing valid monotonic manifest_version")
        if manifest.get("hosts") != digests:
            raise SignatureError("Registry contents do not match signed manifest")
        if version_store is not None:
            key = _manifest_version_key(root)
            if dry_run:
                version_store.check_manifest(key, manifest_version)
            else:
                version_store.record_manifest(key, manifest_version)
        return records, digests, True, manifest_version
    return records, digests, False, None


def describe_registry_changes(
    directory: Path, trust: RegistryTrust
) -> dict[str, Any]:
    """Compare current host records against the existing signed manifest (if present)."""
    records, digests = _read_records(directory)
    path = trust.path(directory)
    prev_hosts: dict[str, str] = {}
    prev_version: int | None = None
    is_initial = True
    if path.is_file():
        root = trust.root(records)
        existing = _verify_control(_json_object(path.read_bytes()), "registry-v1", root)
        prev_hosts = dict(existing.get("hosts") or {})
        raw_v = existing.get("manifest_version")
        prev_version = raw_v if type(raw_v) is int else None
        is_initial = False

    added: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    unchanged: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []

    for host_id in sorted(records):
        rec = records[host_id]
        summary = {
            "host_id": rec.host_id,
            "ed25519_fp": rec.ed25519_fp,
            "roles": list(rec.roles),
        }
        if host_id not in prev_hosts:
            added.append(summary)
        elif prev_hosts[host_id] != digests[host_id]:
            changed.append(summary)
        else:
            unchanged.append(summary)

    for host_id in sorted(prev_hosts):
        if host_id not in records:
            removed.append({"host_id": host_id})

    return {
        "is_initial": is_initial,
        "prev_version": prev_version,
        "added": added,
        "changed": changed,
        "removed": removed,
        "unchanged": unchanged,
    }


def _write_manifest(
    directory: Path,
    trust: RegistryTrust,
    identity: HostIdentity,
    root: HostPublicRecord,
    digests: dict[str, str],
    *,
    manifest_version: int | None = None,
) -> dict:
    if identity.host_id != root.host_id or identity.ed25519_pub != root.ed25519_pub:
        raise AuthorizationError("Only the pinned CA can sign the registry")
    path = trust.path(directory)
    if path.resolve().parent == directory.resolve():
        raise FleetSecretsError("Keep the manifest outside the host directory")
    existing_version: int | None = None
    if path.is_file():
        existing = _verify_control(_json_object(path.read_bytes()), "registry-v1", root)
        prev_version = existing.get("manifest_version", 0)
        if type(prev_version) is not int or prev_version < 0:
            raise SignatureError("Existing registry manifest has invalid manifest_version")
        existing_version = prev_version

    if manifest_version is not None:
        if type(manifest_version) is not int or manifest_version < 1 or manifest_version > MAX_VERSION:
            raise FleetSecretsError(f"manifest_version must be an integer in 1..{MAX_VERSION}")
        if existing_version is not None and manifest_version <= existing_version:
            raise FleetSecretsError(
                f"Requested --version {manifest_version} must be greater than existing "
                f"manifest_version {existing_version}"
            )
        next_version = manifest_version
    elif existing_version is not None:
        if existing_version >= MAX_VERSION:
            raise FleetSecretsError(f"manifest_version reached maximum bound ({MAX_VERSION})")
        next_version = existing_version + 1
    else:
        next_version = 1
    signed = _signed(
        {
            "kind": "registry-v1",
            "from_host": root.host_id,
            "manifest_version": next_version,
            "hosts": digests,
        },
        identity,
    )
    _verify_control(signed, "registry-v1", root)
    path.write_bytes(_canonical_json_bytes(signed) + b"\n")
    return {"manifest": str(path), "hosts": len(digests), "manifest_version": next_version}


def sign_registry(
    directory: Path,
    trust: RegistryTrust,
    identity: HostIdentity,
    *,
    version: int | None = None,
) -> dict:
    records, digests = _read_records(directory)
    return _write_manifest(
        directory,
        trust,
        identity,
        trust.root(records),
        digests,
        manifest_version=version,
    )


def _box(payload: bytes, recipient: HostPublicRecord, header: dict) -> dict:
    _, _, _, _, _, private, public, aes, _ = _import_crypto()
    ephemeral = private.generate()
    eph = ephemeral.public_key().public_bytes_raw()
    target = recipient.x25519_pub_bytes
    shared = ephemeral.exchange(public.from_public_bytes(target))
    kek = _derive_kek(shared, eph, target, header["kind"], recipient.host_id)
    nonce = os.urandom(NONCE_BYTES)
    aad = {**header, "to_host": recipient.host_id, "ephemeral": _b64url_encode(eph)}
    encrypted = aes(kek).encrypt(nonce, payload, _canonical_json_bytes(aad))
    return {**aad, "box": _b64url_encode(nonce + encrypted)}


def _unbox(envelope: dict, identity: HostIdentity, kind: str) -> bytes:
    _, _, _, _, _, private, public, aes, _ = _import_crypto()
    from cryptography.exceptions import InvalidTag

    if envelope.get("kind") != kind or envelope.get("to_host") != identity.host_id:
        raise AuthorizationError("Wrong envelope type or recipient")
    aad = dict(envelope)
    boxed = _b64url_decode(aad.pop("box", None))
    eph = _b64url_decode(aad.get("ephemeral"))
    try:
        shared = private.from_private_bytes(identity.x25519_priv_bytes).exchange(
            public.from_public_bytes(eph)
        )
        kek = _derive_kek(shared, eph, identity.public_record().x25519_pub_bytes,
                          kind, identity.host_id)
        return aes(kek).decrypt(boxed[:NONCE_BYTES], boxed[NONCE_BYTES:], _canonical_json_bytes(aad))
    except (InvalidTag, ValueError) as exc:
        raise FleetSecretsError("Invalid encrypted envelope") from exc


def register_request(identity: HostIdentity, root: HostPublicRecord) -> dict:
    proof = _signed({"kind": "registration-v1", "from_host": identity.host_id,
                     "record": identity.public_record().to_dict()}, identity)
    return _box(_canonical_json_bytes(proof), root, {"kind": "request-v1"})


def approve_host(directory: Path, trust: RegistryTrust, identity: HostIdentity,
                 request: dict, host_id: str, fingerprint: str, roles: str | None = None) -> dict:
    records, digests, _, prev_version = _load_registry_snapshot(directory, trust)
    root = trust.root(records)
    if identity.host_id != root.host_id or identity.ed25519_pub != root.ed25519_pub:
        raise AuthorizationError("Only the pinned CA can approve hosts")
    proof = _json_object(_unbox(request, identity, "request-v1"))
    record = HostPublicRecord.from_dict(proof.get("record"))
    _verify_control(proof, "registration-v1", record)
    if record.host_id != host_id or record.ed25519_fp != fingerprint or host_id in records:
        raise AuthorizationError("Unexpected or already registered host")
    # Roles are assigned by the CA, never by an unauthenticated applicant.
    record = dataclasses.replace(record, roles=tuple(normalize_roles(roles)))
    path = directory / f"{host_id}.json"
    with path.open("x", encoding="utf-8") as stream:
        json.dump(record.to_dict(), stream, indent=2, sort_keys=True)
        stream.write("\n")
    digests[host_id] = hashlib.sha256(_canonical_json_bytes(record.to_dict())).hexdigest()
    return _write_manifest(
        directory,
        trust,
        identity,
        root,
        digests,
        manifest_version=(prev_version or 0) + 1,
    )


MAX_SESSION_TTL = 86400


class Sessions:
    """One local identity and its authenticated, persistent two-way sessions."""

    def __init__(self, identity: HostIdentity, directory: Path, trust: RegistryTrust,
                 state_dir: Path | None = None):
        self.registry = load_registry(directory, trust)
        trust.root(self.registry)
        self.identity = identity
        self.local = identity.host_id
        local = self.registry.get(self.local)
        if not local or (local.ed25519_pub, local.x25519_pub) != (
            identity.ed25519_pub, identity.x25519_pub
        ):
            raise AuthorizationError("Local identity does not match signed registry")
        folder = (state_dir or default_state_dir()) / "sessions"
        harden_dir_acl(folder)
        self.path = folder / "cache.sqlite3"
        self.path.touch(mode=0o600, exist_ok=True)
        harden_file_acl(self.path)
        self.dpapi = WindowsDpapiKeyStore(folder) if detect_platform() in ("windows", "wsl") else None

    @contextlib.contextmanager
    def _transaction(self):
        # Serialize across CLI processes; release no output before commit.
        with contextlib.closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA secure_delete = ON")
            db.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, "
                       "peer TEXT, binding TEXT, expires INTEGER, secret TEXT, sent INTEGER, received INTEGER)")
            db.execute("DELETE FROM sessions WHERE expires <= ?", (int(time.time()),))
            db.commit()
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _binding(self, peer: str) -> str:
        if not isinstance(peer, str) or peer == self.local or peer not in self.registry:
            raise AuthorizationError("Expected a distinct registered peer")
        return hashlib.sha256(_canonical_json_bytes([
            (host, self.registry[host].ed25519_pub, self.registry[host].x25519_pub)
            for host in (self.local, peer)
        ])).hexdigest()

    def _cache(self, header: dict, peer: str, key: bytes) -> str:
        sid = header.get("session_id")
        start, expiry = header.get("issued"), header.get("expires")
        if not isinstance(sid, str) or not re.fullmatch("[0-9a-f]{32}", sid) or len(key) != KEY_BYTES:
            raise FleetSecretsError("Invalid session ID or key")
        if type(start) is not int or type(expiry) is not int or not 0 < expiry - start <= MAX_SESSION_TTL:
            raise FleetSecretsError("Invalid session lifetime")
        secret = _b64url_encode(key)
        if self.dpapi:
            secret = self.dpapi.protect(secret)
        with self._transaction() as db:
            if not start <= time.time() < expiry:
                raise FleetSecretsError("Expired or not yet valid session")
            if db.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
                raise FleetSecretsError("Replayed session exchange")
            db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, 0, 0)",
                       (sid, peer, self._binding(peer), expiry, secret))
        return sid

    def session_init(self, peer: str, ttl: int = 3600) -> dict:
        self._binding(peer)
        if type(ttl) is not int or not 0 < ttl <= MAX_SESSION_TTL:
            raise FleetSecretsError(f"TTL must be 1..{MAX_SESSION_TTL} seconds")
        now = int(time.time())
        header = {"kind": "exchange-v1", "session_id": os.urandom(16).hex(),
                  "from_host": self.local, "issued": now, "expires": now + ttl}
        key = os.urandom(KEY_BYTES)
        exchange = _signed(_box(key, self.registry[peer], header), self.identity)
        self._cache(header, peer, key)
        return exchange

    def session_accept(self, exchange: dict) -> str:
        peer = exchange.get("from_host")
        self._binding(peer)
        body = _verify_control(exchange, "exchange-v1", self.registry[peer])
        key = _unbox(body, self.identity, "exchange-v1")
        return self._cache(body, peer, key)

    def _lookup(self, db: sqlite3.Connection, sid: str):
        if not isinstance(sid, str):
            raise FleetSecretsError("Expected session ID")
        row = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        if not row or row["binding"] != self._binding(row["peer"]):
            raise AuthorizationError("Unknown, rotated or expired session")
        secret = self.dpapi.unprotect(row["secret"]) if self.dpapi else row["secret"]
        if time.time() >= row["expires"]:
            raise AuthorizationError("Expired session")
        *_, aes, _ = _import_crypto()
        return row, aes(_b64url_decode(secret))

    def session_seal(self, session_id: str, payload: bytes) -> dict:
        with self._transaction() as db:
            row, cipher = self._lookup(db, session_id)
            seq = row["sent"] + 1
            nonce = os.urandom(NONCE_BYTES)
            aad = {"kind": "message-v1", "session_id": session_id, "from_host": self.local,
                   "to_host": row["peer"], "seq": seq, "nonce": _b64url_encode(nonce)}
            ciphertext = cipher.encrypt(nonce, payload, _canonical_json_bytes(aad))
            db.execute("UPDATE sessions SET sent=? WHERE id=?", (seq, session_id))
        return {**aad, "ciphertext": _b64url_encode(ciphertext)}

    def session_open(self, message: dict) -> bytes:
        from cryptography.exceptions import InvalidTag

        aad = dict(message)
        encoded = aad.pop("ciphertext", None)
        ciphertext = _b64url_decode(encoded)
        sid, seq = aad.get("session_id"), aad.get("seq")
        with self._transaction() as db:
            row, cipher = self._lookup(db, sid)
            if (aad.get("kind") != "message-v1" or aad.get("from_host") != row["peer"]
                    or aad.get("to_host") != self.local):
                raise AuthorizationError("Unexpected message type, sender or recipient")
            if type(seq) is not int or seq <= row["received"]:
                raise FleetSecretsError("Replayed or out-of-order message")
            nonce = _b64url_decode(aad.get("nonce"))
            if len(nonce) != NONCE_BYTES or _b64url_encode(ciphertext) != encoded:
                raise FleetSecretsError("Invalid message encoding")
            try:
                plaintext = cipher.decrypt(nonce, ciphertext, _canonical_json_bytes(aad))
            except InvalidTag as exc:
                raise FleetSecretsError("Message authentication failed") from exc
            db.execute("UPDATE sessions SET received=? WHERE id=?", (seq, sid))
        return plaintext


def resolve_recipients(
    registry: dict[str, HostPublicRecord],
    *,
    roles: Sequence[str] | str | None = None,
    hosts: Sequence[str] | str | None = None,
) -> list[HostPublicRecord]:
    role_set = set(normalize_roles(roles))
    host_list: list[str] = []
    if isinstance(hosts, str):
        host_list = [validate_host_id(h) for h in hosts.split(",") if h.strip()]
    elif hosts:
        for item in hosts:
            for h in str(item).split(","):
                if h.strip():
                    host_list.append(validate_host_id(h))

    if not role_set and not host_list:
        raise FleetSecretsError("Specify at least one recipient via --roles or --hosts")

    selected: dict[str, HostPublicRecord] = {}
    for h_id in host_list:
        if h_id not in registry:
            raise FleetSecretsError(f"Unknown recipient host_id in registry: {h_id}")
        selected[h_id] = registry[h_id]

    if role_set:
        for h_id, rec in registry.items():
            if role_set.intersection(rec.roles):
                selected[h_id] = rec

    if not selected:
        raise FleetSecretsError(
            f"No hosts in registry matched roles={sorted(role_set)} hosts={host_list}"
        )
    return [selected[k] for k in sorted(selected)]


# ---------------------------------------------------------------------------
# Bundle encryption, signing, verification, and decryption
# ---------------------------------------------------------------------------


def _derive_kek(
    shared_secret: bytes,
    eph_pub: bytes,
    recipient_pub: bytes,
    secret_name: str,
    recipient_host_id: str,
) -> bytes:
    _, hashes, _, _, _, _, _, _, HKDF = _import_crypto()
    info = (
        DEK_WRAP_INFO_PREFIX
        + secret_name.encode("utf-8")
        + b"|"
        + recipient_host_id.encode("utf-8")
    )
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=KEY_BYTES,
        salt=eph_pub + recipient_pub,
        info=info,
    )
    return hkdf.derive(shared_secret)


def _sign_bundle_dict(
    unsigned_bundle: dict[str, Any],
    identity: HostIdentity,
    *,
    bundle_version: int | None = None,
) -> dict[str, Any]:
    _, _, _, Ed25519PrivateKey, _, _, _, _, _ = _import_crypto()
    signer_priv = Ed25519PrivateKey.from_private_bytes(identity.ed25519_priv_bytes)
    payload_to_sign = dict(unsigned_bundle)
    payload_to_sign.pop("signature", None)
    payload_to_sign["v"] = SCHEMA_VERSION
    version = (
        bundle_version
        if bundle_version is not None
        else payload_to_sign.get("bundle_version", 1)
    )
    if type(version) is not int or version < 1:
        raise FleetSecretsError("bundle_version must be a positive integer")
    payload_to_sign["bundle_version"] = version
    payload_to_sign["signer_host_id"] = identity.host_id
    payload_to_sign["signer_ed25519_fp"] = identity.public_record().ed25519_fp
    payload_to_sign["updated_at"] = _utc_now_iso()
    sig = signer_priv.sign(BUNDLE_SIG_DOMAIN + _canonical_json_bytes(payload_to_sign))
    signed = dict(payload_to_sign)
    signed["signature"] = _b64url_encode(sig)
    return signed


def verify_entry_signature(
    secret_name: str,
    entry: dict[str, Any],
    registry: dict[str, HostPublicRecord],
    *,
    signed_registry: bool = False,
) -> HostPublicRecord:
    """Verify per-entry Ed25519 signature, monotonic entry_version, and signer role policy."""
    if not isinstance(entry, dict) or entry.get("v") != SCHEMA_VERSION:
        raise SignatureError(f"Invalid or unsupported secret entry schema for {secret_name!r}")
    if entry.get("name") != secret_name:
        raise SignatureError(f"Secret entry name mismatch for {secret_name!r}")
    entry_version = entry.get("entry_version")
    if type(entry_version) is not int or entry_version < 1 or entry_version > MAX_VERSION:
        raise SignatureError(
            f"Secret entry {secret_name!r} has invalid monotonic entry_version "
            f"(must be 1..{MAX_VERSION})"
        )

    sealed_by = entry.get("sealed_by")
    sealed_fp = entry.get("sealed_by_ed25519_fp")
    sealed_at = entry.get("sealed_at")
    sig_b64 = entry.get("signature")
    if not isinstance(sealed_by, str) or not sealed_by:
        raise SignatureError(f"Secret entry {secret_name!r} missing sealed_by")
    if not isinstance(sealed_fp, str) or not FP_HEX_RE.fullmatch(sealed_fp):
        raise SignatureError(
            f"Secret entry {secret_name!r} missing or invalid sealed_by_ed25519_fp"
        )
    if not isinstance(sealed_at, str) or not sealed_at.strip():
        raise SignatureError(f"Secret entry {secret_name!r} missing sealed_at")
    if not isinstance(sig_b64, str) or not sig_b64:
        raise SignatureError(f"Secret entry {secret_name!r} missing per-entry signature")

    if sealed_by not in registry:
        raise SignatureError(
            f"Unknown entry signer {sealed_by!r} for {secret_name!r} (not in host registry)"
        )
    signer_rec = registry[sealed_by]
    if not hmac.compare_digest(signer_rec.ed25519_fp, sealed_fp):
        raise SignatureError(
            f"Entry signer fingerprint mismatch for {sealed_by!r} on {secret_name!r}"
        )

    try:
        sig_bytes = _b64url_decode(sig_b64, label=f"entry signature for {secret_name}")
    except FleetSecretsError as exc:
        raise SignatureError(str(exc)) from exc
    if len(sig_bytes) != SIG_BYTES:
        raise SignatureError(f"Invalid Ed25519 entry signature length for {secret_name!r}")

    unsigned = dict(entry)
    unsigned.pop("signature", None)
    (
        InvalidSignature,
        _,
        _,
        _,
        Ed25519PublicKey,
        _,
        _,
        _,
        _,
    ) = _import_crypto()
    pub = Ed25519PublicKey.from_public_bytes(signer_rec.ed25519_pub_bytes)
    try:
        pub.verify(sig_bytes, ENTRY_SIG_DOMAIN + _canonical_json_bytes(unsigned))
    except InvalidSignature as exc:
        raise SignatureError(
            f"Entry Ed25519 signature verification failed for {secret_name!r} (signer {sealed_by!r})"
        ) from exc

    if entry.get("deleted") is True:
        validate_target_secret_name(secret_name)
        if not _is_privileged_signer(signer_rec):
            raise SignatureError(
                f"Tombstone for {secret_name!r} signed by non-sealer {sealed_by!r} is rejected; "
                "requires role 'sealer' or 'admin'"
            )
        return signer_rec

    authorize_secret_signer(
        secret_name, signer_rec, signed_registry=signed_registry, error_cls=SignatureError
    )
    return signer_rec


def _verify_outer_bundle_signature(
    bundle: dict[str, Any],
    registry: dict[str, HostPublicRecord],
    *,
    signed_registry: bool = False,
    require_bundle_version: bool = True,
) -> HostPublicRecord:
    """Verify only the outer bundle Ed25519 signature (used directly and for legacy upgrades)."""
    if not isinstance(bundle, dict) or bundle.get("v") != SCHEMA_VERSION:
        raise SignatureError("Invalid or unsupported bundle schema")
    if require_bundle_version:
        bundle_version = bundle.get("bundle_version")
        if type(bundle_version) is not int or bundle_version < 1 or bundle_version > MAX_VERSION:
            raise SignatureError(
                f"Bundle has invalid monotonic bundle_version (must be 1..{MAX_VERSION})"
            )
    signer_id = bundle.get("signer_host_id")
    signer_fp = bundle.get("signer_ed25519_fp")
    sig_b64 = bundle.get("signature")
    if not isinstance(signer_id, str) or not signer_id:
        raise SignatureError("Bundle missing signer_host_id")
    if not isinstance(signer_fp, str) or not FP_HEX_RE.fullmatch(signer_fp):
        raise SignatureError("Bundle missing or invalid signer_ed25519_fp")
    if not isinstance(sig_b64, str) or not sig_b64:
        raise SignatureError("Bundle missing signature")

    if signer_id not in registry:
        raise SignatureError(f"Unknown bundle signer {signer_id!r} (not in host registry)")
    signer_rec = registry[signer_id]
    if not hmac.compare_digest(signer_rec.ed25519_fp, signer_fp):
        raise SignatureError(
            f"Bundle signer fingerprint mismatch for {signer_id!r}"
        )
    if not _is_privileged_signer(signer_rec):
        raise SignatureError(
            f"Bundle signer {signer_id!r} (roles={list(signer_rec.roles)}) is not authorized "
            "to sign outer secret bundles; requires role 'sealer' or 'admin'"
        )

    try:
        sig_bytes = _b64url_decode(sig_b64, label="bundle signature")
    except FleetSecretsError as exc:
        raise SignatureError(str(exc)) from exc
    if len(sig_bytes) != SIG_BYTES:
        raise SignatureError("Invalid Ed25519 signature length")

    unsigned = dict(bundle)
    unsigned.pop("signature", None)
    (
        InvalidSignature,
        _,
        _,
        _,
        Ed25519PublicKey,
        _,
        _,
        _,
        _,
    ) = _import_crypto()
    pub = Ed25519PublicKey.from_public_bytes(signer_rec.ed25519_pub_bytes)
    try:
        pub.verify(sig_bytes, BUNDLE_SIG_DOMAIN + _canonical_json_bytes(unsigned))
    except InvalidSignature as exc:
        raise SignatureError(
            f"Bundle Ed25519 signature verification failed for signer {signer_id!r}"
        ) from exc
    return signer_rec


def verify_bundle_signature(
    bundle: dict[str, Any],
    registry: dict[str, HostPublicRecord],
    *,
    signed_registry: bool = False,
) -> HostPublicRecord:
    """Verify the bundle Ed25519 signature, monotonic version, and all per-entry signatures."""
    signer_rec = _verify_outer_bundle_signature(
        bundle, registry, signed_registry=signed_registry, require_bundle_version=True
    )
    secrets_map = bundle.get("secrets")
    if not isinstance(secrets_map, dict):
        raise SignatureError("Bundle contains no valid secrets map")
    for secret_name, entry in secrets_map.items():
        if not isinstance(secret_name, str):
            raise SignatureError("Bundle secret name must be a string")
        verify_entry_signature(
            secret_name, entry, registry, signed_registry=signed_registry
        )
    return signer_rec


def _sign_entry_dict(unsigned_entry: dict[str, Any], sealer: HostIdentity) -> dict[str, Any]:
    _, _, _, Ed25519PrivateKey, *_ = _import_crypto()
    signer_priv = Ed25519PrivateKey.from_private_bytes(sealer.ed25519_priv_bytes)
    entry_sig = signer_priv.sign(ENTRY_SIG_DOMAIN + _canonical_json_bytes(unsigned_entry))
    signed_entry = dict(unsigned_entry)
    signed_entry["signature"] = _b64url_encode(entry_sig)
    return signed_entry


def seal_tombstone_entry(
    secret_name: str,
    sealer: HostIdentity,
    *,
    entry_version: int,
) -> dict[str, Any]:
    """Create a sealer/admin-signed tombstone entry to cleanly remove a secret and clear ownership."""
    name = validate_target_secret_name(secret_name)
    if type(entry_version) is not int or entry_version < 1 or entry_version > MAX_VERSION:
        raise FleetSecretsError(f"entry_version must be an integer in 1..{MAX_VERSION}")
    unsigned_entry: dict[str, Any] = {
        "v": SCHEMA_VERSION,
        "name": name,
        "deleted": True,
        "entry_version": entry_version,
        "sealed_at": _utc_now_iso(),
        "sealed_by": sealer.host_id,
        "sealed_by_ed25519_fp": sealer.public_record().ed25519_fp,
    }
    return _sign_entry_dict(unsigned_entry, sealer)


def seal_secret_entry(
    secret_name: str,
    secret_value: str,
    recipients: Sequence[HostPublicRecord],
    sealer: HostIdentity,
    *,
    entry_version: int = 1,
) -> dict[str, Any]:
    """Encrypt and Ed25519-sign one secret entry for ``recipients``."""
    name = validate_target_secret_name(secret_name)
    if not isinstance(secret_value, str) or not secret_value:
        raise FleetSecretsError(f"Secret value for {name} must be non-empty")
    if not recipients:
        raise FleetSecretsError("At least one recipient is required to seal a secret")
    if type(entry_version) is not int or entry_version < 1 or entry_version > MAX_VERSION:
        raise FleetSecretsError(f"entry_version must be an integer in 1..{MAX_VERSION}")

    (
        _,
        _,
        serialization,
        _,
        _,
        X25519PrivateKey,
        X25519PublicKey,
        AESGCM,
        _,
    ) = _import_crypto()

    dek = os.urandom(KEY_BYTES)
    nonce = os.urandom(NONCE_BYTES)
    aad = f"{SECRET_AAD_PREFIX}{name}|{sealer.host_id}".encode("utf-8")
    ciphertext = AESGCM(dek).encrypt(nonce, secret_value.encode("utf-8"), aad)

    wrapped_recipients: dict[str, dict[str, str]] = {}
    for rec in recipients:
        eph_priv = X25519PrivateKey.generate()
        eph_pub = eph_priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        rec_pub_raw = rec.x25519_pub_bytes
        rec_pub = X25519PublicKey.from_public_bytes(rec_pub_raw)
        shared = eph_priv.exchange(rec_pub)
        kek = _derive_kek(shared, eph_pub, rec_pub_raw, name, rec.host_id)
        wrap_nonce = os.urandom(NONCE_BYTES)
        wrap_aad = (
            WRAP_AAD_PREFIX
            + name.encode("utf-8")
            + b"|"
            + rec.host_id.encode("utf-8")
            + b"|"
            + eph_pub
            + b"|"
            + rec_pub_raw
        )
        wrapped_dek = AESGCM(kek).encrypt(wrap_nonce, dek, wrap_aad)
        wrapped_recipients[rec.host_id] = {
            "epk": _b64url_encode(eph_pub),
            "fp": rec.x25519_fp,
            "nonce": _b64url_encode(wrap_nonce),
            "wrapped_dek": _b64url_encode(wrapped_dek),
        }

    unsigned_entry: dict[str, Any] = {
        "v": SCHEMA_VERSION,
        "name": name,
        "entry_version": entry_version,
        "algorithm": "AES-256-GCM",
        "nonce": _b64url_encode(nonce),
        "ciphertext": _b64url_encode(ciphertext),
        "sealed_at": _utc_now_iso(),
        "sealed_by": sealer.host_id,
        "sealed_by_ed25519_fp": sealer.public_record().ed25519_fp,
        "recipients": wrapped_recipients,
    }
    return _sign_entry_dict(unsigned_entry, sealer)


def unseal_secret_from_bundle(
    bundle: dict[str, Any],
    secret_name: str,
    identity: HostIdentity,
    registry: dict[str, HostPublicRecord],
    *,
    verify_signature: bool = True,
    signed_registry: bool = False,
) -> str:
    """Verify bundle & per-entry signatures and decrypt ``secret_name`` for ``identity``."""
    secret_name = validate_secret_name(secret_name)
    if verify_signature:
        verify_bundle_signature(bundle, registry, signed_registry=signed_registry)

    secrets_map = bundle.get("secrets")
    if not isinstance(secrets_map, dict) or secret_name not in secrets_map:
        raise FleetSecretsError(f"Secret {secret_name!r} not found in bundle")

    entry = secrets_map[secret_name]
    if not isinstance(entry, dict) or entry.get("v") != SCHEMA_VERSION:
        raise FleetSecretsError(f"Invalid secret entry schema for {secret_name!r}")
    if entry.get("name") != secret_name:
        raise FleetSecretsError(f"Secret entry name mismatch for {secret_name!r}")

    recipients = entry.get("recipients")
    if not isinstance(recipients, dict) or identity.host_id not in recipients:
        raise AuthorizationError(
            f"Host {identity.host_id!r} is not an authorized recipient for {secret_name!r}"
        )

    wrap = recipients[identity.host_id]
    local_pub_raw = identity.public_record().x25519_pub_bytes
    local_fp = key_fingerprint(local_pub_raw)
    if not hmac.compare_digest(str(wrap.get("fp", "")), local_fp):
        raise FleetSecretsError(
            f"Recipient X25519 fingerprint mismatch for host {identity.host_id!r}"
        )

    eph_pub = _b64url_decode(str(wrap.get("epk", "")), label="recipient epk")
    wrap_nonce = _b64url_decode(str(wrap.get("nonce", "")), label="recipient wrap nonce")
    wrapped_dek = _b64url_decode(str(wrap.get("wrapped_dek", "")), label="wrapped_dek")
    nonce = _b64url_decode(str(entry.get("nonce", "")), label="secret nonce")
    ciphertext = _b64url_decode(str(entry.get("ciphertext", "")), label="secret ciphertext")

    (
        _,
        _,
        _,
        _,
        _,
        X25519PrivateKey,
        X25519PublicKey,
        AESGCM,
        _,
    ) = _import_crypto()

    priv = X25519PrivateKey.from_private_bytes(identity.x25519_priv_bytes)
    try:
        eph_pub_obj = X25519PublicKey.from_public_bytes(eph_pub)
        shared = priv.exchange(eph_pub_obj)
    except Exception as exc:
        raise FleetSecretsError(f"X25519 key agreement failed for {secret_name!r}") from exc

    kek = _derive_kek(shared, eph_pub, local_pub_raw, secret_name, identity.host_id)
    wrap_aad = (
        WRAP_AAD_PREFIX
        + secret_name.encode("utf-8")
        + b"|"
        + identity.host_id.encode("utf-8")
        + b"|"
        + eph_pub
        + b"|"
        + local_pub_raw
    )
    try:
        dek = AESGCM(kek).decrypt(wrap_nonce, wrapped_dek, wrap_aad)
    except Exception as exc:
        raise FleetSecretsError(
            f"Failed to unwrap DEK for {secret_name!r} (tampered or wrong key)"
        ) from exc

    sealed_by = str(entry.get("sealed_by", ""))
    aad = f"{SECRET_AAD_PREFIX}{secret_name}|{sealed_by}".encode("utf-8")
    try:
        plaintext = AESGCM(dek).decrypt(nonce, ciphertext, aad)
    except Exception as exc:
        raise FleetSecretsError(
            f"Failed to decrypt {secret_name!r} (tampered ciphertext or AAD)"
        ) from exc

    return plaintext.decode("utf-8")


def load_bundle(bundle_path: Path) -> dict[str, Any]:
    if not bundle_path.is_file():
        raise FleetSecretsError(f"Bundle file not found: {bundle_path}")
    try:
        data = json.loads(bundle_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise FleetSecretsError(f"Failed to parse bundle JSON: {bundle_path}") from exc
    if not isinstance(data, dict):
        raise FleetSecretsError("Bundle root must be a JSON object")
    return data


def save_bundle(bundle_path: Path, bundle: dict[str, Any]) -> None:
    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    bundle_path.write_text(
        json.dumps(bundle, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Sender verification helpers (importable Python API + CLI)
# ---------------------------------------------------------------------------


def sign_payload(
    payload: bytes,
    identity: HostIdentity,
    *,
    context: str = "fleet-msg-v1",
) -> dict[str, Any]:
    """Sign arbitrary payload bytes using ``identity``'s Ed25519 private key."""
    if not isinstance(payload, (bytes, bytearray)):
        raise FleetSecretsError("payload must be bytes")
    _, _, _, Ed25519PrivateKey, _, _, _, _, _ = _import_crypto()
    priv = Ed25519PrivateKey.from_private_bytes(identity.ed25519_priv_bytes)
    header = {
        "v": SCHEMA_VERSION,
        "context": context,
        "host_id": identity.host_id,
        "ed25519_fp": identity.public_record().ed25519_fp,
        "signed_at": _utc_now_iso(),
        "payload_sha256": hashlib.sha256(bytes(payload)).hexdigest(),
    }
    sig = priv.sign(PAYLOAD_SIG_DOMAIN + _canonical_json_bytes(header))
    result = dict(header)
    result["signature"] = _b64url_encode(sig)
    return result


def verify_payload(
    payload: bytes,
    signature_obj: dict[str, Any],
    registry: dict[str, HostPublicRecord],
    *,
    expected_context: str = "fleet-msg-v1",
    required_roles: Sequence[str] | None = None,
) -> HostPublicRecord:
    """Verify a signed payload against the host public-key registry."""
    if not isinstance(payload, (bytes, bytearray)):
        raise SignatureError("payload must be bytes")
    if not isinstance(signature_obj, dict) or signature_obj.get("v") != SCHEMA_VERSION:
        raise SignatureError("Invalid signature envelope schema")
    if signature_obj.get("context") != expected_context:
        raise SignatureError(
            f"Signature context mismatch: expected {expected_context!r}, "
            f"got {signature_obj.get('context')!r}"
        )

    host_id = signature_obj.get("host_id")
    ed_fp = signature_obj.get("ed25519_fp")
    payload_hash = signature_obj.get("payload_sha256")
    sig_b64 = signature_obj.get("signature")
    if not isinstance(host_id, str) or host_id not in registry:
        raise SignatureError(f"Unknown sender host_id {host_id!r}")
    if not isinstance(ed_fp, str) or not FP_HEX_RE.fullmatch(ed_fp):
        raise SignatureError("Invalid ed25519_fp in signature envelope")
    if not isinstance(payload_hash, str):
        raise SignatureError("Missing payload_sha256 in signature envelope")
    if not isinstance(sig_b64, str) or not sig_b64:
        raise SignatureError("Missing signature in signature envelope")

    actual_hash = hashlib.sha256(bytes(payload)).hexdigest()
    if not hmac.compare_digest(actual_hash, payload_hash):
        raise SignatureError("Payload SHA-256 digest does not match signature envelope")

    sender = registry[host_id]
    if not hmac.compare_digest(sender.ed25519_fp, ed_fp):
        raise SignatureError(f"Sender ed25519_fp mismatch for {host_id!r}")

    try:
        sig_bytes = _b64url_decode(sig_b64, label="payload signature")
    except FleetSecretsError as exc:
        raise SignatureError(str(exc)) from exc
    if len(sig_bytes) != SIG_BYTES:
        raise SignatureError("Invalid Ed25519 signature length")

    header = dict(signature_obj)
    header.pop("signature", None)
    (
        InvalidSignature,
        _,
        _,
        _,
        Ed25519PublicKey,
        _,
        _,
        _,
        _,
    ) = _import_crypto()
    pub = Ed25519PublicKey.from_public_bytes(sender.ed25519_pub_bytes)
    try:
        pub.verify(sig_bytes, PAYLOAD_SIG_DOMAIN + _canonical_json_bytes(header))
    except InvalidSignature as exc:
        raise SignatureError(
            f"Ed25519 signature verification failed for sender {host_id!r}"
        ) from exc

    req = set(normalize_roles(required_roles))
    if req and not req.issubset(set(sender.roles)):
        raise SignatureError(
            f"Sender {host_id!r} lacks required role(s): {sorted(req - set(sender.roles))}"
        )
    return sender


# ---------------------------------------------------------------------------
# Local target persistence (Windows User env, POSIX fleet.env, bus key files)
# ---------------------------------------------------------------------------


def _read_windows_user_env(name: str) -> str | None:
    if os.name != "nt":
        return None
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ
        ) as key:
            val, _ = winreg.QueryValueEx(key, name)
            return str(val)
    except FileNotFoundError:
        return None


def _set_windows_user_env(values: dict[str, str], *, delete_keys: Sequence[str] = ()) -> None:
    if os.name != "nt":
        return
    import ctypes
    import winreg

    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE
    ) as key:
        for name, value in values.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        for del_name in delete_keys:
            try:
                winreg.DeleteValue(key, del_name)
            except FileNotFoundError:
                pass

    HWND_BROADCAST = 0xFFFF
    WM_SETTINGCHANGE = 0x001A
    SMTO_ABORTIFHUNG = 0x0002
    result = ctypes.c_size_t(0)
    ctypes.windll.user32.SendMessageTimeoutW(
        HWND_BROADCAST,
        WM_SETTINGCHANGE,
        0,
        "Environment",
        SMTO_ABORTIFHUNG,
        5000,
        ctypes.byref(result),
    )


def _read_posix_env_file(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        try:
            parsed = shlex.split(v)
            val = parsed[0] if len(parsed) == 1 else v
        except ValueError:
            val = v
        values[k] = val
    return values


def _validate_env_secret_value(name: str, value: str) -> str:
    cleaned = value.strip()
    if "\n" in cleaned or "\r" in cleaned or "\x00" in cleaned:
        raise FleetSecretsError(
            f"Multi-line or NUL-containing values are not supported for env-var target {name!r}"
        )
    return cleaned


def _write_posix_env_file(env_path: Path, values: dict[str, str]) -> None:
    lines = ["# Managed by tools/fleet_secrets/fleet_secrets.py — do not commit."]
    for key in sorted(values):
        valid_key = validate_target_secret_name(key)
        valid_val = _validate_env_secret_value(valid_key, values[key])
        lines.append(f"export {valid_key}={shlex.quote(valid_val)}")
    write_protected_file(env_path, "\n".join(lines) + "\n")


class LocalTargetApplier:
    """Reads and writes synced fleet secrets to platform-appropriate local targets."""

    def __init__(
        self,
        *,
        bus_dir: Path | None = None,
        platform_name: str | None = None,
        env_reader: Callable[[str], str | None] | None = None,
        env_writer: Callable[[dict[str, str], Sequence[str]], None] | None = None,
        respect_existing_key_file_env: bool = True,
    ) -> None:
        self.bus_dir = bus_dir or default_bus_dir()
        self.platform_name = platform_name or detect_platform()
        self._env_reader = env_reader
        self._env_writer = env_writer
        self._respect_existing_key_file_env = respect_existing_key_file_env
        self.env_file = self.bus_dir / FLEET_ENV_FILENAME

    def _get_persisted_env(self, name: str) -> str | None:
        if self._env_reader is not None:
            return self._env_reader(name)
        if self.platform_name == "windows" and os.name == "nt":
            return _read_windows_user_env(name)
        return _read_posix_env_file(self.env_file).get(name)

    def _set_persisted_env(
        self, updates: dict[str, str], *, delete_keys: Sequence[str] = ()
    ) -> None:
        if self._env_writer is not None:
            self._env_writer(updates, delete_keys)
            return
        if self.platform_name == "windows" and os.name == "nt":
            _set_windows_user_env(updates, delete_keys=delete_keys)
            return
        current = _read_posix_env_file(self.env_file)
        for key in delete_keys:
            current.pop(key, None)
        current.update(updates)
        _write_posix_env_file(self.env_file, current)

    def resolve_bus_key_path(self) -> Path:
        if self._respect_existing_key_file_env:
            existing = (
                self._get_persisted_env("AGENT_BUS_KEY_FILE")
                or os.environ.get("AGENT_BUS_KEY_FILE")
                or ""
            ).strip()
            if existing:
                return Path(existing)
        return self.bus_dir / BUS_KEY_FILENAME

    def apply_secret(
        self, name: str, value: str, *, dry_run: bool = False
    ) -> dict[str, str]:
        """Apply one secret to its local target. Returns status metadata (never values)."""
        name = validate_target_secret_name(name)
        cleaned = value.strip()
        if name in ("AGENT_BUS_KEY_FILE", "AGENT_BUS_KEY"):
            key_path = self.resolve_bus_key_path()
            resolved_path_str = str(key_path.resolve())
            current_file = (
                key_path.read_text(encoding="utf-8").strip()
                if key_path.is_file()
                else ""
            )
            current_env = (self._get_persisted_env("AGENT_BUS_KEY_FILE") or "").strip()
            unchanged = hmac.compare_digest(current_file, cleaned) and (
                current_env == resolved_path_str
            )
            if unchanged:
                return {
                    "name": name,
                    "target": f"file:{resolved_path_str}+env:AGENT_BUS_KEY_FILE",
                    "status": "unchanged",
                }
            if dry_run:
                return {
                    "name": name,
                    "target": f"file:{resolved_path_str}+env:AGENT_BUS_KEY_FILE",
                    "status": "would-update",
                }
            write_protected_file(key_path, cleaned + "\n")
            self._set_persisted_env(
                {"AGENT_BUS_KEY_FILE": resolved_path_str},
                delete_keys=("AGENT_BUS_KEY",),
            )
            return {
                "name": name,
                "target": f"file:{resolved_path_str}+env:AGENT_BUS_KEY_FILE",
                "status": "updated",
            }

        if name == "AGENT_BUS_TOKEN":
            cleaned = _validate_env_secret_value(name, cleaned)
            token_path = self.bus_dir / BUS_TOKEN_FILENAME
            current_file = (
                token_path.read_text(encoding="utf-8").strip()
                if token_path.is_file()
                else ""
            )
            current_env = (self._get_persisted_env("AGENT_BUS_TOKEN") or "").strip()
            unchanged = hmac.compare_digest(current_file, cleaned) and hmac.compare_digest(
                current_env, cleaned
            )
            target_desc = f"file:{token_path.resolve()}+env:AGENT_BUS_TOKEN"
            if unchanged:
                return {"name": name, "target": target_desc, "status": "unchanged"}
            if dry_run:
                return {"name": name, "target": target_desc, "status": "would-update"}
            write_protected_file(token_path, cleaned + "\n")
            self._set_persisted_env({"AGENT_BUS_TOKEN": cleaned})
            return {"name": name, "target": target_desc, "status": "updated"}

        # Default: environment-variable target (e.g. AGENT_BUS_WEBHOOK_KEY, AGENT_BUS_API_URL)
        cleaned = _validate_env_secret_value(name, cleaned)
        current_env = (self._get_persisted_env(name) or "").strip()
        target_desc = (
            f"win-user-env:{name}"
            if self.platform_name == "windows"
            else f"env-file:{self.env_file}:{name}"
        )
        if hmac.compare_digest(current_env, cleaned):
            return {"name": name, "target": target_desc, "status": "unchanged"}
        if dry_run:
            return {"name": name, "target": target_desc, "status": "would-update"}
        self._set_persisted_env({name: cleaned})
        return {"name": name, "target": target_desc, "status": "updated"}

    def remove_secret(
        self, name: str, *, dry_run: bool = False
    ) -> dict[str, str]:
        """Remove a tombstoned secret from its local target."""
        name = validate_target_secret_name(name)
        if name in ("AGENT_BUS_KEY_FILE", "AGENT_BUS_KEY"):
            key_path = self.resolve_bus_key_path()
            resolved_path_str = str(key_path.resolve())
            target_desc = f"file:{resolved_path_str}+env:AGENT_BUS_KEY_FILE"
            exists = key_path.is_file() or bool(
                (self._get_persisted_env("AGENT_BUS_KEY_FILE") or "").strip()
            )
            if not exists:
                return {"name": name, "target": target_desc, "status": "unchanged"}
            if dry_run:
                return {"name": name, "target": target_desc, "status": "would-remove"}
            if key_path.is_file():
                key_path.unlink()
            self._set_persisted_env({}, delete_keys=("AGENT_BUS_KEY_FILE", "AGENT_BUS_KEY"))
            return {"name": name, "target": target_desc, "status": "removed"}

        if name == "AGENT_BUS_TOKEN":
            token_path = self.bus_dir / BUS_TOKEN_FILENAME
            target_desc = f"file:{token_path.resolve()}+env:AGENT_BUS_TOKEN"
            exists = token_path.is_file() or bool(
                (self._get_persisted_env("AGENT_BUS_TOKEN") or "").strip()
            )
            if not exists:
                return {"name": name, "target": target_desc, "status": "unchanged"}
            if dry_run:
                return {"name": name, "target": target_desc, "status": "would-remove"}
            if token_path.is_file():
                token_path.unlink()
            self._set_persisted_env({}, delete_keys=("AGENT_BUS_TOKEN",))
            return {"name": name, "target": target_desc, "status": "removed"}

        current_env = (self._get_persisted_env(name) or "").strip()
        target_desc = (
            f"win-user-env:{name}"
            if self.platform_name == "windows"
            else f"env-file:{self.env_file}:{name}"
        )
        if not current_env:
            return {"name": name, "target": target_desc, "status": "unchanged"}
        if dry_run:
            return {"name": name, "target": target_desc, "status": "would-remove"}
        self._set_persisted_env({}, delete_keys=(name,))
        return {"name": name, "target": target_desc, "status": "removed"}

    def check_target(self, name: str) -> tuple[bool, str]:
        """Return (ok, message) verifying local target presence without exposing values."""
        name = validate_target_secret_name(name)
        if name == "AGENT_BUS_KEY_FILE":
            key_path = self.resolve_bus_key_path()
            env_val = (
                self._get_persisted_env("AGENT_BUS_KEY_FILE")
                or os.environ.get("AGENT_BUS_KEY_FILE")
                or ""
            ).strip()
            if not key_path.is_file():
                return (
                    False,
                    f"AGENT_BUS_KEY_FILE target file missing ({key_path}); run --sync",
                )
            content = key_path.read_text(encoding="utf-8").strip()
            if not content:
                return (
                    False,
                    f"AGENT_BUS_KEY_FILE target file is empty ({key_path}); run --sync",
                )
            if not env_val:
                return (
                    False,
                    f"AGENT_BUS_KEY_FILE env var not persisted (file exists at {key_path}); run --sync",
                )
            return True, f"AGENT_BUS_KEY_FILE present ({key_path})"

        persisted = (self._get_persisted_env(name) or "").strip()
        runtime = (os.environ.get(name) or "").strip()
        if persisted:
            return True, f"{name} present in local target"
        if runtime:
            return True, f"{name} present in current process environment"
        return False, f"{name} missing from local target; run --sync"


# ---------------------------------------------------------------------------
# High-level command implementations
# ---------------------------------------------------------------------------


def cmd_init_host(
    *,
    host_id: str | None = None,
    roles: Sequence[str] | str | None = None,
    registry_dir: Path | None = None,
    key_store: PrivateKeyStore | None = None,
    force: bool = False,
) -> dict[str, Any]:
    store = key_store or select_key_store()
    if store.exists() and not force:
        raise FleetSecretsError(
            f"Host identity already exists in {store.location_hint()}; "
            "pass --force to rotate/replace"
        )
    resolved_id = validate_host_id(host_id or socket.gethostname())
    identity = generate_host_identity(resolved_id, roles=roles)
    store.save(identity)
    pub = identity.public_record()

    written_path: str | None = None
    if registry_dir is not None:
        written_path = str(write_registry_record(registry_dir, pub))

    return {
        "host_id": pub.host_id,
        "hostname": pub.hostname,
        "roles": list(pub.roles),
        "x25519_fp": pub.x25519_fp,
        "ed25519_fp": pub.ed25519_fp,
        "key_store": store.location_hint(),
        "registry_file": written_path,
        "public_record": pub.to_dict(),
    }


def _upgrade_legacy_entry(
    secret_name: str,
    entry: dict[str, Any],
    identity: HostIdentity,
    registry: dict[str, HostPublicRecord],
    *,
    signed_registry: bool,
    drop_revoked: bool = False,
) -> dict[str, Any]:
    """Upgrade a legacy bundle entry (missing per-entry signature/entry_version) to v1 signed format."""
    if not isinstance(entry, dict) or entry.get("v") != SCHEMA_VERSION:
        raise FleetSecretsError(f"Invalid legacy entry schema for {secret_name!r}")

    # Already upgraded? Verify and keep verbatim (or tombstone if drop_revoked and retired).
    if "signature" in entry and "entry_version" in entry:
        try:
            verify_entry_signature(
                secret_name, entry, registry, signed_registry=signed_registry
            )
            return entry
        except SignatureError:
            if not drop_revoked:
                raise
            prev_ev = entry.get("entry_version")
            ev = prev_ev + 1 if type(prev_ev) is int and prev_ev >= 1 else 2
            return seal_tombstone_entry(secret_name, identity, entry_version=ev)

    orig_sealed_by = entry.get("sealed_by")
    if orig_sealed_by == identity.host_id:
        upgraded = dict(entry)
        upgraded["entry_version"] = 1
        upgraded["sealed_by_ed25519_fp"] = identity.public_record().ed25519_fp
        upgraded.pop("signature", None)
        return _sign_entry_dict(upgraded, identity)

    # Different original sealer: unwrap using current sealer's key and re-seal for active recipients
    recipients_map = entry.get("recipients")
    if not isinstance(recipients_map, dict) or identity.host_id not in recipients_map:
        if drop_revoked:
            return seal_tombstone_entry(secret_name, identity, entry_version=1)
        raise FleetSecretsError(
            f"Cannot upgrade legacy entry {secret_name!r} sealed by {orig_sealed_by!r}: "
            f"sealer {identity.host_id!r} is not a recipient (pass --drop-revoked to tombstone or reseal explicitly)"
        )
    plaintext = unseal_secret_from_bundle(
        {"v": SCHEMA_VERSION, "secrets": {secret_name: entry}},
        secret_name,
        identity,
        registry,
        verify_signature=False,
        signed_registry=signed_registry,
    )
    active_recipients = [
        registry[hid] for hid in sorted(recipients_map) if hid in registry
    ]
    if not active_recipients:
        return seal_tombstone_entry(secret_name, identity, entry_version=1)
    return seal_secret_entry(
        secret_name, plaintext, active_recipients, identity, entry_version=1
    )


def _next_tombstone_version(entry: Any) -> int:
    """Compute a safe, bounded monotonic tombstone entry_version even for malformed retired entries."""
    prev_ev = entry.get("entry_version") if isinstance(entry, dict) else None
    if type(prev_ev) is int and 1 <= prev_ev < MAX_VERSION:
        return prev_ev + 1
    if type(prev_ev) is int and prev_ev >= MAX_VERSION:
        return MAX_VERSION
    return 2


def cmd_seal(
    *,
    trust: RegistryTrust | None = None,
    secret_name: str | None = None,
    secret_value: str | None = None,
    registry_dir: Path,
    bundle_path: Path,
    roles: Sequence[str] | str | None = None,
    hosts: Sequence[str] | str | None = None,
    key_store: PrivateKeyStore | None = None,
    drop_revoked: bool = False,
    upgrade_legacy: bool = False,
) -> dict[str, Any]:
    store = key_store or select_key_store()
    identity = store.load()
    resolved_trust = trust or _default_registry_trust()
    registry, _, signed_registry, _ = _load_registry_snapshot(registry_dir, resolved_trust)

    if identity.host_id not in registry:
        raise FleetSecretsError(
            f"Sealing host {identity.host_id!r} is not registered in {registry_dir}; "
            "commit its public key record first"
        )
    sealer_rec = registry[identity.host_id]
    if not hmac.compare_digest(sealer_rec.ed25519_pub, identity.ed25519_pub):
        raise FleetSecretsError(
            f"Local Ed25519 key does not match registry record for {identity.host_id!r}"
        )

    if not _is_privileged_signer(sealer_rec):
        raise AuthorizationError(
            f"Host {identity.host_id!r} (roles={list(sealer_rec.roles)}) is not authorized "
            "to sign outer secret bundles; requires role 'sealer' or 'admin'"
        )
    if upgrade_legacy and drop_revoked:
        raise FleetSecretsError(
            "--upgrade-legacy cannot be combined with --drop-revoked; "
            "upgrade a verified sealer-signed legacy bundle first, then run --drop-revoked if needed"
        )

    validated_name: str | None = None
    if secret_name is not None:
        validated_name = validate_target_secret_name(secret_name)
        authorize_secret_signer(
            validated_name,
            sealer_rec,
            signed_registry=signed_registry,
            error_cls=AuthorizationError,
        )
    elif not upgrade_legacy and not drop_revoked:
        raise FleetSecretsError("--seal requires --name <SECRET_NAME>")

    dropped_entries: list[str] = []
    kept_entries: list[str] = []
    upgraded_entries: list[str] = []

    if bundle_path.is_file():
        existing = load_bundle(bundle_path)
        if upgrade_legacy:
            # High A: Unconditionally verify the legacy outer signature against a registered sealer/admin.
            _verify_outer_bundle_signature(
                existing,
                registry,
                signed_registry=signed_registry,
                require_bundle_version=False,
            )
            raw_secrets = existing.get("secrets")
            if not isinstance(raw_secrets, dict):
                raise FleetSecretsError("Legacy bundle contains no valid secrets map")
            secrets_map: dict[str, Any] = {}
            for k, v in raw_secrets.items():
                if validated_name is not None and k == validated_name:
                    secrets_map[k] = v
                    continue
                upgraded = _upgrade_legacy_entry(
                    k,
                    v,
                    identity,
                    registry,
                    signed_registry=signed_registry,
                    drop_revoked=False,
                )
                secrets_map[k] = upgraded
                upgraded_entries.append(k)
            raw_bv = existing.get("bundle_version")
            next_bundle_version = (
                raw_bv + 1 if type(raw_bv) is int and 1 <= raw_bv < MAX_VERSION else 1
            )
        elif drop_revoked:
            try:
                _verify_outer_bundle_signature(
                    existing,
                    registry,
                    signed_registry=signed_registry,
                    require_bundle_version=True,
                )
            except SignatureError as exc:
                raise SignatureError(
                    f"--seal --drop-revoked refused: outer bundle signature verification failed ({exc}). "
                    "Restore the last verified bundle from git history, and rotate/replace any retiring "
                    "sealer as outer signer before removing it from the registry."
                ) from exc
            raw_secrets = existing.get("secrets")
            if not isinstance(raw_secrets, dict):
                raise FleetSecretsError("Bundle contains no valid secrets map")
            raw_bv = existing.get("bundle_version")
            if type(raw_bv) is not int or raw_bv < 1 or raw_bv >= MAX_VERSION:
                raise SignatureError(
                    f"Bundle has invalid or maxed monotonic bundle_version: {raw_bv!r}"
                )
            secrets_map = {}
            for k, v in raw_secrets.items():
                if validated_name is not None and k == validated_name:
                    secrets_map[k] = v
                    continue
                try:
                    verify_entry_signature(
                        k, v, registry, signed_registry=signed_registry
                    )
                    secrets_map[k] = v
                    kept_entries.append(k)
                except SignatureError:
                    secrets_map[k] = seal_tombstone_entry(
                        k, identity, entry_version=_next_tombstone_version(v)
                    )
                    dropped_entries.append(k)
            next_bundle_version = raw_bv + 1
        else:
            verify_bundle_signature(existing, registry, signed_registry=signed_registry)
            secrets_map = dict(existing.get("secrets") or {})
            kept_entries = [k for k in secrets_map if k != validated_name]
            raw_bv = int(existing["bundle_version"])
            if raw_bv >= MAX_VERSION:
                raise FleetSecretsError(f"bundle_version reached maximum bound ({MAX_VERSION})")
            next_bundle_version = raw_bv + 1
    else:
        if upgrade_legacy:
            raise FleetSecretsError(f"Bundle not found for --upgrade-legacy: {bundle_path}")
        secrets_map = {}
        next_bundle_version = 1

    recipients_list: list[str] = []
    sealed_entry_version: int | None = None
    if validated_name is not None:
        if secret_value is None:
            raise FleetSecretsError(f"Secret value for {validated_name} is required")
        recipients = resolve_recipients(registry, roles=roles, hosts=hosts)
        prev_entry = secrets_map.get(validated_name)
        prev_ev = (
            prev_entry.get("entry_version")
            if isinstance(prev_entry, dict)
            and type(prev_entry.get("entry_version")) is int
            and 1 <= prev_entry["entry_version"] <= MAX_VERSION
            else 0
        )
        if prev_ev >= MAX_VERSION:
            raise FleetSecretsError(
                f"entry_version for {validated_name!r} reached maximum bound ({MAX_VERSION})"
            )
        next_ev = prev_ev + 1
        entry = seal_secret_entry(
            validated_name, secret_value, recipients, identity, entry_version=next_ev
        )
        # Preserve untouched entries verbatim (their original signer metadata and per-entry signatures).
        secrets_map[entry["name"]] = entry
        recipients_list = [r.host_id for r in recipients]
        sealed_entry_version = next_ev

    signed_bundle = _sign_bundle_dict(
        {"v": SCHEMA_VERSION, "secrets": secrets_map},
        identity,
        bundle_version=next_bundle_version,
    )
    save_bundle(bundle_path, signed_bundle)

    return {
        "name": validated_name,
        "entry_version": sealed_entry_version,
        "bundle": str(bundle_path),
        "bundle_version": next_bundle_version,
        "signer_host_id": identity.host_id,
        "signer_ed25519_fp": identity.public_record().ed25519_fp,
        "recipients": recipients_list,
        "kept_entries": sorted(kept_entries),
        "dropped_entries": sorted(dropped_entries),
        "upgraded_entries": sorted(upgraded_entries),
        "total_secrets_in_bundle": len(secrets_map),
    }


def cmd_remove_secret(
    *,
    trust: RegistryTrust | None = None,
    secret_name: str,
    registry_dir: Path,
    bundle_path: Path,
    key_store: PrivateKeyStore | None = None,
    drop_revoked: bool = False,
) -> dict[str, Any]:
    """Sealer/admin-only removal of a secret via a signed tombstone with entry_version = prev + 1."""
    store = key_store or select_key_store()
    identity = store.load()
    resolved_trust = trust or _default_registry_trust()
    registry, _, signed_registry, _ = _load_registry_snapshot(registry_dir, resolved_trust)

    if identity.host_id not in registry:
        raise FleetSecretsError(
            f"Host {identity.host_id!r} is not registered in {registry_dir}"
        )
    sealer_rec = registry[identity.host_id]
    if not hmac.compare_digest(sealer_rec.ed25519_pub, identity.ed25519_pub):
        raise FleetSecretsError(
            f"Local Ed25519 key does not match registry record for {identity.host_id!r}"
        )
    if not _is_privileged_signer(sealer_rec):
        raise AuthorizationError(
            f"Host {identity.host_id!r} (roles={list(sealer_rec.roles)}) is not authorized "
            "to remove secrets; requires role 'sealer' or 'admin'"
        )

    validated_name = validate_target_secret_name(secret_name)
    existing = load_bundle(bundle_path)
    try:
        _verify_outer_bundle_signature(
            existing, registry, signed_registry=signed_registry, require_bundle_version=True
        )
    except SignatureError as exc:
        raise SignatureError(
            f"remove-secret refused: outer bundle signature verification failed ({exc}). "
            "Restore the last verified bundle from git history, and rotate/replace any retiring "
            "sealer as outer signer before removing it from the registry."
        ) from exc

    raw_bv = existing.get("bundle_version")
    if type(raw_bv) is not int or raw_bv < 1 or raw_bv >= MAX_VERSION:
        raise SignatureError(
            f"Bundle has invalid or maxed monotonic bundle_version: {raw_bv!r}"
        )
    raw_secrets = existing.get("secrets")
    if not isinstance(raw_secrets, dict):
        raise FleetSecretsError("Bundle contains no valid secrets map")
    if validated_name not in raw_secrets:
        raise FleetSecretsError(f"Secret {validated_name!r} not found in bundle {bundle_path}")

    secrets_map: dict[str, Any] = {}
    kept_entries: list[str] = []
    dropped_entries: list[str] = []
    for k, v in raw_secrets.items():
        if k == validated_name:
            secrets_map[k] = seal_tombstone_entry(
                validated_name, identity, entry_version=_next_tombstone_version(v)
            )
            continue
        try:
            verify_entry_signature(k, v, registry, signed_registry=signed_registry)
            secrets_map[k] = v
            kept_entries.append(k)
        except SignatureError:
            if not drop_revoked:
                raise
            secrets_map[k] = seal_tombstone_entry(
                k, identity, entry_version=_next_tombstone_version(v)
            )
            dropped_entries.append(k)

    next_bundle_version = raw_bv + 1
    signed_bundle = _sign_bundle_dict(
        {"v": SCHEMA_VERSION, "secrets": secrets_map},
        identity,
        bundle_version=next_bundle_version,
    )
    save_bundle(bundle_path, signed_bundle)

    return {
        "name": validated_name,
        "deleted": True,
        "entry_version": secrets_map[validated_name]["entry_version"],
        "bundle": str(bundle_path),
        "bundle_version": next_bundle_version,
        "signer_host_id": identity.host_id,
        "signer_ed25519_fp": identity.public_record().ed25519_fp,
        "kept_entries": sorted(kept_entries),
        "dropped_entries": sorted(dropped_entries),
    }


def cmd_sync(
    *,
    trust: RegistryTrust | None = None,
    registry_dir: Path,
    bundle_path: Path,
    dry_run: bool = False,
    key_store: PrivateKeyStore | None = None,
    applier: LocalTargetApplier | None = None,
    only_names: Sequence[str] | None = None,
    state_dir: Path | None = None,
    version_store: MonotonicVersionStore | None = None,
    on_change: Callable[[dict[str, Any]], None] | None = None,
    confirm_changes: Callable[[list[dict[str, Any]]], bool] | None = None,
) -> dict[str, Any]:
    store = key_store or select_key_store()
    identity = store.load()
    resolved_trust = trust or _default_registry_trust()

    v_store = version_store
    if v_store is None:
        resolved_state_dir = state_dir or getattr(store, "state_dir", None)
        if resolved_state_dir is not None:
            v_store = MonotonicVersionStore(resolved_state_dir)

    registry, _, signed_registry, manifest_version = _load_registry_snapshot(
        registry_dir, resolved_trust, version_store=v_store, dry_run=True
    )
    bundle = load_bundle(bundle_path)
    signer_rec = verify_bundle_signature(bundle, registry, signed_registry=signed_registry)
    bundle_version = bundle["bundle_version"]
    scope_key = _bundle_scope_key(registry, resolved_trust, signed_registry=signed_registry)
    if v_store is not None:
        v_store.check_bundle_and_entries(scope_key, bundle, signer_rec, registry)

    secrets_map = bundle.get("secrets")
    if not isinstance(secrets_map, dict):
        raise FleetSecretsError("Bundle contains no valid secrets map")

    target_applier = applier or LocalTargetApplier()
    filter_set = {validate_target_secret_name(n) for n in only_names} if only_names else None

    # Each planned item: (name, action_kind, plaintext_or_none, preview_row)
    planned: list[tuple[str, str, str | None, dict[str, Any]]] = []
    for name in sorted(secrets_map):
        validate_target_secret_name(name)
        if filter_set is not None and name not in filter_set:
            continue
        entry = secrets_map[name]
        entry_signer_id = str(entry.get("sealed_by", ""))
        entry_signer = registry[entry_signer_id]
        entry_version = int(entry["entry_version"])
        signer_meta: dict[str, Any] = {
            "signer_host_id": entry_signer.host_id,
            "signer_roles": list(entry_signer.roles),
            "signer_ed25519_fp": entry_signer.ed25519_fp,
            "entry_version": entry_version,
            "sealed_at": str(entry.get("sealed_at", "")),
        }
        if entry.get("deleted") is True:
            preview = target_applier.remove_secret(name, dry_run=True)
            preview_row: dict[str, Any] = {**preview, **signer_meta, "deleted": True}
            planned.append((name, "remove", None, preview_row))
            continue

        recipients = entry.get("recipients") if isinstance(entry, dict) else None
        if not isinstance(recipients, dict) or identity.host_id not in recipients:
            planned.append(
                (
                    name,
                    "skip",
                    None,
                    {"name": name, "target": "-", "status": "not-addressed", **signer_meta},
                )
            )
            continue
        plaintext = unseal_secret_from_bundle(
            bundle,
            name,
            identity,
            registry,
            verify_signature=False,
            signed_registry=signed_registry,
        )
        preview = target_applier.apply_secret(name, plaintext, dry_run=True)
        preview_row = {**preview, **signer_meta}
        planned.append((name, "apply", plaintext, preview_row))

    pending_changes = [
        preview_row
        for _, _, _, preview_row in planned
        if preview_row["status"] in ("would-update", "would-remove")
    ]

    # Always display signer identity, roles, and entry_version BEFORE confirmation or apply.
    if on_change is not None:
        for row in pending_changes:
            on_change(row)

    if not dry_run and confirm_changes is not None and pending_changes:
        if not confirm_changes(pending_changes):
            return {
                "host_id": identity.host_id,
                "signer_host_id": signer_rec.host_id,
                "signer_ed25519_fp": signer_rec.ed25519_fp,
                "signer_roles": list(signer_rec.roles),
                "bundle_version": bundle_version,
                "manifest_version": manifest_version,
                "signed_registry": signed_registry,
                "dry_run": False,
                "aborted": True,
                "results": [preview_row for _, _, _, preview_row in planned],
            }

    results: list[dict[str, Any]] = []
    for name, action_kind, plaintext, preview_row in planned:
        if dry_run or action_kind == "skip":
            results.append(preview_row)
            continue
        if action_kind == "remove":
            removed = target_applier.remove_secret(name, dry_run=False)
            results.append(
                {
                    **removed,
                    "signer_host_id": preview_row["signer_host_id"],
                    "signer_roles": preview_row["signer_roles"],
                    "signer_ed25519_fp": preview_row["signer_ed25519_fp"],
                    "entry_version": preview_row["entry_version"],
                    "sealed_at": preview_row["sealed_at"],
                    "deleted": True,
                }
            )
            continue
        assert plaintext is not None
        applied = target_applier.apply_secret(name, plaintext, dry_run=False)
        results.append(
            {
                **applied,
                "signer_host_id": preview_row["signer_host_id"],
                "signer_roles": preview_row["signer_roles"],
                "signer_ed25519_fp": preview_row["signer_ed25519_fp"],
                "entry_version": preview_row["entry_version"],
                "sealed_at": preview_row["sealed_at"],
            }
        )

    if not dry_run and v_store is not None:
        if signed_registry and manifest_version is not None:
            root = resolved_trust.root(registry)
            v_store.record_manifest(_manifest_version_key(root), manifest_version)
        v_store.record_bundle_and_entries(scope_key, bundle, signer_rec, registry)

    return {
        "host_id": identity.host_id,
        "signer_host_id": signer_rec.host_id,
        "signer_ed25519_fp": signer_rec.ed25519_fp,
        "signer_roles": list(signer_rec.roles),
        "bundle_version": bundle_version,
        "manifest_version": manifest_version,
        "signed_registry": signed_registry,
        "dry_run": dry_run,
        "aborted": False,
        "results": results,
    }


def _parse_utc_iso(ts: Any) -> datetime.datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    text = ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(datetime.timezone.utc)


def cmd_doctor(
    *,
    trust: RegistryTrust | None = None,
    registry_dir: Path | None = None,
    bundle_path: Path | None = None,
    key_store: PrivateKeyStore | None = None,
    applier: LocalTargetApplier | None = None,
    required_secrets: Sequence[str] = DEFAULT_REQUIRED_SECRETS,
    max_bundle_age_days: float | None = None,
    now_utc: datetime.datetime | None = None,
    state_dir: Path | None = None,
    version_store: MonotonicVersionStore | None = None,
) -> dict[str, Any]:
    store = key_store or select_key_store()
    target_applier = applier or LocalTargetApplier()
    validated_required = tuple(validate_target_secret_name(s) for s in required_secrets)
    checks: list[dict[str, Any]] = []
    identity: HostIdentity | None = None
    registry: dict[str, HostPublicRecord] | None = None
    signed_registry = False
    v_store = version_store
    if v_store is None:
        resolved_state_dir = state_dir or getattr(store, "state_dir", None)
        if resolved_state_dir is not None:
            v_store = MonotonicVersionStore(resolved_state_dir)

    # 1. Local private key identity
    if store.exists():
        try:
            identity = store.load()
            pub = identity.public_record()
            checks.append(
                {
                    "name": "local_identity",
                    "ok": True,
                    "code": "OK",
                    "detail": (
                        f"host_id={pub.host_id} x25519_fp={pub.x25519_fp} "
                        f"ed25519_fp={pub.ed25519_fp} store={store.location_hint()}"
                    ),
                }
            )
        except FleetSecretsError as exc:
            checks.append(
                {
                    "name": "local_identity",
                    "ok": False,
                    "code": "UNREADABLE_IDENTITY",
                    "detail": f"Failed to load local identity: {exc}",
                }
            )
    else:
        checks.append(
            {
                "name": "local_identity",
                "ok": False,
                "code": "MISSING_IDENTITY",
                "detail": f"No local host identity in {store.location_hint()}; run --init-host",
            }
        )

    # 2. Public-key registry registration
    if registry_dir is not None:
        try:
            resolved_trust = trust or _default_registry_trust()
            registry, _, signed_registry, _ = _load_registry_snapshot(
                registry_dir, resolved_trust, version_store=v_store, dry_run=True
            )
            if identity is None:
                checks.append(
                    {
                        "name": "registry_registration",
                        "ok": False,
                        "code": "MISSING_IDENTITY",
                        "detail": "Cannot verify registry match without readable local identity",
                    }
                )
            elif identity.host_id not in registry:
                checks.append(
                    {
                        "name": "registry_registration",
                        "ok": False,
                        "code": "UNREGISTERED_HOST",
                        "detail": (
                            f"Host {identity.host_id!r} not found in {registry_dir}; "
                            "commit its public key record"
                        ),
                    }
                )
            else:
                reg_rec = registry[identity.host_id]
                keys_match = hmac.compare_digest(
                    reg_rec.x25519_pub, identity.x25519_pub
                ) and hmac.compare_digest(reg_rec.ed25519_pub, identity.ed25519_pub)
                checks.append(
                    {
                        "name": "registry_registration",
                        "ok": keys_match,
                        "code": "OK" if keys_match else "KEY_MISMATCH",
                        "detail": (
                            f"Host {identity.host_id!r} registered with matching public keys "
                            f"(roles={list(reg_rec.roles)})"
                            if keys_match
                            else f"Registry public keys for {identity.host_id!r} do not match local identity"
                        ),
                    }
                )
        except FleetSecretsError as exc:
            checks.append(
                {
                    "name": "registry_registration",
                    "ok": False,
                    "code": "MISSING_REGISTRY",
                    "detail": str(exc),
                }
            )

    # 3. Bundle presence, signature, freshness, and local sync parity
    if bundle_path is not None:
        if registry is None:
            checks.append(
                {
                    "name": "bundle_signature",
                    "ok": False,
                    "code": "MISSING_REGISTRY",
                    "detail": "--registry is required to verify --bundle signature",
                }
            )
        elif not bundle_path.is_file():
            checks.append(
                {
                    "name": "bundle_signature",
                    "ok": False,
                    "code": "MISSING_BUNDLE",
                    "detail": f"Encrypted bundle not found: {bundle_path}",
                }
            )
        else:
            bundle: dict[str, Any] | None = None
            try:
                bundle = load_bundle(bundle_path)
                signer = verify_bundle_signature(
                    bundle, registry, signed_registry=signed_registry
                )
                if v_store is not None:
                    resolved_trust_doc = trust or _default_registry_trust()
                    scope_key = _bundle_scope_key(
                        registry, resolved_trust_doc, signed_registry=signed_registry
                    )
                    v_store.check_bundle_and_entries(scope_key, bundle, signer, registry)
                secrets_map = bundle.get("secrets")
                if not isinstance(secrets_map, dict):
                    raise FleetSecretsError("Bundle contains no valid secrets map")
                addressed_names: list[str] = []
                if identity is not None:
                    addressed_names = sorted(
                        name
                        for name, entry in secrets_map.items()
                        if isinstance(entry, dict)
                        and isinstance(entry.get("recipients"), dict)
                        and identity.host_id in entry["recipients"]
                    )
                checks.append(
                    {
                        "name": "bundle_signature",
                        "ok": True,
                        "code": "OK",
                        "detail": (
                            f"Verified Ed25519 signature by {signer.host_id} "
                            f"({signer.ed25519_fp}); {len(addressed_names)}/{len(secrets_map)} "
                            "secrets addressed to this host"
                        ),
                    }
                )
            except SignatureError as exc:
                checks.append(
                    {
                        "name": "bundle_signature",
                        "ok": False,
                        "code": "INVALID_BUNDLE_SIGNATURE",
                        "detail": str(exc),
                    }
                )
                bundle = None
            except FleetSecretsError as exc:
                checks.append(
                    {
                        "name": "bundle_signature",
                        "ok": False,
                        "code": "INVALID_BUNDLE",
                        "detail": str(exc),
                    }
                )
                bundle = None

            if bundle is not None:
                # 3b. Optional bundle max-age freshness check
                if max_bundle_age_days is not None:
                    if max_bundle_age_days <= 0:
                        raise FleetSecretsError("--max-bundle-age-days must be > 0")
                    updated_dt = _parse_utc_iso(bundle.get("updated_at"))
                    ref_now = now_utc or datetime.datetime.now(datetime.timezone.utc)
                    if updated_dt is None:
                        checks.append(
                            {
                                "name": "bundle_freshness",
                                "ok": False,
                                "code": "STALE_BUNDLE",
                                "detail": "Bundle missing valid UTC updated_at timestamp",
                            }
                        )
                    else:
                        age_days = (ref_now - updated_dt).total_seconds() / 86400.0
                        if age_days > max_bundle_age_days:
                            checks.append(
                                {
                                    "name": "bundle_freshness",
                                    "ok": False,
                                    "code": "STALE_BUNDLE",
                                    "detail": (
                                        f"Bundle is {age_days:.1f} days old "
                                        f"(exceeds max {max_bundle_age_days:g} days); refresh/re-seal bundle"
                                    ),
                                }
                            )
                        else:
                            checks.append(
                                {
                                    "name": "bundle_freshness",
                                    "ok": True,
                                    "code": "OK",
                                    "detail": (
                                        f"Bundle updated_at={bundle.get('updated_at')} "
                                        f"({max(age_days, 0.0):.1f} days old, max {max_bundle_age_days:g})"
                                    ),
                                }
                            )

                # 3c. Bundle-to-local sync parity & recipient key freshness
                if identity is not None:
                    secrets_map = bundle.get("secrets") or {}
                    drifted: list[str] = []
                    stale_key: list[str] = []
                    checked_count = 0
                    for name in sorted(secrets_map):
                        entry = secrets_map[name]
                        if isinstance(entry, dict) and entry.get("deleted") is True:
                            continue
                        recipients = (
                            entry.get("recipients") if isinstance(entry, dict) else None
                        )
                        if not isinstance(recipients, dict) or identity.host_id not in recipients:
                            continue
                        checked_count += 1
                        try:
                            plaintext = unseal_secret_from_bundle(
                                bundle,
                                name,
                                identity,
                                registry,
                                verify_signature=False,
                            )
                        except FleetSecretsError:
                            stale_key.append(name)
                            continue
                        preview = target_applier.apply_secret(name, plaintext, dry_run=True)
                        if preview["status"] != "unchanged":
                            drifted.append(name)

                    if stale_key:
                        checks.append(
                            {
                                "name": "bundle_sync_parity",
                                "ok": False,
                                "code": "STALE_BUNDLE",
                                "detail": (
                                    f"Bundle entries cannot be unwrapped with current local key "
                                    f"({', '.join(stale_key)}); re-seal bundle for {identity.host_id}"
                                ),
                            }
                        )
                    elif drifted:
                        checks.append(
                            {
                                "name": "bundle_sync_parity",
                                "ok": False,
                                "code": "BUNDLE_DRIFT",
                                "detail": (
                                    f"Local target(s) out of sync with encrypted bundle "
                                    f"({', '.join(drifted)}); run --sync"
                                ),
                            }
                        )
                    else:
                        checks.append(
                            {
                                "name": "bundle_sync_parity",
                                "ok": True,
                                "code": "OK",
                                "detail": (
                                    f"All {checked_count} addressed bundle secret(s) match local targets"
                                ),
                            }
                        )

    # 4. Expected local secret targets
    for secret_name in validated_required:
        ok, detail = target_applier.check_target(secret_name)
        checks.append(
            {
                "name": f"target:{secret_name}",
                "ok": ok,
                "code": "OK" if ok else "MISSING_TARGET",
                "detail": detail,
            }
        )

    all_ok = all(c["ok"] for c in checks)
    return {
        "ok": all_ok,
        "exit_code": 0 if all_ok else 1,
        "platform": detect_platform(),
        "host_id": identity.host_id if identity is not None else None,
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# CLI parser & entrypoint
# ---------------------------------------------------------------------------


CONTROL_COMMANDS = ("sign-registry", "verify-registry", "register-request", "approve-host",
                    "session-init", "session-accept", "session-seal", "session-open")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fleet_secrets.py",
        description="Per-machine X25519 + Ed25519 fleet secret distribution and sender verification.",
    )
    action = parser.add_mutually_exclusive_group(required=True)
    for command in CONTROL_COMMANDS:
        action.add_argument("--" + command, dest="command", action="store_const", const=command)
    parser.add_argument("--ca-host-id", default=os.getenv("FLEET_SECRETS_CA_HOST_ID"))
    parser.add_argument("--ca-pubkey", default=os.getenv("FLEET_SECRETS_CA_PUBKEY"),
                        help="Pinned base64url Ed25519 CA public key")
    parser.add_argument("--manifest", type=Path, help="Signed manifest outside the hosts directory")
    parser.add_argument(
        "--require-signed-registry",
        action="store_true",
        help="Fail closed if a CA-signed registry manifest and pinned CA root are not configured and verified.",
    )
    parser.add_argument("--fingerprint", help="Independently verified applicant Ed25519 fingerprint")
    parser.add_argument("--to-host", help="Registered session peer")
    parser.add_argument("--ttl", type=int, default=3600, help="Session lifetime in seconds")
    parser.add_argument("--session-id", help="Local session for session-seal")
    action.add_argument(
        "--init-host",
        action="store_true",
        help="Generate a per-machine X25519 + Ed25519 keypair and store private keys in OS-native protection.",
    )
    action.add_argument(
        "--seal",
        action="store_true",
        help="Encrypt a secret for authorized recipient hosts and sign the Git-committable bundle.",
    )
    action.add_argument(
        "--remove-secret",
        action="store_true",
        help="Sealer/admin-only: replace a secret entry with a signed tombstone (entry_version = prev + 1).",
    )
    action.add_argument(
        "--sync",
        action="store_true",
        help="Verify bundle signature, unwrap secrets for this host, and apply to local targets.",
    )
    action.add_argument(
        "--sign",
        action="store_true",
        help="Sign a payload (stdin or --input) with this host's Ed25519 private key.",
    )
    action.add_argument(
        "--verify",
        action="store_true",
        help="Verify a signed payload against the host public-key registry.",
    )
    action.add_argument(
        "--doctor",
        action="store_true",
        help="Verify local private key, registry record, bundle signature, and synced targets.",
    )

    parser.add_argument("--host-id", help="Host identifier (defaults to machine hostname).")
    parser.add_argument(
        "--roles",
        help="Comma-separated roles (e.g. board,webhook,sms-relay).",
    )
    parser.add_argument(
        "--hosts",
        help="Comma-separated recipient host IDs (for --seal).",
    )
    parser.add_argument(
        "--registry",
        type=Path,
        help="Directory containing per-host public-key JSON records.",
    )
    parser.add_argument(
        "--bundle",
        type=Path,
        help="Path to encrypted, signed fleet secrets bundle JSON file.",
    )
    parser.add_argument(
        "--name",
        help="Secret name (for --seal or optional filter for --sync).",
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help="Read secret value from stdin (for --seal).",
    )
    parser.add_argument(
        "--from-env",
        help="Read secret value from an existing local environment variable or key file (for --seal).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview --sync changes without modifying local files or environment.",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip interactive confirmation prompts for --sync and sign-registry.",
    )
    parser.add_argument(
        "--version",
        type=int,
        help="Explicit monotonic manifest_version for sign-registry (for manifest loss recovery).",
    )
    parser.add_argument(
        "--drop-revoked",
        action="store_true",
        help="Sealer/admin-only: allow --seal or remove-secret to tombstone entries whose signers were retired or re-keyed.",
    )
    parser.add_argument(
        "--upgrade-legacy",
        action="store_true",
        help="Sealer/admin-only: upgrade a legacy bundle lacking per-entry signatures/entry_version during --seal.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing host identity during --init-host.",
    )
    parser.add_argument(
        "--input",
        type=Path,
        help="Input payload or JSON envelope (defaults to stdin).",
    )
    parser.add_argument(
        "--sig",
        help="Signature JSON file path or inline JSON string for --verify.",
    )
    parser.add_argument(
        "--context",
        default="fleet-msg-v1",
        help="Domain context string for --sign / --verify (default: fleet-msg-v1).",
    )
    parser.add_argument(
        "--require-role",
        action="append",
        default=[],
        help="Require the verified sender to hold this role (repeatable, for --verify).",
    )
    parser.add_argument(
        "--require-secret",
        action="append",
        default=[],
        help="Required secret/env name for --doctor (repeatable; defaults to AGENT_BUS_WEBHOOK_KEY and AGENT_BUS_KEY_FILE).",
    )
    parser.add_argument(
        "--max-bundle-age-days",
        type=float,
        help="Fail --doctor if the encrypted bundle updated_at is older than this many days.",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        help="Override local OS key-store directory (default: ~/.config/agent-secrets).",
    )
    parser.add_argument(
        "--bus-dir",
        type=Path,
        help="Override local agent-bus config directory (default: ~/.config/agent-bus).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON status output (never contains secret values).",
    )
    return parser


def _read_secret_for_seal(args: argparse.Namespace) -> str:
    if args.from_env:
        env_name = args.from_env.strip()
        raw = (os.environ.get(env_name) or "").strip()
        if not raw and os.name == "nt":
            raw = (_read_windows_user_env(env_name) or "").strip()
        if not raw:
            raise FleetSecretsError(f"Environment variable {env_name!r} is unset or empty")
        # If sealing from AGENT_BUS_KEY_FILE, require the referenced key file to exist.
        if env_name == "AGENT_BUS_KEY_FILE":
            key_path = Path(raw)
            if not key_path.is_file():
                raise FleetSecretsError(
                    f"Key file referenced by {env_name!r} does not exist: {key_path}"
                )
            file_val = key_path.read_text(encoding="utf-8").strip()
            if not file_val:
                raise FleetSecretsError(f"Key file referenced by {env_name!r} is empty")
            return file_val
        return raw
    if args.stdin:
        val = sys.stdin.read().strip()
        if not val:
            raise FleetSecretsError("No secret value provided on stdin")
        return val
    val = getpass.getpass(f"Enter value for {args.name}: ").strip()
    if not val:
        raise FleetSecretsError("Empty secret value rejected")
    return val


def _control_command(
    args: argparse.Namespace,
    trust: RegistryTrust,
    store: PrivateKeyStore,
    version_store: MonotonicVersionStore | None = None,
) -> dict | bytes:
    def read() -> bytes:
        return args.input.read_bytes() if args.input else sys.stdin.buffer.read()

    if not args.registry or not trust.ca_host_id or not trust.ca_pubkey:
        raise FleetSecretsError("Requires --registry and pinned --ca-host-id and --ca-pubkey")
    if args.command == "sign-registry":
        diff = describe_registry_changes(args.registry, trust)
        header = (
            "Initial registry manifest hosts:"
            if diff["is_initial"]
            else f"Registry changes since manifest v{diff['prev_version']}:"
        )
        print(header, file=sys.stderr)
        for item in diff["added"]:
            print(
                f"  + {item['host_id']} (fp={item['ed25519_fp']}, roles={','.join(item['roles']) or 'none'})",
                file=sys.stderr,
            )
        for item in diff["changed"]:
            print(
                f"  ~ {item['host_id']} (fp={item['ed25519_fp']}, roles={','.join(item['roles']) or 'none'})",
                file=sys.stderr,
            )
        for item in diff["removed"]:
            print(f"  - {item['host_id']}", file=sys.stderr)
        if not diff["added"] and not diff["changed"] and not diff["removed"]:
            print("  (no host record changes)", file=sys.stderr)
        if not args.yes:
            print("Sign registry manifest? [y/N]: ", end="", flush=True, file=sys.stderr)
            answer = sys.stdin.readline().strip().lower()
            if answer not in ("y", "yes"):
                raise FleetSecretsError("Aborted signing registry manifest")
        return sign_registry(args.registry, trust, store.load(), version=args.version)
    if args.command == "verify-registry":
        records, _, _, manifest_version = _load_registry_snapshot(
            args.registry, trust, version_store=version_store, dry_run=True
        )
        return {
            "verified": True,
            "hosts": len(records),
            "manifest_version": manifest_version,
        }
    if args.command == "register-request":
        root = trust.root(load_registry(args.registry, trust))
        return register_request(store.load(), root)
    if args.command == "approve-host":
        if not args.host_id or not args.fingerprint:
            raise FleetSecretsError("approve-host requires --host-id and --fingerprint")
        return approve_host(args.registry, trust, store.load(), _json_object(read()),
                            args.host_id, args.fingerprint, args.roles)
    sessions = Sessions(store.load(), args.registry, trust, args.state_dir)
    if args.command == "session-init":
        return sessions.session_init(args.to_host, args.ttl)
    if args.command == "session-accept":
        return {"session_id": sessions.session_accept(_json_object(read()))}
    if args.command == "session-seal":
        return sessions.session_seal(args.session_id, read())
    return sessions.session_open(_json_object(read()))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and (argv[0] in CONTROL_COMMANDS or argv[0] == "remove-secret"):
        argv[0] = "--" + argv[0]
    args = parser.parse_args(argv)
    trust = RegistryTrust(
        args.ca_host_id or None,
        args.ca_pubkey or None,
        args.manifest,
        require_signed=args.require_signed_registry,
    )
    store = select_key_store(args.state_dir)
    version_store = MonotonicVersionStore(
        args.state_dir or getattr(store, "state_dir", None) or default_state_dir()
    )
    applier = LocalTargetApplier(
        bus_dir=args.bus_dir,
        respect_existing_key_file_env=args.bus_dir is None,
    )

    try:
        if args.command:
            output = _control_command(args, trust, store, version_store=version_store)
            if isinstance(output, bytes):
                sys.stdout.buffer.write(output)
            else:
                print(_canonical_json_bytes(output).decode("ascii"))
            return 0

        if args.init_host:
            result = cmd_init_host(
                host_id=args.host_id,
                roles=args.roles,
                registry_dir=args.registry,
                key_store=store,
                force=args.force,
            )
            if args.json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                print(
                    f"Initialized host {result['host_id']} "
                    f"(x25519_fp={result['x25519_fp']}, ed25519_fp={result['ed25519_fp']})"
                )
                print(f"Private keys stored in: {result['key_store']}")
                if result["registry_file"]:
                    print(f"Public record written to: {result['registry_file']}")
                else:
                    print(json.dumps(result["public_record"], indent=2, sort_keys=True))
            return 0

        if args.seal:
            if not args.name and not args.upgrade_legacy and not args.drop_revoked:
                raise FleetSecretsError("--seal requires --name <SECRET_NAME>")
            if not args.registry:
                raise FleetSecretsError("--seal requires --registry <dir>")
            if not args.bundle:
                raise FleetSecretsError("--seal requires --bundle <file>")
            secret_value = _read_secret_for_seal(args) if args.name else None
            result = cmd_seal(
                trust=trust,
                secret_name=args.name,
                secret_value=secret_value,
                registry_dir=args.registry,
                bundle_path=args.bundle,
                roles=args.roles,
                hosts=args.hosts,
                key_store=store,
                drop_revoked=args.drop_revoked,
                upgrade_legacy=args.upgrade_legacy,
            )
            if args.json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                if result["name"]:
                    print(
                        f"Sealed {result['name']} (entry v{result['entry_version']}) into {result['bundle']} "
                        f"for {len(result['recipients'])} host(s): {', '.join(result['recipients'])}"
                    )
                else:
                    print(
                        f"Resealed bundle v{result['bundle_version']} at {result['bundle']} "
                        f"({result['total_secrets_in_bundle']} secret(s))"
                    )
                if result["upgraded_entries"]:
                    print(f"Upgraded legacy entries: {', '.join(result['upgraded_entries'])}")
                if args.drop_revoked:
                    kept_text = ", ".join(result["kept_entries"]) if result["kept_entries"] else "(none)"
                    dropped_text = ", ".join(result["dropped_entries"]) if result["dropped_entries"] else "(none)"
                    print(f"Kept verified entries: {kept_text}")
                    print(f"Tombstoned revoked entries: {dropped_text}")
                elif result["dropped_entries"]:
                    print(f"Tombstoned revoked entries: {', '.join(result['dropped_entries'])}")
                print(
                    f"Signed by {result['signer_host_id']} ({result['signer_ed25519_fp']})"
                )
            return 0

        if args.remove_secret:
            if not args.name:
                raise FleetSecretsError("remove-secret requires --name <SECRET_NAME>")
            if not args.registry:
                raise FleetSecretsError("remove-secret requires --registry <dir>")
            if not args.bundle:
                raise FleetSecretsError("remove-secret requires --bundle <file>")
            result = cmd_remove_secret(
                trust=trust,
                secret_name=args.name,
                registry_dir=args.registry,
                bundle_path=args.bundle,
                key_store=store,
                drop_revoked=args.drop_revoked,
            )
            if args.json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                print(
                    f"Removed {result['name']} (tombstone entry v{result['entry_version']}) "
                    f"in bundle v{result['bundle_version']} ({result['bundle']})"
                )
                if args.drop_revoked:
                    kept_text = ", ".join(result["kept_entries"]) if result["kept_entries"] else "(none)"
                    dropped_text = ", ".join(result["dropped_entries"]) if result["dropped_entries"] else "(none)"
                    print(f"Kept verified entries: {kept_text}")
                    print(f"Tombstoned revoked entries: {dropped_text}")
                print(
                    f"Signed by {result['signer_host_id']} ({result['signer_ed25519_fp']})"
                )
            return 0

        if args.sync:
            if not args.registry:
                raise FleetSecretsError("--sync requires --registry <dir>")
            if not args.bundle:
                raise FleetSecretsError("--sync requires --bundle <file>")
            only = [args.name] if args.name else None

            def _announce_change(row: dict[str, Any]) -> None:
                roles_str = ",".join(row.get("signer_roles") or []) or "none"
                action_label = "remove" if row.get("deleted") else "change"
                print(
                    f"  [{action_label}] {row['name']}: signer={row['signer_host_id']} "
                    f"roles={roles_str} entry_version={row['entry_version']} target={row['target']}",
                    flush=True,
                )

            def _confirm_changes(changes: list[dict[str, Any]]) -> bool:
                print(
                    f"Apply {len(changes)} secret change(s)? [y/N]: ",
                    end="",
                    flush=True,
                )
                answer = sys.stdin.readline().strip().lower()
                return answer in ("y", "yes")

            need_prompt = not args.yes and not args.dry_run and not args.json
            result = cmd_sync(
                trust=trust,
                registry_dir=args.registry,
                bundle_path=args.bundle,
                dry_run=args.dry_run,
                key_store=store,
                applier=applier,
                only_names=only,
                version_store=version_store,
                on_change=None if args.json else _announce_change,
                confirm_changes=_confirm_changes if need_prompt else None,
            )
            if result.get("aborted"):
                if args.json:
                    print(json.dumps(result, indent=2, sort_keys=True))
                else:
                    print("Aborted.")
                return 1
            if args.json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                mode = " (dry-run)" if result["dry_run"] else ""
                print(
                    f"Synced bundle v{result['bundle_version']} for host {result['host_id']}{mode} "
                    f"[verified signer={result['signer_host_id']} {result['signer_ed25519_fp']}]"
                )
                for row in result["results"]:
                    roles_str = ",".join(row.get("signer_roles") or []) or "none"
                    print(
                        f"  {row['name']}: {row['status']} ({row['target']}) "
                        f"[signer={row['signer_host_id']} roles={roles_str} entry_version={row['entry_version']}]"
                    )
            return 0

        if args.sign:
            identity = store.load()
            payload = (
                args.input.read_bytes() if args.input else sys.stdin.buffer.read()
            )
            sig_obj = sign_payload(payload, identity, context=args.context)
            print(json.dumps(sig_obj, indent=2, sort_keys=True))
            return 0

        if args.verify:
            if not args.registry:
                raise FleetSecretsError("--verify requires --registry <dir>")
            if not args.sig and not args.bundle:
                raise FleetSecretsError(
                    "--verify requires --sig <file-or-json> or --bundle <file>"
                )
            registry, _, signed_registry, manifest_version = _load_registry_snapshot(
                args.registry, trust, version_store=version_store, dry_run=True
            )
            if args.bundle and not args.sig:
                bundle = load_bundle(args.bundle)
                signer = verify_bundle_signature(
                    bundle, registry, signed_registry=signed_registry
                )
                bundle_version = bundle["bundle_version"]
                scope_key = _bundle_scope_key(
                    registry, trust, signed_registry=signed_registry
                )
                version_store.check_bundle_and_entries(
                    scope_key, bundle, signer, registry
                )
                out = {
                    "verified": True,
                    "bundle": str(args.bundle),
                    "bundle_version": bundle_version,
                    "manifest_version": manifest_version,
                    "signed_registry": signed_registry,
                    "signer_host_id": signer.host_id,
                    "signer_ed25519_fp": signer.ed25519_fp,
                    "signer_roles": list(signer.roles),
                    "secrets": sorted((bundle.get("secrets") or {}).keys()),
                }
                if args.json:
                    print(json.dumps(out, indent=2, sort_keys=True))
                else:
                    print(
                        f"[OK] Verified bundle v{bundle_version} "
                        f"(signer={signer.host_id}, ed25519_fp={signer.ed25519_fp}, "
                        f"roles={','.join(signer.roles) or 'none'})"
                    )
                return 0
            sig_path = Path(args.sig)
            sig_text = (
                sig_path.read_text(encoding="utf-8")
                if sig_path.is_file()
                else args.sig
            )
            try:
                sig_obj = json.loads(sig_text)
            except Exception as exc:
                raise FleetSecretsError("Invalid JSON in --sig") from exc
            payload = (
                args.input.read_bytes() if args.input else sys.stdin.buffer.read()
            )
            sender = verify_payload(
                payload,
                sig_obj,
                registry,
                expected_context=args.context,
                required_roles=args.require_role,
            )
            out = {
                "verified": True,
                "host_id": sender.host_id,
                "ed25519_fp": sender.ed25519_fp,
                "roles": list(sender.roles),
                "manifest_version": manifest_version,
            }
            if args.json:
                print(json.dumps(out, indent=2, sort_keys=True))
            else:
                print(
                    f"[OK] Verified sender {sender.host_id} "
                    f"(ed25519_fp={sender.ed25519_fp}, roles={','.join(sender.roles) or 'none'})"
                )
            return 0

        if args.doctor:
            req_secrets = (
                tuple(args.require_secret)
                if args.require_secret
                else DEFAULT_REQUIRED_SECRETS
            )
            result = cmd_doctor(
                trust=trust,
                registry_dir=args.registry,
                bundle_path=args.bundle,
                key_store=store,
                applier=applier,
                required_secrets=req_secrets,
                max_bundle_age_days=args.max_bundle_age_days,
                version_store=version_store,
            )
            if args.json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                for chk in result["checks"]:
                    tag = "OK" if chk["ok"] else "FAIL"
                    print(f"[{tag}] {chk['name']} ({chk['code']}): {chk['detail']}")
            return int(result["exit_code"])

    except (FleetSecretsError, OSError, sqlite3.Error, ValueError) as exc:
        if args.json:
            print(
                json.dumps(
                    {"ok": False, "exit_code": 1, "error": str(exc)},
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
