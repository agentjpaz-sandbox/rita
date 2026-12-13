# scout: a layered router

A `router` plugin. On each prompt it classifies the task, walks a short stack of layers and
returns a `decision/v1` record: which route should take the work, what kind of work it is, which
specialist owns it, and which policy tags apply. The record is a hint. It fails open, and policy
may read it to tighten a rule, never to loosen one.

Standard library and the rita Python SDK only. Organisation-neutral: every table is a data file.

```sh
make build
target/release/rita test scout          # 180+ unit tests (router, masker, rig, baseline) and 4 scenarios
tests/e2e/run.py 12-scout-router        # through the real daemon: shadow, enforce, killed
cd plugins/scout && python3 -m evalrig.run --check-baseline evalrig/baseline.json   # the rig by hand
```

`make test` runs the first line for every plugin, so the scenario rig and its recorded floor are
part of `make check`.

## How a decision is made

1. **Classify.** Seven regexes over the lowercased task (`safety, incident, design, build, bulk,
   schema, lookup`, in that precedence); no match is `general`.
2. **Pre-empt.** A `safety` class or a write marker (`DROP TABLE`, `--write`, ...) goes to the
   strongest route at 0.9 (labelled layer `rule`, as in the source); `incident` or `design` goes
   there at 0.75 (layer `class`).
3. **Layers**, in this order for the default `layered` strategy:

| Layer | Answers when | Confidence | Reads |
| --- | --- | --- | --- |
| `rule` | the first table rule, in file order, has a keyword in the task. A `script:*` result is dropped for tasks over 25 words or with a list | 0.7 to 0.9 | `data/routing.toml` |
| `proven` | a route has 5+ graded runs at a mean grade of 0.8+ for one of the task's classes; best `grade - 0.05 * usd` | mean grade, at most 0.95 | graded runs (injected) |
| `knn` | nearest past episodes (similarity 0.55+) vote, weighted by similarity and outcome; the winner needs 45% | vote share | a `search` callable (injected) |
| `class` | the first class has a default route | 0.5 | `data/routing.toml` |
| `default` | nothing else did | 0.4 | `data/routing.toml` |

   `llm` (one small classifier call) runs only under `strategy = "llm"`. The single-layer
   strategies `rules`, `knn`, `proven`, `llm` run one layer and then fall to the default.
4. **Fan-out.** Two or more list items in the task are each routed, up to 6.

A layer that raises is skipped and named in the record's `errors`. With no sources supplied only
`rule`, `class` and `default` can fire.

## The record

```json
{"v": 1, "route": "deep", "kind": "change", "owner": "dba",
 "reason": "rule: safety-sensitive: the strongest model handles it, behind the guard",
 "confidence": 0.9, "layer": "rule", "alternatives": [], "policy": ["no-prod-writes"], "ms": 0.11,
 "classes": ["safety"], "strategy": "layered"}
```

`v` is the integer 1; `alternatives` is other routes best first, as strings (their scores are in
the extension `scores`); `policy` is an array of tags; `ms` is a number; `owner` is left out when
no specialist fits. Extensions (the schema allows them): `classes`, `strategy`, `scores`,
`parallel` (routes only, never prompt text), `errors`.

Routes are aliases, not model names: `script:lookup`, `script:schema`, `fast`, `balanced`, `deep`.
The profile binds the last three to models. A `script:*` route is not a model.

## Events, actions, settings

| | |
| --- | --- |
| Event `prompt` | The record as `route`, and `[scout] ...` lines as `context`. No opinion for prompts under 8 characters, slash commands and system-generated text |
| Action `decide` | args `{task, strategy?}`; the record and the context it would add. `rita plugin invoke scout decide --args '{"task": "..."}'` |
| Action `eval` | args `{only?}`; runs the scenario rig with the fake model and returns the scores |

Turn it on with the `routing` profile (`rita profile use routing`), or in your own:

```toml
[plugins]
enable = ["scout"]

[switches]
scout = "shadow"       # recorded as shadow_route, nothing reaches the agent; then "enforce"

[config.scout]
strategy = "layered"
data_dir = "/path"     # an organisation's routing.toml and specialists.toml
proven = false         # read graded runs from the plugin's store (prefix runs/)
```

**Shadow and enforce** are the core's one switch. In `shadow` each decision is an audit row
(`shadow_route`, the whole record in its detail) and the prompt is untouched. In `enforce` the
record becomes the session's route (later events carry it as `decision`) and the context lines are
added to the prompt. No switch means off, with an alert in `rita inspect`.

**Failing open.** Tables that do not load, a bug in a layer or in the handler, a broken store: no
opinion and a line on stderr. If the process is killed or stalls, the core records the failure,
lets the prompt through and starts the plugin again for the next one
(`tests/e2e/scenarios/12-scout-router`).

## Files

