//! `rita-loop-plugin`: the loop plugin on stdio. See `wire.rs` for the actions.

fn main() {
    rita_sdk::run_stdio(&rita_loop::wire::plugin());
}
