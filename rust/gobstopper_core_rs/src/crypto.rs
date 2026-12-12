use argon2::password_hash::{PasswordHash, PasswordHasher, PasswordVerifier, SaltString};
use argon2::{Algorithm, Argon2, Params, Version};
use hmac::{Hmac, Mac};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rand_core::OsRng;
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;

type HmacSha256 = Hmac<Sha256>;

/// Compute SHA-256 hex digest completely off the GIL.
#[pyfunction]
pub fn sha256_hex(py: Python<'_>, data: &[u8]) -> String {
    py.allow_threads(|| {
        let mut hasher = Sha256::new();
        hasher.update(data);
        hex::encode(hasher.finalize())
    })
}

/// Compute HMAC-SHA256 hex digest completely off the GIL.
#[pyfunction]
pub fn hmac_sha256_hex(py: Python<'_>, key: &[u8], data: &[u8]) -> PyResult<String> {
    let res: Result<String, String> = py.allow_threads(|| {
        let mut mac =
            HmacSha256::new_from_slice(key).map_err(|e| format!("Invalid HMAC key: {e}"))?;
        mac.update(data);
        Ok(hex::encode(mac.finalize().into_bytes()))
    });
    res.map_err(PyValueError::new_err)
}

/// Constant-time HMAC-SHA256 hex verification completely off the GIL.
#[pyfunction]
pub fn hmac_sha256_verify(
    py: Python<'_>,
    key: &[u8],
    data: &[u8],
    expected_hex: &str,
) -> bool {
    py.allow_threads(|| {
        let Ok(expected_bytes) = hex::decode(expected_hex) else {
            return false;
        };
        let Ok(mut mac) = HmacSha256::new_from_slice(key) else {
            return false;
        };
        mac.update(data);
        let computed = mac.finalize().into_bytes();
        if computed.len() != expected_bytes.len() {
            return false;
        }
        bool::from(computed.as_slice().ct_eq(expected_bytes.as_slice()))
    })
}

/// Hash a password using Argon2id (OWASP recommended parameters) completely off the GIL.
///
/// Defaults: m_cost=19456 KiB (19 MiB), t_cost=2 iterations, p_cost=1 lane.
/// Returns a standard PHC string (`$argon2id$v=19$...`).
#[pyfunction]
#[pyo3(signature = (password, m_cost=19456, t_cost=2, p_cost=1))]
pub fn hash_password(
    py: Python<'_>,
    password: &str,
    m_cost: u32,
    t_cost: u32,
    p_cost: u32,
) -> PyResult<String> {
    let res: Result<String, String> = py.allow_threads(|| {
        let params = Params::new(m_cost, t_cost, p_cost, None)
            .map_err(|e| format!("Invalid Argon2id params: {e}"))?;
        let argon2 = Argon2::new(Algorithm::Argon2id, Version::V0x13, params);
        let salt = SaltString::generate(&mut OsRng);
        argon2
            .hash_password(password.as_bytes(), &salt)
            .map(|h| h.to_string())
            .map_err(|e| format!("Argon2id hash failed: {e}"))
    });
    res.map_err(PyValueError::new_err)
}

/// Verify a plaintext password against an Argon2id PHC hash string completely off the GIL.
#[pyfunction]
pub fn verify_password(py: Python<'_>, password: &str, phc_hash: &str) -> bool {
    py.allow_threads(|| {
        let Ok(parsed) = PasswordHash::new(phc_hash) else {
            return false;
        };
        Argon2::default()
            .verify_password(password.as_bytes(), &parsed)
            .is_ok()
    })
}
