"""
`ciris-manager-client owner-key`: the operator's v62 composite person key.

The v62 mesh names a person by ONE composite key (ML-DSA-65 + Ed25519, COSE alg
-70100) and its RFC 9679 thumbprint URN. Every statement the operator signs as
a seat's named owner (the root acceptance, the seat's owner-binding) carries
one composite signature over the Sig_structure that persist's draft hands out.

This command never does cryptography in Python. It runs `ciris-owner-signer`
(tools/owner-signer), which signs through verify's own `ciris_crypto::composite`
at the same tag as the genesis ceremony tool, so its bytes match the
ceremony's exactly. Nothing here talks to the manager: it runs offline, without
a manager token.

The key directory belongs on the operator's offline medium. The v61 owner key
(the TPM-sealed fed-ID in ~/ciris-manager-node) is not read or touched.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from typing import List, Optional

from ciris_manager_client.protocols import EXIT_ERROR, EXIT_INVALID_ARGS

SIGNER_ENV = "CIRIS_OWNER_SIGNER"
SIGNER_NAME = "ciris-owner-signer"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_BUILT = [
    _REPO_ROOT / "tools" / "owner-signer" / "target" / "release" / SIGNER_NAME,
    _REPO_ROOT / "tools" / "owner-signer" / "target" / "debug" / SIGNER_NAME,
]


def find_signer(explicit: Optional[str] = None) -> Optional[str]:
    """--signer, then $CIRIS_OWNER_SIGNER, then PATH, then this repo's own build."""
    for cand in (explicit, os.environ.get(SIGNER_ENV)):
        if cand:
            return cand
    on_path = shutil.which(SIGNER_NAME)
    if on_path:
        return on_path
    for p in _BUILT:
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def build_argv(args: Namespace) -> List[str]:
    """The signer's argv for a parsed `owner-key` command."""
    cmd = args.owner_key_command
    argv = [cmd, "--key-dir", args.key_dir] if getattr(args, "key_dir", None) else [cmd]
    if cmd == "keygen":
        if args.yubikey:
            argv.append("--yubikey")
    elif cmd == "sign":
        argv += ["--in", args.input, "--out", args.out]
        if args.what:
            argv += ["--what", args.what]
        if args.yes:
            argv.append("--yes")
    elif cmd == "verify":
        if args.public:
            argv += ["--public", args.public]
        argv += ["--in", args.input, "--sig", args.sig]
    if cmd in ("keygen", "sign") and getattr(args, "slot", None):
        argv += ["--slot", args.slot]
    if cmd in ("keygen", "sign") and getattr(args, "module", None):
        argv += ["--module", args.module]
    return argv


def run(args: Namespace) -> int:
    """Run one `owner-key` subcommand. Stdio is the operator's terminal (PIN, yes, touch)."""
    if not getattr(args, "owner_key_command", None):
        print("Error: No owner-key subcommand specified", file=sys.stderr)
        print("Available commands: keygen, public, sign, verify", file=sys.stderr)
        return EXIT_INVALID_ARGS
    if args.owner_key_command == "verify" and not (args.key_dir or args.public):
        print("Error: verify needs --key-dir or --public", file=sys.stderr)
        return EXIT_INVALID_ARGS
    signer = find_signer(getattr(args, "signer", None))
    if not signer:
        print(
            f"Error: {SIGNER_NAME} not found. Build it with\n"
            f"  cargo build --release --manifest-path {_REPO_ROOT}/tools/owner-signer/Cargo.toml"
            " [--features pkcs11]\n"
            f"or pass --signer PATH / set {SIGNER_ENV}.",
            file=sys.stderr,
        )
        return EXIT_ERROR
    try:
        return subprocess.run([signer, *build_argv(args)], check=False).returncode
    except OSError as e:
        print(f"Error: cannot run {signer}: {e}", file=sys.stderr)
        return EXIT_ERROR


def setup_owner_key_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "owner-key",
        help="The operator's v62 composite person key (offline; no manager token)",
        description=(
            "Make, show and sign with the operator's v62 composite (ML-DSA-65 + Ed25519) "
            "person key, through ciris-owner-signer. The Ed25519 half may live on a YubiKey."
        ),
    )
    p.add_argument(
        "--signer", help=f"Path to {SIGNER_NAME} (default: ${SIGNER_ENV}, PATH, repo build)"
    )
    sp = p.add_subparsers(dest="owner_key_command", help="owner-key commands")

    def token_args(x):
        x.add_argument("--slot", help="YubiKey PIV slot of the Ed25519 half (default 9c)")
        x.add_argument("--module", help="PKCS#11 module (libykcs11) path")

    kg = sp.add_parser("keygen", help="Make a new key in an empty directory (never replaces one)")
    kg.add_argument(
        "--key-dir", required=True, help="Key directory (the operator's offline medium)"
    )
    kg.add_argument(
        "--yubikey", action="store_true", help="Ed25519 half on a YubiKey (needs a pkcs11 build)"
    )
    token_args(kg)

    pb = sp.add_parser("public", help="Print the composite public key, identity_ref and kid")
    pb.add_argument("--key-dir", required=True)

    sg = sp.add_parser("sign", help="One composite signature over the bytes of a file")
    sg.add_argument("--key-dir", required=True)
    sg.add_argument("--in", dest="input", required=True, help="The Sig_structure bytes")
    sg.add_argument("--out", required=True, help="Where the raw signature is written (new file)")
    sg.add_argument("--what", help="What is being signed, shown before the confirmation")
    sg.add_argument("--yes", action="store_true", help="Skip the typed confirmation")
    token_args(sg)

    vf = sp.add_parser("verify", help="Check a composite signature over the bytes of a file")
    vf.add_argument("--key-dir")
    vf.add_argument("--public", help="Composite public key file (raw or hex)")
    vf.add_argument("--in", dest="input", required=True)
    vf.add_argument("--sig", required=True)
