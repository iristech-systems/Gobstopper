use httpdate::{fmt_http_date, parse_http_date};
use once_cell::sync::Lazy;
use percent_encoding::percent_decode_str;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use sha2::{Digest, Sha256};
use std::collections::{HashMap, VecDeque};
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, RwLock};
use std::time::{SystemTime, UNIX_EPOCH};

const MAX_CACHEABLE_FILE_BYTES: usize = 2 * 1024 * 1024; // 2 MiB per file
const DEFAULT_MAX_CACHE_BYTES: usize = 50 * 1024 * 1024; // 50 MiB total

struct CachedAsset {
    content: Vec<u8>,
    content_type: String,
    etag: String,
    last_modified_http: String,
    mtime: SystemTime,
    cache_control: String,
    encoding: Option<&'static str>,
}

struct AssetCache {
    entries: HashMap<String, Arc<CachedAsset>>,
    order: VecDeque<String>,
    total_bytes: usize,
    max_bytes: usize,
}

impl AssetCache {
    fn new(max_bytes: usize) -> Self {
        AssetCache {
            entries: HashMap::new(),
            order: VecDeque::new(),
            total_bytes: 0,
            max_bytes,
        }
    }

    fn get(&self, key: &str) -> Option<Arc<CachedAsset>> {
        self.entries.get(key).cloned()
    }

    fn insert(&mut self, key: String, asset: Arc<CachedAsset>) {
        let size = asset.content.len();
        if size > self.max_bytes {
            return;
        }
        if let Some(old) = self.entries.remove(&key) {
            self.total_bytes = self.total_bytes.saturating_sub(old.content.len());
        }
        // Evict FIFO until space is available
        while self.total_bytes + size > self.max_bytes {
            if let Some(evict_key) = self.order.pop_front() {
                if let Some(evicted) = self.entries.remove(&evict_key) {
                    self.total_bytes = self.total_bytes.saturating_sub(evicted.content.len());
                }
            } else {
                break;
            }
        }
        self.total_bytes += size;
        self.order.push_back(key.clone());
        self.entries.insert(key, asset);
    }

    fn clear(&mut self) {
        self.entries.clear();
        self.order.clear();
        self.total_bytes = 0;
    }
}

#[pyclass]
pub struct StaticHandler {
    root_path: PathBuf,
    canonical_root: Option<PathBuf>,
    cache: Arc<RwLock<AssetCache>>,
}

static STATIC_BYTES_TOTAL: Lazy<AtomicU64> = Lazy::new(|| AtomicU64::new(0));
static STATIC_REQUESTS_TOTAL: Lazy<AtomicU64> = Lazy::new(|| AtomicU64::new(0));
static STATIC_304_TOTAL: Lazy<AtomicU64> = Lazy::new(|| AtomicU64::new(0));
static STATIC_206_TOTAL: Lazy<AtomicU64> = Lazy::new(|| AtomicU64::new(0));
static STATIC_COMPRESSED_BYTES_TOTAL: Lazy<AtomicU64> = Lazy::new(|| AtomicU64::new(0));
static STATIC_UNCOMPRESSED_BYTES_TOTAL: Lazy<AtomicU64> = Lazy::new(|| AtomicU64::new(0));
static STATIC_CACHE_HITS: Lazy<AtomicU64> = Lazy::new(|| AtomicU64::new(0));
static STATIC_CACHE_MISSES: Lazy<AtomicU64> = Lazy::new(|| AtomicU64::new(0));

impl StaticHandler {
    fn resolve_canonical_root(&self) -> Option<PathBuf> {
        if let Some(ref c) = self.canonical_root {
            return Some(c.clone());
        }
        fs::canonicalize(&self.root_path).ok()
    }

