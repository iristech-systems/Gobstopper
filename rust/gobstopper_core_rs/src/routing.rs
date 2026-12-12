use percent_encoding::percent_decode_str;
use pyo3::prelude::*;
use pyo3::types::PyDict;
use std::collections::{HashMap, HashSet};

// Zero-allocation HTTP method slots for the 9 common methods (including OpenAPI 3.2 QUERY)
const NUM_FAST_METHODS: usize = 9;

#[inline]
fn fast_method_index(method: &str) -> Option<usize> {
    match method {
        "GET" | "get" => Some(0),
        "POST" | "post" => Some(1),
        "PUT" | "put" => Some(2),
        "DELETE" | "delete" => Some(3),
        "PATCH" | "patch" => Some(4),
        "HEAD" | "head" => Some(5),
        "OPTIONS" | "options" => Some(6),
        "WEBSOCKET" | "websocket" => Some(7),
        "QUERY" | "query" => Some(8),
        _ => None,
    }
}

#[inline]
fn fast_method_name(idx: usize) -> &'static str {
    match idx {
        0 => "GET",
        1 => "POST",
        2 => "PUT",
        3 => "DELETE",
        4 => "PATCH",
        5 => "HEAD",
        6 => "OPTIONS",
        7 => "WEBSOCKET",
        8 => "QUERY",
        _ => "",
    }
}

// Converter types for typed path parameters, ordered by specificity
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum Converter {
    Int = 0,
    Float = 1,
    Uuid = 2,
    Date = 3,
    String = 4,
    Path = 5, // tail wildcard that consumes remaining segments
}

impl Converter {
    #[inline]
    fn from_name(name: &str) -> Self {
        match name {
            "int" => Converter::Int,
            "float" => Converter::Float,
            "uuid" => Converter::Uuid,
            "date" => Converter::Date,
            "path" => Converter::Path,
            _ => Converter::String,
        }
    }

    /// Zero-allocation byte-level validator (no regex compilation!).
    #[inline]
    fn validate(&self, value: &str) -> bool {
        match self {
            Converter::String | Converter::Path => !value.is_empty(),
            Converter::Int => validate_int(value),
            Converter::Float => validate_float(value),
            Converter::Uuid => validate_uuid(value),
            Converter::Date => validate_date(value),
        }
    }
}

#[inline]
fn validate_float(s: &str) -> bool {
    if s.is_empty() {
        return false;
    }
    match s.parse::<f64>() {
        Ok(v) => v.is_finite(),
        Err(_) => false,
    }
}

#[inline]
fn validate_int(s: &str) -> bool {
    let bytes = s.as_bytes();
    if bytes.is_empty() {
        return false;
    }
    let start = if bytes[0] == b'-' {
        if bytes.len() == 1 {
            return false;
        }
        1
    } else {
        0
    };
    if !bytes[start..].iter().all(|b| b.is_ascii_digit()) {
        return false;
    }
    s.parse::<i64>().is_ok()
}

#[inline]
fn validate_uuid(s: &str) -> bool {
    let b = s.as_bytes();
    if b.len() != 36 {
        return false;
    }
    if b[8] != b'-' || b[13] != b'-' || b[18] != b'-' || b[23] != b'-' {
        return false;
    }
    for (i, &c) in b.iter().enumerate() {
        if i == 8 || i == 13 || i == 18 || i == 23 {
            continue;
        }
        if !c.is_ascii_hexdigit() {
            return false;
        }
    }
    true
}

#[inline]
fn validate_date(s: &str) -> bool {
    let b = s.as_bytes();
    if b.len() != 10 || b[4] != b'-' || b[7] != b'-' {
        return false;
    }
    if !(b[0].is_ascii_digit()
        && b[1].is_ascii_digit()
        && b[2].is_ascii_digit()
        && b[3].is_ascii_digit()
        && b[5].is_ascii_digit()
        && b[6].is_ascii_digit()
        && b[8].is_ascii_digit()
        && b[9].is_ascii_digit())
    {
        return false;
    }
    let month = (b[5] - b'0') * 10 + (b[6] - b'0');
    let day = (b[8] - b'0') * 10 + (b[9] - b'0');
    (1..=12).contains(&month) && (1..=31).contains(&day)
}

#[inline]
fn decode_segment(raw: &str) -> String {
    if raw.as_bytes().contains(&b'%') {
        percent_decode_str(raw).decode_utf8_lossy().into_owned()
    } else {
        raw.to_string()
    }
}

