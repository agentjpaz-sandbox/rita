//! The gate plugin over stdio.

fn main() {
    rita_sdk::run_stdio(&rita_gate::shim::plugin());
}