    /// Resolve a user request path strictly inside canonical_root (blocks .., %2e%2e, null bytes, backslashes, symlinks).
    fn resolve_safe_file(&self, raw_path: &str, index: bool) -> Option<(PathBuf, String)> {
        let decoded = percent_decode_str(raw_path).decode_utf8().ok()?;
        if decoded.contains('\0') || decoded.contains('\\') {
            return None;
        }
        let mut rel = decoded.trim_start_matches('/').to_string();
        if rel.is_empty() {
            if index {
                rel = "index.html".to_string();
            } else {
                return None;
            }
        }
        if rel.split('/').any(|seg| seg == "..") {
            return None;
        }

        let canonical_root = self.resolve_canonical_root()?;
        let mut candidate = canonical_root.join(&rel);
        if candidate.is_dir() {
            if index {
                candidate = candidate.join("index.html");
                rel = format!("{}/index.html", rel.trim_end_matches('/'));
            } else {
                return None;
            }
        }

        let canonical = fs::canonicalize(&candidate).ok()?;
        // Component-wise containment check: blocks symlinks & sibling directory prefix bypass!
        if !canonical.starts_with(&canonical_root) || !canonical.is_file() {
            return None;
        }
        Some((canonical, rel))
    }

    fn load_or_cache_asset(
        &self,
        raw_path: &str,
        accept_encoding: Option<&str>,
        index: bool,
    ) -> PyResult<Option<Arc<CachedAsset>>> {
        let want_br = accept_encoding.map_or(false, |ae| encoding_accepted(ae, "br"));
        let want_gz = accept_encoding.map_or(false, |ae| encoding_accepted(ae, "gzip"));

        // 1. Fast cache lookup (zero syscalls on hot hits!)
        let cache_key = format!(
            "{}|{}|{}|{}",
            raw_path,
            if want_br { "b" } else { "" },
            if want_gz { "g" } else { "" },
            if index { "i" } else { "" }
        );
        if let Ok(guard) = self.cache.read() {
            if let Some(hit) = guard.get(&cache_key) {
                STATIC_CACHE_HITS.fetch_add(1, Ordering::Relaxed);
                return Ok(Some(hit));
            }
        }

        STATIC_CACHE_MISSES.fetch_add(1, Ordering::Relaxed);

        // 2. Resolve safely on disk (canonicalize + containment check)
        let (mut final_path, rel) = match self.resolve_safe_file(raw_path, index) {
            Some(pair) => pair,
            None => return Ok(None),
        };
        let orig_mime = mime_type_from_path(&final_path);
        let canonical_root = match self.resolve_canonical_root() {
            Some(r) => r,
            None => return Ok(None),
        };

        // Check precompressed variants safely inside canonical_root
        let mut encoding: Option<&'static str> = None;
        if want_br {
            let mut br_os = final_path.as_os_str().to_os_string();
            br_os.push(".br");
            let br_path = PathBuf::from(br_os);
            if let Ok(c) = fs::canonicalize(&br_path) {
                if c.starts_with(&canonical_root) && c.is_file() {
                    final_path = c;
                    encoding = Some("br");
                }
            }
        }
        if encoding.is_none() && want_gz {
            let mut gz_os = final_path.as_os_str().to_os_string();
            gz_os.push(".gz");
            let gz_path = PathBuf::from(gz_os);
            if let Ok(c) = fs::canonicalize(&gz_path) {
                if c.starts_with(&canonical_root) && c.is_file() {
                    final_path = c;
                    encoding = Some("gzip");
                }
            }
        }

        let mut file = fs::File::open(&final_path).map_err(|e| {
            PyErr::new::<pyo3::exceptions::PyIOError, _>(format!("Failed to open file: {}", e))
        })?;
        let metadata = file.metadata().map_err(|e| {
            PyErr::new::<pyo3::exceptions::PyIOError, _>(format!("Failed to stat file: {}", e))
        })?;
        let file_size = metadata.len() as usize;
        let mtime = metadata.modified().unwrap_or(SystemTime::now());
        let last_modified_http = fmt_http_date(mtime);

        let mut content = Vec::with_capacity(file_size);
        file.read_to_end(&mut content).map_err(|e| {
            PyErr::new::<pyo3::exceptions::PyIOError, _>(format!("Failed to read file: {}", e))
        })?;

        let etag = if file_size <= MAX_CACHEABLE_FILE_BYTES {
            generate_strong_etag(&content)
        } else {
            generate_weak_etag(metadata.len(), mtime)
        };

        let asset = Arc::new(CachedAsset {
            content,
            content_type: orig_mime,
            etag,
            last_modified_http,
            mtime,
            cache_control: cache_policy_for(&rel),
            encoding,
        });

        if file_size <= MAX_CACHEABLE_FILE_BYTES {
            if let Ok(mut guard) = self.cache.write() {
                guard.insert(cache_key, Arc::clone(&asset));
            }
        }

        Ok(Some(asset))
    }
}