// Trailing slash policy
#[pyclass(eq, eq_int)]
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum SlashPolicy {
    Strict,
    RedirectToSlash,
    RedirectToNoSlash,
}

#[pymethods]
impl SlashPolicy {
    #[new]
    fn new() -> Self {
        SlashPolicy::Strict
    }
}

// Route conflict types
#[pyclass]
#[derive(Clone)]
pub struct RouteConflict {
    #[pyo3(get)]
    pub conflict_type: String,
    #[pyo3(get)]
    pub pattern: String,
    #[pyo3(get)]
    pub method: String,
    #[pyo3(get)]
    pub existing_pattern: Option<String>,
    #[pyo3(get)]
    pub reason: String,
}

#[pymethods]
impl RouteConflict {
    fn __repr__(&self) -> String {
        format!(
            "RouteConflict({}: {} [{}] - {})",
            self.conflict_type, self.pattern, self.method, self.reason
        )
    }
}

// Router statistics
#[pyclass]
#[derive(Clone)]
pub struct RouterStats {
    #[pyo3(get)]
    pub routes: usize,
    #[pyo3(get)]
    pub dynamic_segments: usize,
    #[pyo3(get)]
    pub nodes: usize,
    #[pyo3(get)]
    pub max_depth: usize,
}

impl RouterStats {
    fn new() -> Self {
        RouterStats {
            routes: 0,
            dynamic_segments: 0,
            nodes: 0,
            max_depth: 0,
        }
    }
}

#[derive(Clone, Debug)]
struct PatternSegment {
    is_dynamic: bool,
    name: Option<String>,
    converter: Converter,
    literal: String,
}

struct RouteEntry {
    handler: PyObject,
    pattern: String,
    param_names: Vec<String>,
}

struct DynamicEdge {
    converter: Converter,
    node: Node,
}

struct Node {
    // Static children (exact literal segments)
    children: HashMap<String, Node>,
    // Typed dynamic children sorted by Converter specificity (Int, Uuid, Date, String, Path)
    dynamic_children: Vec<DynamicEdge>,
    // Terminal routes keyed by (method, trailing_slash)
    routes_no_slash: HashMap<String, RouteEntry>,
    routes_with_slash: HashMap<String, RouteEntry>,
}

impl Node {
    fn new() -> Self {
        Node {
            children: HashMap::new(),
            dynamic_children: Vec::new(),
            routes_no_slash: HashMap::new(),
            routes_with_slash: HashMap::new(),
        }
    }

    fn get_or_create_dynamic(&mut self, converter: Converter) -> &mut Node {
        if let Some(pos) = self
            .dynamic_children
            .iter()
            .position(|e| e.converter == converter)
        {
            return &mut self.dynamic_children[pos].node;
        }
        let insert_pos = self
            .dynamic_children
            .iter()
            .position(|e| e.converter > converter)
            .unwrap_or(self.dynamic_children.len());
        self.dynamic_children.insert(
            insert_pos,
            DynamicEdge {
                converter,
                node: Node::new(),
            },
        );
        &mut self.dynamic_children[insert_pos].node
    }

