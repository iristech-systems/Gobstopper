use brotli::enc::BrotliEncoderParams;
use flate2::write::{DeflateEncoder, GzEncoder};
use flate2::Compression;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use std::io::Write;

/// Compress bytes completely off the GIL using Zstandard, Brotli, Gzip, or Deflate.
///
/// Supported encodings: `"zstd"`, `"br"`, `"gzip"`, `"deflate"`.
/// `level` <= 0 uses balanced fast defaults (zstd=3, br=4, gzip=5).
#[pyfunction]
#[pyo3(signature = (data, encoding, level=0))]
pub fn compress_bytes<'py>(
    py: Python<'py>,
    data: &[u8],
    encoding: &str,
    level: i32,
) -> PyResult<Bound<'py, PyBytes>> {
    let enc_lower = encoding.to_ascii_lowercase();
    let compressed: Result<Vec<u8>, String> = py.allow_threads(|| match enc_lower.as_str() {
        "zstd" => {
            let lvl = if level <= 0 { 3 } else { level.clamp(1, 22) };
            zstd::bulk::compress(data, lvl).map_err(|e| format!("zstd error: {e}"))
        }
        "br" | "brotli" => {
            let q = if level <= 0 { 4 } else { level.clamp(0, 11) };
            let mut params = BrotliEncoderParams::default();
            params.quality = q;
            params.lgwin = 20;
            let mut out = Vec::with_capacity(data.len() / 2 + 64);
            let mut reader = std::io::Cursor::new(data);
            brotli::BrotliCompress(&mut reader, &mut out, &params)
                .map_err(|e| format!("brotli error: {e}"))?;
            Ok(out)
        }
        "gzip" => {
            let lvl = if level <= 0 {
                5
            } else {
                level.clamp(0, 9) as u32
            };
            let mut encoder = GzEncoder::new(
                Vec::with_capacity(data.len() / 2 + 32),
                Compression::new(lvl),
            );
            encoder
                .write_all(data)
                .and_then(|_| encoder.finish())
                .map_err(|e| format!("gzip error: {e}"))
        }
        "deflate" => {
            let lvl = if level <= 0 {
                5
            } else {
                level.clamp(0, 9) as u32
            };
            let mut encoder = DeflateEncoder::new(
                Vec::with_capacity(data.len() / 2 + 32),
                Compression::new(lvl),
            );
            encoder
                .write_all(data)
                .and_then(|_| encoder.finish())
                .map_err(|e| format!("deflate error: {e}"))
        }
        other => Err(format!("Unsupported compression encoding: {other}")),
    });

    match compressed {
        Ok(buf) => Ok(PyBytes::new(py, &buf)),
        Err(msg) => Err(PyValueError::new_err(msg)),
    }
}

/// RFC 9110 Accept-Encoding negotiation respecting `q=` quality weights and `q=0` rejections.
///
/// Ties are broken by the order of `supported` (typically `["zstd", "br", "gzip"]`).
#[pyfunction]
#[pyo3(signature = (accept_encoding, supported=None))]
pub fn negotiate_encoding(
    accept_encoding: &str,
    supported: Option<Vec<String>>,
) -> Option<String> {
    if accept_encoding.is_empty() {
        return None;
    }
    let prefs: Vec<String> = supported.unwrap_or_else(|| {
        vec!["zstd".to_string(), "br".to_string(), "gzip".to_string()]
    });

    let mut wildcard_q: Option<f32> = None;
    let mut explicit: Vec<(String, f32)> = Vec::with_capacity(6);

    for item in accept_encoding.split(',') {
        let mut parts = item.split(';');
        let token = parts.next().unwrap_or("").trim().to_ascii_lowercase();
        if token.is_empty() {
            continue;
        }
        let mut q = 1.0_f32;
        for param in parts {
            let p = param.trim();
            if let Some(val) = p.strip_prefix("q=").or_else(|| p.strip_prefix("Q=")) {
                q = val.trim().parse::<f32>().unwrap_or(0.0).clamp(0.0, 1.0);
            }
        }
        if token == "*" {
            wildcard_q = Some(q);
        } else {
            explicit.push((token, q));
        }
    }

    let mut best: Option<(String, f32)> = None;
    for candidate in &prefs {
        let cand_low = candidate.to_ascii_lowercase();
        let q = explicit
            .iter()
            .find(|(tok, _)| *tok == cand_low)
            .map(|(_, q)| *q)
            .or(wildcard_q)
            .unwrap_or(0.0);
        if q <= 0.0 {
            continue;
        }
        match &best {
            None => best = Some((cand_low, q)),
            Some((_, best_q)) if q > *best_q => best = Some((cand_low, q)),
            _ => {}
        }
    }

    best.map(|(enc, _)| enc)
}