#[pymethods]
impl StaticHandler {
    #[new]
    pub fn new(root_path: &str) -> Self {
        let root = PathBuf::from(root_path);
        let canonical = fs::canonicalize(&root).ok();
        StaticHandler {
            root_path: root,
            canonical_root: canonical,
            cache: Arc::new(RwLock::new(AssetCache::new(DEFAULT_MAX_CACHE_BYTES))),
        }
    }

    #[pyo3(signature = (path, if_none_match=None))]
    pub fn serve<'py>(
        &self,
        py: Python<'py>,
        path: &str,
        if_none_match: Option<&str>,
    ) -> PyResult<Option<(Bound<'py, PyBytes>, String, String, u16)>> {
        // Release GIL during filesystem I/O and hashing!
        let asset_opt = py.allow_threads(|| self.load_or_cache_asset(path, None, false))?;
        let asset = match asset_opt {
            Some(a) => a,
            None => return Ok(None),
        };

        if let Some(client_etag) = if_none_match {
            if client_etag == asset.etag {
                STATIC_304_TOTAL.fetch_add(1, Ordering::Relaxed);
                return Ok(Some((
                    PyBytes::new_bound(py, &[]),
                    asset.content_type.clone(),
                    asset.etag.clone(),
                    304,
                )));
            }
        }

        Ok(Some((
            PyBytes::new_bound(py, &asset.content),
            asset.content_type.clone(),
            asset.etag.clone(),
            200,
        )))
    }

    #[pyo3(signature = (path, if_none_match=None, if_modified_since=None, range_header=None, if_range=None, accept_encoding=None, index=false))]
    pub fn serve_adv<'py>(
        &self,
        py: Python<'py>,
        path: &str,
        if_none_match: Option<&str>,
        if_modified_since: Option<&str>,
        range_header: Option<&str>,
        if_range: Option<&str>,
        accept_encoding: Option<&str>,
        index: bool,
    ) -> PyResult<Option<(Bound<'py, PyBytes>, HashMap<String, String>, u16)>> {
        STATIC_REQUESTS_TOTAL.fetch_add(1, Ordering::Relaxed);

        // Release GIL during cache lookup / filesystem I/O / SHA-256!
        let asset_opt =
            py.allow_threads(|| self.load_or_cache_asset(path, accept_encoding, index))?;
        let asset = match asset_opt {
            Some(a) => a,
            None => return Ok(None),
        };

        // Conditional GET checks (before allocating PyBytes!)
        if let Some(tag) = if_none_match {
            if tag == asset.etag {
                STATIC_304_TOTAL.fetch_add(1, Ordering::Relaxed);
                let mut headers = HashMap::with_capacity(4);
                headers.insert("etag".to_string(), asset.etag.clone());
                headers.insert("last-modified".to_string(), asset.last_modified_http.clone());
                headers.insert("cache-control".to_string(), asset.cache_control.clone());
                if asset.encoding.is_some() {
                    headers.insert("vary".to_string(), "Accept-Encoding".to_string());
                }
                return Ok(Some((PyBytes::new_bound(py, &[]), headers, 304)));
            }
        }
        if let Some(since) = if_modified_since {
            if let Ok(since_time) = parse_http_date(since) {
                if asset.mtime <= since_time {
                    STATIC_304_TOTAL.fetch_add(1, Ordering::Relaxed);
                    let mut headers = HashMap::with_capacity(4);
                    headers.insert("etag".to_string(), asset.etag.clone());
                    headers.insert("last-modified".to_string(), asset.last_modified_http.clone());
                    headers.insert("cache-control".to_string(), asset.cache_control.clone());
                    if asset.encoding.is_some() {
                        headers.insert("vary".to_string(), "Accept-Encoding".to_string());
                    }
                    return Ok(Some((PyBytes::new_bound(py, &[]), headers, 304)));
                }
            }
        }

        // Range handling (single range)
        let mut status: u16 = 200;
        let mut headers = HashMap::with_capacity(8);
        let total_len = asset.content.len() as u64;
        let mut body_slice: &[u8] = &asset.content;

        if let Some(rh) = range_header {
            if let Some(spec) = rh.strip_prefix("bytes=") {
                let mut apply_range = true;
                if let Some(ir) = if_range {
                    if ir.starts_with('"') {
                        apply_range = ir == asset.etag;
                    } else if let Ok(ir_time) = parse_http_date(ir) {
                        apply_range = asset.mtime <= ir_time;
                    }
                }
                if apply_range {
                    if let Some((start, end)) = parse_single_range(spec, total_len) {
                        let s = start as usize;
                        let e = end as usize;
                        if s <= e && e < asset.content.len() {
                            status = 206;
                            body_slice = &asset.content[s..=e];
                            headers.insert(
                                "content-range".to_string(),
                                format!("bytes {}-{}/{}", start, end, total_len),
                            );
                            STATIC_206_TOTAL.fetch_add(1, Ordering::Relaxed);
                        } else {
                            let mut h = HashMap::with_capacity(1);
                            h.insert("content-range".to_string(), format!("bytes */{}", total_len));
                            return Ok(Some((PyBytes::new_bound(py, &[]), h, 416)));
                        }
                    } else {
                        let mut h = HashMap::with_capacity(1);
                        h.insert("content-range".to_string(), format!("bytes */{}", total_len));
                        return Ok(Some((PyBytes::new_bound(py, &[]), h, 416)));
                    }
                }
            }
        }

        STATIC_BYTES_TOTAL.fetch_add(body_slice.len() as u64, Ordering::Relaxed);
        if let Some(enc) = asset.encoding {
            headers.insert("content-encoding".to_string(), enc.to_string());
            headers.insert("vary".to_string(), "Accept-Encoding".to_string());
            STATIC_COMPRESSED_BYTES_TOTAL.fetch_add(body_slice.len() as u64, Ordering::Relaxed);
        } else {
            STATIC_UNCOMPRESSED_BYTES_TOTAL.fetch_add(body_slice.len() as u64, Ordering::Relaxed);
        }

        headers.insert("content-type".to_string(), asset.content_type.clone());
        headers.insert("etag".to_string(), asset.etag.clone());
        headers.insert("last-modified".to_string(), asset.last_modified_http.clone());
        headers.insert("cache-control".to_string(), asset.cache_control.clone());
        headers.insert("content-length".to_string(), body_slice.len().to_string());

        Ok(Some((PyBytes::new_bound(py, body_slice), headers, status)))
    }

    pub fn clear_cache(&self) {
        if let Ok(mut guard) = self.cache.write() {
            guard.clear();
        }
    }

    pub fn metrics(&self) -> HashMap<String, f64> {
        let bytes = STATIC_BYTES_TOTAL.load(Ordering::Relaxed) as f64;
        let reqs = STATIC_REQUESTS_TOTAL.load(Ordering::Relaxed) as f64;
        let m304 = STATIC_304_TOTAL.load(Ordering::Relaxed) as f64;
        let m206 = STATIC_206_TOTAL.load(Ordering::Relaxed) as f64;
        let comp = STATIC_COMPRESSED_BYTES_TOTAL.load(Ordering::Relaxed) as f64;
        let uncomp = STATIC_UNCOMPRESSED_BYTES_TOTAL.load(Ordering::Relaxed) as f64;
        let hits = STATIC_CACHE_HITS.load(Ordering::Relaxed) as f64;
        let misses = STATIC_CACHE_MISSES.load(Ordering::Relaxed) as f64;
        let (cache_bytes, files_cached) = self
            .cache
            .read()
            .map(|g| (g.total_bytes as f64, g.entries.len() as f64))
            .unwrap_or((0.0, 0.0));
        let ratio = if (comp + uncomp) > 0.0 {
            uncomp.max(1.0) / (comp + uncomp)
        } else {
            1.0
        };
        let mut m = HashMap::new();
        m.insert("static_bytes_total".to_string(), bytes);
        m.insert("static_requests_total".to_string(), reqs);
        m.insert("static_304_total".to_string(), m304);
        m.insert("static_206_total".to_string(), m206);
        m.insert("static_compression_ratio".to_string(), ratio);
        m.insert("cache_hits".to_string(), hits);
        m.insert("cache_misses".to_string(), misses);
        m.insert("cache_size_bytes".to_string(), cache_bytes);
        m.insert("files_cached".to_string(), files_cached);
        m
    }
}