    /// Backtracking lookup supporting static priority, typed converters, and <path:...> tails.
    fn match_dynamic<'a>(
        &'a self,
        segments: &[&str],
        method: &str,
        trailing_slash: bool,
        captured: &mut Vec<String>,
    ) -> Option<&'a RouteEntry> {
        if segments.is_empty() {
            let map = if trailing_slash {
                &self.routes_with_slash
            } else {
                &self.routes_no_slash
            };
            return map.get(method);
        }

        let head = segments[0];
        let tail = &segments[1..];

        // 1. Try exact static segment first (highest specificity)
        if let Some(child) = self.children.get(head) {
            if let Some(found) = child.match_dynamic(tail, method, trailing_slash, captured) {
                return Some(found);
            }
        }

        // 2. Backtrack across typed dynamic children in specificity order
        for edge in &self.dynamic_children {
            if edge.converter == Converter::Path {
                // Tail wildcard consumes all remaining segments joined with '/'
                let joined = segments
                    .iter()
                    .map(|s| decode_segment(s))
                    .collect::<Vec<_>>()
                    .join("/");
                if !joined.is_empty() {
                    captured.push(joined);
                    let map = if trailing_slash {
                        &edge.node.routes_with_slash
                    } else {
                        &edge.node.routes_no_slash
                    };
                    if let Some(found) = map.get(method) {
                        return Some(found);
                    }
                    captured.pop();
                }
            } else {
                let decoded_owned;
                let value = if head.as_bytes().contains(&b'%') {
                    decoded_owned = percent_decode_str(head).decode_utf8_lossy().into_owned();
                    decoded_owned.as_str()
                } else {
                    head
                };
                if edge.converter.validate(value) {
                    captured.push(value.to_string());
                    if let Some(found) =
                        edge.node
                            .match_dynamic(tail, method, trailing_slash, captured)
                    {
                        return Some(found);
                    }
                    captured.pop();
                }
            }
        }

        None
    }

    fn collect_allowed_methods(
        &self,
        segments: &[&str],
        trailing_slash: bool,
        allowed: &mut HashSet<String>,
    ) {
        if segments.is_empty() {
            let map = if trailing_slash {
                &self.routes_with_slash
            } else {
                &self.routes_no_slash
            };
            for m in map.keys() {
                allowed.insert(m.clone());
            }
            return;
        }

        let head = segments[0];
        let tail = &segments[1..];

        if let Some(child) = self.children.get(head) {
            child.collect_allowed_methods(tail, trailing_slash, allowed);
        }

        for edge in &self.dynamic_children {
            if edge.converter == Converter::Path {
                let map = if trailing_slash {
                    &edge.node.routes_with_slash
                } else {
                    &edge.node.routes_no_slash
                };
                for m in map.keys() {
                    allowed.insert(m.clone());
                }
            } else {
                let decoded_owned;
                let value = if head.as_bytes().contains(&b'%') {
                    decoded_owned = percent_decode_str(head).decode_utf8_lossy().into_owned();
                    decoded_owned.as_str()
                } else {
                    head
                };
                if edge.converter.validate(value) {
                    edge.node
                        .collect_allowed_methods(tail, trailing_slash, allowed);
                }
            }
        }
    }

    fn accumulate_stats(&self, depth: usize, stats: &mut RouterStats) {
        stats.nodes += 1;
        if depth > stats.max_depth {
            stats.max_depth = depth;
        }
        stats.routes += self.routes_no_slash.len() + self.routes_with_slash.len();
        stats.dynamic_segments += self.dynamic_children.len();

        for child in self.children.values() {
            child.accumulate_stats(depth + 1, stats);
        }
        for edge in &self.dynamic_children {
            edge.node.accumulate_stats(depth + 1, stats);
        }
    }
}

#[pyclass]
pub struct Router {
    // O(1) static route tables indexed by fast_method_index (zero splitting/decoding!)
    static_fast: [HashMap<String, PyObject>; NUM_FAST_METHODS],
    static_other: HashMap<(String, String), PyObject>,
    // Dynamic trie (only consulted if static lookup misses)
    root: Node,
    has_dynamic_routes: bool,
    slash_policy: SlashPolicy,
    conflicts: Vec<RouteConflict>,
    named_routes: HashMap<String, (String, String)>,
}

#[pymethods]
impl Router {
    #[new]
    #[pyo3(signature = (slash_policy=None))]
    pub fn new(slash_policy: Option<SlashPolicy>) -> Self {
        Router {
            static_fast: std::array::from_fn(|_| HashMap::new()),
            static_other: HashMap::new(),
            root: Node::new(),
            has_dynamic_routes: false,
            slash_policy: slash_policy.unwrap_or(SlashPolicy::Strict),
            conflicts: Vec::new(),
            named_routes: HashMap::new(),
        }
    }

    pub fn set_slash_policy(&mut self, policy: SlashPolicy) {
        self.slash_policy = policy;
    }