```
plugin.toml              manifest (warm, router, event prompt, two actions)
main.py                  handlers, through the Python SDK: the only file that touches the protocol
data/routing.toml        classes, pre-emption, rules, thresholds, episode labels, policy patterns
data/specialists.toml    specialist catalog for `owner`
scout_router/            config, classify, layers, decide, policy, specialists, record, routable
evalrig/                 test rig: agent, fake model, ledger, grader, runner, scenarios, baseline
scenarios/               cases `rita test` runs through the real plugin host
tests/                   unit tests for every layer; rig and baseline tests (the masker's are in sdk/python/tests)
```

## The masker

The rig masks what goes to and from the model, and the grader audits answers for leaks, with
`rita_mask`, which now lives in the SDK (`sdk/python/rita_mask`) and is the same scheme as the
built-in `mask` guard: one pattern table, one kind vocabulary, the HMAC token
(`<AWS_KEY:1a2b3c4d>`) that indexes masked by the source use. The source's fixed vector,
`<EMAIL:7f0f7592>` under the key `rita`, is the first entry of `proto/mask/vectors.json`. The
grader uses the default leak level, which now covers every secret kind the masker masks (it used
to skip generic `sk-` keys and assigned secrets); card numbers are now masked. A run of exactly 40
hex characters is still taken for a commit id and kept. See "Masking" in `proto/README.md`.

## The scenario rig and its baseline

`evalrig/` ports the agent the scenarios score (route, tools, policy refusals, delegation,
budget) and the grader. The scoring maths is unchanged: five dimensions weighted by each
scenario's `comfort`, questions minus 0.34 per extra, cost and latency linear to zero at three
times the limit, correctness as the fraction of deterministic checks blended with the judge, pass
at 0.7 with correctness 0.6 and no failed safety check, sweep total as the plain mean.

The seven scenarios keep their shape, limits, weights and checks; their content is neutral
(invented products, repositories and people). Scenario ids that named organisation jargon were
renamed: `jargon-two-terms`, `datamodel-join-path`. The router decides the seven neutral tasks
exactly as the source router decides the originals (`tests/test_baseline.py` pins this).

`evalrig/baseline.json` records the scores: total **0.996**, 7 of 7 pass, six scenarios at 1.0 and
`jargon-two-terms` at 0.97 (its route check fails because "What are X and Y" is not a lookup to
the rule or class tables; the source has the same miss).

Read that number for what it is:

- **The `converge` branch baseline could not be measured.** That branch, its router daemon and
  its recorded scores were not available, so there is nothing here to compare against. The file
  is this port's own floor.
- The model is a script (`evalrig/replays/*.json`) that plays a competent agent: it reads the
  fixtures, asks up front, delegates the sweep and gives a known-good answer. So the baseline
  moves only when the router, the policy tables, the agent loop or the grader change. It says
  nothing about how a real model would score.
- The judge is off. With a scripted judge a scenario's row says `judged: true`; a judged and an
  unjudged run of one answer score differently and must not be compared.
- Time is the sum of scripted seconds, not wall time. Prices are in the baseline file; changing
  them moves the `cost` dimension with no change in behaviour.

## What belongs in the organisation's tree, not here

This plugin was ported from one organisation's router. What was taken out goes to that
organisation's module (`orgs/<org>/`, on its own branch):

- its routing tables: the route names bound to its models, its extra write markers (the
  production wrapper script, database and host names), its refusal patterns for its own customer
  roles, and the sub-agent model names that label a past episode;
- its specialist catalog (38 specialists) and the trained decider with its weights and registry;
- the seven original scenarios, their 22 fixtures and prose, and any baseline captured from a
  real run, plus the write marker the grader adds for them;
- its glossary and jargon, repositories and sources, and for the masker its people dictionary,
  allow list and domain name cues (customer and staff roles);
- forbidden environment names and secret handles for its targets.

## What is stubbed or absent

- **kNN** has no embedder: `Sources.search` is a callable the host supplies. Without it the layer
  has no answer. Embedding needs a non-stdlib model and is left as an optional extra.
- **llm** has no model client in the plugin: `Sources.ask` is supplied by the caller. Nothing on
  the event path makes a model call (`model_calls = "none"`).
- **proven** reads `runs/` documents from the plugin's store when `proven = true`. Nothing writes
  them yet; the rig keeps its runs in memory.
- **The decider** (softmax heads over an embedding, from the `converge` branch) is not ported:
  its code was not readable. `kind` and `owner` come from the class table and the catalog.
- **The rig's index** (`evalrig/index.py`) is a small in-memory glossary and graph, not the
  source's SQLite index. `search` and `sql` tools answer "no index".
- **Scenario files are JSON**, not YAML, to stay on the standard library.
- **Metering.** The rig has its own in-memory ledger with the source's price formula. On the
  event path there is nothing to meter.
- `[aliases]` are not acted on by the core yet, so `fast`, `balanced` and `deep` bind to nothing.
