//! The operator's v62 person key (CC 2.6.1.7): one composite ML-DSA-65 + Ed25519 key.
//!
//! A key directory holds:
//!
//! | file | what | secret |
//! |---|---|---|
//! | `mldsa65.seed` | the ML-DSA-65 seed (FIPS 204 `ξ`), 32 raw bytes, mode 0600 | yes |
//! | `ed25519.seed` | the Ed25519 seed, 32 raw bytes, mode 0600 (software custody only) | yes |
//! | `ed25519.token.json` | `{slot, ed25519_public_hex}` (YubiKey custody only) | no |
//! | `identity.json` | the composite public key, its identity-ref and kid | no |
//!
//! The seed files use the genesis ceremony tool's format (raw, or hex), so a token-held key dir's
//! `mldsa65.seed` is directly the ceremony's `--mldsa-seed`.
//!
//! Signing goes through verify's `ciris_crypto::composite`: [`CompositeSigningKey`] for a software
//! key, [`SplitCompositeSigner`] when the Ed25519 half is on a token (the ceremony's holder path).
//! Both produce the same bytes for the same keys. Nothing here re-implements the construction.

use std::io::Write as _;
use std::path::Path;

use anyhow::{anyhow, bail, Context, Result};
use ciris_crypto::composite::{CompositePublicKey, CompositeSigningKey, SplitCompositeSigner, SIGNATURE_LEN};
use zeroize::Zeroizing;

pub const MLDSA_SEED: &str = "mldsa65.seed";
pub const ED25519_SEED: &str = "ed25519.seed";
pub const TOKEN_JSON: &str = "ed25519.token.json";
pub const IDENTITY_JSON: &str = "identity.json";

/// The identity of a composite public key, as every v62 statement names it.
pub struct Identity {
    pub public: CompositePublicKey,
}

impl Identity {
    /// RFC 9679 thumbprint (the statement `kid`), as verify computes it.
    #[must_use]
    pub fn kid(&self) -> [u8; 32] {
        ciris_verify_core::edition2::thumbprint(&self.public)
    }
    /// `urn:ietf:params:oauth:ckt:sha-256:…` (the statement `iss`).
    #[must_use]
    pub fn identity_ref(&self) -> String {
        ciris_verify_core::edition2::identity_ref(&self.kid())
    }
    #[must_use]
    pub fn to_json(&self, ed25519_custody: &str) -> serde_json::Value {
        serde_json::json!({
            "format": "ciris-owner-key/1",
            "alg": ciris_crypto::composite::COSE_ALG,
            "identity_ref": self.identity_ref(),
            "kid_hex": hex::encode(self.kid()),
            "composite_public_hex": hex::encode(self.public.as_bytes()),
            "ed25519_public_hex": hex::encode(self.public.ed25519_half()),
            "ed25519_custody": ed25519_custody,
            "mldsa65_custody": "seed_file",
        })
    }
}

/// Read a seed file: exactly `N` raw bytes, or `2N` hex characters (whitespace ignored).
/// The same rule as the ceremony tool's `read_seed`. The bytes are never printed.
pub fn read_seed<const N: usize>(path: &Path) -> Result<Zeroizing<[u8; N]>> {
    let raw = Zeroizing::new(std::fs::read(path).with_context(|| format!("read seed file {}", path.display()))?);
    let mut out = Zeroizing::new([0u8; N]);
    if raw.len() == N {
        out.copy_from_slice(&raw);
        return Ok(out);
    }
    let text: Zeroizing<String> =
        Zeroizing::new(String::from_utf8_lossy(&raw).chars().filter(|c| !c.is_whitespace()).collect());
    if text.len() == 2 * N {
        let bytes = Zeroizing::new(
            hex::decode(text.as_bytes()).map_err(|_| anyhow!("{}: not {N} raw bytes or {} hex characters", path.display(), 2 * N))?,
        );
        out.copy_from_slice(&bytes);
        return Ok(out);
    }
    bail!("{}: a seed file holds exactly {N} raw bytes or {} hex characters", path.display(), 2 * N)
}

/// Create a file that must not exist, with the given mode, and write it fully.
pub fn write_new(path: &Path, bytes: &[u8], mode: u32) -> Result<()> {
    use std::os::unix::fs::OpenOptionsExt;
    let mut f = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(mode)
        .open(path)
        .with_context(|| format!("{}: refusing to overwrite an existing file, or cannot create it", path.display()))?;
    f.write_all(bytes)?;
    f.sync_all()?;
    Ok(())
}

/// Make the key directory: new or empty, mode 0700.
pub fn prepare_key_dir(dir: &Path) -> Result<()> {
    use std::os::unix::fs::PermissionsExt;
    if dir.exists() {
        if std::fs::read_dir(dir)?.next().is_some() {
            bail!("{}: the key directory is not empty; a key is never replaced", dir.display());
        }
    } else {
        std::fs::create_dir_all(dir).with_context(|| format!("create {}", dir.display()))?;
    }
    std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700))?;
    Ok(())
}

pub fn random32() -> Zeroizing<[u8; 32]> {
    let mut s = Zeroizing::new([0u8; 32]);
    rand::RngCore::fill_bytes(&mut rand::rngs::OsRng, &mut *s);
    s
}