/// RFC 7231 Accept-Encoding token check respecting q=0 rejections.
fn encoding_accepted(header: &str, target: &str) -> bool {
    for part in header.split(',') {
        let mut segs = part.split(';');
        let token = segs.next().unwrap_or("").trim();
        if !token.eq_ignore_ascii_case(target) {
            continue;
        }
        let mut q = 1.0_f32;
        for param in segs {
            let p = param.trim();
            if let Some(val) = p.strip_prefix("q=").or_else(|| p.strip_prefix("Q=")) {
                q = val.trim().parse::<f32>().unwrap_or(0.0);
            }
        }
        return q > 0.0;
    }
    false
}

fn mime_type_from_path(path: &Path) -> String {
    match path.extension().and_then(|s| s.to_str()) {
        Some("html") => "text/html; charset=utf-8",
        Some("css") => "text/css; charset=utf-8",
        Some("js") | Some("mjs") => "application/javascript; charset=utf-8",
        Some("json") => "application/json",
        Some("png") => "image/png",
        Some("jpg") | Some("jpeg") => "image/jpeg",
        Some("gif") => "image/gif",
        Some("svg") => "image/svg+xml",
        Some("ico") => "image/x-icon",
        Some("webp") => "image/webp",
        Some("avif") => "image/avif",
        Some("woff") => "font/woff",
        Some("woff2") => "font/woff2",
        Some("ttf") => "font/ttf",
        Some("eot") => "application/vnd.ms-fontobject",
        Some("pdf") => "application/pdf",
        Some("zip") => "application/zip",
        Some("tar") => "application/x-tar",
        Some("gz") => "application/gzip",
        Some("mp4") => "video/mp4",
        Some("webm") => "video/webm",
        Some("mp3") => "audio/mpeg",
        Some("wav") => "audio/wav",
        Some("ogg") => "audio/ogg",
        Some("txt") => "text/plain; charset=utf-8",
        Some("xml") => "text/xml; charset=utf-8",
        Some("md") => "text/markdown; charset=utf-8",
        _ => "application/octet-stream",
    }
    .to_string()
}

