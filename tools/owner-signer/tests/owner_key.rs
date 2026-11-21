//! The owner key signs as verify's composite does, byte for byte.
//!
//! `vectors/mldsa65_ed25519_draft_kats.json` is copied unchanged from CIRISVerify v23.4.0
//! (`src/ciris-crypto/tests/vectors/composite/`): the LAMPS -19 and JOSE -06 drafts' own vectors.

use std::process::Command;

use ciris_crypto::composite::{CompositePublicKey, CompositeSigningKey, SIGNATURE_LEN};
use ciris_owner_signer::*;
use serde_json::Value;

const VECTORS: &str = include_str!("vectors/mldsa65_ed25519_draft_kats.json");

fn h(v: &Value, k: &str) -> Vec<u8> {
    hex::decode(v[k].as_str().unwrap()).unwrap()
}

/// A software key dir from two seeds, written as `keygen` writes one.
fn soft_dir(ml: &[u8], ed: &[u8]) -> tempfile::TempDir {
    let d = tempfile::tempdir().unwrap();
    write_new(&d.path().join(MLDSA_SEED), ml, 0o600).unwrap();
    write_new(&d.path().join(ED25519_SEED), ed, 0o600).unwrap();
    let (id, c) = identity_of(d.path()).unwrap();
    write_new(&d.path().join(IDENTITY_JSON), id.to_json(c).to_string().as_bytes(), 0o644).unwrap();
    d
}

#[test]
fn lamps_19_known_answer() {
    let v: Value = serde_json::from_str(VECTORS).unwrap();
    let l = &v["lamps_19"];
    let sk = h(l, "sk_hex");
    let d = soft_dir(&sk[..32], &sk[32..]);
    let (id, custody) = identity_of(d.path()).unwrap();
    assert_eq!(custody, "software_seed_file");
    assert_eq!(id.public.as_bytes().as_slice(), h(l, "pk_hex"), "public key = the draft's");
    // The draft's own signature verifies under the key dir's public key.
    id.public.verify(&h(l, "m_hex"), &h(l, "s_hex")).unwrap();
}

#[test]
fn jose_06_known_answer() {
    let v: Value = serde_json::from_str(VECTORS).unwrap();
    let j = &v["jose_06"];
    let d = soft_dir(&h(j, "mldsa_seed_hex"), &h(j, "ed25519_seed_hex"));
    let (id, _) = identity_of(d.path()).unwrap();
    assert_eq!(id.public.as_bytes().as_slice(), h(j, "pub_hex"));
}

#[test]
fn software_and_split_sign_the_same_bytes_as_the_ceremony_signers() {
    // The ceremony tool's fixture holder: ML-DSA seed [1;32], Ed25519 seed [101;32]. Its
    // SoftSigner / SeatSigner call CompositeSigningKey::sign at the same verify tag.
    let (ml, ed) = ([1u8; 32], [101u8; 32]);
    let twin = CompositeSigningKey::from_seeds(&ml, &ed);
    let msg = b"a Sig_structure";
    let expected = twin.sign(msg).unwrap();

    let soft = OwnerKey::Software(Box::new(CompositeSigningKey::from_seeds(&ml, &ed)));
    let split = OwnerKey::split(&ml, Box::new(SoftHalf(ed25519_dalek::SigningKey::from_bytes(&ed)))).unwrap();
    for k in [&soft, &split] {
        assert_eq!(k.public_key().as_bytes(), twin.public_key().as_bytes());
        let s = k.sign(msg).unwrap();
        assert_eq!(s.len(), SIGNATURE_LEN);
        assert_eq!(s, expected, "byte for byte the ceremony signers' signature");
    }

    // A token signing with another key is caught before a signature is returned.
    struct Wrong;
    impl Ed25519Half for Wrong {
        fn public(&self) -> [u8; 32] {
            ed25519_dalek::SigningKey::from_bytes(&[101u8; 32]).verifying_key().to_bytes()
        }
        fn sign_representative(&self, mp: &[u8]) -> anyhow::Result<[u8; 64]> {
            SoftHalf(ed25519_dalek::SigningKey::from_bytes(&[7u8; 32])).sign_representative(mp)
        }
    }
    assert!(OwnerKey::split(&ml, Box::new(Wrong)).unwrap().sign(msg).is_err());
}