/// The Ed25519 half held on a token.
pub trait Ed25519Half {
    fn public(&self) -> [u8; 32];
    /// Sign the 127-byte composite message representative.
    fn sign_representative(&self, mp: &[u8]) -> Result<[u8; 64]>;
}

/// A software stand-in for a token. Tests only.
pub struct SoftHalf(pub ed25519_dalek::SigningKey);

impl Ed25519Half for SoftHalf {
    fn public(&self) -> [u8; 32] {
        self.0.verifying_key().to_bytes()
    }
    fn sign_representative(&self, mp: &[u8]) -> Result<[u8; 64]> {
        use ed25519_dalek::Signer as _;
        Ok(self.0.sign(mp).to_bytes())
    }
}

/// An opened owner key.
pub enum OwnerKey {
    /// Both seeds in the key directory.
    Software(Box<CompositeSigningKey>),
    /// ML-DSA-65 seed in the key directory, Ed25519 on a token.
    Split { split: Box<SplitCompositeSigner>, token: Box<dyn Ed25519Half> },
}

impl OwnerKey {
    #[must_use]
    pub fn public_key(&self) -> &CompositePublicKey {
        match self {
            OwnerKey::Software(k) => k.public_key(),
            OwnerKey::Split { split, .. } => split.public_key(),
        }
    }

    /// One composite signature over `msg`, checked under the key's own public key before it is
    /// returned.
    pub fn sign(&self, msg: &[u8]) -> Result<Vec<u8>> {
        let sig = match self {
            OwnerKey::Software(k) => k.sign(msg).map_err(|e| anyhow!("composite sign: {e:?}"))?,
            OwnerKey::Split { split, token } => {
                let mp = SplitCompositeSigner::representative(msg);
                let ed = token.sign_representative(&mp)?;
                split
                    .assemble(msg, &ed)
                    .map_err(|e| anyhow!("composite assemble (did the token sign with another key?): {e:?}"))?
            }
        };
        if sig.len() != SIGNATURE_LEN {
            bail!("composite signature is {} bytes, expected {SIGNATURE_LEN}", sig.len());
        }
        self.public_key()
            .verify(msg, &sig)
            .map_err(|e| anyhow!("the signature does not verify under this key: {e:?}"))?;
        Ok(sig)
    }

    pub fn split(mldsa_seed: &[u8; 32], token: Box<dyn Ed25519Half>) -> Result<Self> {
        let split = SplitCompositeSigner::new(mldsa_seed, &token.public())
            .map_err(|e| anyhow!("composite from the ML-DSA seed and the token's key: {e:?}"))?;
        Ok(OwnerKey::Split { split: Box::new(split), token })
    }
}

/// How the Ed25519 half of a key directory is held.
pub enum Custody {
    Software,
    /// `(slot, ed25519 public)`.
    Token(String, [u8; 32]),
}

pub fn custody_of(dir: &Path) -> Result<Custody> {
    let token = dir.join(TOKEN_JSON);
    if token.exists() {
        let v: serde_json::Value = serde_json::from_slice(&std::fs::read(&token)?)
            .with_context(|| format!("parse {}", token.display()))?;
        let slot = v["slot"].as_str().ok_or_else(|| anyhow!("{}: no slot", token.display()))?.to_owned();
        let pk: [u8; 32] = hex::decode(v["ed25519_public_hex"].as_str().unwrap_or_default())
            .ok()
            .and_then(|b| b.try_into().ok())
            .ok_or_else(|| anyhow!("{}: ed25519_public_hex is not 32 bytes of hex", token.display()))?;
        if dir.join(ED25519_SEED).exists() {
            bail!("{}: holds both a token record and an Ed25519 seed; refusing to guess", dir.display());
        }
        return Ok(Custody::Token(slot, pk));
    }
    if dir.join(ED25519_SEED).exists() {
        return Ok(Custody::Software);
    }
    bail!("{}: no {ED25519_SEED} and no {TOKEN_JSON}: not an owner key directory", dir.display())
}

/// The key directory's public identity, derived from what is on disk. A token-held key needs no
/// token for this: its Ed25519 public key is recorded beside the ML-DSA seed.
pub fn identity_of(dir: &Path) -> Result<(Identity, &'static str)> {
    let ml = read_seed::<32>(&dir.join(MLDSA_SEED))?;
    match custody_of(dir)? {
        Custody::Software => {
            let ed = read_seed::<32>(&dir.join(ED25519_SEED))?;
            let k = CompositeSigningKey::from_seeds(&ml, &ed);
            Ok((Identity { public: k.public_key().clone() }, "software_seed_file"))
        }
        Custody::Token(_, pk) => {
            let s = SplitCompositeSigner::new(&ml, &pk).map_err(|e| anyhow!("composite public: {e:?}"))?;
            Ok((Identity { public: s.public_key().clone() }, "yubikey_piv"))
        }
    }
}

/// Check `identity.json` against the seeds: a key dir whose recorded identity is not what its
/// seeds derive is refused rather than signed with.
pub fn check_recorded_identity(dir: &Path, derived: &Identity) -> Result<()> {
    let p = dir.join(IDENTITY_JSON);
    let v: serde_json::Value =
        serde_json::from_slice(&std::fs::read(&p).with_context(|| format!("read {}", p.display()))?)?;
    if v["identity_ref"].as_str() != Some(derived.identity_ref().as_str()) {
        bail!("{}: the recorded identity_ref is not the one these seeds derive", p.display());
    }
    Ok(())
}
