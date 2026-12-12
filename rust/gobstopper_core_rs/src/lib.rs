use pyo3::prelude::*;

mod compression;
mod crypto;
mod json_guard;
mod multipart;
mod routing;
mod static_files;

/// Returns True to confirm the Rust extension was built with PEP 703 `gil_used = false`.
#[pyfunction]
fn is_gil_free_ready() -> bool {
    true
}

/// High-performance, PEP 703 free-threaded ready Rust core extension for Gobstopper.
#[pymodule(gil_used = false)]
fn _core(_py: Python<'_>, m: &Bound<'_, PyModule>) -> PyResult<()> {
    // HTTP / WebSocket routing
    m.add_class::<routing::Router>()?;
    m.add_class::<routing::RouterStats>()?;
    m.add_class::<routing::RouteConflict>()?;
    m.add_class::<routing::SlashPolicy>()?;

    // GIL-free static file serving
    m.add_class::<static_files::StaticHandler>()?;

    // GIL-free response compression (zstd / br / gzip / deflate)
    m.add_function(wrap_pyfunction!(compression::compress_bytes, m)?)?;
    m.add_function(wrap_pyfunction!(compression::negotiate_encoding, m)?)?;

    // GIL-free SIMD multipart/form-data parser
    m.add_function(wrap_pyfunction!(multipart::parse_multipart, m)?)?;

    // GIL-free pre-allocation JSON nesting depth DoS guard
    m.add_function(wrap_pyfunction!(json_guard::check_json_depth, m)?)?;

    // GIL-free cryptography (SHA-256, HMAC-SHA256, Argon2id)
    m.add_function(wrap_pyfunction!(crypto::sha256_hex, m)?)?;
    m.add_function(wrap_pyfunction!(crypto::hmac_sha256_hex, m)?)?;
    m.add_function(wrap_pyfunction!(crypto::hmac_sha256_verify, m)?)?;
    m.add_function(wrap_pyfunction!(crypto::hash_password, m)?)?;
    m.add_function(wrap_pyfunction!(crypto::verify_password, m)?)?;

    // Free-threaded Python capability probe
    m.add_function(wrap_pyfunction!(is_gil_free_ready, m)?)?;

    Ok(())
}