fn generate_strong_etag(content: &[u8]) -> String {
    let mut hasher = Sha256::new();
    hasher.update(content);
    let hash = hasher.finalize();
    format!("\"{}\"", hex::encode(hash))
}

fn generate_weak_etag(size: u64, mtime: SystemTime) -> String {
    let secs = mtime
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs();
    format!("W/\"{}-{}\"", size, secs)
}

fn is_fingerprinted(path: &str) -> bool {
    let bytes = path.as_bytes();
    for i in 0..bytes.len() {
        if bytes[i] == b'.' {
            let mut j = i + 1;
            let mut count = 0;
            while j < bytes.len() {
                let c = bytes[j];
                let is_hex = c.is_ascii_digit() || (b'a'..=b'f').contains(&c);
                if !is_hex {
                    break;
                }
                count += 1;
                j += 1;
            }
            if count >= 8 {
                return true;
            }
        }
    }
    false
}

fn cache_policy_for(rel: &str) -> String {
    if is_fingerprinted(rel) {
        "public, max-age=31536000, immutable".to_string()
    } else {
        "public, max-age=3600".to_string()
    }
}

fn parse_single_range(spec: &str, total: u64) -> Option<(u64, u64)> {
    if spec.contains(',') {
        return None;
    }
    let s = spec.trim();
    let (a, b) = s.split_once('-')?;
    if a.is_empty() {
        let n: u64 = b.parse().ok()?;
        if n == 0 || total == 0 {
            return None;
        }
        let start = if n > total { 0 } else { total - n };
        Some((start, total - 1))
    } else {
        let start: u64 = a.parse().ok()?;
        if b.is_empty() {
            if start >= total {
                return None;
            }
            Some((start, total - 1))
        } else {
            let end: u64 = b.parse().ok()?;
            if start > end || end >= total {
                return None;
            }
            Some((start, end))
        }
    }
}
