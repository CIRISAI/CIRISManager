# ciris-owner-signer: the operator's v62 person key

One composite key (ML-DSA-65 + Ed25519, COSE alg -70100, CC 2.6.1.7). Its identity is the RFC 9679
thumbprint URN `urn:ietf:params:oauth:ckt:sha-256:…`. It signs the bytes a persist draft hands out
(the COSE Sig_structure of the root acceptance or a seat's owner-binding) with ONE composite
signature, through verify's `ciris_crypto::composite` at the genesis ceremony tool's tag (v23.4.0).
Nothing re-implements the construction, so the bytes match the ceremony's signers exactly
(`tests/owner_key.rs`: the LAMPS -19 and JOSE -06 draft vectors, and software == split ==
`CompositeSigningKey::sign` byte for byte).

`ciris-manager-client owner-key …` runs this binary. It works offline, with no manager token.

## Build

    cargo build --release                      # software Ed25519 half
    cargo build --release --features pkcs11    # Ed25519 half on a YubiKey (libykcs11)

## Use

    owner-key keygen --key-dir /media/OWNER/owner [--yubikey --slot 9c]
    owner-key public --key-dir /media/OWNER/owner
    owner-key sign   --key-dir /media/OWNER/owner --in draft.sig_structure --out draft.sig \
                     --what "canonical-1 owner-binding"
    owner-key verify --public composite.pub --in draft.sig_structure --sig draft.sig

`public` prints `identity_ref` (the draft's `owner_iss`), `kid_hex` (`owner_kid_hex`) and
`composite_public_hex`. `sign` prints the signer, custody and the input's SHA-256, waits for a typed
`yes`, signs, checks the signature under the key's own public key, and writes the raw 3373-byte
signature to a new file.

## The key directory

| file | contents | mode |
|---|---|---|
| `mldsa65.seed` | ML-DSA-65 seed, 32 raw bytes (the ceremony's `--mldsa-seed` format) | 0600 |
| `ed25519.seed` | Ed25519 seed, 32 raw bytes, software custody only | 0600 |
| `ed25519.token.json` | YubiKey custody only: slot and Ed25519 public key | 0644 |
| `identity.json` | composite public key, identity_ref, kid | 0644 |

The directory is mode 0700. `keygen` refuses a directory that isn't empty, and no file is ever
overwritten. Keep the directory on the operator's offline medium. With `--yubikey` the Ed25519 half
never leaves the token (generate it in the slot first, as the accord holders do, e.g.
`ykman piv keys generate -a ED25519 9c …`); the ML-DSA-65 seed is then the only secret on the medium.

The seeds are not encrypted at rest, the same as the holders' ML-DSA-65 media: what protects them
is that the medium is offline, plus the token for the Ed25519 half.
