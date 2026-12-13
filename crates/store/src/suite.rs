//! The shared backend suite. Every backend must pass [`run`]; SQLite does today, and the Postgres
//! and remote stubs carry an ignored test that calls it.

use crate::*;

fn audit(event: &str, decision: &str, session: &str) -> NewAudit {
    NewAudit {
        ts_ms: 1,
        session: session.into(),
        event: event.into(),
        decision: decision.into(),
        input_hash: "abc".into(),
        ..NewAudit::default()
    }
}

/// Run every contract check against fresh stores from `make`. Panics on the first failure.
pub fn run(make: &dyn Fn() -> Box<dyn Store>) {
    audit_is_ordered_chained_and_filterable(&*make());
    grants_round_trip(&*make());
    meter_sums(&*make());
    usage_accumulates(&*make());
    kv_is_namespaced(&*make());
}

fn audit_is_ordered_chained_and_filterable(s: &dyn Store) {
    assert!(s.audit_query(&AuditQuery::default()).unwrap().is_empty());
    let first = s.audit_append(&audit("pre_tool", "deny", "s1")).unwrap();
    assert_eq!(first.prev, GENESIS);
    assert_eq!(first.hash, chain_hash(GENESIS, &first.body));
    let second = s.audit_append(&audit("pre_tool", "allow", "s2")).unwrap();
    assert!(second.seq > first.seq);
    assert_eq!(second.prev, first.hash);
    s.audit_append(&audit("prompt", "allow", "s1")).unwrap();

    let all = s.audit_query(&AuditQuery::default()).unwrap();
    assert_eq!(all.len(), 3);
    assert_eq!(verify_chain(&all), Ok(()));
    let s1 = s.audit_query(&AuditQuery { session: Some("s1".into()), ..AuditQuery::default() }).unwrap();
    assert_eq!(s1.len(), 2);
    let denies = s.audit_query(&AuditQuery { decision: Some("deny".into()), ..AuditQuery::default() }).unwrap();
    assert_eq!(denies.len(), 1);
    let after = s.audit_query(&AuditQuery { after_seq: first.seq, ..AuditQuery::default() }).unwrap();
    assert_eq!(after.len(), 2);
    let newest = s.audit_query(&AuditQuery { limit: 2, newest: true, ..AuditQuery::default() }).unwrap();
    assert_eq!(newest.iter().map(|r| r.seq).collect::<Vec<_>>(), vec![all[1].seq, all[2].seq]);
}

fn grants_round_trip(s: &dyn Store) {
    let mut g = Grant {
        id: "g1".into(),
        name: "deploy".into(),
        session: Some("s1".into()),
        status: "pending".into(),
        requested_ms: 10,
        ..Grant::default()
    };
    s.grant_put(&g).unwrap();
    assert_eq!(s.grant_get("g1").unwrap(), Some(g.clone()));
    assert_eq!(s.grant_get("nope").unwrap(), None);
    g.status = "active".into();
    g.expires_ms = Some(99);
    g.decided_ms = Some(20);
    s.grant_put(&g).unwrap();
    s.grant_put(&Grant {
        id: "g2".into(),
        name: "x".into(),
        status: "pending".into(),
        requested_ms: 11,
        ..Grant::default()
    })
    .unwrap();
    assert_eq!(s.grant_list(None).unwrap().len(), 2);
    assert_eq!(s.grant_list(Some("active")).unwrap(), vec![g.clone()]);
    // A decision lands only while the status is what the decider saw. Seeded red: the second one loses.
    let asked = Grant {
        id: "g3".into(),
        name: "y".into(),
        status: "pending".into(),
        requested_ms: 12,
        requested_scope: "duration".into(),
        requested_duration_ms: Some(1_800_000),
        ..Grant::default()
    };
    s.grant_put(&asked).unwrap();
    assert_eq!(s.grant_get("g3").unwrap(), Some(asked.clone()));
    let approved = Grant { status: "active".into(), decided_ms: Some(30), expires_ms: Some(90), ..asked.clone() };
    assert!(s.grant_decide(&approved, "pending").unwrap());
    assert_eq!(s.grant_get("g3").unwrap(), Some(approved.clone()));
    let denied = Grant { status: "denied".into(), ..asked };
    assert!(!s.grant_decide(&denied, "pending").unwrap());
    assert_eq!(s.grant_get("g3").unwrap(), Some(approved));
    assert!(!s.grant_decide(&Grant { id: "nope".into(), ..g }, "pending").unwrap());
}

