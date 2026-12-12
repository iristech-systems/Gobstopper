use pyo3::prelude::*;

mod routing;
mod static_files;

/// High-performance Rust core extension for Gobstopper.
#[pymodule]
fn _core(_py: Python<'_>, m: &Bound<'_, PyModule>) -> PyResult<()> {
    // HTTP / WebSocket routing
    m.add_class::<routing::Router>()?;
    m.add_class::<routing::RouterStats>()?;
    m.add_class::<routing::RouteConflict>()?;
    m.add_class::<routing::SlashPolicy>()?;

    // Static file serving
    m.add_class::<static_files::StaticHandler>()?;

    Ok(())
}
