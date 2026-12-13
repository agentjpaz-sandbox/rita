//! The forge plugin over stdio: one `invoke` action per forge operation.

fn main() {
    rita_sdk::run_stdio(&rita_forge::shim::plugin());
}
