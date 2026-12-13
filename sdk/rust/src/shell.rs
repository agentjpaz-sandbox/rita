//! A small shell command splitter for guards. It is not a shell: it splits a command line into
//! simple commands and words well enough to see which program runs with which arguments, and it
//! looks inside `sh -c '...'` and friends so a rule cannot be stepped around by quoting.

/// Shells that run their `-c` argument as a command.
const SHELLS: &[&str] = &["sh", "bash", "zsh", "dash", "ksh", "fish"];
/// Prefixes that run the next word as the program.
const WRAPPERS: &[&str] = &["sudo", "env", "command", "builtin", "nohup", "time", "nice", "timeout", "exec", "xargs"];

/// The simple commands of a command line: split on `; & | ( ) \n` and backticks outside quotes,
/// heredoc bodies dropped, quotes removed. `sh -c "a; b"` and `eval "a"` are expanded in place.
pub fn simple_commands(cmd: &str) -> Vec<Vec<String>> {
    let mut out = Vec::new();
    collect(cmd, 0, &mut out);
    out
}

fn collect(cmd: &str, depth: usize, out: &mut Vec<Vec<String>>) {
    for words in split(&drop_heredocs(cmd)) {
        if depth < 4 {
            if let Some(inner) = inner_script(&words) {
                collect(&inner, depth + 1, out);
            }
        }
        out.push(words);
    }
}

/// The index of the word that names the program: past assignments, wrappers and their flags.
pub fn program_index(words: &[String]) -> Option<usize> {
    words.iter().position(|w| {
        let base = basename(w);
        !(is_assignment(w) || WRAPPERS.contains(&base) || w.starts_with('-') || w.chars().all(|c| c.is_ascii_digit()))
    })
}

/// The program a simple command runs and its arguments, with wrappers (`sudo`, `env X=1`) removed.
pub fn program(words: &[String]) -> Option<(&str, &[String])> {
    let i = program_index(words)?;
    Some((basename(&words[i]), &words[i + 1..]))
}

/// True when the command line is one simple command: no `;`, `&`, `|`, backticks, `$(` or newline,
/// so an allowed prefix cannot carry a second command.
pub fn is_simple(cmd: &str) -> bool {
    !cmd.contains([';', '&', '|', '`', '\n']) && !cmd.contains("$(")
}

fn basename(w: &str) -> &str {
    w.rsplit('/').next().unwrap_or(w)
}

fn is_assignment(w: &str) -> bool {
    w.split_once('=').is_some_and(|(name, _)| {
        name.chars().next().is_some_and(|c| c.is_ascii_alphabetic() || c == '_')
            && name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
    })
}

/// The script a command hands to a shell: `bash -c '<script>'`, `eval <script>`.
fn inner_script(words: &[String]) -> Option<String> {
    let (prog, args) = program(words)?;
    if prog == "eval" {
        return Some(args.join(" "));
    }
    if SHELLS.contains(&prog) {
        let c = args.iter().position(|a| a.starts_with('-') && !a.starts_with("--") && a.contains('c'))?;
        return args.get(c + 1).cloned();
    }
    None
}

#[allow(unused_assignments)]
fn split(s: &str) -> Vec<Vec<String>> {
    let chars: Vec<char> = s.chars().collect();
    let mut segs: Vec<Vec<String>> = vec![Vec::new()];
    let mut cur = String::new();
    let mut has_cur = false;
    let mut i = 0;
    macro_rules! flush {
        () => {
            if has_cur {
                segs.last_mut().unwrap().push(std::mem::take(&mut cur));
                has_cur = false;
            }
        };
    }
    while i < chars.len() {
        let c = chars[i];
        match c {
            '\'' | '"' => {
                has_cur = true;
                i += 1;
                while i < chars.len() && chars[i] != c {
                    if c == '"' && chars[i] == '\\' && i + 1 < chars.len() {
                        i += 1;
                    }
                    cur.push(chars[i]);
                    i += 1;
                }
                i += 1;
            }
            '\\' => {
                if let Some(n) = chars.get(i + 1) {
                    if *n != '\n' {
                        cur.push(*n);
                        has_cur = true;
                    }
                }
                i += 2;
            }
            ';' | '&' | '|' | '\n' | '(' | ')' | '`' => {
                flush!();
                segs.push(Vec::new());
                i += 1;
            }
            c if c.is_whitespace() => {
                flush!();
                i += 1;
            }
            _ => {
                cur.push(c);
                has_cur = true;
                i += 1;
            }
        }
    }
    flush!();
    segs.retain(|w| !w.is_empty());
    segs
}

/// Remove heredoc bodies (the lines between `<<WORD` and its terminator) unless a shell reads them.
fn drop_heredocs(cmd: &str) -> String {
    if !cmd.contains("<<") {
        return cmd.to_string();
    }
    let lines: Vec<&str> = cmd.split_inclusive('\n').collect();
    let mut out = String::with_capacity(cmd.len());
    let mut i = 0;
    while i < lines.len() {
        out.push_str(lines[i]);
        let delim = heredoc_delim(lines[i]);
        i += 1;
        let Some(delim) = delim else { continue };
        let head_is_shell = split(lines[i - 1]).iter().any(|w| program(w).is_some_and(|(p, _)| SHELLS.contains(&p)));
        if let Some(end) = (i..lines.len()).find(|&t| lines[t].trim() == delim) {
            if head_is_shell {
                // The shell runs the body: keep it visible to the guards.
                lines[i..end].iter().for_each(|l| out.push_str(l));
            }
            i = end + 1;
        }
    }
    out
}

fn heredoc_delim(line: &str) -> Option<String> {
    let at = line.find("<<")?;
    if line[at..].starts_with("<<<") {
        return None;
    }
    let rest = line[at + 2..].trim_start_matches('-').trim_start().trim_start_matches(['\'', '"']);
    let word: String = rest.chars().take_while(|c| c.is_ascii_alphanumeric() || *c == '_').collect();
    (!word.is_empty()).then_some(word)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn words(cmd: &str) -> Vec<Vec<String>> {
        simple_commands(cmd)
    }

    #[test]
    fn splits_on_operators_and_keeps_quotes_together() {
        let w = words("cd /tmp && git commit -m 'a; b' | cat");
        assert_eq!(w, vec![vec!["cd", "/tmp"], vec!["git", "commit", "-m", "a; b"], vec!["cat"]]);
    }

    #[test]
    fn sees_inside_shell_dash_c() {
        let w = words("bash -c 'git push --force origin main'");
        assert!(w.iter().any(|c| c == &["git", "push", "--force", "origin", "main"]));
        let w = words("sudo sh -lc \"eval 'rm -rf /'\"");
        assert!(w.iter().any(|c| c == &["rm", "-rf", "/"]));
    }

    #[test]
    fn heredoc_body_is_text_unless_a_shell_reads_it() {
        let w = words("cat > notes.txt <<EOF\ngit push --force\nEOF\necho done");
        assert!(!w.iter().any(|c| c.first().map(String::as_str) == Some("git")));
        let w = words("bash <<EOF\ngit push --force\nEOF");
        assert!(w.iter().any(|c| c.first().map(String::as_str) == Some("git")));
    }

    #[test]
    fn program_skips_wrappers_and_assignments() {
        let w = words("FOO=1 sudo -n env BAR=2 /usr/bin/git status");
        assert_eq!(program(&w[0]).unwrap().0, "git");
    }

    #[test]
    fn simple_means_one_command() {
        assert!(is_simple("git status --short"));
        assert!(!is_simple("git status; rm -rf /"));
        assert!(!is_simple("echo $(whoami)"));
    }
}
