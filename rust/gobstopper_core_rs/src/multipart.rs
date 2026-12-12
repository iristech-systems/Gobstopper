use memchr::memmem;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;

struct ParsedPart {
    name: String,
    filename: Option<String>,
    content_type: String,
    data: Vec<u8>,
}

fn extract_boundary(content_type: &str) -> Option<String> {
    for part in content_type.split(';').skip(1) {
        let trimmed = part.trim();
        if trimmed.len() >= 9 && trimmed[..9].eq_ignore_ascii_case("boundary=") {
            let raw = trimmed[9..].trim();
            let unquoted = raw.trim_matches('"');
            if !unquoted.is_empty() {
                return Some(unquoted.to_string());
            }
        }
    }
    None
}

fn extract_quoted_param(header_val: &str, key: &str) -> Option<String> {
    let needle = format!("{key}=");
    for segment in header_val.split(';').skip(1) {
        let trimmed = segment.trim();
        if trimmed.len() >= needle.len()
            && trimmed[..needle.len()].eq_ignore_ascii_case(&needle)
        {
            let raw = trimmed[needle.len()..].trim();
            if raw.starts_with('"') && raw.ends_with('"') && raw.len() >= 2 {
                return Some(raw[1..raw.len() - 1].to_string());
            }
            return Some(raw.to_string());
        }
    }
    None
}

fn parse_multipart_inner(
    body: &[u8],
    boundary: &str,
    max_parts: usize,
    max_header_bytes: usize,
) -> Result<Vec<ParsedPart>, String> {
    let delim = format!("--{boundary}");
    let delim_bytes = delim.as_bytes();
    let finder = memmem::Finder::new(delim_bytes);
    let header_sep = memmem::Finder::new(b"\r\n\r\n");

    let mut positions: Vec<usize> = finder.find_iter(body).collect();
    if positions.is_empty() {
        return Ok(Vec::new());
    }
    // Cap parts to prevent multipart DoS
    if positions.len() > max_parts + 2 {
        return Err(format!("Multipart body exceeds max_parts limit ({max_parts})"));
    }

    let mut out: Vec<ParsedPart> = Vec::with_capacity(positions.len().saturating_sub(1));

    for win in positions.windows(2) {
        let start = win[0] + delim_bytes.len();
        let end = win[1];
        if start >= end {
            continue;
        }
        let mut slice = &body[start..end];
        if slice.starts_with(b"--") {
            break;
        }
        if slice.starts_with(b"\r\n") {
            slice = &slice[2..];
        } else if slice.starts_with(b"\n") {
            slice = &slice[1..];
        }
        if slice.ends_with(b"\r\n") {
            slice = &slice[..slice.len() - 2];
        } else if slice.ends_with(b"\n") {
            slice = &slice[..slice.len() - 1];
        }

        let Some(hdr_end) = header_sep.find(slice) else {
            continue;
        };
        if hdr_end > max_header_bytes {
            return Err(format!(
                "Multipart part headers exceed max_header_bytes ({max_header_bytes})"
            ));
        }

        let headers_text = String::from_utf8_lossy(&slice[..hdr_end]);
        let content = &slice[hdr_end + 4..];

        let mut disposition: Option<&str> = None;
        let mut part_ct = "application/octet-stream".to_string();

        for line in headers_text.split("\r\n") {
            if let Some((k, v)) = line.split_once(':') {
                let k_trim = k.trim();
                let v_trim = v.trim();
                if k_trim.eq_ignore_ascii_case("content-disposition") {
                    disposition = Some(v_trim);
                } else if k_trim.eq_ignore_ascii_case("content-type") {
                    part_ct = v_trim.to_string();
                }
            }
        }

        let Some(disp) = disposition else {
            continue;
        };
        let Some(name) = extract_quoted_param(disp, "name") else {
            continue;
        };
        let filename = extract_quoted_param(disp, "filename");

        out.push(ParsedPart {
            name,
            filename,
            content_type: part_ct,
            data: content.to_vec(),
        });
    }

    // Drop positions explicitly (keep clippy happy)
    positions.clear();
    Ok(out)
}

type MultipartResult<'py> = (
    Vec<(String, String)>,
    Vec<(String, String, String, Bound<'py, PyBytes>)>,
);

/// GIL-free SIMD-accelerated `multipart/form-data` parser.
///
/// Returns `(fields, files)` where:
/// - `fields`: `list[(name, value)]`
/// - `files`: `list[(field_name, filename, content_type, data_bytes)]`
#[pyfunction]
#[pyo3(signature = (body, content_type, max_parts=1000, max_header_bytes=16384))]
pub fn parse_multipart<'py>(
    py: Python<'py>,
    body: &[u8],
    content_type: &str,
    max_parts: usize,
    max_header_bytes: usize,
) -> PyResult<MultipartResult<'py>> {
    let boundary = extract_boundary(content_type)
        .ok_or_else(|| PyValueError::new_err("No boundary found in Content-Type header"))?;

    let parsed = py
        .allow_threads(|| parse_multipart_inner(body, &boundary, max_parts, max_header_bytes))
        .map_err(PyValueError::new_err)?;

    let mut fields: Vec<(String, String)> = Vec::new();
    let mut files: Vec<(String, String, String, Bound<'py, PyBytes>)> = Vec::new();

    for part in parsed {
        if let Some(filename) = part.filename {
            let py_bytes = PyBytes::new(py, &part.data);
            files.push((part.name, filename, part.content_type, py_bytes));
        } else {
            let text = String::from_utf8_lossy(&part.data).into_owned();
            fields.push((part.name, text));
        }
    }

    Ok((fields, files))
}
