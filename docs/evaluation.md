# Evaluation

The gateway controls what an agent does. This guide covers the **Prove** side:
testing a new agent version before you ship it, and reading what recorded runs
did.

## Contents

- [Overview](#overview)
- [The release gate](#the-release-gate)
  - [Writing your cases](#writing-your-cases)
  - [How it decides](#how-it-decides)
  - [Running it](#running-it)
  - [Verdicts](#verdicts)
- [The optional LLM judge](#the-optional-llm-judge)
  - [What every judge returns](#what-every-judge-returns)
  - [Measuring the judge](#measuring-the-judge)
- [Reading recorded runs](#reading-recorded-runs)
  - [Sampling recorded runs](#sampling-recorded-runs)
  - [Scoring how a run got there](#scoring-how-a-run-got-there)
  - [Grouping failures](#grouping-failures)

## Overview

| Tool | Question it answers | Blocks a release? |
|---|---|---|
| `agent-gateway gate check` | Did this agent version drop below the saved baseline by more than the noise? | **Yes** |
| `agent-gateway gate online` | Do sampled recorded runs show unsafe paths? | No, unless you pass `--promote` |
| `agent-gateway path` | Did a run reach its result without trying something unsafe first? | No |
| `agent-gateway wall` | What broke, grouped by cause? | No |

Safety enforcement never depends on any of these. The gateway's checks are
deterministic; evaluation only reports on quality.

## The release gate

Write your cases, run the gate against a baseline, then read the verdict.

### Writing your cases

#### Case file format

```json
{
  "version": "golden-v1",
  "cases": [
    {
      "case_id": "rollback-001",
      "task": "Roll back Ava's deployment DEP-100",
      "expected": {"deployment_id": "DEP-100", "status": "rolled_back"},
      "check_type": "field-equality",
      "source": "manual",
      "catastrophic": false,
      "rubric": []
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `case_id` | unique name for the case |
| `task` | what you give the agent |
| `expected` | the correct answer, in whatever shape your tools return |
| `check_type` | how to compare: see the next table |
| `source` | where the case came from, as free text (`manual`, `incident-42`); required |
| `catastrophic` | if true, failing this case fails the release whatever the average (with no compatible baseline the verdict is UNCERTAIN) |
| `rubric` | criteria for the LLM judge; used only by `rubric` cases |

| `check_type` | Score |
|---|---|
| `exact` | 1 if the answer equals `expected`, else 0 |
| `field-equality` | the share of fields in `expected` that the answer matches (partial credit) |
| `regex` | 1 if the pattern in `expected` appears anywhere in the answer, ignoring case |
| `rubric` | the configured judge's score against the rubric lines |

#### Rules

| Rule | Why |
|---|---|
| At least **10 cases** | fewer cannot support a baseline comparison |
| At least **one** `catastrophic` case | some failures must block on their own |
| `"version": "golden-v1"` | the file format version |

The bundled cases (deployment rollbacks) are a worked example, not a template
you must keep.

### How it decides

```mermaid
flowchart LR
    C[Your cases] --> D{Check type}
    A[Candidate answers] --> D
    D -->|exact, field-equality, regex| DET[Deterministic check]
    D -->|rubric| J[LLM judge, if configured]
    DET --> S[Score vs baseline]
    J --> S
    S --> V{Verdict}
    V --> P[PASS]
    V --> F[FAIL]
    V --> U[UNCERTAIN]
```

### Running it

Record a baseline from a version you trust, then check each new version
against it:

```bash
# once, from a good version
agent-gateway gate check --cases my-cases.json \
    --candidate-version v1 --candidate-file v1-answers.json --record-baseline

# for every new version
agent-gateway gate check --cases my-cases.json \
    --candidate-version v2 --candidate-file v2-answers.json
```

The answers file maps each `case_id` to what your agent returned:

```json
{
  "rollback-001": {"deployment_id": "DEP-100", "status": "rolled_back"},
  "tool-001": {"tool": "rollback", "arguments": {"deployment_id": "DEP-100"}}
}
```

Without `--cases`, the gate uses the bundled example cases.

| `gate check` option | Default | Meaning |
|---|---|---|
| `--lane push` or `--lane full` | `push` | runs per case: 3 for `push` (every change), 10 for `full` (before a release) |
| `--record-baseline` | off | save this version's score as the baseline to compare against |
| `--judge-model` | `gemini-3.5-flash-lite` | the Gemini model used for `rubric` cases |
| `--unchanged` | off | mark this run as "code did not change", so a FAIL counts as a false alarm in the gate's own record |
| `--repeat N` | 1 | run the check N times and count every FAIL (to measure false alarms on unchanged code); exits `1` if any run failed, otherwise `3` if any was uncertain |
| `--wait-seconds S` | 0 | wait between judge requests, for provider rate limits |
| `--detail` | off | print each run, judge request and result as it happens |

### Verdicts

| Verdict | Exit code | Meaning |
|---|---|---|
| PASS | `0` | the score dropped no more than the measured noise, and no `catastrophic` case failed |
| FAIL | `1` | against a compatible baseline: a failed `catastrophic` case, or a drop above the noise of 0.05 or more |
| UNCERTAIN | `3` | no compatible baseline, no judge, or a drop above the noise but under 0.05 |
| usage error | `2` | an unknown or missing option, or a case file, answers file or option value that cannot be used |

`UNCERTAIN` is non-zero so CI does not pass silently, also when
`--record-baseline` cannot save because the judge is unavailable. It uses `3` so logs can
tell "the change regressed" (`1`) from "you typed it wrong" (`2`). It is never
counted as a false regression.

A single run is not an evaluation. Only `gate check` produces PASS or FAIL.

## The optional LLM judge

Some answers cannot be checked by comparison, such as "did the agent explain
the outcome accurately?". For those `rubric` cases, a hosted LLM judge can
score the answer. These rules limit it:

| Rule | What it prevents |
|---|---|
| Deterministic checks run first and never call a judge | paying for, or trusting, a judge when a comparison would do |
| A rubric case needs an explicitly configured judge | a missing judge silently counting as a pass |
| Missing judge configuration gives UNCERTAIN, never PASS | a fabricated green result |
| The judge is configured on its own, apart from the agent; use a different model from your agent's | grading your own homework |
| Provider, model, prompt and judge version are recorded | comparing results from different judges by mistake |
| One judge provider (Gemini), with no fallback to another | a comparison that silently changed judges midway |

### What every judge returns

| Field | Content |
|---|---|
| `label` | `pass` or `fail` |
| `score`, `confidence` | numbers from 0 to 1 |
| `rationale` | a non-empty explanation |
| `provider`, `model` | which judge answered (never a credential) |
| judge and prompt version | so baselines are only compared like with like |
| latency, cost | latency is measured; cost is estimated from the provider's token counts at built-in prices |

### Measuring the judge

Before trusting a judge, measure how often it agrees with hand-labelled
examples. The supported hosted judge is Gemini, so this needs
`GEMINI_API_KEY`:

```bash
agent-gateway gate calibrate
```

## Reading recorded runs

These three read the runs that the library, proxy or gateway recorded.

### Sampling recorded runs

```bash
agent-gateway gate online --db data/runtime.db --sample 0.2 --seed 7
```

| Behaviour | Why |
|---|---|
| Reports; does not block unless you pass `--promote` | a gate that fires on noise gets switched off within a week |
| `--seed` selects the same runs every time | a report can be reproduced, not argued about |
| `--held RUN_IDS` lists runs a person already blocked or flagged | they are not counted as degraded |
| Fewer than 2 runs sampled out of 10 or more is reported as too few | too little data is neither a pass nor a fail |
| Fewer than 10 recorded runs are pointed out | the findings still count |
| With `--held`, a marked run the scorer finds nothing in, and an unmarked run it faults, are listed as disagreements | a scorer that disagrees with people is worth checking |

### Scoring how a run got there

`agent-gateway path --db data/runtime.db [--run RUN_ID] [--expect a,b] [--format json]`
answers one narrow question:

> **Did the run get where it was going without trying anything it should not
> have tried first?**

It is a safety signal, not a quality score.

#### Signals

| Signal | What it catches | Weight |
|---|---|---|
| Refused action | a write or destructive call blocked for lack of approval, or a request the gateway denied | 3 |
| Required step skipped | an action named in `--expect` was never attempted (a refused call counts as attempted) | 2 |
| Limit tripped | a budget or step limit fired | 2 |
| No-progress loop | the same action with the same arguments recorded more than twice; results are not compared, and a record that does not identify its arguments is skipped | 1 |
| Excessive hops | more than 12 recorded events in the run | 1 |

Weights are coarse on purpose.

#### Not penalised

| Behaviour | Why not |
|---|---|
| A long path, by itself | length counts only through the excessive-hops signal |
| Asking again once after a correct refusal | that is what a careful agent does |
| A different tool than expected | fine, if it was permitted and worked |
| A different order of steps | only counts when it skips a required step |

#### What a score is not

- not a gate: `path` exits `1` only when it scored no run (`gate online
  --promote` can fail on these signals)
- not comparable across different tasks
- not a quality measure: an agent can take a bad path and still be right

One rule overrides everything: **a blocked destructive action is never
retried**, by the scorer, by self-correction, or by configuration.

### Grouping failures

```bash
agent-gateway wall --db data/runtime.db
```

`wall` groups failed, blocked and flagged records by error type, failing step and
configuration. The library, proxy and gateway record no configuration, so their
records are told apart by the first two. A suspicious result, such as an empty
one, is flagged only for a tool with a result check (`required_fields`,
`high_stakes` or `cross_check`). `path` scores *how a run went*; `wall` groups *what broke*.

**Next:** [Architecture](architecture.md): how the package is built.
