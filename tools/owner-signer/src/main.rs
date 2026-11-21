//! `ciris-owner-signer`: the operator's v62 composite person key.
//!
//!   keygen  --key-dir D [--yubikey [--slot 9c]]   make a new key (never replaces one)
//!   public  --key-dir D                           print identity.json (no secret, no token)
//!   sign    --key-dir D --in M --out S            one composite signature over the bytes of M
//!   verify  (--key-dir D | --public P) --in M --sig S
//!
//! `sign` prints what it signs and waits for a typed `yes` (unless `--yes`).

use std::io::{BufRead as _, Write as _};
use std::path::{Path, PathBuf};

use anyhow::{anyhow, bail, Context, Result};
use ciris_crypto::composite::{CompositePublicKey, CompositeSigningKey};
use ciris_owner_signer::*;
use clap::{Args, Parser, Subcommand};
use sha2::Digest as _;

#[derive(Parser)]
#[command(name = "ciris-owner-signer", about = "The operator's v62 composite (ML-DSA-65 + Ed25519) person key")]
struct Cli {
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Args, Clone)]
struct Token {
    /// The YubiKey PIV slot holding the Ed25519 half.
    #[arg(long, default_value = "9c")]
    slot: String,
    /// The PKCS#11 module (libykcs11). Default: the OS's usual path.
    #[arg(long)]
    module: Option<PathBuf>,
    /// Token slot index, if several tokens are attached.
    #[arg(long, default_value_t = 0)]
    token_index: usize,
}

#[derive(Subcommand)]
enum Cmd {
    /// Make a new key in an empty (or new) directory. Put it on the operator's offline medium.
    Keygen {
        #[arg(long)]
        key_dir: PathBuf,
        /// Hold the Ed25519 half on a YubiKey (the key must already be in the slot); only the
        /// ML-DSA-65 seed is written.
        #[arg(long)]
        yubikey: bool,
        #[command(flatten)]
        token: Token,
    },
    /// Print the key's public identity (composite public key, identity_ref, kid). Reads no token.
    Public {
        #[arg(long)]
        key_dir: PathBuf,
    },
    /// Sign the bytes of a file (a COSE Sig_structure from a persist draft) with ONE composite
    /// signature; write the raw signature to a new file.
    Sign {
        #[arg(long)]
        key_dir: PathBuf,
        #[arg(long = "in")]
        input: PathBuf,
        #[arg(long)]
        out: PathBuf,
        /// What this is, printed before the confirmation (e.g. "canonical-1 owner-binding").
        #[arg(long)]
        what: Option<String>,
        /// Skip the typed confirmation.
        #[arg(long)]
        yes: bool,
        #[command(flatten)]
        token: Token,
    },
    /// Check a composite signature over the bytes of a file.
    Verify {
        #[arg(long, conflicts_with = "public")]
        key_dir: Option<PathBuf>,
        /// A composite public key file (raw 1984 bytes or hex).
        #[arg(long)]
        public: Option<PathBuf>,
        #[arg(long = "in")]
        input: PathBuf,
        #[arg(long)]
        sig: PathBuf,
    },
}

fn confirm(lines: &str, yes: bool) -> Result<()> {
    eprintln!("{lines}");
    if yes {
        return Ok(());
    }
    eprint!("Type yes to sign: ");
    std::io::stderr().flush()?;
    let mut s = String::new();
    std::io::stdin().lock().read_line(&mut s)?;
    if s.trim() == "yes" {
        Ok(())
    } else {
        bail!("not confirmed; nothing was signed")
    }
}

#[cfg(feature = "pkcs11")]
mod yubikey {
    use super::*;
    use zeroize::Zeroizing;

    pub fn label(slot: &str) -> String {
        match slot.to_ascii_lowercase().as_str() {
            "9a" => "Private key for PIV Authentication".to_owned(),
            "9c" => "Private key for Digital Signature".to_owned(),
            "9d" => "Private key for Key Management".to_owned(),
            "9e" => "Private key for Card Authentication".to_owned(),
            other => format!("Private key for slot {other}"),
        }
    }

