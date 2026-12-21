# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "cryptography>=42.0",
# ]
# ///
"""Deterministic Plane 1 secret-provisioning CLI for the agent event bus.

Uses ephemeral X25519 key agreement + HKDF-SHA256 + AES-256-GCM so remote
hosts without personal Azure CLI login or Tailscale can safely receive
``bus.token`` and ``bus.key`` over untrusted channels (e.g. a GitHub board)
with zero plaintext secrets in transit or on disk after unsealing.

Subcommands:
  init   Generate an ephemeral X25519 keypair, store private key with strict
         user-only ACLs, and print the target public key + fingerprint.
  seal   Read local bus secrets from files/env (never CLI args) and encrypt
         them into a single-line ASCII ``SEALED-v1:...`` envelope bound to
         ``host_id`` and both ephemeral public keys.
  unseal Authenticate and decrypt a ``SEALED-v1:...`` envelope, write
         ``bus.token`` and ``bus.key`` with strict user-only ACLs, optionally
         persist Windows User environment variables via ``winreg`` (no secret
         CLI args), and zero-wipe + delete ``provision-eph.key``.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Sequence

ENVELOPE_PREFIX = "SEALED-v1:"
ENVELOPE_VERSION = 1
KEY_BYTES = 32
NONCE_BYTES = 12
HKDF_INFO_PREFIX = b"agent-bus-provision-v1|"
HOST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
FP_HEX_RE = re.compile(r"^[0-9a-f]{16}$")

EPH_KEY_FILENAME = "provision-eph.key"
BUS_TOKEN_FILENAME = "bus.token"
BUS_KEY_FILENAME = "bus.key"


class ProvisionError(RuntimeError):
    """Raised on provisioning validation, I/O, ACL, or cryptographic errors."""


def _import_crypto():
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import (
            X25519PrivateKey,
            X25519PublicKey,
        )
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    except ImportError as exc:
        raise ProvisionError(
            "The 'cryptography' package (>=42.0) is required. "
            "Run via: uv run tools/bus/provision_secrets.py ..."
        ) from exc
    return hashes, serialization, X25519PrivateKey, X25519PublicKey, AESGCM, HKDF


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(text: str, *, label: str = "value") -> bytes:
    if not isinstance(text, str) or not text:
        raise ProvisionError(f"Expected non-empty base64url {label}")
    padded = text + "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception as exc:
        raise ProvisionError(f"Invalid base64url encoding for {label}") from exc


def validate_host_id(host_id: str) -> str:
    cleaned = (host_id or "").strip()
    if not HOST_ID_RE.fullmatch(cleaned):
        raise ProvisionError(
            "Invalid --host value: must be 1-128 characters matching [A-Za-z0-9._-]"
        )
    return cleaned


def default_config_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("USERPROFILE") or str(Path.home())
        return Path(base) / ".config" / "agent-bus"
    return Path.home() / ".config" / "agent-bus"


def pubkey_fingerprint(pub_bytes: bytes) -> str:
    if len(pub_bytes) != KEY_BYTES:
        raise ProvisionError(f"Expected {KEY_BYTES}-byte X25519 public key")
    return hashlib.sha256(pub_bytes).hexdigest()[:16]


def bus_key_id(key_bytes: bytes) -> str:
    """Match tools/bus/crypto.py:key_id (8-hex-char SHA-256 prefix)."""
    if len(key_bytes) != KEY_BYTES:
        raise ProvisionError(f"Expected {KEY_BYTES}-byte AES-256 bus key")
    return hashlib.sha256(key_bytes).hexdigest()[:8]


def _windows_username() -> str:
    user = (os.environ.get("USERNAME") or "").strip()
    if not user:
        user = getpass.getuser()
    if not user:
        raise ProvisionError("Unable to determine current Windows username for icacls")
    return user


def _run_icacls(path: Path, grant_spec: str) -> None:
    proc = subprocess.run(
        ["icacls", str(path), "/inheritance:r", "/grant:r", grant_spec],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ProvisionError(
            f"Failed to set user-only ACL on {path} (icacls exit {proc.returncode}): {detail}"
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


def write_secret_file(path: Path, text: str) -> None:
    """Write a secret file atomically with strict user-only permissions."""
    harden_dir_acl(path.parent)
    data = text.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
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


def wipe_and_delete(path: Path) -> None:
    """Overwrite file contents with zeros, fsync, and unlink."""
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


def _derive_key(
    shared_secret: bytes,
    sender_pub: bytes,
    target_pub: bytes,
    host_id: str,
) -> bytes:
    hashes, _, _, _, _, HKDF = _import_crypto()
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=KEY_BYTES,
        salt=sender_pub + target_pub,
        info=HKDF_INFO_PREFIX + host_id.encode("utf-8"),
    )
    return hkdf.derive(shared_secret)


def _build_aad(host_id: str, sender_pub: bytes, target_pub: bytes) -> bytes:
    return b"v1|" + host_id.encode("utf-8") + b"|" + sender_pub + b"|" + target_pub


def _set_windows_user_env(values: dict[str, str]) -> None:
    """Persist Windows User environment variables via winreg without subprocesses."""
    if os.name != "nt":
        return
    import ctypes
    import winreg

    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        "Environment",
        0,
        winreg.KEY_SET_VALUE,
    ) as key:
        for name, value in values.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        if "AGENT_BUS_KEY_FILE" in values:
            try:
                winreg.DeleteValue(key, "AGENT_BUS_KEY")
            except FileNotFoundError:
                pass

    # Notify running shells/Explorer of the Environment registry update.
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


def _read_local_secrets(
    config_dir: Path,
    *,
    api_url_override: str | None = None,
    topic_override: str | None = None,
) -> tuple[str, str, str, str, str]:
    """Read (api_url, token, key_b64, kid, topic) from local files and/or env."""
    token_file = config_dir / BUS_TOKEN_FILENAME
    token = ""
    if token_file.is_file():
        token = token_file.read_text(encoding="utf-8").strip()
    if not token:
        token = (os.environ.get("AGENT_BUS_TOKEN") or "").strip()
    if not token:
        raise ProvisionError(
            f"No bus token found in {token_file} or AGENT_BUS_TOKEN environment variable"
        )

    key_file = config_dir / BUS_KEY_FILENAME
    key_text = ""
    if key_file.is_file():
        key_text = key_file.read_text(encoding="utf-8").strip()
    if not key_text:
        env_key_file = (os.environ.get("AGENT_BUS_KEY_FILE") or "").strip()
        if env_key_file:
            kp = Path(env_key_file)
            if not kp.is_file():
                raise ProvisionError(f"AGENT_BUS_KEY_FILE does not exist: {kp}")
            key_text = kp.read_text(encoding="utf-8").strip()
    if not key_text:
        key_text = (os.environ.get("AGENT_BUS_KEY") or "").strip()
    if not key_text:
        raise ProvisionError(
            f"No bus key found in {key_file}, AGENT_BUS_KEY_FILE, or AGENT_BUS_KEY"
        )

    key_raw = _b64url_decode(key_text, label="bus key")
    if len(key_raw) != KEY_BYTES:
        raise ProvisionError(f"Expected {KEY_BYTES}-byte AES-256 bus key, got {len(key_raw)} bytes")
    key_b64 = _b64url_encode(key_raw)
    kid = bus_key_id(key_raw)

    api_url = (
        api_url_override.strip()
        if isinstance(api_url_override, str) and api_url_override.strip()
        else (os.environ.get("AGENT_BUS_API_URL") or "").strip()
    )
    if not api_url or not api_url.startswith(("https://", "http://")):
        raise ProvisionError(
            "Valid api_url (https:// or http://) is required via --api-url or AGENT_BUS_API_URL"
        )

    topic = (
        topic_override.strip()
        if isinstance(topic_override, str) and topic_override.strip()
        else (os.environ.get("AGENT_BUS_TOPIC") or "").strip()
    )
    return api_url, token, key_b64, kid, topic


def cmd_init(
    host_id: str,
    *,
    config_dir: Path | None = None,
    force: bool = False,
) -> str:
    host = validate_host_id(host_id)
    cfg_dir = config_dir or default_config_dir()
    eph_path = cfg_dir / EPH_KEY_FILENAME

    if eph_path.exists() and not force:
        raise ProvisionError(
            f"Refusing to overwrite existing {eph_path}; pass --force to replace"
        )

    _, serialization, X25519PrivateKey, _, _, _ = _import_crypto()
    priv = X25519PrivateKey.generate()
    priv_raw = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )

    write_secret_file(eph_path, _b64url_encode(priv_raw) + "\n")
    pub_b64 = _b64url_encode(pub_raw)
    fp = pubkey_fingerprint(pub_raw)
    return f"PUBKEY host={host} pub={pub_b64} fp={fp}"


def cmd_seal(
    host_id: str,
    pubkey_b64: str,
    *,
    config_dir: Path | None = None,
    api_url: str | None = None,
    topic: str | None = None,
) -> str:
    host = validate_host_id(host_id)
    cfg_dir = config_dir or default_config_dir()

    target_pub = _b64url_decode(pubkey_b64.strip(), label="target pubkey")
    if len(target_pub) != KEY_BYTES:
        raise ProvisionError(f"Expected {KEY_BYTES}-byte X25519 target public key")

    _, serialization, X25519PrivateKey, X25519PublicKey, AESGCM, _ = _import_crypto()
    try:
        target_pub_obj = X25519PublicKey.from_public_bytes(target_pub)
    except Exception as exc:
        raise ProvisionError("Invalid X25519 target public key") from exc

    resolved_api_url, token, key_b64, kid, resolved_topic = _read_local_secrets(
        cfg_dir,
        api_url_override=api_url,
        topic_override=topic,
    )

    sender_priv = X25519PrivateKey.generate()
    sender_pub = sender_priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    try:
        shared_secret = sender_priv.exchange(target_pub_obj)
    except ValueError as exc:
        raise ProvisionError("X25519 key agreement failed (invalid or low-order target public key)") from exc
    aes_key = _derive_key(shared_secret, sender_pub, target_pub, host)

    payload = {
        "v": ENVELOPE_VERSION,
        "api_url": resolved_api_url,
        "token": token,
        "key_b64": key_b64,
        "kid": kid,
        "topic": resolved_topic,
    }
    plaintext = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    nonce = os.urandom(NONCE_BYTES)
    aad = _build_aad(host, sender_pub, target_pub)
    ct = AESGCM(aes_key).encrypt(nonce, plaintext, aad)

    envelope_obj = {
        "v": ENVELOPE_VERSION,
        "host": host,
        "epk": _b64url_encode(sender_pub),
        "fp": pubkey_fingerprint(target_pub),
        "nonce": _b64url_encode(nonce),
        "ct": _b64url_encode(ct),
    }
    envelope_bytes = json.dumps(envelope_obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return f"{ENVELOPE_PREFIX}{_b64url_encode(envelope_bytes)}"


def _parse_envelope(envelope_str: str) -> dict[str, Any]:
    cleaned = (envelope_str or "").strip()
    if not cleaned.startswith(ENVELOPE_PREFIX):
        raise ProvisionError(f"Envelope must start with {ENVELOPE_PREFIX!r}")
    body_b64 = cleaned[len(ENVELOPE_PREFIX):]
    raw_json = _b64url_decode(body_b64, label="envelope")
    try:
        obj = json.loads(raw_json.decode("utf-8"))
    except Exception as exc:
        raise ProvisionError("Malformed envelope JSON") from exc
    if not isinstance(obj, dict):
        raise ProvisionError("Envelope payload must be a JSON object")
    if obj.get("v") != ENVELOPE_VERSION:
        raise ProvisionError(f"Unsupported envelope version: {obj.get('v')!r}")
    for field in ("host", "epk", "fp", "nonce", "ct"):
        if not isinstance(obj.get(field), str) or not obj[field]:
            raise ProvisionError(f"Envelope missing required field: {field}")
    if not FP_HEX_RE.fullmatch(obj["fp"]):
        raise ProvisionError("Envelope fingerprint has invalid format")
    return obj


def cmd_unseal(
    host_id: str,
    envelope_str: str,
    *,
    config_dir: Path | None = None,
    no_env: bool = False,
    env_setter: Callable[[dict[str, str]], None] | None = None,
) -> str:
    host = validate_host_id(host_id)
    cfg_dir = config_dir or default_config_dir()
    eph_path = cfg_dir / EPH_KEY_FILENAME

    if not eph_path.is_file():
        raise ProvisionError(f"Ephemeral private key not found: {eph_path}")

    env_obj = _parse_envelope(envelope_str)
    if env_obj["host"] != host:
        raise ProvisionError(
            f"Envelope host mismatch: expected {host!r}, got {env_obj['host']!r}"
        )

    sender_pub = _b64url_decode(env_obj["epk"], label="envelope epk")
    if len(sender_pub) != KEY_BYTES:
        raise ProvisionError(f"Expected {KEY_BYTES}-byte sender public key in envelope")
    nonce = _b64url_decode(env_obj["nonce"], label="envelope nonce")
    if len(nonce) != NONCE_BYTES:
        raise ProvisionError(f"Expected {NONCE_BYTES}-byte nonce in envelope")
    ct = _b64url_decode(env_obj["ct"], label="envelope ciphertext")
    if len(ct) < 16:
        raise ProvisionError("Envelope ciphertext is too short")

    priv_raw = _b64url_decode(eph_path.read_text(encoding="utf-8").strip(), label="ephemeral key")
    if len(priv_raw) != KEY_BYTES:
        raise ProvisionError(f"Expected {KEY_BYTES}-byte X25519 ephemeral private key")

    _, serialization, X25519PrivateKey, X25519PublicKey, AESGCM, _ = _import_crypto()
    try:
        priv = X25519PrivateKey.from_private_bytes(priv_raw)
        sender_pub_obj = X25519PublicKey.from_public_bytes(sender_pub)
    except Exception as exc:
        raise ProvisionError("Invalid X25519 key material") from exc

    target_pub = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    actual_fp = pubkey_fingerprint(target_pub)
    if not hmac.compare_digest(actual_fp, env_obj["fp"]):
        raise ProvisionError(
            f"Target public key fingerprint mismatch: local={actual_fp} envelope={env_obj['fp']}"
        )

    try:
        shared_secret = priv.exchange(sender_pub_obj)
    except ValueError as exc:
        raise ProvisionError("X25519 key agreement failed (invalid or low-order sender public key)") from exc
    aes_key = _derive_key(shared_secret, sender_pub, target_pub, host)
    aad = _build_aad(host, sender_pub, target_pub)

    try:
        plaintext = AESGCM(aes_key).decrypt(nonce, ct, aad)
    except Exception as exc:
        raise ProvisionError("AES-256-GCM authentication or decryption failed") from exc

    try:
        payload = json.loads(plaintext.decode("utf-8"))
    except Exception as exc:
        raise ProvisionError("Decrypted payload is not valid JSON") from exc

    if not isinstance(payload, dict) or payload.get("v") != ENVELOPE_VERSION:
        raise ProvisionError("Decrypted payload has invalid schema or version")

    api_url = payload.get("api_url")
    token = payload.get("token")
    key_b64 = payload.get("key_b64")
    kid = payload.get("kid")
    topic = payload.get("topic", "")

    if not isinstance(api_url, str) or not api_url.startswith(("https://", "http://")):
        raise ProvisionError("Decrypted payload has invalid api_url")
    if not isinstance(token, str) or not token.strip():
        raise ProvisionError("Decrypted payload has missing token")
    if not isinstance(key_b64, str) or not key_b64.strip():
        raise ProvisionError("Decrypted payload has missing key_b64")
    if not isinstance(topic, str):
        raise ProvisionError("Decrypted payload has invalid topic")

    key_raw = _b64url_decode(key_b64.strip(), label="decrypted bus key")
    if len(key_raw) != KEY_BYTES:
        raise ProvisionError("Decrypted bus key has invalid length")
    computed_kid = bus_key_id(key_raw)
    if not isinstance(kid, str) or not hmac.compare_digest(computed_kid, kid):
        raise ProvisionError("Decrypted bus key fingerprint (kid) mismatch")

    normalized_key_b64 = _b64url_encode(key_raw)
    token_path = cfg_dir / BUS_TOKEN_FILENAME
    key_path = cfg_dir / BUS_KEY_FILENAME

    write_secret_file(token_path, token.strip() + "\n")
    write_secret_file(key_path, normalized_key_b64 + "\n")

    env_set = False
    if not no_env and (env_setter is not None or os.name == "nt"):
        env_values: dict[str, str] = {
            "AGENT_BUS_API_URL": api_url.strip(),
            "AGENT_BUS_TOKEN": token.strip(),
            "AGENT_BUS_KEY_FILE": str(key_path.resolve()),
        }
        if topic.strip():
            env_values["AGENT_BUS_TOPIC"] = topic.strip()
        setter = env_setter or _set_windows_user_env
        setter(env_values)
        env_set = True

    wipe_and_delete(eph_path)
    return (
        f"UNSEALED host={host} kid={computed_kid} api_url={api_url.strip()} "
        f"topic={topic.strip()} env_set={str(env_set).lower()}"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="provision_secrets.py",
        description="Deterministic Plane 1 secret-provisioning CLI (X25519 + HKDF-SHA256 + AES-256-GCM)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Generate ephemeral X25519 keypair on target host")
    p_init.add_argument("--host", required=True, help="Target host identifier")
    p_init.add_argument("--config-dir", type=Path, default=None, help="Config directory override")
    p_init.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing provision-eph.key if present",
    )

    p_seal = sub.add_parser("seal", help="Encrypt local bus secrets for a target host public key")
    p_seal.add_argument("--host", required=True, help="Target host identifier")
    p_seal.add_argument("--pubkey", required=True, help="Target host base64url X25519 public key")
    p_seal.add_argument("--config-dir", type=Path, default=None, help="Config directory override")
    p_seal.add_argument("--api-url", default=None, help="Bus API URL override (else AGENT_BUS_API_URL)")
    p_seal.add_argument("--topic", default=None, help="Bus topic override (else AGENT_BUS_TOPIC)")

    p_unseal = sub.add_parser("unseal", help="Decrypt a sealed envelope on the target host")
    p_unseal.add_argument("--host", required=True, help="Target host identifier")
    src = p_unseal.add_mutually_exclusive_group(required=True)
    src.add_argument("--envelope", default=None, help="SEALED-v1:... envelope string")
    src.add_argument("--stdin", action="store_true", help="Read SEALED-v1:... envelope from stdin")
    p_unseal.add_argument("--config-dir", type=Path, default=None, help="Config directory override")
    p_unseal.add_argument(
        "--no-env",
        action="store_true",
        help="Do not set Windows User environment variables after unsealing",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            line = cmd_init(args.host, config_dir=args.config_dir, force=args.force)
        elif args.command == "seal":
            line = cmd_seal(
                args.host,
                args.pubkey,
                config_dir=args.config_dir,
                api_url=args.api_url,
                topic=args.topic,
            )
        elif args.command == "unseal":
            envelope = sys.stdin.read() if args.stdin else args.envelope
            line = cmd_unseal(
                args.host,
                envelope,
                config_dir=args.config_dir,
                no_env=args.no_env,
            )
        else:
            raise ProvisionError(f"Unknown command: {args.command}")
        print(line)
        return 0
    except ProvisionError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
