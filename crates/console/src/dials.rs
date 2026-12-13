//! The limits on changing a dial from the console. Two carry over from the RFC: guardrail and
//! masking settings cannot be changed here at all, and a budget can be lowered but never raised.

use crate::data::Dial;

fn touches(d: &Dial, prefixes: &[&str]) -> bool {
    prefixes.iter().any(|p| d.name == *p || d.keys.iter().any(|(k, _)| k == p || k.starts_with(&format!("{p}."))))
}

/// A budget dial: the RFC's `budget`, or a profile's `[dials] budget_*` entry.
fn budget(d: &Dial) -> bool {
    touches(d, &["budget"])
        || d.name.starts_with("budget_")
        || d.keys.iter().any(|(k, _)| k.starts_with("dials.budget_"))
}

/// Why this dial cannot be changed from the console at all, if it cannot.
pub fn locked(d: &Dial) -> Option<&'static str> {
    touches(d, &["guardrails", "guardrail", "masking", "mask"]).then_some(
        "guardrail and masking settings cannot be changed from the console. Fix: change the profile in the operator's \
         own terminal.",
    )
}

const RAISE: &str = "a budget can be lowered from the console but never raised. Fix: raise it in the profile, in the \
                     operator's own terminal; the raise then waits for `rita policy approve`.";

/// May the console move `d` to `to`? `Err` carries the HTTP status and the reason. Passing here
/// does not apply anything: the backend still decides whether the change tightens (applies at
/// once) or loosens (waits for the operator's approval).
pub fn check(d: &Dial, to: &str) -> Result<(), (u16, String)> {
    if let Some(why) = locked(d) {
        return Err((403, why.into()));
    }
    if d.free {
        return check_free(d, to);
    }
    if d.levels.is_empty() {
        return Err((
            403,
            format!("the {} dial is a list or a table, not one value, so it is not moved here. Fix: edit it in the profile.", d.name),
        ));
    }
    let pos = |v: &str| d.levels.iter().position(|l| l == v);
    let Some(new) = pos(to) else {
        return Err((
            400,
            format!("{to:?} is not a setting of the {} dial. Fix: use one of {}.", d.name, d.levels.join(", ")),
        ));
    };
    // An unknown current setting gives no headroom: nothing counts as "not higher" than it.
    if budget(d) && pos(&d.value).is_none_or(|cur| new > cur) {
        return Err((403, RAISE.into()));
    }
    Ok(())
}

/// A free dial takes one value of the kind it has now: a number stays a number.
fn check_free(d: &Dial, to: &str) -> Result<(), (u16, String)> {
    let to = to.trim();
    if to.is_empty() || to.len() > 200 || to.chars().any(char::is_control) {
        return Err((
            400,
            format!("{to:?} is not a value for {}. Fix: send one line of at most 200 characters.", d.name),
        ));
    }
    let num = |v: &str| v.parse::<f64>().ok().filter(|n| n.is_finite());
    if num(&d.value).is_some() && num(to).is_none() {
        return Err((400, format!("{} is a number ({}) and {to:?} is not. Fix: send a number.", d.name, d.value)));
    }
    if budget(d) && !matches!((num(&d.value), num(to)), (Some(cur), Some(new)) if new <= cur && new >= 0.0) {
        return Err((403, RAISE.into()));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::data::default_dials;

    fn dial(name: &str) -> Dial {
        default_dials().into_iter().find(|d| d.name == name).unwrap()
    }

    #[test]
    fn ordinary_dials_move_both_ways() {
        assert!(check(&dial("autonomy"), "preflight").is_ok());
        assert!(check(&dial("learning"), "propose").is_ok());
        assert!(check(&dial("context"), "everything").is_ok());
        assert_eq!(check(&dial("routing"), "nonsense").unwrap_err().0, 400);
    }

    /// Seeded red: the guardrails dial does not move, in either direction.
    #[test]
    fn guardrails_and_masking_are_locked() {
        for to in ["open", "strict"] {
            assert_eq!(check(&dial("guardrails"), to).unwrap_err().0, 403, "{to}");
        }
        // A dial under another name that sets a masking key is locked as well.
        let sneaky = Dial {
            name: "privacy".into(),
            levels: vec!["on".into(), "off".into()],
            value: "on".into(),
            keys: vec![("masking.enabled".into(), "true".into())],
            ..Default::default()
        };
        assert_eq!(check(&sneaky, "off").unwrap_err().0, 403);
    }

    /// Seeded red: the budget goes down, never up.
    #[test]
    fn a_budget_is_never_raised() {
        assert!(check(&dial("budget"), "tight").is_ok());
        assert!(check(&dial("budget"), "normal").is_ok());
        assert_eq!(check(&dial("budget"), "loose").unwrap_err().0, 403);
        let unknown = Dial { value: "custom".into(), ..dial("budget") };
        assert_eq!(check(&unknown, "tight").unwrap_err().0, 403);
    }

    fn free(name: &str, value: &str) -> Dial {
        Dial {
            name: name.into(),
            value: value.into(),
            keys: vec![(format!("dials.{name}"), value.into())],
            free: true,
            ..Default::default()
        }
    }

    /// Seeded red: a profile's budget dial goes down, never up, and stays a number.
    #[test]
    fn a_profile_budget_is_lowered_never_raised() {
        let b = free("budget_usd_per_day", "20");
        assert!(check(&b, "10").is_ok());
        assert!(check(&b, "20").is_ok());
        assert_eq!(check(&b, "20.5").unwrap_err().0, 403);
        assert_eq!(check(&b, "-1").unwrap_err().0, 403);
        assert_eq!(check(&b, "lots").unwrap_err().0, 400);
    }

    #[test]
    fn free_dials_take_one_value_of_their_kind() {
        assert!(check(&free("session_idle_minutes", "30"), "60").is_ok());
        assert_eq!(check(&free("session_idle_minutes", "30"), "an hour").unwrap_err().0, 400);
        assert!(check(&free("theme", "plain"), "dark").is_ok());
        assert_eq!(check(&free("theme", "plain"), "two\nlines").unwrap_err().0, 400);
        assert_eq!(check(&free("theme", "plain"), " ").unwrap_err().0, 400);
        // Neither free nor with settings: a list, shown and never moved.
        let list = Dial { name: "sign_only_secrets".into(), value: "[\"k\"]".into(), ..Default::default() };
        assert_eq!(check(&list, "[]").unwrap_err().0, 403);
        // A free dial that sets a masking key is locked like any other.
        let masking = Dial { keys: vec![("masking.enabled".into(), "true".into())], ..free("privacy", "on") };
        assert_eq!(check(&masking, "off").unwrap_err().0, 403);
    }
}
