//! STUB. The remote control-plane backend is not implemented (see `docs/status.md`).
//!
//! It will forward the same trait to another rita instance over HTTP on loopback or the tailnet.
//! `RemoteStore::connect` always fails, so nothing can run on it by accident. It must pass the
//! ignored test below before it is wired in.

use crate::*;

pub struct RemoteStore {
    _private: (),
}

impl RemoteStore {
    pub fn connect(_url: &str) -> Result<RemoteStore> {
        Err(StoreError("the remote backend is a stub; use sqlite (docs/status.md)".into()))
    }
}

crate::stub_store!(RemoteStore, "remote");

#[cfg(test)]
mod tests {
    #[test]
    #[ignore = "stub backend: must pass the shared suite before it is wired in"]
    fn remote_passes_the_backend_suite() {
        crate::suite::run(&|| Box::new(super::RemoteStore::connect("http://127.0.0.1:0").unwrap()));
    }

    #[test]
    fn stub_cannot_be_constructed() {
        assert!(super::RemoteStore::connect("http://127.0.0.1:0").is_err());
    }
}
