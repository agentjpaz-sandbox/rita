//! The stdio transport: one JSON object per line. Requests arrive on stdin, replies leave on stdout.
//! While answering a request the plugin may write `{"api": verb, "id": ..., "args": ...}` and read
//! one `{"api_reply": id, ...}` line back.

use crate::{Api, ApiError, Invoke, Plugin, Reply, Request, PROTOCOL};
use serde_json::{json, Value};
use std::cell::{Cell, RefCell};
use std::io::{BufRead, Write};

struct StdioApi<'a> {
    input: RefCell<&'a mut dyn BufRead>,
    output: RefCell<&'a mut dyn Write>,
    next: Cell<u64>,
}

impl Api for StdioApi<'_> {
    fn call(&self, verb: &str, args: Value) -> Result<Value, ApiError> {
        let id = format!("a{}", self.next.get());
        self.next.set(self.next.get() + 1);
        {
            let mut out = self.output.borrow_mut();
            writeln!(out, "{}", json!({"api": verb, "id": id, "args": args}))
                .and_then(|_| out.flush())
                .map_err(|e| ApiError::new("io", e.to_string()))?;
        }
        let mut line = String::new();
        let n = self.input.borrow_mut().read_line(&mut line).map_err(|e| ApiError::new("io", e.to_string()))?;
        if n == 0 {
            return Err(ApiError::new("io", "core closed the stream during an api call"));
        }
        let v: Value = serde_json::from_str(&line).map_err(|e| ApiError::new("bad_reply", e.to_string()))?;
        if v["api_reply"].as_str() != Some(&id) {
            return Err(ApiError::new("bad_reply", "api reply id does not match"));
        }
        if v["ok"].as_bool() == Some(true) {
            Ok(v["value"].clone())
        } else {
            Err(serde_json::from_value(v["error"].clone())
                .unwrap_or_else(|_| ApiError::new("error", "api call failed")))
        }
    }
}

/// The reply line for one request line. A handler's panic is an error reply, never a dead plugin
/// or a blocked session.
fn answer(plugin: &dyn Plugin, line: &str, api: &dyn Api) -> Reply {
    let Ok(msg) = serde_json::from_str::<Value>(line) else {
        return Reply::error("bad_request", "the line is not a JSON object");
    };
    let id = msg["id"].as_str().map(str::to_string);
    let guarded = |f: &dyn Fn() -> Reply| {
        std::panic::catch_unwind(std::panic::AssertUnwindSafe(f))
            .unwrap_or_else(|_| Reply::error("handler_error", "handler panicked"))
    };
    let mut reply = if msg["v"].as_u64() != Some(PROTOCOL as u64) {
        Reply::error("unsupported_version", format!("this plugin speaks protocol {PROTOCOL}"))
    } else if msg.get("invoke").is_some() {
        match serde_json::from_value::<Invoke>(msg) {
            Err(e) => Reply::error("bad_request", e.to_string()),
            Ok(inv) => guarded(&|| match plugin.invoke(&inv.invoke, &inv.args, api) {
                Ok(result) => Reply { result: Some(result), ..Reply::default() },
                Err(error) => Reply { error: Some(error), ..Reply::default() },
            }),
        }
    } else {
        match serde_json::from_value::<Request>(msg) {
            Err(e) => Reply::error("bad_request", e.to_string()),
            Ok(req) => guarded(&|| plugin.handle(&req, api)),
        }
    };
    reply.id = id;
    reply
}

/// Serve a plugin on stdin and stdout until stdin closes. Call this from `main`.
pub fn run_stdio(plugin: &dyn Plugin) {
    let stdin = std::io::stdin();
    let stdout = std::io::stdout();
    run_stdio_on(plugin, &mut stdin.lock(), &mut stdout.lock());
}

/// [`run_stdio`] over any pair of streams.
pub fn run_stdio_on(plugin: &dyn Plugin, input: &mut dyn BufRead, output: &mut dyn Write) {
    let mut line = String::new();
    loop {
        line.clear();
        match input.read_line(&mut line) {
            Ok(0) | Err(_) => return,
            Ok(_) => {}
        }
        if line.trim().is_empty() {
            continue;
        }
        let api = StdioApi { input: RefCell::new(input), output: RefCell::new(output), next: Cell::new(1) };
        let reply = answer(plugin, &line, &api);
        let text = serde_json::to_string(&reply).unwrap_or_else(|_| "{}".into());
        if writeln!(output, "{text}").and_then(|_| output.flush()).is_err() {
            return;
        }
    }
}
