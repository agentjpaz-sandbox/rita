//! `rita audit`: read the append-only record, check its chain, and issue signed receipts.

use crate::app;
use clap::{Arg, ArgAction, ArgMatches, Command};
use rita_core::receipts::{Receipt, Signer};
use rita_core::util;
use rita_store::AuditQuery;
use serde_json::json;

pub fn command() -> Command {
    Command::new("audit")
        .about("Show the audit record; `verify` checks the chain, `receipt` signs one record")
        .arg(Arg::new("session").long("session").value_name("ID"))
        .arg(Arg::new("decision").long("decision").value_name("allow|deny|ask|granted|..."))
        .arg(Arg::new("limit").long("limit").short('n').default_value("30").value_parser(clap::value_parser!(usize)))
        .arg(Arg::new("json").long("json").action(ArgAction::SetTrue).help("One JSON object per line"))
        .subcommand(Command::new("verify").about("Check every record against the hash chain"))
        .subcommand(
            Command::new("receipt")
                .about("Print a signed receipt for one record, or check one with --verify")
                .arg(Arg::new("seq").value_parser(clap::value_parser!(u64)))
                .arg(Arg::new("verify").long("verify").value_name("FILE").help("Check a receipt file against the record")),
        )
}

fn subject(r: &rita_store::AuditRecord) -> String {
    format!("{}:{}", r.seq, r.hash)
}

pub fn run(m: &ArgMatches) -> i32 {
    let home = app::home();
    let store = match app::open_store(&home) {
        Ok(s) => s,
        Err(e) => return app::fail(e),
    };
    let all = || store.audit_query(&AuditQuery::default()).map_err(|e| e.to_string());
    match m.subcommand() {
        Some(("verify", _)) => match all() {
            Err(e) => app::fail(e),
            Ok(rows) => match rita_store::verify_chain(&rows) {
                Ok(()) => {
                    println!("audit chain ok: {} record(s).", rows.len());
                    0
                }
                Err(seq) => app::fail(format!("audit chain broken at record {seq}.")),
            },
        },
        Some(("receipt", sub)) => {
            let rows = match all() {
                Ok(r) => r,
                Err(e) => return app::fail(e),
            };
            if let Some(file) = sub.get_one::<String>("verify") {
                let parsed = std::fs::read_to_string(file).ok().and_then(|t| serde_json::from_str::<Receipt>(&t).ok());
                let Some(receipt) = parsed else { return app::fail(format!("{file} is not a receipt.")) };
                if receipt.kind == "grant_approved" {
                    // An approval's receipt is about the grant id, and must be the one the store holds.
                    let id = receipt.body["id"].as_str().unwrap_or_default();
                    let held = store.grant_get(id).ok().flatten().and_then(|g| serde_json::from_str::<Receipt>(&g.receipt).ok());
                    if held.as_ref() == Some(&receipt) && receipt.verify(Some(id.as_bytes())) {
                        println!("receipt ok: grant {id}, signed by {}.", receipt.key);
                        return 0;
                    }
                    return app::fail("the receipt does not match the grant, or its signature is not valid.");
                }
                let seq = receipt.body["seq"].as_u64().unwrap_or(0);
                let ok = rows.iter().find(|r| r.seq == seq).is_some_and(|r| receipt.verify(Some(subject(r).as_bytes())));
                if ok {
                    println!("receipt ok: record {seq}, signed by {}.", receipt.key);
                    return 0;
                }
                return app::fail("the receipt does not match the record, or its signature is not valid.");
            }
            let Some(seq) = sub.get_one::<u64>("seq") else { return app::fail("give a record number.") };
            let Some(r) = rows.iter().find(|r| r.seq == *seq) else { return app::fail(format!("no record {seq}.")) };
            let signer = match Signer::load_or_create(&home.receipt_key()) {
                Ok(s) => s,
                Err(e) => return app::fail(e),
            };
            let body = json!({"seq": r.seq, "hash": r.hash, "decision": r.body.decision, "rule": r.body.rule, "event": r.body.event});
            println!("{}", json!(signer.sign("audit_record", subject(r).as_bytes(), body, util::now_ms())));
            0
        }
        _ => {
            let q = AuditQuery {
                session: m.get_one::<String>("session").cloned(),
                decision: m.get_one::<String>("decision").cloned(),
                limit: *m.get_one::<usize>("limit").expect("defaulted"),
                newest: true,
                ..AuditQuery::default()
            };
            let rows = match store.audit_query(&q) {
                Ok(r) => r,
                Err(e) => return app::fail(e),
            };
            if m.get_flag("json") {
                rows.iter().for_each(|r| println!("{}", json!(r)));
                return 0;
            }
            let table: Vec<Vec<String>> = rows
                .iter()
                .map(|r| {
                    let b = &r.body;
                    let by = if b.plugin.is_empty() { b.layer.clone() } else { format!("plugin:{}", b.plugin) };
                    vec![r.seq.to_string(), util::iso(b.ts_ms), b.session.chars().take(12).collect(), b.event.clone(),
                         b.tool.clone(), b.decision.clone(), by, b.rule.clone(), b.grant.clone(), b.input_hash.chars().take(10).collect()]
                })
                .collect();
            app::table(&["SEQ", "TIME", "SESSION", "EVENT", "TOOL", "DECISION", "BY", "RULE", "GRANT", "INPUT"], &table);
            0
        }
    }
}