fn meter_sums(s: &dyn Store) {
    assert_eq!(s.meter_spend_since(0).unwrap(), 0.0);
    for (ts, usd) in [(100, 0.25), (200, 0.5)] {
        s.meter_add(&MeterRow {
            ts_ms: ts,
            model: "fast".into(),
            usd: Some(usd),
            input_tokens: 10,
            ..MeterRow::default()
        })
        .unwrap();
    }
    assert_eq!(s.meter_spend_since(0).unwrap(), 0.75);
    assert_eq!(s.meter_spend_since(150).unwrap(), 0.5);
    assert_eq!(s.meter_rows(0, 0).unwrap().len(), 2);
    assert_eq!(s.meter_rows(0, 1).unwrap()[0].usd, Some(0.25));
    // A list-price equivalent is not money billed: it never counts against a budget.
    s.meter_add(&MeterRow {
        ts_ms: 300,
        model: "deep".into(),
        usd: Some(9.0),
        list_price: true,
        ..MeterRow::default()
    })
    .unwrap();
    assert_eq!(s.meter_spend_since(0).unwrap(), 0.75);
    // An unknown model is stored with no price, not zero, and is counted until it is priced.
    assert_eq!(s.meter_unpriced_since(0).unwrap(), 0);
    s.meter_add(&MeterRow { ts_ms: 400, model: "mystery".into(), usd: None, ..MeterRow::default() }).unwrap();
    let row = s.meter_rows(400, 0).unwrap().remove(0);
    assert_eq!((row.usd, row.id > 0), (None, true));
    assert_eq!((s.meter_unpriced_since(0).unwrap(), s.meter_unpriced_since(500).unwrap()), (1, 0));
    assert_eq!(s.meter_spend_since(0).unwrap(), 0.75);
    s.meter_price(row.id, 2.0).unwrap();
    s.meter_price(row.id, 99.0).unwrap(); // a priced row is never rewritten
    assert_eq!((s.meter_unpriced_since(0).unwrap(), s.meter_spend_since(0).unwrap()), (0, 2.75));
}

fn usage_accumulates(s: &dyn Store) {
    s.usage_add("p", "2026-01-01", 100, false, false).unwrap();
    s.usage_add("p", "2026-01-01", 300, true, false).unwrap();
    s.usage_add("p", "2026-01-02", 5, false, true).unwrap();
    let u = s.usage_list().unwrap();
    assert_eq!(u.len(), 2);
    assert_eq!((u[0].calls, u[0].wall_us_total, u[0].wall_us_max, u[0].timeouts), (2, 400, 300, 1));
    assert_eq!(u[1].errors, 1);
}

fn kv_is_namespaced(s: &dyn Store) {
    s.kv_put("a", "k1", "1", 0).unwrap();
    s.kv_put("a", "k2", "2", 0).unwrap();
    s.kv_put("b", "k1", "other", 0).unwrap();
    s.kv_put("a", "k1", "1b", 1).unwrap();
    assert_eq!(s.kv_get("a", "k1").unwrap().as_deref(), Some("1b"));
    assert_eq!(s.kv_get("b", "k1").unwrap().as_deref(), Some("other"));
    assert_eq!(s.kv_get("a", "nope").unwrap(), None);
    assert_eq!(s.kv_list("a", "k").unwrap().len(), 2);
    assert_eq!(s.kv_list("a", "k2").unwrap(), vec![("k2".to_string(), "2".to_string())]);
    s.kv_delete("a", "k1").unwrap();
    assert_eq!(s.kv_get("a", "k1").unwrap(), None);
}