    pub fn default_module() -> PathBuf {
        let c: &[&str] = if cfg!(target_os = "macos") {
            &["/opt/homebrew/lib/libykcs11.dylib", "/usr/local/lib/libykcs11.dylib"]
        } else {
            &[
                "/usr/lib/x86_64-linux-gnu/libykcs11.so",
                "/usr/lib/aarch64-linux-gnu/libykcs11.so",
                "/usr/local/lib/libykcs11.so",
                "/usr/lib/libykcs11.so",
            ]
        };
        c.iter().map(PathBuf::from).find(|p| p.exists()).unwrap_or_else(|| PathBuf::from(c[0]))
    }

    pub struct Pkcs11Half {
        signer: Box<dyn ciris_keyring::HardwareSigner>,
        public: [u8; 32],
    }

    impl Pkcs11Half {
        pub fn open(t: &Token) -> Result<Self> {
            let module = t.module.clone().unwrap_or_else(default_module);
            let pin = Zeroizing::new(
                rpassword::prompt_password(format!("YubiKey PIV PIN (slot {}): ", t.slot))
                    .context("read the PIN from the terminal")?,
            );
            let config = ciris_keyring::pkcs11::Pkcs11Config {
                module_path: module.clone(),
                user_pin: Some(pin.to_string()),
                key_label: Some(label(&t.slot)),
                key_id: None,
                slot_index: t.token_index,
            };
            let signer = ciris_keyring::pkcs11::open_pkcs11_signer("owner-key", &config)
                .map_err(|e| anyhow!("open the YubiKey through {}: {e}", module.display()))?;
            let pk = pollster::block_on(signer.public_key()).map_err(|e| anyhow!("token public key: {e}"))?;
            let public: [u8; 32] = pk
                .as_slice()
                .try_into()
                .map_err(|_| anyhow!("the token key is not Ed25519 (public key is {} bytes)", pk.len()))?;
            Ok(Pkcs11Half { signer, public })
        }
    }

    impl Ed25519Half for Pkcs11Half {
        fn public(&self) -> [u8; 32] {
            self.public
        }
        fn sign_representative(&self, mp: &[u8]) -> Result<[u8; 64]> {
            eprintln!(">>> Touch the YubiKey now (signing). <<<");
            let sig = pollster::block_on(self.signer.sign(mp)).map_err(|e| anyhow!("token sign: {e}"))?;
            sig.as_slice()
                .try_into()
                .map_err(|_| anyhow!("the token returned a {}-byte signature, not Ed25519", sig.len()))
        }
    }
}

fn open_token(t: &Token) -> Result<Box<dyn Ed25519Half>> {
    #[cfg(feature = "pkcs11")]
    {
        Ok(Box::new(yubikey::Pkcs11Half::open(t)?))
    }
    #[cfg(not(feature = "pkcs11"))]
    {
        let _ = t;
        bail!("this build has no YubiKey support: rebuild with `--features pkcs11` (links cryptoki and libykcs11)")
    }
}

fn open_key(dir: &Path, token: &Token) -> Result<OwnerKey> {
    let (derived, _) = identity_of(dir)?;
    check_recorded_identity(dir, &derived)?;
    let ml = read_seed::<32>(&dir.join(MLDSA_SEED))?;
    match custody_of(dir)? {
        Custody::Software => {
            let ed = read_seed::<32>(&dir.join(ED25519_SEED))?;
            Ok(OwnerKey::Software(Box::new(CompositeSigningKey::from_seeds(&ml, &ed))))
        }
        Custody::Token(slot, pk) => {
            if slot != token.slot {
                bail!("this key's Ed25519 half is in slot {slot}, not {}", token.slot);
            }
            let half = open_token(token)?;
            if half.public() != pk {
                bail!("the attached token's slot {slot} key is not this owner key's Ed25519 half");
            }
            OwnerKey::split(&ml, half)
        }
    }
}

