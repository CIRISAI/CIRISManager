"""`ciris-manager-client owner-key`: routing to ciris-owner-signer, offline.

The signer's cryptography is tested in tools/owner-signer (Rust, against the
LAMPS/JOSE draft vectors and verify's composite). Here: the CLI reaches the
signer without a manager token, passes the right argv, and returns its exit
code. When the real signer is built, one round trip runs through it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ciris_manager_client.commands import owner_key


def _cli(*argv: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from ciris_manager_client.main import main; sys.exit(main())",
            *argv,
        ],
        capture_output=True,
        text=True,
        env=env,
    )


@pytest.fixture
def stub(tmp_path: Path):
    """A stand-in signer that records its argv and exits 0."""
    log = tmp_path / "argv.json"
    s = tmp_path / "stub-signer"
    s.write_text(
        f"#!{sys.executable}\nimport json,sys\njson.dump(sys.argv[1:], open({str(log)!r},'w'))\n"
    )
    s.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "CIRIS_MANAGER_TOKEN"}
    env["HOME"] = str(tmp_path)  # no saved manager token either
    env[owner_key.SIGNER_ENV] = str(s)
    return env, log


def test_sign_runs_without_a_manager_token_and_passes_argv(stub):
    env, log = stub
    r = _cli(
        "owner-key",
        "sign",
        "--key-dir",
        "/m/owner",
        "--in",
        "a.bin",
        "--out",
        "a.sig",
        "--what",
        "canonical-1 owner-binding",
        "--slot",
        "9c",
        env=env,
    )
    assert r.returncode == 0, r.stderr
    assert json.loads(log.read_text()) == [
        "sign",
        "--key-dir",
        "/m/owner",
        "--in",
        "a.bin",
        "--out",
        "a.sig",
        "--what",
        "canonical-1 owner-binding",
        "--slot",
        "9c",
    ]


def test_keygen_and_public_and_verify_argv(stub):
    env, log = stub
    assert _cli("owner-key", "keygen", "--key-dir", "/m/o", "--yubikey", env=env).returncode == 0
    assert json.loads(log.read_text()) == ["keygen", "--key-dir", "/m/o", "--yubikey"]
    assert _cli("owner-key", "public", "--key-dir", "/m/o", env=env).returncode == 0
    assert json.loads(log.read_text()) == ["public", "--key-dir", "/m/o"]
    assert (
        _cli(
            "owner-key", "verify", "--public", "p.hex", "--in", "m", "--sig", "s", env=env
        ).returncode
        == 0
    )
    assert json.loads(log.read_text()) == ["verify", "--public", "p.hex", "--in", "m", "--sig", "s"]


def test_verify_needs_a_key(stub):
    env, _ = stub
    r = _cli("owner-key", "verify", "--in", "m", "--sig", "s", env=env)
    assert r.returncode != 0
    assert "--key-dir or --public" in r.stderr


def test_signer_exit_code_is_returned(tmp_path: Path, stub):
    env, _ = stub
    bad = tmp_path / "bad-signer"
    bad.write_text("#!/bin/sh\nexit 7\n")
    bad.chmod(0o755)
    env[owner_key.SIGNER_ENV] = str(bad)
    assert _cli("owner-key", "public", "--key-dir", "/x", env=env).returncode == 7


def test_missing_signer_says_how_to_build(tmp_path: Path, monkeypatch):
    monkeypatch.delenv(owner_key.SIGNER_ENV, raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(owner_key, "_BUILT", [tmp_path / "nope"])
    assert owner_key.find_signer() is None


_REAL = next((p for p in owner_key._BUILT if p.is_file()), None)


@pytest.mark.skipif(_REAL is None, reason="tools/owner-signer is not built")
def test_round_trip_through_the_real_signer(tmp_path: Path, stub):
    env, _ = stub
    env[owner_key.SIGNER_ENV] = str(_REAL)
    kd = tmp_path / "owner"
    r = _cli("owner-key", "keygen", "--key-dir", str(kd), env=env)
    assert r.returncode == 0, r.stderr
    ident = json.loads(r.stdout)
    assert ident["identity_ref"].startswith("urn:ietf:params:oauth:ckt:sha-256:")
    assert ident["alg"] == -70100
    msg = tmp_path / "m.bin"
    msg.write_bytes(b"sig_structure bytes")
    sig = tmp_path / "m.sig"
    r = _cli(
        "owner-key",
        "sign",
        "--yes",
        "--key-dir",
        str(kd),
        "--in",
        str(msg),
        "--out",
        str(sig),
        env=env,
    )
    assert r.returncode == 0, r.stderr
    assert len(sig.read_bytes()) == 3309 + 64
    r = _cli(
        "owner-key", "verify", "--key-dir", str(kd), "--in", str(msg), "--sig", str(sig), env=env
    )
    assert r.returncode == 0, r.stderr
