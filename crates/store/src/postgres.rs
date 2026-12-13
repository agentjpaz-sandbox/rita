//! STUB. The Postgres backend is not implemented (see `docs/status.md`).
//!
//! `PostgresStore::connect` always fails, so nothing can run on it by accident. To implement it:
//! keep the same tables as `migrations/`, fill in the methods, and make the ignored test below
//! pass (`cargo test -p rita-store -- --ignored postgres`).

use crate::*;

pub struct PostgresStore {
    _private: (),
}

impl PostgresStore {
    pub fn connect(_url: &str) -> Result<PostgresStore> {
        Err(StoreError("the postgres backend is a stub; use sqlite (docs/status.md)".into()))
    }
}

crate::stub_store!(PostgresStore, "postgres");

#[cfg(test)]
mod tests {
    #[test]
    #[ignore = "stub backend: must pass the shared suite before it is wired in"]
    fn postgres_passes_the_backend_suite() {
        crate::suite::run(&|| Box::new(super::PostgresStore::connect("postgres://127.0.0.1/rita_test").unwrap()));
    }

    #[test]
    fn stub_cannot_be_constructed() {
        assert!(super::PostgresStore::connect("postgres://127.0.0.1/x").is_err());
    }
}