    #[pyo3(signature = (path, method, value, name=None))]
    pub fn insert(
        &mut self,
        path: &str,
        method: &str,
        value: PyObject,
        name: Option<String>,
    ) -> PyResult<()> {
        let segments = self.parse_pattern(path)?;
        let method_upper = method.to_uppercase();
        let is_dynamic = segments.iter().any(|s| s.is_dynamic);

        if let Some(ref n) = name {
            self.named_routes
                .insert(n.clone(), (path.to_string(), method_upper.clone()));
        }

        if !is_dynamic {
            // Insert into O(1) static table
            let normalized = if path.is_empty() { "/" } else { path };
            if let Some(idx) = fast_method_index(&method_upper) {
                if self.static_fast[idx].contains_key(normalized) {
                    self.conflicts.push(RouteConflict {
                        conflict_type: "duplicate".to_string(),
                        pattern: path.to_string(),
                        method: method_upper.clone(),
                        existing_pattern: Some(path.to_string()),
                        reason: format!(
                            "Route {} [{}] is registered multiple times",
                            path, method_upper
                        ),
                    });
                }
                self.static_fast[idx].insert(normalized.to_string(), value);
            } else {
                let key = (method_upper.clone(), normalized.to_string());
                if self.static_other.contains_key(&key) {
                    self.conflicts.push(RouteConflict {
                        conflict_type: "duplicate".to_string(),
                        pattern: path.to_string(),
                        method: method_upper.clone(),
                        existing_pattern: Some(path.to_string()),
                        reason: format!(
                            "Route {} [{}] is registered multiple times",
                            path, method_upper
                        ),
                    });
                }
                self.static_other.insert(key, value);
            }
            return Ok(());
        }

        // Dynamic route: insert into backtracking trie
        self.has_dynamic_routes = true;
        let trailing_slash = path.len() > 1 && path.ends_with('/');
        let mut param_names = Vec::new();
        let mut current = &mut self.root;

        for seg in &segments {
            if seg.is_dynamic {
                if let Some(ref pname) = seg.name {
                    param_names.push(pname.clone());
                }
                current = current.get_or_create_dynamic(seg.converter);
            } else {
                current = current
                    .children
                    .entry(seg.literal.clone())
                    .or_insert_with(Node::new);
            }
        }

        let target_map = if trailing_slash {
            &mut current.routes_with_slash
        } else {
            &mut current.routes_no_slash
        };

        if let Some(existing) = target_map.get(&method_upper) {
            self.conflicts.push(RouteConflict {
                conflict_type: "duplicate".to_string(),
                pattern: path.to_string(),
                method: method_upper.clone(),
                existing_pattern: Some(existing.pattern.clone()),
                reason: format!(
                    "Route {} [{}] conflicts with {}",
                    path, method_upper, existing.pattern
                ),
            });
        }

        target_map.insert(
            method_upper,
            RouteEntry {
                handler: value,
                pattern: path.to_string(),
                param_names,
            },
        );

        Ok(())
    }

    pub fn get(&self, py: Python<'_>, path: &str, method: &str) -> PyResult<Option<PyObject>> {
        if let Some((handler, _)) = self.lookup(py, path, method)? {
            return Ok(Some(handler));
        }
        if let Some(alt) = self.alt_slash_path(path) {
            if let Some((handler, _)) = self.lookup(py, &alt, method)? {
                return Ok(Some(handler));
            }
        }
        Ok(None)
    }

    pub fn get_with_params(
        &self,
        py: Python<'_>,
        path: &str,
        method: &str,
    ) -> PyResult<Option<(PyObject, Option<HashMap<String, String>>)>> {
        if let Some(found) = self.lookup(py, path, method)? {
            return Ok(Some(found));
        }
        if let Some(alt) = self.alt_slash_path(path) {
            if let Some(found) = self.lookup(py, &alt, method)? {
                return Ok(Some(found));
            }
        }
        Ok(None)
    }

    pub fn allowed_methods(&self, path: &str) -> Vec<String> {
        let mut allowed: HashSet<String> = HashSet::new();

        // Check static tables
        for (idx, table) in self.static_fast.iter().enumerate() {
            if idx != 7 && table.contains_key(path) {
                allowed.insert(fast_method_name(idx).to_string());
            }
        }
        for (m, p) in self.static_other.keys() {
            if p == path && m != "WEBSOCKET" {
                allowed.insert(m.clone());
            }
        }

        // Check dynamic trie
        if self.has_dynamic_routes {
            let trailing_slash = path.len() > 1 && path.ends_with('/');
            let segments: Vec<&str> = path.split('/').filter(|s| !s.is_empty()).collect();
            self.root
                .collect_allowed_methods(&segments, trailing_slash, &mut allowed);
            allowed.remove("WEBSOCKET");
        }

        let mut list: Vec<String> = allowed.into_iter().collect();
        list.sort();
        list
    }

    #[pyo3(signature = (name, params=None))]
    pub fn url_for(
        &self,
        name: &str,
        params: Option<&Bound<'_, PyDict>>,
    ) -> PyResult<Option<String>> {
        if let Some((pattern, _method)) = self.named_routes.get(name) {
            let mut url = pattern.clone();

            if let Some(p) = params {
                for (key, value) in p {
                    let key_str = key.to_string();
                    let value_str = value.to_string();
                    url = url.replace(&format!("<{}>", key_str), &value_str);
                    url = url.replace(&format!("<int:{}>", key_str), &value_str);
                    url = url.replace(&format!("<float:{}>", key_str), &value_str);
                    url = url.replace(&format!("<uuid:{}>", key_str), &value_str);
                    url = url.replace(&format!("<date:{}>", key_str), &value_str);
                    url = url.replace(&format!("<path:{}>", key_str), &value_str);
                }
            }

            Ok(Some(url))
        } else {
            Ok(None)
        }
    }