#[test]
fn identity_is_verifys_thumbprint_urn() {
    let d = soft_dir(&[1u8; 32], &[101u8; 32]);
    let (id, _) = identity_of(d.path()).unwrap();
    let r = id.identity_ref();
    assert!(r.starts_with("urn:ietf:params:oauth:ckt:sha-256:"));
    assert!(ciris_verify_core::edition2::is_identity_ref(&r));
    assert_eq!(ciris_verify_core::edition2::identity_ref_thumbprint(&r), Some(id.kid()));
}

#[test]
fn a_recorded_identity_that_the_seeds_do_not_derive_is_refused() {
    let d = soft_dir(&[1u8; 32], &[101u8; 32]);
    let other = soft_dir(&[2u8; 32], &[102u8; 32]);
    std::fs::remove_file(d.path().join(IDENTITY_JSON)).unwrap();
    std::fs::copy(other.path().join(IDENTITY_JSON), d.path().join(IDENTITY_JSON)).unwrap();
    let (id, _) = identity_of(d.path()).unwrap();
    assert!(check_recorded_identity(d.path(), &id).is_err());
}

fn bin() -> Command {
    Command::new(env!("CARGO_BIN_EXE_ciris-owner-signer"))
}

#[test]
fn the_cli_keygen_public_sign_verify() {
    use std::os::unix::fs::PermissionsExt;
    let t = tempfile::tempdir().unwrap();
    let kd = t.path().join("owner");
    let out = bin().args(["keygen", "--key-dir"]).arg(&kd).output().unwrap();
    assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
    let id: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(id["alg"], -70100);
    for s in [MLDSA_SEED, ED25519_SEED] {
        let m = std::fs::metadata(kd.join(s)).unwrap().permissions().mode() & 0o777;
        assert_eq!(m, 0o600, "{s}");
    }
    assert_eq!(std::fs::metadata(&kd).unwrap().permissions().mode() & 0o777, 0o700);

    // A second keygen never replaces the key.
    assert!(!bin().args(["keygen", "--key-dir"]).arg(&kd).output().unwrap().status.success());

    let public = bin().args(["public", "--key-dir"]).arg(&kd).output().unwrap();
    assert_eq!(serde_json::from_slice::<Value>(&public.stdout).unwrap(), id);

    let msg = t.path().join("sig_structure.bin");
    std::fs::write(&msg, b"\x84\x6aSignature1 ...").unwrap();
    let sig = t.path().join("sig.bin");
    let s = bin()
        .args(["sign", "--yes", "--what", "test", "--key-dir"])
        .arg(&kd)
        .arg("--in")
        .arg(&msg)
        .arg("--out")
        .arg(&sig)
        .output()
        .unwrap();
    assert!(s.status.success(), "{}", String::from_utf8_lossy(&s.stderr));
    let bytes = std::fs::read(&sig).unwrap();
    assert_eq!(bytes.len(), SIGNATURE_LEN);
    let pk = CompositePublicKey::from_bytes(&hex::decode(id["composite_public_hex"].as_str().unwrap()).unwrap()).unwrap();
    pk.verify(&std::fs::read(&msg).unwrap(), &bytes).unwrap();

    // The signature is never overwritten.
    let again = bin().args(["sign", "--yes", "--key-dir"]).arg(&kd).arg("--in").arg(&msg).arg("--out").arg(&sig).output().unwrap();
    assert!(!again.status.success());

    // Without --yes and without a typed yes, nothing is signed.
    let sig2 = t.path().join("sig2.bin");
    let no = bin().args(["sign", "--key-dir"]).arg(&kd).arg("--in").arg(&msg).arg("--out").arg(&sig2)
        .stdin(std::process::Stdio::null()).output().unwrap();
    assert!(!no.status.success());
    assert!(!sig2.exists());

    let pubf = t.path().join("pub.hex");
    std::fs::write(&pubf, id["composite_public_hex"].as_str().unwrap()).unwrap();
    let v = bin().args(["verify", "--public"]).arg(&pubf).arg("--in").arg(&msg).arg("--sig").arg(&sig).output().unwrap();
    assert!(v.status.success(), "{}", String::from_utf8_lossy(&v.stderr));
    std::fs::write(&msg, b"other bytes").unwrap();
    let bad = bin().args(["verify", "--key-dir"]).arg(&kd).arg("--in").arg(&msg).arg("--sig").arg(&sig).output().unwrap();
    assert!(!bad.status.success());
}
