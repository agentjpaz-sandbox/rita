//! Evals: scenario scores, the improve history and graded runs, read-only. `GET /evals`,
//! `GET /api/v1/evals`.
//! nav: 70 /evals Evals
//!
//! The RFC's Evals page shows scenario scores, variant comparison and the improve history. This
//! page shows what something on this instance produces (see `data::Evals`) and names each part
//! nothing produces yet, rather than showing an empty table as if it were a result.

use crate::data::Evals;
use crate::pages::{chip, chip_as, esc, fmt_ts, layout, mono, table, Chrome};
use crate::router::{unavailable, Ctx, Reply};

fn score(v: Option<f64>) -> String {
    v.map_or_else(|| "<span class=\"dim\">none</span>".into(), |s| format!("{s:.3}"))
}

fn verdict_class(v: &str) -> &'static str {
    match v {
        "kept" => "ok",
        "forced" => "warn",
        _ => "bad",
    }
}

fn usd(v: Option<f64>) -> String {
    v.map_or_else(String::new, |d| format!("${d:.4}"))
}

pub fn page(c: &Chrome, e: &Evals) -> String {
    let mut body = String::from(
        "<p class=\"dim\">Read-only. Scenario scores from the eval suites on this instance, the improve history (each \
         candidate change the learn plugin's gate scored, kept or not), and the graded runs the core recorded.</p>",
    );
    if !e.missing.is_empty() {
        let items: String = e.missing.iter().map(|m| format!("<li>{}</li>", esc(m))).collect();
        body += &format!("<section class=\"card\" aria-label=\"Not produced\"><strong>Not produced here yet</strong><ul>{items}</ul></section>");
    }
    body += "<h2>Scenario scores</h2>";
    if e.suites.is_empty() {
        body += "<p class=\"card dim\">No eval suite was found.</p>";
    }
    for s in &e.suites {
        let passed = s.scenarios.iter().filter(|x| x.passed).count();
        body += &format!(
            "<section class=\"card\" aria-label=\"{name}\"><strong>{name}</strong> {chip}<dl><dt>Total</dt><dd>{total}</dd>\
             <dt>Passed</dt><dd>{passed} of {n}</dd><dt>Model</dt><dd>{model}</dd><dt>Judge</dt><dd>{judge}</dd>\
             <dt>Cost</dt><dd>{cost}</dd><dt>Source</dt><dd>{source}</dd></dl><p class=\"dim\">{note}</p></section>",
            name = esc(&s.name),
            chip = if passed == s.scenarios.len() { chip_as("all pass", "ok") } else { chip_as("failing", "bad") },
            total = score(s.total),
            n = s.scenarios.len(),
            model = esc(&s.model),
            judge = if s.judge { "on" } else { "off" },
            cost = usd(s.usd),
            source = mono(&s.source),
            note = esc(&s.note),
        );
        let rows: Vec<Vec<String>> = s
            .scenarios
            .iter()
            .map(|x| {
                vec![
                    mono(&x.id),
                    if x.passed { chip_as("pass", "ok") } else { chip_as("fail", "bad") },
                    format!("{:.3}", x.score),
                    esc(&x.outcome),
                    esc(&[x.route.as_str(), x.layer.as_str()].iter().filter(|v| !v.is_empty()).copied().collect::<Vec<_>>().join(" · ")),
                    usd(x.usd),
                    esc(&x.failed_checks.join(", ")),
                ]
            })
            .collect();
        body += &table(&["Scenario", "Result", "Score", "Outcome", "Route · layer", "Cost", "Failed checks"], &rows, "The suite has no scenarios.");
    }
    body += "<h2>Variant comparison</h2><p class=\"card dim\">Nothing on this instance runs one scenario set under two \
             variants (two routes, two prompts) side by side, so there is nothing to compare. The improve history below \
             is the nearest thing: each candidate's score before and after.</p>";
    body += "<h2>Improve history</h2>";
    let rows: Vec<Vec<String>> = e
        .history
        .iter()
        .rev()
        .map(|h| {
            let deltas: Vec<String> = h.deltas.iter().map(|(s, d)| format!("{s} {d:+.3}")).collect();
            vec![
                esc(&h.at),
                mono(&h.candidate),
                esc(&h.kind),
                chip_as(&h.verdict, verdict_class(&h.verdict)),
                score(h.before),
                score(h.after),
                esc(&deltas.join(", ")),
                esc(&[h.reason.clone(), h.gate_failed.join(", ")].iter().filter(|v| !v.is_empty()).cloned().collect::<Vec<_>>().join(": ")),
            ]
        })
        .collect();
    body += &table(
        &["When", "Candidate", "Kind", "Verdict", "Before", "After", "Changes", "Why"],
        &rows,
        "No candidate has been scored: the learn plugin's gate has recorded no decision.",
    );
    body += "<h2>Graded runs</h2>";
    let rows: Vec<Vec<String>> = e
        .runs
        .iter()
        .rev()
        .map(|r| {
            vec![
                format!("<span title=\"seq {}\">{}</span>", r.seq, fmt_ts(r.ts_ms)),
                mono(&r.session),
                mono(&r.tool),
                chip(&r.decision),
                esc(&r.reason),
            ]
        })
        .collect();
    body += &table(&["Time", "Session", "Run", "Decision", "Reason"], &rows, "No graded run is on the record.");
    layout(c, "Evals", &body)
}

pub fn route(c: &Ctx) -> Option<Reply> {
    if !(c.get() && c.seg == ["evals"]) {
        return None;
    }
    Some(c.st.data.evals().map_err(unavailable).and_then(|e| c.reply(|| page(&c.chrome(), &e), || e.to_json())))
}
