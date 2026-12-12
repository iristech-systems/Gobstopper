use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// Single-pass RFC 8259 string-aware JSON nesting depth scanner running completely off the GIL.
///
/// Blocks deeply nested JSON DoS payloads *before* any Python objects are allocated.
/// Returns the maximum observed nesting depth, or raises `ValueError` if `max_depth` is exceeded.
#[pyfunction]
pub fn check_json_depth(py: Python<'_>, data: &[u8], max_depth: usize) -> PyResult<usize> {
    let result: Result<usize, usize> = py.allow_threads(|| {
        let mut depth: usize = 0;
        let mut max_seen: usize = 0;
        let mut in_string = false;
        let mut escaped = false;

        for &b in data {
            if in_string {
                if escaped {
                    escaped = false;
                } else if b == b'\\' {
                    escaped = true;
                } else if b == b'"' {
                    in_string = false;
                }
                continue;
            }

            match b {
                b'"' => in_string = true,
                b'{' | b'[' => {
                    depth += 1;
                    if depth > max_depth {
                        return Err(depth);
                    }
                    if depth > max_seen {
                        max_seen = depth;
                    }
                }
                b'}' | b']' => {
                    depth = depth.saturating_sub(1);
                }
                _ => {}
            }
        }
        Ok(max_seen)
    });

    match result {
        Ok(seen) => Ok(seen),
        Err(_) => Err(PyValueError::new_err(format!(
            "JSON nesting depth exceeds maximum allowed ({max_depth})"
        ))),
    }
}
