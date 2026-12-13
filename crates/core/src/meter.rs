//! The meter: every model call is priced from one table before it is recorded.

use rita_store::{MeterRow, Store, StoreError};
use serde::Deserialize;
use std::collections::BTreeMap;
use std::path::Path;

const DEFAULT_PRICES: &str = include_str!("../data/prices.toml");

#[derive(Debug, Clone, Copy, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Price {
    pub input_per_mtok: f64,
    pub output_per_mtok: f64,
}

#[derive(Deserialize)]
struct PriceFile {
    #[serde(default)]
    models: BTreeMap<String, Price>,
}

/// The price table: the core's rows, with the operator's own `prices.toml` laid over them.
#[derive(Debug, Clone)]
pub struct Prices {
    rows: BTreeMap<String, Price>,
}

/// A model call as a plugin reports it.
#[derive(Debug, Clone, Default)]
pub struct Call {
    pub session: String,
    pub plugin: String,
    pub model: String,
    pub purpose: String,
    pub input_tokens: u64,
    pub output_tokens: u64,
    /// True on a plan login: the price is a list-price equivalent, not money billed.
    pub list_price: bool,
}

impl Prices {
    pub fn load(operator_file: Option<&Path>) -> Result<Prices, String> {
        let mut rows = toml::from_str::<PriceFile>(DEFAULT_PRICES).expect("bundled price table is valid").models;
        if let Some(text) = operator_file.and_then(|p| std::fs::read_to_string(p).ok()) {
            let over: PriceFile = toml::from_str(&text).map_err(|e| format!("prices.toml: {}", e.message()))?;
            rows.extend(over.models);
        }
        Ok(Prices { rows })
    }

    /// Dollars for a call, or `None` when the model has no row. An unknown model is never
    /// priced at zero and never guessed: missing data is never headroom.
    pub fn price(&self, model: &str, input_tokens: u64, output_tokens: u64) -> Option<f64> {
        let p = self.rows.get(model)?;
        Some((input_tokens as f64 * p.input_per_mtok + output_tokens as f64 * p.output_per_mtok) / 1e6)
    }

    /// Price a call and write its row. Returns the row and whether the model was known.
    pub fn record(&self, store: &dyn Store, call: Call, now_ms: i64) -> Result<(MeterRow, bool), StoreError> {
        let usd = self.price(&call.model, call.input_tokens, call.output_tokens);
        let row = MeterRow {
            id: 0,
            ts_ms: now_ms,
            session: call.session,
            plugin: call.plugin,
            model: call.model,
            purpose: call.purpose,
            input_tokens: call.input_tokens,
            output_tokens: call.output_tokens,
            usd,
            list_price: call.list_price,
        };
        store.meter_add(&row)?;
        Ok((row, usd.is_some()))
    }

    /// Price the rows since `since_ms` that had no price and whose model the table now knows.
    /// Runs when the daemon starts, so adding a row to `prices.toml` and restarting unblocks a day.
    pub fn reprice(&self, store: &dyn Store, since_ms: i64) -> Result<u64, StoreError> {
        let mut priced = 0;
        for row in store.meter_rows(since_ms, 0)?.iter().filter(|r| r.usd.is_none()) {
            if let Some(usd) = self.price(&row.model, row.input_tokens, row.output_tokens) {
                store.meter_price(row.id, usd)?;
                priced += 1;
            }
        }
        Ok(priced)
    }
}

/// Dollars left today under a cap. `None` when today's spend is not known, because the meter
/// cannot be read or a billed call has no price: the caller must treat that as no budget, never
/// as room.
pub fn remaining_today(store: &dyn Store, cap_usd: f64, now_ms: i64) -> Option<f64> {
    let since = crate::util::day_start(now_ms);
    match store.meter_unpriced_since(since) {
        Ok(0) => store.meter_spend_since(since).ok().map(|spent| cap_usd - spent),
        _ => None,
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    use rita_store::sqlite::SqliteStore;

    #[test]
    fn prices_from_the_table() {
        let p = Prices::load(None).unwrap();
        assert_eq!(p.price("fast", 1_000_000, 1_000_000), Some(6.0));
        assert_eq!(p.price("local", 5_000, 5_000), Some(0.0));
    }

    /// Seeded red: an unknown model has no price (not zero), and one such call makes the day's
    /// budget unknown until the table gains its row.
    #[test]
    fn unknown_model_is_unpriced_and_blocks_the_budget_until_priced() {
        let s = SqliteStore::memory().unwrap();
        let p = Prices::load(None).unwrap();
        assert_eq!(p.price("mystery", 1_000_000, 0), None);
        let now = 1_797_076_800_000;
        let (row, known) =
            p.record(&s, Call { model: "mystery".into(), input_tokens: 1_000_000, ..Call::default() }, now).unwrap();
        assert_eq!((row.usd, known), (None, false));
        assert_eq!(remaining_today(&s, 100.0, now), None);
        assert_eq!(p.reprice(&s, 0).unwrap(), 0);
        let mut taught = p.clone();
        taught.rows.insert("mystery".into(), Price { input_per_mtok: 2.0, output_per_mtok: 2.0 });
        assert_eq!(taught.reprice(&s, 0).unwrap(), 1);
        assert_eq!(remaining_today(&s, 100.0, now), Some(98.0));
    }

    /// A plan login's list-price equivalent is not money billed and never spends the budget.
    #[test]
    fn list_price_rows_do_not_count_against_the_day() {
        let s = SqliteStore::memory().unwrap();
        let p = Prices::load(None).unwrap();
        let now = 1_797_076_800_000;
        p.record(&s, Call { model: "deep".into(), input_tokens: 1_000_000, list_price: true, ..Call::default() }, now)
            .unwrap();
        p.record(&s, Call { model: "mystery".into(), list_price: true, ..Call::default() }, now).unwrap();
        assert_eq!(remaining_today(&s, 5.0, now), Some(5.0));
    }

    #[test]
    fn records_and_counts_against_the_day() {
        let s = SqliteStore::memory().unwrap();
        let p = Prices::load(None).unwrap();
        let now = 1_797_076_800_000;
        let call =
            Call { model: "balanced".into(), input_tokens: 1_000_000, plugin: "router".into(), ..Call::default() };
        p.record(&s, call.clone(), now).unwrap();
        p.record(&s, call, now - 86_400_000).unwrap();
        assert_eq!(remaining_today(&s, 5.0, now), Some(2.0));
    }
}