    pub fn stats(&self) -> RouterStats {
        let mut s = RouterStats::new();
        self.root.accumulate_stats(0, &mut s);
        for table in &self.static_fast {
            s.routes += table.len();
        }
        s.routes += self.static_other.len();
        s
    }

    pub fn conflicts(&self) -> Vec<RouteConflict> {
        self.conflicts.clone()
    }
}

impl Router {
    #[inline]
    fn alt_slash_path(&self, path: &str) -> Option<String> {
        match self.slash_policy {
            SlashPolicy::Strict => None,
            SlashPolicy::RedirectToSlash => {
                if !path.ends_with('/') {
                    Some(format!("{}/", path))
                } else {
                    None
                }
            }
            SlashPolicy::RedirectToNoSlash => {
                if path.len() > 1 && path.ends_with('/') {
                    Some(path.trim_end_matches('/').to_string())
                } else {
                    None
                }
            }
        }
    }

    #[inline]
    fn lookup(
        &self,
        py: Python<'_>,
        path: &str,
        method: &str,
    ) -> PyResult<Option<(PyObject, Option<HashMap<String, String>>)>> {
        // 1. O(1) static fast path (zero allocation!)
        if let Some(idx) = fast_method_index(method) {
            if let Some(handler) = self.static_fast[idx].get(path) {
                return Ok(Some((handler.clone_ref(py), None)));
            }
            if !self.has_dynamic_routes {
                return Ok(None);
            }
            return Ok(self.lookup_dynamic(py, path, fast_method_name(idx)));
        }

        let method_upper = method.to_uppercase();
        if let Some(handler) = self
            .static_other
            .get(&(method_upper.clone(), path.to_string()))
        {
            return Ok(Some((handler.clone_ref(py), None)));
        }
        if !self.has_dynamic_routes {
            return Ok(None);
        }
        Ok(self.lookup_dynamic(py, path, &method_upper))
    }

    fn lookup_dynamic(
        &self,
        py: Python<'_>,
        path: &str,
        method_upper: &str,
    ) -> Option<(PyObject, Option<HashMap<String, String>>)> {
        let trailing_slash = path.len() > 1 && path.ends_with('/');
        // Split raw path on '/' BEFORE percent-decoding to prevent %2F smuggling
        let segments: Vec<&str> = path.split('/').filter(|s| !s.is_empty()).collect();
        let mut captured: Vec<String> = Vec::with_capacity(4);

        if let Some(entry) =
            self.root
                .match_dynamic(&segments, method_upper, trailing_slash, &mut captured)
        {
            let mut params = HashMap::with_capacity(entry.param_names.len());
            for (name, val) in entry.param_names.iter().zip(captured.into_iter()) {
                params.insert(name.clone(), val);
            }
            return Some((entry.handler.clone_ref(py), Some(params)));
        }
        None
    }

    fn parse_pattern(&self, pattern: &str) -> PyResult<Vec<PatternSegment>> {
        let mut segments = Vec::new();
        let path_parts: Vec<&str> = pattern.split('/').filter(|s| !s.is_empty()).collect();
        let total = path_parts.len();

        for (idx, part) in path_parts.iter().enumerate() {
            if part.starts_with('<') && part.ends_with('>') && part.len() > 2 {
                let inner = &part[1..part.len() - 1];
                let (converter, name) = if let Some((conv_name, param_name)) = inner.split_once(':')
                {
                    let conv = Converter::from_name(conv_name);
                    if matches!(conv, Converter::Path) && idx != total - 1 {
                        return Err(PyErr::new::<pyo3::exceptions::PyValueError, _>(format!(
                            "<path:{}> must be the last segment in route pattern",
                            param_name
                        )));
                    }
                    (conv, param_name.to_string())
                } else {
                    (Converter::String, inner.to_string())
                };

                segments.push(PatternSegment {
                    is_dynamic: true,
                    name: Some(name),
                    converter,
                    literal: String::new(),
                });
            } else {
                segments.push(PatternSegment {
                    is_dynamic: false,
                    name: None,
                    converter: Converter::String,
                    literal: (*part).to_string(),
                });
            }
        }

        Ok(segments)
    }
}
