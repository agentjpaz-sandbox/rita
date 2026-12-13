# session-observer (test fixture)

Subscribes to `prompt` and `session_end` and appends what it receives to
`<state>/plugins/session-observer/<event>.jsonl`. e2e `17-session-end` reads it to count the
summaries each session end delivers. Never enable it outside the tests.