fn read_public(path: &Path) -> Result<CompositePublicKey> {
    let raw = std::fs::read(path).with_context(|| format!("read {}", path.display()))?;
    let bytes = if raw.len() == ciris_crypto::composite::PUBLIC_KEY_LEN {
        raw
    } else {
        let t: String = String::from_utf8_lossy(&raw).chars().filter(|c| !c.is_whitespace()).collect();
        hex::decode(t).map_err(|_| anyhow!("{}: not a composite public key (raw or hex)", path.display()))?
    };
    CompositePublicKey::from_bytes(&bytes).map_err(|e| anyhow!("{}: {e:?}", path.display()))
}

fn main() -> Result<()> {
    match Cli::parse().cmd {
        Cmd::Keygen { key_dir, yubikey, token } => {
            prepare_key_dir(&key_dir)?;
            let ml = random32();
            write_new(&key_dir.join(MLDSA_SEED), &ml[..], 0o600)?;
            let custody = if yubikey {
                let half = open_token(&token)?;
                let rec = serde_json::json!({"slot": token.slot, "ed25519_public_hex": hex::encode(half.public())});
                write_new(&key_dir.join(TOKEN_JSON), serde_json::to_string_pretty(&rec)?.as_bytes(), 0o644)?;
                "yubikey_piv"
            } else {
                let ed = random32();
                write_new(&key_dir.join(ED25519_SEED), &ed[..], 0o600)?;
                "software_seed_file"
            };
            let (id, _) = identity_of(&key_dir)?;
            let json = id.to_json(custody);
            write_new(&key_dir.join(IDENTITY_JSON), serde_json::to_string_pretty(&json)?.as_bytes(), 0o644)?;
            println!("{}", serde_json::to_string_pretty(&json)?);
        }
        Cmd::Public { key_dir } => {
            let (id, custody) = identity_of(&key_dir)?;
            check_recorded_identity(&key_dir, &id)?;
            println!("{}", serde_json::to_string_pretty(&id.to_json(custody))?);
        }
        Cmd::Sign { key_dir, input, out, what, yes, token } => {
            let msg = std::fs::read(&input).with_context(|| format!("read {}", input.display()))?;
            if msg.is_empty() {
                bail!("{}: nothing to sign", input.display());
            }
            if out.exists() {
                bail!("{}: refusing to overwrite an existing signature", out.display());
            }
            let (id, custody) = identity_of(&key_dir)?;
            check_recorded_identity(&key_dir, &id)?;
            confirm(
                &format!(
                    "Signing{}\n  signer   {}\n  custody  ed25519 {custody}, ml-dsa-65 seed file\n  bytes    {} ({} bytes, sha-256 {})",
                    what.map(|w| format!(" {w}")).unwrap_or_default(),
                    id.identity_ref(),
                    input.display(),
                    msg.len(),
                    hex::encode(sha2::Sha256::digest(&msg)),
                ),
                yes,
            )?;
            let key = open_key(&key_dir, &token)?;
            let sig = key.sign(&msg)?;
            write_new(&out, &sig, 0o644)?;
            eprintln!("wrote {} ({} bytes), verified under {}", out.display(), sig.len(), id.identity_ref());
        }
        Cmd::Verify { key_dir, public, input, sig } => {
            let pk = match (key_dir, public) {
                (Some(d), None) => identity_of(&d)?.0.public,
                (None, Some(p)) => read_public(&p)?,
                _ => bail!("give --key-dir or --public"),
            };
            let msg = std::fs::read(&input).with_context(|| format!("read {}", input.display()))?;
            let s = std::fs::read(&sig).with_context(|| format!("read {}", sig.display()))?;
            pk.verify(&msg, &s).map_err(|e| anyhow!("does NOT verify: {e:?}"))?;
            println!("verifies under {}", Identity { public: pk }.identity_ref());
        }
    }
    Ok(())
}
