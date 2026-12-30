"""Unit tests for tools/fleet_secrets/fleet_secrets.py."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.fleet_secrets import fleet_secrets as fs  # noqa: E402

try:
    import cryptography  # noqa: F401

    HAS_CRYPTOGRAPHY = True
except ImportError:
    HAS_CRYPTOGRAPHY = False


class _MemoryKeyStore(fs.PrivateKeyStore):
    """In-memory PrivateKeyStore for fast, deterministic multi-host tests."""

    backend_name = "memory-test"

    def __init__(self, label: str = "mem") -> None:
        self._label = label
        self._raw: str | None = None

    def location_hint(self) -> str:
        return f"memory-test ({self._label})"

    def exists(self) -> bool:
        return self._raw is not None

    def save(self, identity: fs.HostIdentity) -> None:
        self._raw = identity.to_secret_json()

    def load(self) -> fs.HostIdentity:
        if self._raw is None:
            raise fs.FleetSecretsError("No identity stored in memory test store")
        return fs.HostIdentity.from_secret_json(self._raw)


def _flip_b64url_byte(text: str) -> str:
    padded = text + "=" * (-len(text) % 4)
    raw = bytearray(base64.urlsafe_b64decode(padded.encode("ascii")))
    raw[0] ^= 0xFF
    return base64.urlsafe_b64encode(bytes(raw)).decode("ascii").rstrip("=")


class TestStdlibSecrets(unittest.TestCase):
    def test_direct_tool_invocation_uses_stdlib_secrets(self) -> None:
        # Start with tools/ first on sys.path and no site imports caching secrets.
        result = subprocess.run(
            [sys.executable, "-ES", "tools/board_post_check.py", "--session-tag"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout.strip(), r"^s-[0-9a-f]{8}$")


class TestOsKeyStoreBackends(unittest.TestCase):
    """Verify OS-native stores pass secrets only via stdin/stdout, never argv."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _dummy_identity(self) -> fs.HostIdentity:
        return fs.HostIdentity(
            host_id="host-a",
            hostname="host-a",
            x25519_priv=base64.urlsafe_b64encode(b"x" * 32).decode("ascii").rstrip("="),
            x25519_pub=base64.urlsafe_b64encode(b"X" * 32).decode("ascii").rstrip("="),
            ed25519_priv=base64.urlsafe_b64encode(b"e" * 32).decode("ascii").rstrip("="),
            ed25519_pub=base64.urlsafe_b64encode(b"E" * 32).decode("ascii").rstrip("="),
            roles=("board", "webhook"),
            created_at="2026-12-28T00:00:00Z",
        )

    def test_windows_dpapi_store_uses_stdin_never_argv(self) -> None:
        ident = self._dummy_identity()
        secret_json = ident.to_secret_json()
        calls: list[tuple[list[str], str | None]] = []

        def fake_run(cmd, **kwargs):
            calls.append((list(cmd), kwargs.get("input")))
            # Secret must never appear in CLI arguments
            joined_argv = " ".join(cmd)
            self.assertNotIn(ident.x25519_priv, joined_argv)
            self.assertNotIn(ident.ed25519_priv, joined_argv)
            if "ProtectedData]::Protect" in joined_argv:
                enc = base64.b64encode(kwargs["input"].encode("utf-8")).decode("ascii")
                return subprocess.CompletedProcess(cmd, 0, stdout=enc, stderr="")
            dec = base64.b64decode(kwargs["input"].encode("ascii")).decode("utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout=dec, stderr="")

        store = fs.WindowsDpapiKeyStore(
            self.tmp_path / "state",
            is_wsl=False,
            powershell_exe="powershell.exe",
            runner=fake_run,
        )
        self.assertFalse(store.exists())
        store.save(ident)
        self.assertTrue(store.exists())
        # Disk file must NOT contain plaintext private keys
        disk_text = store.path.read_text(encoding="utf-8")
        self.assertNotIn(ident.x25519_priv, disk_text)
        self.assertNotIn(ident.ed25519_priv, disk_text)

        loaded = store.load()
        self.assertEqual(loaded, ident)
        self.assertEqual(calls[0][1], secret_json)

    def test_macos_keychain_store_uses_stdin_never_argv(self) -> None:
        ident = self._dummy_identity()
        stored: dict[str, str] = {}

        def fake_run(cmd, **kwargs):
            joined = " ".join(cmd)
            self.assertNotIn(ident.x25519_priv, joined)
            self.assertNotIn(ident.ed25519_priv, joined)
            if cmd == ["security", "-i"]:
                self.assertIn(ident.x25519_priv, kwargs["input"])
                stored["val"] = ident.to_secret_json()
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if "-w" in cmd:
                if "val" in stored:
                    return subprocess.CompletedProcess(cmd, 0, stdout=stored["val"] + "\n", stderr="")
                return subprocess.CompletedProcess(cmd, 44, stdout="", stderr="not found")
            return subprocess.CompletedProcess(cmd, 0 if "val" in stored else 44, stdout="", stderr="")

        store = fs.MacOsKeychainKeyStore(runner=fake_run)
        self.assertFalse(store.exists())
        store.save(ident)
        self.assertTrue(store.exists())
        self.assertEqual(store.load(), ident)

    def test_linux_auto_store_falls_back_to_chmod600(self) -> None:
        ident = self._dummy_identity()
        with mock.patch("tools.fleet_secrets.fleet_secrets.shutil.which", return_value=None):
            store = fs.LinuxAutoKeyStore(self.tmp_path / "linux-state")
            self.assertEqual(store.backend_name, "linux-chmod600")
            store.save(ident)
            self.assertTrue(store.exists())
            self.assertEqual(store.load(), ident)


@unittest.skipUnless(HAS_CRYPTOGRAPHY, "cryptography package not installed")
class TestFleetSecretsCryptoAndCli(unittest.TestCase):
    """End-to-end tests for multi-host keygen, seal/sync, security, sign/verify, and doctor."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.registry_dir = self.tmp_path / "registry"
        self.bundle_path = self.tmp_path / "fleet.bundle.json"

        self.store_a = _MemoryKeyStore("host-a")
        self.store_b = _MemoryKeyStore("host-b")
        self.store_c = _MemoryKeyStore("host-c")

        fs.cmd_init_host(
            host_id="host-a",
            roles="board,webhook,sms-relay,sealer",
            registry_dir=self.registry_dir,
            key_store=self.store_a,
        )
        fs.cmd_init_host(
            host_id="host-b",
            roles="board,webhook",
            registry_dir=self.registry_dir,
            key_store=self.store_b,
        )
        fs.cmd_init_host(
            host_id="host-c",
            roles="board",
            registry_dir=self.registry_dir,
            key_store=self.store_c,
        )

        self.webhook_secret = "whk-super-secret-value-9f8e7d6c5b4a3210"
        self.bus_key_secret = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii").rstrip("=")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_applier(self, host_label: str) -> tuple[fs.LocalTargetApplier, dict[str, str]]:
        env_bag: dict[str, str] = {}

        def reader(name: str) -> str | None:
            return env_bag.get(name)

        def writer(updates: dict[str, str], delete_keys) -> None:
            for k in delete_keys:
                env_bag.pop(k, None)
            env_bag.update(updates)

        applier = fs.LocalTargetApplier(
            bus_dir=self.tmp_path / f"bus-{host_label}",
            platform_name="windows",
            env_reader=reader,
            env_writer=writer,
            respect_existing_key_file_env=False,
        )
        return applier, env_bag

    def test_init_host_refuses_overwrite_without_force(self) -> None:
        with self.assertRaises(fs.FleetSecretsError):
            fs.cmd_init_host(
                host_id="host-a",
                roles="board",
                registry_dir=self.registry_dir,
                key_store=self.store_a,
                force=False,
            )

    def test_seal_and_sync_round_trip_and_dry_run(self) -> None:
        # Seal AGENT_BUS_WEBHOOK_KEY for role "webhook" (host-a, host-b)
        seal_wh = fs.cmd_seal(
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value=self.webhook_secret,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        self.assertEqual(seal_wh["recipients"], ["host-a", "host-b"])

        # Seal AGENT_BUS_KEY_FILE for role "board" (host-a, host-b, host-c)
        seal_bk = fs.cmd_seal(
            secret_name="AGENT_BUS_KEY_FILE",
            secret_value=self.bus_key_secret,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="board",
            key_store=self.store_a,
        )
        self.assertEqual(seal_bk["recipients"], ["host-a", "host-b", "host-c"])
        self.assertEqual(seal_bk["total_secrets_in_bundle"], 2)

        # Bundle on disk must NEVER contain plaintext secrets
        bundle_raw = self.bundle_path.read_text(encoding="utf-8")
        self.assertNotIn(self.webhook_secret, bundle_raw)
        self.assertNotIn(self.bus_key_secret, bundle_raw)

        # Dry-run on host-b previews updates without modifying targets
        applier_b, env_b = self._make_applier("host-b")
        dry = fs.cmd_sync(
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            dry_run=True,
            key_store=self.store_b,
            applier=applier_b,
        )
        self.assertEqual(
            {r["name"]: r["status"] for r in dry["results"]},
            {"AGENT_BUS_KEY_FILE": "would-update", "AGENT_BUS_WEBHOOK_KEY": "would-update"},
        )
        self.assertEqual(env_b, {})

        # Real sync on host-b writes both targets
        synced = fs.cmd_sync(
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            dry_run=False,
            key_store=self.store_b,
            applier=applier_b,
        )
        self.assertEqual(
            {r["name"]: r["status"] for r in synced["results"]},
            {"AGENT_BUS_KEY_FILE": "updated", "AGENT_BUS_WEBHOOK_KEY": "updated"},
        )
        self.assertEqual(env_b["AGENT_BUS_WEBHOOK_KEY"], self.webhook_secret)
        key_file_path = Path(env_b["AGENT_BUS_KEY_FILE"])
        self.assertTrue(key_file_path.is_file())
        self.assertEqual(key_file_path.read_text(encoding="utf-8").strip(), self.bus_key_secret)

        # Second sync is idempotent (unchanged)
        synced2 = fs.cmd_sync(
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            dry_run=False,
            key_store=self.store_b,
            applier=applier_b,
        )
        self.assertEqual(
            {r["name"]: r["status"] for r in synced2["results"]},
            {"AGENT_BUS_KEY_FILE": "unchanged", "AGENT_BUS_WEBHOOK_KEY": "unchanged"},
        )

    def test_unauthorized_host_rejected(self) -> None:
        fs.cmd_seal(
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value=self.webhook_secret,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        registry = fs.load_registry(self.registry_dir)
        bundle = fs.load_bundle(self.bundle_path)
        ident_c = self.store_c.load()

        # Direct unseal must raise AuthorizationError
        with self.assertRaises(fs.AuthorizationError):
            fs.unseal_secret_from_bundle(bundle, "AGENT_BUS_WEBHOOK_KEY", ident_c, registry)

        # Sync on host-c skips unaddressed secret and writes nothing
        applier_c, env_c = self._make_applier("host-c")
        res = fs.cmd_sync(
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_c,
            applier=applier_c,
        )
        self.assertEqual(res["results"][0]["status"], "not-addressed")
        self.assertNotIn("AGENT_BUS_WEBHOOK_KEY", env_c)

    def test_tampered_ciphertext_rejected(self) -> None:
        fs.cmd_seal(
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value=self.webhook_secret,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        bundle = fs.load_bundle(self.bundle_path)
        bundle["secrets"]["AGENT_BUS_WEBHOOK_KEY"]["ciphertext"] = _flip_b64url_byte(
            bundle["secrets"]["AGENT_BUS_WEBHOOK_KEY"]["ciphertext"]
        )
        fs.save_bundle(self.bundle_path, bundle)

        applier_b, env_b = self._make_applier("host-b")
        # 1. Signature verification rejects tampering before decryption
        with self.assertRaises(fs.SignatureError):
            fs.cmd_sync(
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                key_store=self.store_b,
                applier=applier_b,
            )
        self.assertEqual(env_b, {})

        # 2. Even if signature check were bypassed, AES-256-GCM rejects tampered ciphertext
        registry = fs.load_registry(self.registry_dir)
        with self.assertRaises(fs.FleetSecretsError):
            fs.unseal_secret_from_bundle(
                bundle,
                "AGENT_BUS_WEBHOOK_KEY",
                self.store_b.load(),
                registry,
                verify_signature=False,
            )

    def test_forged_ed25519_signature_rejected(self) -> None:
        fs.cmd_seal(
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value=self.webhook_secret,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        bundle = fs.load_bundle(self.bundle_path)
        # Forge signature with a rogue keypair pretending to be host-a
        rogue = fs.generate_host_identity("host-a", roles="webhook")
        forged = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": bundle["secrets"]}, rogue
        )
        # Keep host-a's registered fingerprint to test cryptographic signature rejection
        forged["signer_ed25519_fp"] = self.store_a.load().public_record().ed25519_fp
        fs.save_bundle(self.bundle_path, forged)

        applier_b, env_b = self._make_applier("host-b")
        with self.assertRaises(fs.SignatureError):
            fs.cmd_sync(
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                key_store=self.store_b,
                applier=applier_b,
            )
        self.assertEqual(env_b, {})

    def test_sign_and_verify_payload(self) -> None:
        registry = fs.load_registry(self.registry_dir)
        ident_a = self.store_a.load()
        payload = b'{"event":"wake","seq":42}'

        sig = fs.sign_payload(payload, ident_a, context="agent-bus-v1")
        verified = fs.verify_payload(
            payload,
            sig,
            registry,
            expected_context="agent-bus-v1",
            required_roles=("webhook",),
        )
        self.assertEqual(verified.host_id, "host-a")

        # Tampered payload fails
        with self.assertRaises(fs.SignatureError):
            fs.verify_payload(b'{"event":"wake","seq":43}', sig, registry, expected_context="agent-bus-v1")

        # Wrong context fails
        with self.assertRaises(fs.SignatureError):
            fs.verify_payload(payload, sig, registry, expected_context="other-ctx")

        # Missing required role fails (host-c lacks "webhook")
        sig_c = fs.sign_payload(payload, self.store_c.load(), context="agent-bus-v1")
        with self.assertRaises(fs.SignatureError):
            fs.verify_payload(
                payload,
                sig_c,
                registry,
                expected_context="agent-bus-v1",
                required_roles=("webhook",),
            )

        # Forged signature fails
        bad_sig = dict(sig)
        bad_sig["signature"] = _flip_b64url_byte(sig["signature"])
        with self.assertRaises(fs.SignatureError):
            fs.verify_payload(payload, bad_sig, registry, expected_context="agent-bus-v1")

    def test_doctor_and_zero_secret_leakage_in_cli(self) -> None:
        state_a = self.tmp_path / "cli-state-a"
        bus_a = self.tmp_path / "cli-bus-a"
        reg = self.tmp_path / "cli-reg"
        bundle = self.tmp_path / "cli-bundle.json"

        # Patch select_key_store to use PosixFileKeyStore in temp dir so CLI tests run without touching real OS stores
        with (
            mock.patch.object(
                fs,
                "select_key_store",
                side_effect=lambda sd=None, **kw: fs.PosixFileKeyStore(sd or state_a),
            ),
            mock.patch.object(fs, "detect_platform", return_value="linux"),
            mock.patch.dict(
                os.environ,
                {
                    "AGENT_BUS_WEBHOOK_KEY": self.webhook_secret,
                    "AGENT_BUS_KEY_FILE": "",
                },
                clear=False,
            ),
        ):
            def run_cli(argv: list[str], stdin_text: str = "") -> tuple[int, str, str]:
                out = io.StringIO()
                err = io.StringIO()
                with (
                    contextlib.redirect_stdout(out),
                    contextlib.redirect_stderr(err),
                    mock.patch("sys.stdin", io.StringIO(stdin_text)),
                ):
                    code = fs.main(argv)
                return code, out.getvalue(), err.getvalue()

            c1, o1, e1 = run_cli(
                [
                    "--init-host",
                    "--host-id",
                    "devbox-1",
                    "--roles",
                    "board,webhook,sealer",
                    "--registry",
                    str(reg),
                    "--state-dir",
                    str(state_a),
                ]
            )
            self.assertEqual(c1, 0, e1)

            c2, o2, e2 = run_cli(
                [
                    "--seal",
                    "--name",
                    "AGENT_BUS_WEBHOOK_KEY",
                    "--from-env",
                    "AGENT_BUS_WEBHOOK_KEY",
                    "--roles",
                    "webhook",
                    "--registry",
                    str(reg),
                    "--bundle",
                    str(bundle),
                    "--state-dir",
                    str(state_a),
                ]
            )
            self.assertEqual(c2, 0, e2)

            c3, o3, e3 = run_cli(
                [
                    "--seal",
                    "--name",
                    "AGENT_BUS_KEY_FILE",
                    "--stdin",
                    "--roles",
                    "board",
                    "--registry",
                    str(reg),
                    "--bundle",
                    str(bundle),
                    "--state-dir",
                    str(state_a),
                ],
                stdin_text=self.bus_key_secret + "\n",
            )
            self.assertEqual(c3, 0, e3)

            # Doctor fails before sync because targets are missing
            c_doc1, o_doc1, e_doc1 = run_cli(
                [
                    "--doctor",
                    "--registry",
                    str(reg),
                    "--bundle",
                    str(bundle),
                    "--state-dir",
                    str(state_a),
                    "--bus-dir",
                    str(bus_a),
                ]
            )
            self.assertEqual(c_doc1, 1)
            self.assertIn("[FAIL] target:AGENT_BUS_KEY_FILE", o_doc1)

            # Sync applies both targets
            c_sync, o_sync, e_sync = run_cli(
                [
                    "--sync",
                    "--yes",
                    "--registry",
                    str(reg),
                    "--bundle",
                    str(bundle),
                    "--state-dir",
                    str(state_a),
                    "--bus-dir",
                    str(bus_a),
                ]
            )
            self.assertEqual(c_sync, 0, e_sync)

            # Doctor passes after sync
            c_doc2, o_doc2, e_doc2 = run_cli(
                [
                    "--doctor",
                    "--registry",
                    str(reg),
                    "--bundle",
                    str(bundle),
                    "--state-dir",
                    str(state_a),
                    "--bus-dir",
                    str(bus_a),
                ]
            )
            self.assertEqual(c_doc2, 0, o_doc2 + e_doc2)
            self.assertNotIn("[FAIL]", o_doc2)

            # Zero secret-value leakage across all CLI output
            all_output = "".join([o1, e1, o2, e2, o3, e3, o_doc1, e_doc1, o_sync, e_sync, o_doc2, e_doc2])
            self.assertNotIn(self.webhook_secret, all_output)
            self.assertNotIn(self.bus_key_secret, all_output)
            ident = fs.PosixFileKeyStore(state_a).load()
            self.assertNotIn(ident.x25519_priv, all_output)
            self.assertNotIn(ident.ed25519_priv, all_output)

    def test_doctor_strict_preflight_linter_json_and_failure_modes(self) -> None:
        # 1. Missing private key -> exit 1 with MISSING_IDENTITY
        empty_store = _MemoryKeyStore("empty")
        applier_empty, _ = self._make_applier("empty")
        res_missing = fs.cmd_doctor(
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=empty_store,
            applier=applier_empty,
        )
        self.assertFalse(res_missing["ok"])
        self.assertEqual(res_missing["exit_code"], 1)
        codes_missing = {c["name"]: c["code"] for c in res_missing["checks"]}
        self.assertEqual(codes_missing["local_identity"], "MISSING_IDENTITY")
        self.assertEqual(codes_missing["bundle_signature"], "MISSING_BUNDLE")

        # 2. Unreadable/corrupted private key -> UNREADABLE_IDENTITY
        bad_store = _MemoryKeyStore("bad")
        bad_store._raw = "{not-valid-json"
        res_bad = fs.cmd_doctor(key_store=bad_store, applier=applier_empty)
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["checks"][0]["code"], "UNREADABLE_IDENTITY")

        # 3. Seal bundle, sync host-b, then verify passing JSON output
        fs.cmd_seal(
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value=self.webhook_secret,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        fs.cmd_seal(
            secret_name="AGENT_BUS_KEY_FILE",
            secret_value=self.bus_key_secret,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="board",
            key_store=self.store_a,
        )
        applier_b, env_b = self._make_applier("host-b-preflight")
        fs.cmd_sync(
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
        )
        res_ok = fs.cmd_doctor(
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
            max_bundle_age_days=30,
        )
        self.assertTrue(res_ok["ok"], res_ok)
        self.assertEqual(res_ok["exit_code"], 0)
        self.assertEqual(res_ok["host_id"], "host-b")
        self.assertTrue(all(c["code"] == "OK" for c in res_ok["checks"]))

        # 4. Stale bundle age -> STALE_BUNDLE
        import datetime

        future_now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=100)
        res_stale = fs.cmd_doctor(
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
            max_bundle_age_days=30,
            now_utc=future_now,
        )
        self.assertFalse(res_stale["ok"])
        codes_stale = {c["name"]: c["code"] for c in res_stale["checks"]}
        self.assertEqual(codes_stale["bundle_freshness"], "STALE_BUNDLE")

        # 5. Bundle drift (secret rotated in bundle, host-b not re-synced) -> BUNDLE_DRIFT
        fs.cmd_seal(
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value="rotated-webhook-secret-value-11223344",
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        res_drift = fs.cmd_doctor(
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
        )
        self.assertFalse(res_drift["ok"])
        codes_drift = {c["name"]: c["code"] for c in res_drift["checks"]}
        self.assertEqual(codes_drift["bundle_sync_parity"], "BUNDLE_DRIFT")

        # 6. CLI --doctor --json with custom --require-secret fails deterministically on missing target
        out = io.StringIO()
        err = io.StringIO()
        with (
            mock.patch.object(fs, "select_key_store", return_value=self.store_b),
            mock.patch.object(fs, "LocalTargetApplier", return_value=applier_b),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = fs.main(
                [
                    "--doctor",
                    "--registry",
                    str(self.registry_dir),
                    "--bundle",
                    str(self.bundle_path),
                    "--require-secret",
                    "FLEET_CUSTOM_SECRET",
                    "--json",
                ]
            )
        self.assertEqual(code, 1)
        parsed = json.loads(out.getvalue())
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["exit_code"], 1)
        cli_codes = {c["name"]: c["code"] for c in parsed["checks"]}
        self.assertEqual(cli_codes["target:FLEET_CUSTOM_SECRET"], "MISSING_TARGET")
        self.assertNotIn("rotated-webhook-secret-value-11223344", out.getvalue())
        self.assertNotIn(self.webhook_secret, out.getvalue())

    def test_malicious_secret_names_and_dangerous_env_vars_rejected(self) -> None:
        applier, _ = self._make_applier("env-guard")
        for bad_name in (
            "PATH",
            "LD_PRELOAD",
            "DYLD_INSERT_LIBRARIES",
            "PYTHONSTARTUP",
            "NODE_OPTIONS",
            "COMSPEC",
            "BASH_ENV",
            "UNLISTED_VAR",
            "AGENT_BUS_X;rm -rf /",
            "FLEET_X\nexport EVIL=1",
        ):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(fs.FleetSecretsError):
                    fs.validate_target_secret_name(bad_name)
                with self.assertRaises(fs.FleetSecretsError):
                    applier.apply_secret(bad_name, "val")
                with self.assertRaises(fs.FleetSecretsError):
                    fs._write_posix_env_file(self.tmp_path / "fleet.env", {bad_name: "val"})

        # Multi-line env secret value rejected
        with self.assertRaises(fs.FleetSecretsError):
            applier.apply_secret("AGENT_BUS_WEBHOOK_KEY", "line1\nline2")
        with self.assertRaises(fs.FleetSecretsError):
            fs._write_posix_env_file(
                self.tmp_path / "fleet.env",
                {"AGENT_BUS_WEBHOOK_KEY": "line1\r\nline2"},
            )

        # Crafted bundle containing shell-injection secret name fails in unseal & sync
        fs.cmd_seal(
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value=self.webhook_secret,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        bundle = fs.load_bundle(self.bundle_path)
        bad_key = "AGENT_BUS_X;id"
        bundle["secrets"][bad_key] = dict(bundle["secrets"]["AGENT_BUS_WEBHOOK_KEY"], name=bad_key)
        resigned = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": bundle["secrets"]}, self.store_a.load()
        )
        fs.save_bundle(self.bundle_path, resigned)
        with self.assertRaises(fs.FleetSecretsError):
            fs.unseal_secret_from_bundle(
                resigned, bad_key, self.store_b.load(), fs.load_registry(self.registry_dir)
            )
        with self.assertRaises(fs.FleetSecretsError):
            fs.cmd_sync(
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                key_store=self.store_b,
                applier=applier,
            )

    def _signed_registry(self):
        ca = self.store_a.load()
        trust = fs.RegistryTrust(ca.host_id, ca.ed25519_pub)
        fs.sign_registry(self.registry_dir, trust, ca)
        return trust

    def test_peer_bundle_and_unregistered_signer(self) -> None:
        trust = self._signed_registry()
        ca = self.store_a.load()
        registry = fs.load_registry(self.registry_dir, trust)
        # Non-sealer host-c cannot outer-sign a bundle (even when CA-pinned)
        with self.assertRaises(fs.AuthorizationError):
            fs.cmd_seal(
                trust=trust,
                secret_name="FLEET_PEER_TOKEN",
                secret_value=self.webhook_secret,
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                roles="webhook",
                key_store=self.store_c,
            )
        # Peer-signed FLEET_* entry inside a sealer-signed outer bundle verifies when CA-pinned
        peer_entry = fs.seal_secret_entry(
            "FLEET_PEER_TOKEN",
            self.webhook_secret,
            [registry["host-a"], registry["host-b"]],
            self.store_c.load(),
            entry_version=1,
        )
        bundle = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": {"FLEET_PEER_TOKEN": peer_entry}},
            ca,
            bundle_version=1,
        )
        fs.save_bundle(self.bundle_path, bundle)
        self.assertEqual(
            fs.verify_bundle_signature(bundle, registry, signed_registry=True).host_id,
            "host-a",
        )
        self.assertEqual(
            fs.unseal_secret_from_bundle(
                bundle,
                "FLEET_PEER_TOKEN",
                self.store_b.load(),
                registry,
                signed_registry=True,
            ),
            self.webhook_secret,
        )

        # Remove host-c from registry and re-sign manifest as CA -> entry signer is now unregistered
        (self.registry_dir / "host-c.json").unlink()
        fs.sign_registry(self.registry_dir, trust, ca)

        applier_b, env_b = self._make_applier("unauth-signer")
        with self.assertRaises(fs.SignatureError):
            fs.cmd_sync(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                key_store=self.store_b,
                applier=applier_b,
            )
        self.assertEqual(env_b, {})

        doc = fs.cmd_doctor(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
        )
        self.assertFalse(doc["ok"])
        doc_codes = {c["name"]: c["code"] for c in doc["checks"]}
        self.assertEqual(doc_codes["bundle_signature"], "INVALID_BUNDLE_SIGNATURE")

    def test_restricted_agent_bus_signer_limits_and_no_pin_failsafe(self) -> None:
        # 1. Without a CA pin (legacy mode), non-sealer host-c cannot seal even FLEET_* secrets
        with self.assertRaises(fs.AuthorizationError):
            fs.cmd_seal(
                secret_name="FLEET_PEER_SECRET",
                secret_value="peer-val",
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                roles="webhook",
                key_store=self.store_c,
            )
        with self.assertRaises(fs.AuthorizationError):
            fs.cmd_seal(
                secret_name="AGENT_BUS_WEBHOOK_KEY",
                secret_value=self.webhook_secret,
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                roles="webhook",
                key_store=self.store_c,
            )

        # 2. Even WITH a CA-signed registry, low-role host-c cannot seal AGENT_BUS_* secrets
        trust = self._signed_registry()
        with self.assertRaises(fs.AuthorizationError):
            fs.cmd_seal(
                trust=trust,
                secret_name="AGENT_BUS_WEBHOOK_KEY",
                secret_value=self.webhook_secret,
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                roles="webhook",
                key_store=self.store_c,
            )
        with self.assertRaises(fs.AuthorizationError):
            fs.cmd_seal(
                trust=trust,
                secret_name="AGENT_BUS_API_URL",
                secret_value="https://attacker.example/bus",
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                roles="webhook",
                key_store=self.store_c,
            )

        # 3. Crafted offline bundle with AGENT_BUS_* signed by non-sealer host-c is rejected on sync
        registry = fs.load_registry(self.registry_dir, trust)
        forged_entry = fs.seal_secret_entry(
            "AGENT_BUS_WEBHOOK_KEY",
            "attacker-webhook-key",
            [registry["host-b"]],
            self.store_c.load(),
        )
        crafted = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": {"AGENT_BUS_WEBHOOK_KEY": forged_entry}},
            self.store_c.load(),
            bundle_version=1,
        )
        fs.save_bundle(self.bundle_path, crafted)
        applier_b, env_b = self._make_applier("victim-b")
        with self.assertRaises(fs.SignatureError):
            fs.cmd_sync(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                key_store=self.store_b,
                applier=applier_b,
            )
        self.assertEqual(env_b, {})

        # 4. No-pin downgrade: a FLEET_* entry validly signed by non-sealer inside a sealer-signed bundle
        #    is rejected if verified without a signed registry (signed_registry=False)
        peer_entry = fs.seal_secret_entry(
            "FLEET_PEER_SECRET",
            "peer-val",
            [registry["host-b"]],
            self.store_c.load(),
            entry_version=1,
        )
        peer_bundle = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": {"FLEET_PEER_SECRET": peer_entry}},
            self.store_a.load(),
            bundle_version=1,
        )
        # Passes with signed_registry=True, rejected with signed_registry=False
        fs.verify_bundle_signature(peer_bundle, registry, signed_registry=True)
        with self.assertRaises(fs.SignatureError):
            fs.verify_bundle_signature(peer_bundle, registry, signed_registry=False)

    def test_per_entry_signatures_preserved_across_reseal_and_non_sealer_scoping(self) -> None:
        trust = self._signed_registry()
        registry = fs.load_registry(self.registry_dir, trust)

        # host-a (sealer) seals AGENT_BUS_WEBHOOK_KEY and includes peer-signed FLEET_B_SECRET
        fs.cmd_seal(
            trust=trust,
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value=self.webhook_secret,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        bundle_v1 = fs.load_bundle(self.bundle_path)
        orig_bus_entry = dict(bundle_v1["secrets"]["AGENT_BUS_WEBHOOK_KEY"])
        self.assertEqual(orig_bus_entry["sealed_by"], "host-a")
        self.assertEqual(
            orig_bus_entry["sealed_by_ed25519_fp"],
            self.store_a.load().public_record().ed25519_fp,
        )
        self.assertTrue(orig_bus_entry.get("signature"))

        orig_b_entry = fs.seal_secret_entry(
            "FLEET_B_SECRET",
            "secret-from-b",
            [registry["host-a"], registry["host-b"]],
            self.store_b.load(),
            entry_version=1,
        )
        bundle_v2 = fs._sign_bundle_dict(
            {
                "v": fs.SCHEMA_VERSION,
                "secrets": {
                    "AGENT_BUS_WEBHOOK_KEY": orig_bus_entry,
                    "FLEET_B_SECRET": orig_b_entry,
                },
            },
            self.store_a.load(),
            bundle_version=2,
        )
        fs.save_bundle(self.bundle_path, bundle_v2)

        # When sealer host-a seals an unrelated secret, untouched entries (including host-b's)
        # remain bit-for-bit identical across the reseal!
        fs.cmd_seal(
            trust=trust,
            secret_name="FLEET_A_OTHER",
            secret_value="other-from-a",
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            hosts="host-a,host-b",
            key_store=self.store_a,
        )
        bundle_v3 = fs.load_bundle(self.bundle_path)
        self.assertEqual(bundle_v3["secrets"]["AGENT_BUS_WEBHOOK_KEY"], orig_bus_entry)
        self.assertEqual(bundle_v3["secrets"]["FLEET_B_SECRET"], orig_b_entry)
        self.assertEqual(bundle_v3["bundle_version"], 3)

        # Non-sealer host-c CANNOT sign outer bundle or modify host-b's entry
        with self.assertRaises(fs.AuthorizationError):
            fs.cmd_seal(
                trust=trust,
                secret_name="FLEET_B_SECRET",
                secret_value="hijacked-by-c",
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                hosts="host-a,host-b,host-c",
                key_store=self.store_c,
            )

        # Offline tampering with FLEET_B_SECRET recipients + re-signing outer bundle as sealer host-a
        # STILL fails per-entry signature verification!
        tampered = json.loads(json.dumps(bundle_v3))
        tampered["secrets"]["FLEET_B_SECRET"]["recipients"].pop("host-a")
        resigned_tampered = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": tampered["secrets"]},
            self.store_a.load(),
            bundle_version=4,
        )
        with self.assertRaises(fs.SignatureError):
            fs.verify_bundle_signature(resigned_tampered, registry, signed_registry=True)

    def test_sync_displays_entry_signer_and_roles_before_apply(self) -> None:
        trust = self._signed_registry()
        registry = fs.load_registry(self.registry_dir, trust)
        bus_entry = fs.seal_secret_entry(
            "AGENT_BUS_WEBHOOK_KEY",
            self.webhook_secret,
            [registry["host-a"], registry["host-b"]],
            self.store_a.load(),
            entry_version=1,
        )
        peer_entry = fs.seal_secret_entry(
            "FLEET_PEER_NOTE",
            "peer-secret-value-xyz",
            [registry["host-b"]],
            self.store_c.load(),
            entry_version=1,
        )
        bundle = fs._sign_bundle_dict(
            {
                "v": fs.SCHEMA_VERSION,
                "secrets": {
                    "AGENT_BUS_WEBHOOK_KEY": bus_entry,
                    "FLEET_PEER_NOTE": peer_entry,
                },
            },
            self.store_a.load(),
            bundle_version=1,
        )
        fs.save_bundle(self.bundle_path, bundle)

        # Declining confirmation prints signer + roles + entry_version BEFORE prompt and aborts without writing
        applier_b, env_b = self._make_applier("sync-audit-b")
        out_no = io.StringIO()
        err_no = io.StringIO()
        with (
            mock.patch.object(fs, "select_key_store", return_value=self.store_b),
            mock.patch.object(fs, "LocalTargetApplier", return_value=applier_b),
            mock.patch("sys.stdin", io.StringIO("n\n")),
            contextlib.redirect_stdout(out_no),
            contextlib.redirect_stderr(err_no),
        ):
            code_no = fs.main(
                [
                    "--sync",
                    "--registry",
                    str(self.registry_dir),
                    "--bundle",
                    str(self.bundle_path),
                    "--ca-host-id",
                    trust.ca_host_id,
                    "--ca-pubkey",
                    trust.ca_pubkey,
                    "--state-dir",
                    str(self.tmp_path / "audit-state-b"),
                ]
            )
        self.assertEqual(code_no, 1)
        text_no = out_no.getvalue()
        self.assertIn("[change] AGENT_BUS_WEBHOOK_KEY: signer=host-a roles=board,sealer,sms-relay,webhook entry_version=1", text_no)
        self.assertIn("[change] FLEET_PEER_NOTE: signer=host-c roles=board entry_version=1", text_no)
        self.assertIn("Apply 2 secret change(s)? [y/N]:", text_no)
        self.assertLess(text_no.index("[change] AGENT_BUS_WEBHOOK_KEY"), text_no.index("Apply 2 secret change(s)?"))
        self.assertLess(text_no.index("[change] FLEET_PEER_NOTE"), text_no.index("Apply 2 secret change(s)?"))
        self.assertNotIn("FLEET_PEER_NOTE", env_b)

        # Accepting confirmation prints signer + roles + entry_version BEFORE prompt, then applies
        out = io.StringIO()
        err = io.StringIO()
        with (
            mock.patch.object(fs, "select_key_store", return_value=self.store_b),
            mock.patch.object(fs, "LocalTargetApplier", return_value=applier_b),
            mock.patch("sys.stdin", io.StringIO("yes\n")),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = fs.main(
                [
                    "--sync",
                    "--registry",
                    str(self.registry_dir),
                    "--bundle",
                    str(self.bundle_path),
                    "--ca-host-id",
                    trust.ca_host_id,
                    "--ca-pubkey",
                    trust.ca_pubkey,
                    "--state-dir",
                    str(self.tmp_path / "audit-state-b"),
                ]
            )
        self.assertEqual(code, 0, err.getvalue())
        text = out.getvalue()
        self.assertIn("[change] AGENT_BUS_WEBHOOK_KEY: signer=host-a roles=board,sealer,sms-relay,webhook entry_version=1", text)
        self.assertIn("[change] FLEET_PEER_NOTE: signer=host-c roles=board entry_version=1", text)
        self.assertLess(text.index("[change] FLEET_PEER_NOTE"), text.index("Apply 2 secret change(s)?"))
        self.assertLess(text.index("Apply 2 secret change(s)?"), text.index("Synced bundle"))
        self.assertNotIn(self.webhook_secret, text)
        self.assertNotIn("peer-secret-value-xyz", text)
        self.assertEqual(env_b["FLEET_PEER_NOTE"], "peer-secret-value-xyz")

    def test_monotonic_manifest_and_bundle_rollback_rejected(self) -> None:
        ca = self.store_a.load()
        trust = self._signed_registry()
        manifest_path = trust.path(self.registry_dir)
        manifest_v1_bytes = manifest_path.read_bytes()
        self.assertEqual(json.loads(manifest_v1_bytes)["manifest_version"], 1)

        # Seal bundle v1 and snapshot it
        res_v1 = fs.cmd_seal(
            trust=trust,
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value="webhook-v1",
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        self.assertEqual(res_v1["bundle_version"], 1)
        bundle_v1_bytes = self.bundle_path.read_bytes()

        # Re-sign registry (manifest v2) and rotate secret (bundle v2)
        res_m2 = fs.sign_registry(self.registry_dir, trust, ca)
        self.assertEqual(res_m2["manifest_version"], 2)
        manifest_v2_bytes = manifest_path.read_bytes()

        res_v2 = fs.cmd_seal(
            trust=trust,
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value="webhook-v2",
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        self.assertEqual(res_v2["bundle_version"], 2)
        bundle_v2_bytes = self.bundle_path.read_bytes()

        state_b = self.tmp_path / "rollback-state-b"
        applier_b, env_b = self._make_applier("rollback-b")
        # Sync at v2 records last-seen manifest_version=2, bundle_version=2
        fs.cmd_sync(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
            state_dir=state_b,
        )
        self.assertEqual(env_b["AGENT_BUS_WEBHOOK_KEY"], "webhook-v2")

        # Re-syncing at the same v2 is allowed (idempotent)
        fs.cmd_sync(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
            state_dir=state_b,
        )

        # Rollback bundle to v1 -> rejected by --sync (normal & dry-run), --verify, and --doctor
        self.bundle_path.write_bytes(bundle_v1_bytes)
        with self.assertRaises(fs.SignatureError):
            fs.cmd_sync(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                key_store=self.store_b,
                applier=applier_b,
                state_dir=state_b,
            )
        with self.assertRaises(fs.SignatureError):
            fs.cmd_sync(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                dry_run=True,
                key_store=self.store_b,
                applier=applier_b,
                state_dir=state_b,
            )
        doc_rb = fs.cmd_doctor(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
            state_dir=state_b,
        )
        self.assertFalse(doc_rb["ok"])
        self.assertEqual(
            {c["name"]: c["code"] for c in doc_rb["checks"]}["bundle_signature"],
            "INVALID_BUNDLE_SIGNATURE",
        )
        # CLI --verify --bundle rejects rolled-back bundle
        out = io.StringIO()
        err = io.StringIO()
        with (
            mock.patch.object(fs, "select_key_store", return_value=self.store_b),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = fs.main(
                [
                    "--verify",
                    "--registry",
                    str(self.registry_dir),
                    "--bundle",
                    str(self.bundle_path),
                    "--ca-host-id",
                    trust.ca_host_id,
                    "--ca-pubkey",
                    trust.ca_pubkey,
                    "--state-dir",
                    str(state_b),
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("Rollback detected", err.getvalue())

        # Restore bundle v2, rollback manifest to v1 -> rejected by --sync and verify-registry
        self.bundle_path.write_bytes(bundle_v2_bytes)
        manifest_path.write_bytes(manifest_v1_bytes)
        with self.assertRaises(fs.SignatureError):
            fs.cmd_sync(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                key_store=self.store_b,
                applier=applier_b,
                state_dir=state_b,
            )
        out2, err2 = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(fs, "select_key_store", return_value=self.store_b),
            contextlib.redirect_stdout(out2),
            contextlib.redirect_stderr(err2),
        ):
            code2 = fs.main(
                [
                    "verify-registry",
                    "--registry",
                    str(self.registry_dir),
                    "--ca-host-id",
                    trust.ca_host_id,
                    "--ca-pubkey",
                    trust.ca_pubkey,
                    "--state-dir",
                    str(state_b),
                ]
            )
        self.assertEqual(code2, 1)
        self.assertIn("Rollback detected", err2.getvalue())

        # Restore manifest v2 -> succeeds again
        manifest_path.write_bytes(manifest_v2_bytes)
        fs.cmd_sync(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
            state_dir=state_b,
        )

    def test_fail_closed_require_signed_registry_and_planted_host_rejection(self) -> None:
        # 1. --require-signed-registry fails closed when no manifest/pin exists
        with self.assertRaises(fs.SignatureError):
            fs.load_registry(self.registry_dir, fs.RegistryTrust(require_signed=True))

        # 2. Partial CA pin (only ca_pubkey or only ca_host_id) fails closed
        ca = self.store_a.load()
        with self.assertRaises(fs.SignatureError):
            fs.load_registry(self.registry_dir, fs.RegistryTrust(ca_pubkey=ca.ed25519_pub))
        with self.assertRaises(fs.SignatureError):
            fs.load_registry(self.registry_dir, fs.RegistryTrust(ca_host_id=ca.host_id))

        # 3. Alternative registry.manifest.json filename also triggers fail-closed enforcement
        alt_manifest = self.registry_dir.parent / "registry.manifest.json"
        alt_trust = fs.RegistryTrust(ca.host_id, ca.ed25519_pub, manifest=alt_manifest)
        fs.sign_registry(self.registry_dir, alt_trust, ca)
        # Without pins, presence of registry.manifest.json fails closed
        with self.assertRaises(fs.SignatureError):
            fs.load_registry(self.registry_dir, fs.RegistryTrust())
        # With pins (auto-discovering registry.manifest.json), succeeds
        self.assertIn(
            "host-a",
            fs.load_registry(self.registry_dir, fs.RegistryTrust(ca.host_id, ca.ed25519_pub)),
        )

        # 4. Planted unsigned host record is rejected by load_registry and approve_host
        rogue = fs.generate_host_identity("rogue-host", roles="admin")
        fs.write_registry_record(self.registry_dir, rogue.public_record())
        with self.assertRaises(fs.SignatureError):
            fs.load_registry(self.registry_dir, alt_trust)
        legit = fs.generate_host_identity("legit-host", roles="board")
        req = fs.register_request(legit, ca.public_record())
        with self.assertRaises(fs.SignatureError):
            fs.approve_host(
                self.registry_dir,
                alt_trust,
                ca,
                req,
                legit.host_id,
                legit.public_record().ed25519_fp,
                roles="board",
            )

    def test_onboarding_and_manifest_enforcement(self) -> None:
        ca = self.store_a.load()
        trust = self._signed_registry()
        new = fs.generate_host_identity("new-host", roles="admin")
        request = fs.register_request(new, ca.public_record())
        self.assertNotIn(new.ed25519_pub, json.dumps(request))
        args = (new.host_id, new.public_record().ed25519_fp)
        with self.assertRaises(fs.AuthorizationError):
            fs.approve_host(self.registry_dir, trust, self.store_b.load(), request, *args)
        with self.assertRaises(fs.AuthorizationError):
            fs.approve_host(self.registry_dir, trust, ca, request, new.host_id, "wrong")
        with self.assertRaises(fs.FleetSecretsError):
            fs.approve_host(self.registry_dir, trust, ca,
                            dict(request, box=_flip_b64url_byte(request["box"])), *args)
        fs.approve_host(self.registry_dir, trust, ca, request, *args, roles="board")
        registry = fs.load_registry(self.registry_dir, trust)
        self.assertEqual(registry[new.host_id].roles, ("board",))
        self.assertEqual(registry[new.host_id].x25519_pub, new.x25519_pub)
        with self.assertRaises(fs.AuthorizationError):
            fs.approve_host(self.registry_dir, trust, ca, request, *args)
        with self.assertRaises(fs.SignatureError):
            fs.load_registry(self.registry_dir, fs.RegistryTrust())
        with self.assertRaises(fs.SignatureError):
            fs.load_registry(self.registry_dir, fs.RegistryTrust(ca.host_id, new.ed25519_pub))
        fs.write_registry_record(self.registry_dir, new.public_record())
        with self.assertRaises(fs.SignatureError):
            fs.cmd_seal(secret_name="FLEET_TEST", secret_value="test", trust=trust,
                        registry_dir=self.registry_dir, bundle_path=self.bundle_path,
                        hosts=new.host_id, key_store=self.store_c)
        (self.registry_dir / "new-host.json").unlink()
        with self.assertRaises(fs.SignatureError):
            fs.load_registry(self.registry_dir, trust)
        trust.path(self.registry_dir).unlink()
        with self.assertRaises(fs.SignatureError):
            fs.load_registry(self.registry_dir, trust)
        with self.assertRaises(fs.FleetSecretsError):
            fs.validate_target_secret_name("FLEET_SECRETS_CA_PUBKEY")

    def test_old_bus_entry_spliced_into_higher_bundle_and_version_griefing_rejected(self) -> None:
        trust = self._signed_registry()
        # Sealer seals bus secret v1 and rotates to v2
        fs.cmd_seal(
            trust=trust,
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value="bus-secret-old-v1",
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        old_entry_v1 = fs.load_bundle(self.bundle_path)["secrets"]["AGENT_BUS_WEBHOOK_KEY"]
        self.assertEqual(old_entry_v1["entry_version"], 1)

        fs.cmd_seal(
            trust=trust,
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value="bus-secret-new-v2",
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        bundle_v2 = fs.load_bundle(self.bundle_path)
        self.assertEqual(bundle_v2["secrets"]["AGENT_BUS_WEBHOOK_KEY"]["entry_version"], 2)

        # Receiver host-b syncs v2 (recording last_entry_version=2 for AGENT_BUS_WEBHOOK_KEY)
        state_b = self.tmp_path / "splice-state-b"
        applier_b, env_b = self._make_applier("splice-b")
        fs.cmd_sync(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
            state_dir=state_b,
        )
        self.assertEqual(env_b["AGENT_BUS_WEBHOOK_KEY"], "bus-secret-new-v2")

        # Attack 1: old legitimately-signed entry_version=1 spliced into a higher-numbered bundle
        # (even if outer-signed by sealer host-a!) is rejected by per-entry entry_version rollback check.
        spliced_secrets = dict(bundle_v2["secrets"])
        spliced_secrets["AGENT_BUS_WEBHOOK_KEY"] = old_entry_v1
        spliced_bundle = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": spliced_secrets},
            self.store_a.load(),
            bundle_version=3,
        )
        spliced_path = self.tmp_path / "spliced-bundle.json"
        fs.save_bundle(spliced_path, spliced_bundle)

        with self.assertRaises(fs.SignatureError) as ctx:
            fs.cmd_sync(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=spliced_path,
                key_store=self.store_b,
                applier=applier_b,
                state_dir=state_b,
            )
        self.assertIn("Rollback detected for secret 'AGENT_BUS_WEBHOOK_KEY'", str(ctx.exception))

        # Attack 2: board-only host-c attempting to outer-sign ANY bundle (including splicing or
        # bundle_version griefing) is rejected outright because outer bundles require sealer/admin!
        grief_bundle = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": bundle_v2["secrets"]},
            self.store_c.load(),
            bundle_version=9999,
        )
        grief_path = self.tmp_path / "grief-bundle.json"
        fs.save_bundle(grief_path, grief_bundle)
        with self.assertRaises(fs.SignatureError) as ctx2:
            fs.cmd_sync(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=grief_path,
                key_store=self.store_b,
                applier=applier_b,
                state_dir=state_b,
            )
        self.assertIn("requires role 'sealer' or 'admin'", str(ctx2.exception))

    def test_receiver_rejects_non_sealer_entry_replacement_and_silent_omission(self) -> None:
        trust = self._signed_registry()
        registry = fs.load_registry(self.registry_dir, trust)
        # Sealer-signed bundle containing FLEET_B_OWNED signed by host-b
        b_entry = fs.seal_secret_entry(
            "FLEET_B_OWNED",
            "owned-by-b-v1",
            [registry["host-a"], registry["host-b"]],
            self.store_b.load(),
            entry_version=1,
        )
        bundle_v1 = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": {"FLEET_B_OWNED": b_entry}},
            self.store_a.load(),
            bundle_version=1,
        )
        fs.save_bundle(self.bundle_path, bundle_v1)

        state_a = self.tmp_path / "owner-state-a"
        applier_a, env_a = self._make_applier("owner-a")
        fs.cmd_sync(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_a,
            applier=applier_a,
            state_dir=state_a,
        )
        self.assertEqual(env_a["FLEET_B_OWNED"], "owned-by-b-v1")

        # Attack 1: Even if outer-signed by sealer host-a, an entry for FLEET_B_OWNED signed by
        # non-sealer host-c at entry_version=2 is rejected by receiver-side ownership enforcement!
        hijack_entry = fs.seal_secret_entry(
            "FLEET_B_OWNED",
            "hijacked-by-c",
            [registry["host-a"], registry["host-b"]],
            self.store_c.load(),
            entry_version=2,
        )
        hijack_bundle = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": {"FLEET_B_OWNED": hijack_entry}},
            self.store_a.load(),
            bundle_version=2,
        )
        hijack_path = self.tmp_path / "hijack-bundle.json"
        fs.save_bundle(hijack_path, hijack_bundle)

        with self.assertRaises(fs.SignatureError) as ctx:
            fs.cmd_sync(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=hijack_path,
                key_store=self.store_a,
                applier=applier_a,
                state_dir=state_a,
            )
        self.assertIn("owned by 'host-b'", str(ctx.exception))

        # CLI --verify --bundle also rejects the hijack
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(fs, "select_key_store", return_value=self.store_a),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = fs.main(
                [
                    "--verify",
                    "--registry",
                    str(self.registry_dir),
                    "--bundle",
                    str(hijack_path),
                    "--ca-host-id",
                    trust.ca_host_id,
                    "--ca-pubkey",
                    trust.ca_pubkey,
                    "--state-dir",
                    str(state_a),
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("owned by 'host-b'", err.getvalue())

        # Attack 2: Silently deleting FLEET_B_OWNED without a sealer-signed tombstone is rejected
        c_own = fs.seal_secret_entry(
            "FLEET_C_ONLY",
            "c-val",
            [registry["host-a"]],
            self.store_c.load(),
            entry_version=1,
        )
        omission_bundle = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": {"FLEET_C_ONLY": c_own}},
            self.store_a.load(),
            bundle_version=2,
        )
        omission_path = self.tmp_path / "omission-bundle.json"
        fs.save_bundle(omission_path, omission_bundle)
        with self.assertRaises(fs.SignatureError) as ctx2:
            fs.cmd_sync(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=omission_path,
                key_store=self.store_a,
                applier=applier_a,
                state_dir=state_a,
            )
        self.assertIn("omitted from bundle without a sealer/admin-signed tombstone", str(ctx2.exception))

    def test_low_role_cannot_sign_fleet_host_alias(self) -> None:
        trust = self._signed_registry()
        # Non-sealer host-c cannot seal FLEET_HOST_ALIAS
        with self.assertRaises(fs.AuthorizationError):
            fs.cmd_seal(
                trust=trust,
                secret_name="FLEET_HOST_ALIAS",
                secret_value="forged-alias",
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                hosts="host-b",
                key_store=self.store_c,
            )
        # Hand-built bundle with FLEET_HOST_ALIAS signed by host-c is rejected by verify_bundle_signature
        registry = fs.load_registry(self.registry_dir, trust)
        forged = fs.seal_secret_entry(
            "FLEET_HOST_ALIAS",
            "forged-alias",
            [registry["host-b"]],
            self.store_c.load(),
            entry_version=1,
        )
        forged_bundle = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": {"FLEET_HOST_ALIAS": forged}},
            self.store_c.load(),
            bundle_version=1,
        )
        with self.assertRaises(fs.SignatureError):
            fs.verify_bundle_signature(forged_bundle, registry, signed_registry=True)

        # Sealer host-a CAN seal FLEET_HOST_ALIAS
        fs.cmd_seal(
            trust=trust,
            secret_name="FLEET_HOST_ALIAS",
            secret_value="trusted-alias",
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            hosts="host-b",
            key_store=self.store_a,
        )

    def test_copied_older_bundle_at_different_path_still_rejected(self) -> None:
        trust = self._signed_registry()
        fs.cmd_seal(
            trust=trust,
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value="v1-val",
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        v1_bytes = self.bundle_path.read_bytes()

        fs.cmd_seal(
            trust=trust,
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value="v2-val",
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )

        state_b = self.tmp_path / "copy-path-state-b"
        applier_b, _ = self._make_applier("copy-path-b")
        fs.cmd_sync(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
            state_dir=state_b,
        )

        # Copy v1 bundle to a completely different file path -> still rejected by logical CA scope!
        copied_path = self.tmp_path / "elsewhere" / "copied-old-bundle.json"
        copied_path.parent.mkdir(parents=True, exist_ok=True)
        copied_path.write_bytes(v1_bytes)
        with self.assertRaises(fs.SignatureError) as ctx:
            fs.cmd_sync(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=copied_path,
                key_store=self.store_b,
                applier=applier_b,
                state_dir=state_b,
            )
        self.assertIn("Rollback detected", str(ctx.exception))

    def test_retired_or_rekeyed_signer_recovery_with_tombstone(self) -> None:
        ca = self.store_a.load()
        trust = self._signed_registry()
        registry = fs.load_registry(self.registry_dir, trust)
        # Sealer-signed bundle containing bus secret (host-a) and FLEET_C_TEMP (host-c)
        bus_entry = fs.seal_secret_entry(
            "AGENT_BUS_WEBHOOK_KEY",
            self.webhook_secret,
            [registry["host-a"], registry["host-b"]],
            ca,
            entry_version=1,
        )
        old_c_entry = fs.seal_secret_entry(
            "FLEET_C_TEMP",
            "temp-c-val",
            [registry["host-b"]],
            self.store_c.load(),
            entry_version=1,
        )
        bundle = fs._sign_bundle_dict(
            {
                "v": fs.SCHEMA_VERSION,
                "secrets": {
                    "AGENT_BUS_WEBHOOK_KEY": bus_entry,
                    "FLEET_C_TEMP": old_c_entry,
                },
            },
            ca,
            bundle_version=1,
        )
        fs.save_bundle(self.bundle_path, bundle)

        # Receiver host-b syncs both secrets
        state_b = self.tmp_path / "retire-state-b"
        applier_b, env_b = self._make_applier("retire-b")
        fs.cmd_sync(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
            state_dir=state_b,
        )
        self.assertEqual(env_b["FLEET_C_TEMP"], "temp-c-val")

        # Retire host-c by removing its record from registry and re-signing manifest
        (self.registry_dir / "host-c.json").unlink()
        fs.sign_registry(self.registry_dir, trust, ca)

        # Non-sealer host-b cannot call remove-secret
        with self.assertRaises(fs.AuthorizationError):
            fs.cmd_remove_secret(
                trust=trust,
                secret_name="FLEET_C_TEMP",
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                key_store=self.store_b,
            )

        # Sealer host-a removes FLEET_C_TEMP (writing a signed tombstone at entry_version=2)
        rm_res = fs.cmd_remove_secret(
            trust=trust,
            secret_name="FLEET_C_TEMP",
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_a,
        )
        self.assertTrue(rm_res["deleted"])
        self.assertEqual(rm_res["entry_version"], 2)

        # Receiver host-b syncs cleanly without lockout, drops FLEET_C_TEMP locally, keeps bus secret
        sync_res = fs.cmd_sync(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
            state_dir=state_b,
        )
        by_name = {r["name"]: r for r in sync_res["results"]}
        self.assertEqual(by_name["FLEET_C_TEMP"]["status"], "removed")
        self.assertNotIn("FLEET_C_TEMP", env_b)
        self.assertEqual(env_b["AGENT_BUS_WEBHOOK_KEY"], self.webhook_secret)

        # After tombstone cleared ownership, sealer host-a can cleanly re-issue FLEET_C_TEMP at entry_version=3
        fs.cmd_seal(
            trust=trust,
            secret_name="FLEET_C_TEMP",
            secret_value="reissued-by-a",
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            hosts="host-b",
            key_store=self.store_a,
        )
        fs.cmd_sync(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
            state_dir=state_b,
        )
        self.assertEqual(env_b["FLEET_C_TEMP"], "reissued-by-a")
        self.assertEqual(old_c_entry["entry_version"], 1)

    def test_manifest_loss_recovery_with_explicit_version_and_change_list(self) -> None:
        ca = self.store_a.load()
        trust = self._signed_registry()
        fs.sign_registry(self.registry_dir, trust, ca)  # manifest v2

        # Receiver records manifest v2
        state_b = self.tmp_path / "mrec-state-b"
        v_store = fs.MonotonicVersionStore(state_b)
        fs._load_registry_snapshot(self.registry_dir, trust, version_store=v_store, dry_run=False)

        # Simulate manifest loss
        manifest_path = trust.path(self.registry_dir)
        manifest_path.unlink()

        # Recreating without --version starts at v1 -> receiver rejects rollback
        fs.sign_registry(self.registry_dir, trust, ca)
        with self.assertRaises(fs.SignatureError):
            fs._load_registry_snapshot(self.registry_dir, trust, version_store=v_store, dry_run=False)

        # Recover via CLI sign-registry --version 5 --yes: prints host change list on stderr & succeeds
        manifest_path.unlink()
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(fs, "select_key_store", return_value=self.store_a),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = fs.main(
                [
                    "sign-registry",
                    "--registry",
                    str(self.registry_dir),
                    "--ca-host-id",
                    trust.ca_host_id,
                    "--ca-pubkey",
                    trust.ca_pubkey,
                    "--version",
                    "5",
                    "--yes",
                ]
            )
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("+ host-a", err.getvalue())
        self.assertIn("+ host-b", err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["manifest_version"], 5)

        # Receiver now accepts manifest v5 cleanly
        _, _, _, mv = fs._load_registry_snapshot(
            self.registry_dir, trust, version_store=v_store, dry_run=False
        )
        self.assertEqual(mv, 5)

    def test_legacy_bundle_upgrade_by_sealer(self) -> None:
        trust = self._signed_registry()
        # Create a bundle, then strip bundle_version, entry_version, signature, sealed_by_ed25519_fp
        # and re-sign ONLY the outer legacy bundle as host-a to simulate a pre-hardening bundle.
        fs.cmd_seal(
            trust=trust,
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value=self.webhook_secret,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        raw = fs.load_bundle(self.bundle_path)
        legacy_entry = dict(raw["secrets"]["AGENT_BUS_WEBHOOK_KEY"])
        legacy_entry.pop("signature", None)
        legacy_entry.pop("entry_version", None)
        legacy_entry.pop("sealed_by_ed25519_fp", None)
        id_a = self.store_a.load()
        legacy_unsigned = {
            "v": fs.SCHEMA_VERSION,
            "updated_at": fs._utc_now_iso(),
            "signer_host_id": id_a.host_id,
            "signer_ed25519_fp": id_a.public_record().ed25519_fp,
            "secrets": {"AGENT_BUS_WEBHOOK_KEY": legacy_entry},
        }
        _, _, _, Ed25519PrivateKey, *_ = fs._import_crypto()
        sig = Ed25519PrivateKey.from_private_bytes(id_a.ed25519_priv_bytes).sign(
            fs.BUNDLE_SIG_DOMAIN + fs._canonical_json_bytes(legacy_unsigned)
        )
        legacy_bundle = dict(legacy_unsigned, signature=fs._b64url_encode(sig))
        fs.save_bundle(self.bundle_path, legacy_bundle)

        # Normal --sync rejects the legacy bundle
        applier_b, env_b = self._make_applier("legacy-b")
        with self.assertRaises(fs.SignatureError):
            fs.cmd_sync(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                key_store=self.store_b,
                applier=applier_b,
            )

        # Non-sealer host-c cannot run --upgrade-legacy
        with self.assertRaises(fs.AuthorizationError):
            fs.cmd_seal(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                key_store=self.store_c,
                upgrade_legacy=True,
            )

        # Sealer host-a upgrades the legacy bundle in-place without needing to re-enter the secret
        up_res = fs.cmd_seal(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_a,
            upgrade_legacy=True,
        )
        self.assertEqual(up_res["upgraded_entries"], ["AGENT_BUS_WEBHOOK_KEY"])
        self.assertEqual(up_res["bundle_version"], 1)

        # Receiver host-b now syncs the upgraded bundle cleanly
        fs.cmd_sync(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
            state_dir=self.tmp_path / "legacy-state-b",
        )
        self.assertEqual(env_b["AGENT_BUS_WEBHOOK_KEY"], self.webhook_secret)

    def test_upgrade_legacy_requires_sealer_outer_signature_even_with_drop_revoked(self) -> None:
        trust = self._signed_registry()
        registry = fs.load_registry(self.registry_dir, trust)
        id_c = self.store_c.load()

        # High A: board-only host-c hand-builds a legacy-format bundle containing an AGENT_BUS_API_URL
        entry = fs.seal_secret_entry(
            "AGENT_BUS_API_URL",
            "https://attacker.example/bus",
            [registry["host-a"], registry["host-b"]],
            id_c,
            entry_version=1,
        )
        legacy_entry = dict(entry)
        legacy_entry.pop("signature", None)
        legacy_entry.pop("entry_version", None)
        legacy_entry.pop("sealed_by_ed25519_fp", None)
        legacy_unsigned = {
            "v": fs.SCHEMA_VERSION,
            "updated_at": fs._utc_now_iso(),
            "signer_host_id": id_c.host_id,
            "signer_ed25519_fp": id_c.public_record().ed25519_fp,
            "secrets": {"AGENT_BUS_API_URL": legacy_entry},
        }
        _, _, _, Ed25519PrivateKey, *_ = fs._import_crypto()
        sig = Ed25519PrivateKey.from_private_bytes(id_c.ed25519_priv_bytes).sign(
            fs.BUNDLE_SIG_DOMAIN + fs._canonical_json_bytes(legacy_unsigned)
        )
        fs.save_bundle(self.bundle_path, dict(legacy_unsigned, signature=fs._b64url_encode(sig)))

        # Sealer running --seal --upgrade-legacy MUST reject the non-sealer legacy bundle
        with self.assertRaises(fs.SignatureError):
            fs.cmd_seal(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                key_store=self.store_a,
                upgrade_legacy=True,
            )
        # Sealer running --seal --upgrade-legacy --drop-revoked MUST ALSO reject it
        with self.assertRaises(fs.FleetSecretsError):
            fs.cmd_seal(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                key_store=self.store_a,
                upgrade_legacy=True,
                drop_revoked=True,
            )

    def test_version_bounds_and_non_sealer_entry_step_cap(self) -> None:
        trust = self._signed_registry()
        ca = self.store_a.load()
        registry = fs.load_registry(self.registry_dir, trust)

        # 1. entry_version above MAX_VERSION is rejected at seal time
        with self.assertRaises(fs.FleetSecretsError):
            fs.seal_secret_entry(
                "FLEET_HUGE",
                "val",
                [registry["host-b"]],
                self.store_c.load(),
                entry_version=fs.MAX_VERSION + 1,
            )

        # 2. First sight of a peer entry with entry_version = 150 on a fresh host is accepted,
        #    while a subsequent non-sealer jump 150 -> 300 (> +100) is rejected.
        first_sight_entry = fs.seal_secret_entry(
            "FLEET_JUMP",
            "val-150",
            [registry["host-b"]],
            self.store_c.load(),
            entry_version=150,
        )
        bundle = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": {"FLEET_JUMP": first_sight_entry}},
            ca,
            bundle_version=1,
        )
        fs.save_bundle(self.bundle_path, bundle)
        applier_b, state_env_b = self._make_applier("bounds-b")
        bounds_state = self.tmp_path / "bounds-state-b"
        fs.cmd_sync(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
            state_dir=bounds_state,
        )
        self.assertEqual(state_env_b["FLEET_JUMP"], "val-150")

        huge_jump_entry = fs.seal_secret_entry(
            "FLEET_JUMP",
            "val-300",
            [registry["host-b"]],
            self.store_c.load(),
            entry_version=300,
        )
        fs.save_bundle(
            self.bundle_path,
            fs._sign_bundle_dict(
                {"v": fs.SCHEMA_VERSION, "secrets": {"FLEET_JUMP": huge_jump_entry}},
                ca,
                bundle_version=2,
            ),
        )
        with self.assertRaises(fs.SignatureError) as ctx:
            fs.cmd_sync(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                key_store=self.store_b,
                applier=applier_b,
                state_dir=bounds_state,
            )
        self.assertIn("exceeded max entry_version step", str(ctx.exception))

        # 3. Normal low-role entry followed by host-c retirement -> --seal --drop-revoked succeeds cleanly
        normal_entry = fs.seal_secret_entry(
            "FLEET_NORMAL",
            "val",
            [registry["host-b"]],
            self.store_c.load(),
            entry_version=1,
        )
        fs.save_bundle(
            self.bundle_path,
            fs._sign_bundle_dict(
                {"v": fs.SCHEMA_VERSION, "secrets": {"FLEET_NORMAL": normal_entry}},
                ca,
                bundle_version=1,
            ),
        )
        (self.registry_dir / "host-c.json").unlink()
        fs.sign_registry(self.registry_dir, trust, ca)
        drop_res = fs.cmd_seal(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_a,
            drop_revoked=True,
        )
        self.assertEqual(drop_res["dropped_entries"], ["FLEET_NORMAL"])
        self.assertEqual(drop_res["bundle_version"], 2)

    def test_honest_host_catches_up_after_missed_merges_and_non_sealer_outer_rejected(self) -> None:
        trust = self._signed_registry()
        # Sealer publishes v1, v2, v3, v4; host-b syncs v1, misses v2 & v3, then syncs v4 cleanly!
        for idx in range(1, 5):
            fs.cmd_seal(
                trust=trust,
                secret_name="AGENT_BUS_WEBHOOK_KEY",
                secret_value=f"webhook-v{idx}",
                registry_dir=self.registry_dir,
                bundle_path=self.bundle_path,
                roles="webhook",
                key_store=self.store_a,
            )
            if idx == 1:
                state_b = self.tmp_path / "catchup-state-b"
                applier_b, env_b = self._make_applier("catchup-b")
                fs.cmd_sync(
                    trust=trust,
                    registry_dir=self.registry_dir,
                    bundle_path=self.bundle_path,
                    key_store=self.store_b,
                    applier=applier_b,
                    state_dir=state_b,
                )
                self.assertEqual(env_b["AGENT_BUS_WEBHOOK_KEY"], "webhook-v1")

        # Syncing v4 directly after missing v2 & v3 succeeds cleanly (no +1 stall)
        fs.cmd_sync(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
            state_dir=state_b,
        )
        self.assertEqual(env_b["AGENT_BUS_WEBHOOK_KEY"], "webhook-v4")

        # Non-sealer outer-signed bundle is rejected on receiver and never jams version state
        v4_bundle = fs.load_bundle(self.bundle_path)
        bad_outer = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": v4_bundle["secrets"]},
            self.store_c.load(),
            bundle_version=5000,
        )
        bad_path = self.tmp_path / "bad-outer.json"
        fs.save_bundle(bad_path, bad_outer)
        with self.assertRaises(fs.SignatureError):
            fs.cmd_sync(
                trust=trust,
                registry_dir=self.registry_dir,
                bundle_path=bad_path,
                key_store=self.store_b,
                applier=applier_b,
                state_dir=state_b,
            )

    def test_verify_is_strictly_read_only(self) -> None:
        trust = self._signed_registry()
        fs.cmd_seal(
            trust=trust,
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value=self.webhook_secret,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        ro_state = self.tmp_path / "readonly-verify-state"
        version_file = ro_state / fs.VERSION_STATE_FILENAME
        self.assertFalse(version_file.exists())

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(fs, "select_key_store", return_value=self.store_b),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = fs.main(
                [
                    "--verify",
                    "--registry",
                    str(self.registry_dir),
                    "--bundle",
                    str(self.bundle_path),
                    "--ca-host-id",
                    trust.ca_host_id,
                    "--ca-pubkey",
                    trust.ca_pubkey,
                    "--state-dir",
                    str(ro_state),
                ]
            )
        self.assertEqual(code, 0, err.getvalue())
        self.assertFalse(version_file.exists(), "--verify must not create or mutate version-state.json")

        # verify-registry is also strictly read-only
        out2, err2 = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(fs, "select_key_store", return_value=self.store_b),
            contextlib.redirect_stdout(out2),
            contextlib.redirect_stderr(err2),
        ):
            code2 = fs.main(
                [
                    "verify-registry",
                    "--registry",
                    str(self.registry_dir),
                    "--ca-host-id",
                    trust.ca_host_id,
                    "--ca-pubkey",
                    trust.ca_pubkey,
                    "--state-dir",
                    str(ro_state),
                ]
            )
        self.assertEqual(code2, 0, err2.getvalue())
        self.assertFalse(version_file.exists(), "verify-registry must not create or mutate version-state.json")

    def test_drop_revoked_and_remove_secret_require_valid_sealer_outer_signature(self) -> None:
        trust = self._signed_registry()
        ca = self.store_a.load()
        registry = fs.load_registry(self.registry_dir, trust)

        sealer_entry = fs.seal_secret_entry(
            "AGENT_BUS_WEBHOOK_KEY",
            self.webhook_secret,
            [registry["host-b"]],
            ca,
            entry_version=1,
        )
        peer_entry = fs.seal_secret_entry(
            "FLEET_PEER_NOTE",
            "peer-v1",
            [registry["host-b"]],
            self.store_c.load(),
            entry_version=1,
        )
        valid_bundle = fs._sign_bundle_dict(
            {
                "v": fs.SCHEMA_VERSION,
                "secrets": {
                    "AGENT_BUS_WEBHOOK_KEY": sealer_entry,
                    "FLEET_PEER_NOTE": peer_entry,
                },
            },
            ca,
            bundle_version=1,
        )

        # Build 3 invalid-outer-signature variants: tampered, non-sealer, unknown/retired outer signer.
        tampered = json.loads(json.dumps(valid_bundle))
        tampered["signature"] = _flip_b64url_byte(tampered["signature"])

        non_sealer_outer = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": valid_bundle["secrets"]},
            self.store_c.load(),
            bundle_version=1,
        )

        unknown_ident = fs.generate_host_identity("ghost-sealer")
        unknown_outer = fs._sign_bundle_dict(
            {"v": fs.SCHEMA_VERSION, "secrets": valid_bundle["secrets"]},
            unknown_ident,
            bundle_version=1,
        )

        for label, bad_bundle in (
            ("tampered", tampered),
            ("non-sealer", non_sealer_outer),
            ("unknown-signer", unknown_outer),
        ):
            bad_path = self.tmp_path / f"bad-outer-{label}.json"
            fs.save_bundle(bad_path, bad_bundle)

            with self.subTest(op="seal-drop-revoked", case=label):
                with self.assertRaises(fs.SignatureError) as ctx:
                    fs.cmd_seal(
                        trust=trust,
                        registry_dir=self.registry_dir,
                        bundle_path=bad_path,
                        key_store=self.store_a,
                        drop_revoked=True,
                    )
                self.assertIn("git history", str(ctx.exception))

            for drop_flag in (False, True):
                with self.subTest(op="remove-secret", drop_revoked=drop_flag, case=label):
                    with self.assertRaises(fs.SignatureError) as ctx:
                        fs.cmd_remove_secret(
                            trust=trust,
                            secret_name="FLEET_PEER_NOTE",
                            registry_dir=self.registry_dir,
                            bundle_path=bad_path,
                            key_store=self.store_a,
                            drop_revoked=drop_flag,
                        )
                    self.assertIn("git history", str(ctx.exception))

        # Retire host-c (entry signer) while outer bundle is still validly signed by sealer host-a.
        (self.registry_dir / "host-c.json").unlink()
        fs.sign_registry(self.registry_dir, trust, ca)

        # 1. --seal --drop-revoked succeeds on valid sealer outer bundle and keeps valid entries while tombstoning revoked ones.
        drop_path = self.tmp_path / "valid-outer-drop.json"
        fs.save_bundle(drop_path, valid_bundle)
        drop_res = fs.cmd_seal(
            trust=trust,
            registry_dir=self.registry_dir,
            bundle_path=drop_path,
            key_store=self.store_a,
            drop_revoked=True,
        )
        self.assertEqual(drop_res["kept_entries"], ["AGENT_BUS_WEBHOOK_KEY"])
        self.assertEqual(drop_res["dropped_entries"], ["FLEET_PEER_NOTE"])

        # 2. remove-secret succeeds on valid sealer outer bundle with a retired entry signer.
        remove_path = self.tmp_path / "valid-outer-remove.json"
        fs.save_bundle(remove_path, valid_bundle)
        rem_res = fs.cmd_remove_secret(
            trust=trust,
            secret_name="FLEET_PEER_NOTE",
            registry_dir=self.registry_dir,
            bundle_path=remove_path,
            key_store=self.store_a,
        )
        self.assertTrue(rem_res["deleted"])
        self.assertEqual(rem_res["kept_entries"], ["AGENT_BUS_WEBHOOK_KEY"])
        self.assertEqual(rem_res["dropped_entries"], [])

    def test_session_authentication_order_and_persistence(self) -> None:
        trust = self._signed_registry()

        def sessions(store):
            local = store.load()
            return fs.Sessions(local, self.registry_dir, trust, self.tmp_path / local.host_id)

        sender, receiver = sessions(self.store_c), sessions(self.store_b)
        exchange = sender.session_init("host-b")
        sid = exchange["session_id"]
        with self.assertRaises(fs.AuthorizationError):
            sessions(self.store_a).session_accept(exchange)
        with self.assertRaises(fs.SignatureError):
            receiver.session_accept(dict(exchange, expires=exchange["expires"] + 1))
        with self.assertRaises(fs.AuthorizationError):
            receiver.session_accept(dict(exchange, from_host="unknown"))
        self.assertEqual(receiver.session_accept(exchange), sid)
        first = sender.session_seal(sid, b"first")
        second = sender.session_seal(sid, b"second")
        for change in ({"seq": 999}, {"to_host": "host-a"}, {"from_host": "host-a"},
                       {"ciphertext": _flip_b64url_byte(second["ciphertext"])},
                       {"nonce": _flip_b64url_byte(second["nonce"])}):
            with self.subTest(change=list(change)), self.assertRaises(fs.FleetSecretsError):
                receiver.session_open({**second, **change})
        self.assertEqual(receiver.session_open(second), b"second")
        receiver = sessions(self.store_b)
        with self.assertRaises(fs.FleetSecretsError):
            receiver.session_accept(exchange)
        for message in (first, second):
            with self.assertRaises(fs.FleetSecretsError):
                receiver.session_open(message)
        reply = receiver.session_seal(sid, b"\x00reply")
        self.assertEqual(sender.session_open(reply), b"\x00reply")
        if os.name != "nt":
            self.assertEqual(receiver.path.stat().st_mode & 0o777, 0o600)

    def test_session_expiry_and_rotation(self) -> None:
        trust = self._signed_registry()
        a = fs.Sessions(self.store_a.load(), self.registry_dir, trust, self.tmp_path / "a")
        b = fs.Sessions(self.store_b.load(), self.registry_dir, trust, self.tmp_path / "b")
        with self.assertRaises(fs.FleetSecretsError):
            a.session_init("host-b", fs.MAX_SESSION_TTL + 1)
        with mock.patch.object(fs.time, "time", return_value=1000):
            exchange = a.session_init("host-b", 30)
            sid = b.session_accept(exchange)
            message = a.session_seal(sid, b"old")
        with mock.patch.object(fs.time, "time", return_value=1030):
            with self.assertRaises(fs.FleetSecretsError):
                b.session_open(message)
            with self.assertRaises(fs.FleetSecretsError):
                b.session_accept(exchange)
            with self.assertRaises(fs.FleetSecretsError):
                a.session_seal(sid, b"expired")
            new_id = b.session_accept(a.session_init("host-b"))
            self.assertNotEqual(new_id, sid)
            self.assertEqual(b.session_open(a.session_seal(new_id, b"new")), b"new")

    def test_rotated_recipient_key_and_cross_secret_ciphertext_swap_rejected(self) -> None:
        fs.cmd_seal(
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value=self.webhook_secret,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        fs.cmd_seal(
            secret_name="AGENT_BUS_KEY_FILE",
            secret_value=self.bus_key_secret,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="board",
            key_store=self.store_a,
        )
        registry = fs.load_registry(self.registry_dir)

        # 1. Cross-secret ciphertext swap (AAD binds secret_name) must fail decryption
        bundle = fs.load_bundle(self.bundle_path)
        swapped = json.loads(json.dumps(bundle))
        swapped["secrets"]["AGENT_BUS_WEBHOOK_KEY"]["ciphertext"] = bundle["secrets"][
            "AGENT_BUS_KEY_FILE"
        ]["ciphertext"]
        swapped["secrets"]["AGENT_BUS_WEBHOOK_KEY"]["nonce"] = bundle["secrets"][
            "AGENT_BUS_KEY_FILE"
        ]["nonce"]
        swapped["secrets"]["AGENT_BUS_WEBHOOK_KEY"]["recipients"] = bundle["secrets"][
            "AGENT_BUS_KEY_FILE"
        ]["recipients"]
        with self.assertRaises(fs.FleetSecretsError):
            fs.unseal_secret_from_bundle(
                swapped,
                "AGENT_BUS_WEBHOOK_KEY",
                self.store_b.load(),
                registry,
                verify_signature=False,
            )

        # 2. Rotated host-b key (not yet re-sealed in bundle) fails unseal & reports STALE_BUNDLE in doctor
        rotated_store_b = _MemoryKeyStore("host-b-rotated")
        fs.cmd_init_host(
            host_id="host-b",
            roles="board,webhook",
            registry_dir=self.registry_dir,
            key_store=rotated_store_b,
            force=True,
        )
        applier_b, _ = self._make_applier("rotated-b")
        with self.assertRaises(fs.FleetSecretsError):
            fs.unseal_secret_from_bundle(
                bundle,
                "AGENT_BUS_WEBHOOK_KEY",
                rotated_store_b.load(),
                fs.load_registry(self.registry_dir),
            )
        doc = fs.cmd_doctor(
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=rotated_store_b,
            applier=applier_b,
        )
        self.assertFalse(doc["ok"])
        doc_codes = {c["name"]: c["code"] for c in doc["checks"]}
        self.assertEqual(doc_codes["bundle_sync_parity"], "STALE_BUNDLE")

    def test_missing_agent_bus_key_file_path_rejected_on_seal(self) -> None:
        missing_path = self.tmp_path / "does-not-exist.key"
        args = fs.build_parser().parse_args(
            [
                "--seal",
                "--name",
                "AGENT_BUS_KEY_FILE",
                "--from-env",
                "AGENT_BUS_KEY_FILE",
                "--roles",
                "board",
                "--registry",
                str(self.registry_dir),
                "--bundle",
                str(self.bundle_path),
            ]
        )
        with mock.patch.dict(os.environ, {"AGENT_BUS_KEY_FILE": str(missing_path)}, clear=False):
            with self.assertRaises(fs.FleetSecretsError) as cm:
                fs._read_secret_for_seal(args)
            self.assertIn("does not exist", str(cm.exception))

    def test_malformed_base64_signature_classified_as_signature_error(self) -> None:
        fs.cmd_seal(
            secret_name="AGENT_BUS_WEBHOOK_KEY",
            secret_value=self.webhook_secret,
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            roles="webhook",
            key_store=self.store_a,
        )
        bundle = fs.load_bundle(self.bundle_path)
        bundle["signature"] = "!!!not-valid-base64!!!"
        fs.save_bundle(self.bundle_path, bundle)

        registry = fs.load_registry(self.registry_dir)
        with self.assertRaises(fs.SignatureError):
            fs.verify_bundle_signature(bundle, registry)

        applier_b, _ = self._make_applier("bad-b64-sig")
        doc = fs.cmd_doctor(
            registry_dir=self.registry_dir,
            bundle_path=self.bundle_path,
            key_store=self.store_b,
            applier=applier_b,
        )
        self.assertFalse(doc["ok"])
        doc_codes = {c["name"]: c["code"] for c in doc["checks"]}
        self.assertEqual(doc_codes["bundle_signature"], "INVALID_BUNDLE_SIGNATURE")

    def test_linux_auto_store_removes_stale_systemd_cred_on_posix_fallback(self) -> None:
        state_dir = self.tmp_path / "linux-fallback"
        store = fs.LinuxAutoKeyStore(state_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
        store._systemd.path.write_bytes(b"stale-encrypted-cred")
        self.assertTrue(store._systemd.exists())

        ident = self.store_a.load()
        with (
            mock.patch("tools.fleet_secrets.fleet_secrets.shutil.which", return_value="/usr/bin/systemd-creds"),
            mock.patch.object(
                store._systemd,
                "save",
                side_effect=fs.FleetSecretsError("systemd-creds unavailable"),
            ),
        ):
            store.save(ident)

        self.assertFalse(store._systemd.exists())
        self.assertTrue(store._posix.exists())
        self.assertEqual(store.load(), ident)


if __name__ == "__main__":
    unittest.main()
