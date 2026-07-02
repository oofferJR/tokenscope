//! tokenscope_exec — PyO3 execution hot-path (imported by execution/engine.py when
//! armed). SCAFFOLD: the armed send is not implemented; the kill-switch is mirrored
//! here as defense-in-depth so the Rust path can NEVER bypass Python's gate.

use pyo3::prelude::*;

fn kill_path() -> String {
    let home = std::env::var("USERPROFILE")
        .or_else(|_| std::env::var("HOME"))
        .unwrap_or_default();
    format!("{home}/.tokenscope/KILL")
}

/// Same 4-condition gate as Python: arm AND TOKENSCOPE_ARMED=1 AND wallet AND no KILL.
fn is_armed(arm: bool, has_wallet: bool) -> bool {
    arm
        && has_wallet
        && std::env::var("TOKENSCOPE_ARMED").as_deref() == Ok("1")
        && !std::path::Path::new(&kill_path()).exists()
}

/// Sign + send a base64 Jupiter swap tx. Returns a signature (armed) or a dry-run
/// note. NOT implemented in the scaffold — the money-gated Rust upgrade.
#[pyfunction]
fn build_sign_send(_b64_tx: String, wallet_secret: String, arm: bool) -> PyResult<String> {
    if !is_armed(arm, !wallet_secret.is_empty()) {
        return Ok("DRY-RUN: disarmed (needs arm + TOKENSCOPE_ARMED=1 + wallet + no ~/.tokenscope/KILL)".into());
    }
    Err(pyo3::exceptions::PyNotImplementedError::new_err(
        "armed send not built yet — add solana-sdk sign + multi-endpoint/Jito send here",
    ))
}

#[pymodule]
fn tokenscope_exec(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(build_sign_send, m)?)?;
    Ok(())
}
