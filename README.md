# handover

A migration kit for an acquired accounting practice. Legacy client books go in, in any layout. A standardized
ledger per client, a review queue for the accountant, plain-language questions for the client, a reconciliation
and a cutover readiness report come out. An AI model reads unfamiliar files and proposes answers for what the
rules cannot settle; code and people decide.

**Try it in your browser: [milgupta.github.io/handover](https://milgupta.github.io/handover/)** (the review app on the
demo firm, with Claude's saved suggestions; no install, clicks are not saved).

**This is an independent student project that runs on synthetic data. It is not Numica's system, it uses no Numica
code or data, and I am not affiliated with Numica.** It is my guess at one problem a company like that has, built
so I could find out how hard the problem actually is.

## The problem

Numica acquires small CPA practices and moves them onto its own ledger platform. Its public site says that after
an acquisition "0 of your clients should notice the handover", and that the plan is to change "as little as
possible, as slowly as possible". It also describes books where "bank and card activity is categorized and
recorded as it arrives", and says that anything needing the client is asked "in one place, in plain language".
(All quotes are from Numica's public website.)

Reading that, I kept thinking about day one after a deal closes. The acquired firm has a few hundred small-business
clients. Each client's books live in whatever the old firm used, with the old bookkeeper's account names, habits
and mistakes. Before anything can be "categorized as it arrives", someone has to get every client onto one chart
of accounts without losing a cent, find out which clients are behind, and work out what needs a human. The site
does not say what software acquired firms come from, so I did not target any real product. I invented three
export layouts instead, which forced me to write the part that matters: detecting a layout and normalizing it.

`handover` is that first pass. It is conservative on purpose. It applies a decision by itself only when it has
strong evidence, it never changes what the old books say without a person approving it, and every decision it
makes can be traced to source rows.

## What it does

```
 legacy exports per client                         handover/
 (3 invented layouts)
 ledger.csv, coa.csv,          +---------+   one schema, every line keeps
 opening_balances.csv,  ---->  | ingest  |   its source file and row number
 bank/*.csv                    +----+----+
                                    |
                               +----v----+   legacy account -> standard account
                               |   coa   |   type constraint, number range, name, usage
                               +----+----+   low confidence -> review queue
                                    |
                               +----v------+ ledger vs bank statement, per account per month
                               | reconcile | finds: unbooked bank lines, duplicates,
                               +----+------+ one-sided transfers, months with no entries
                                    |
                               +----v-------+ unbooked lines only, cascade:
                               | categorize | confirmed answer > client history >
                               +----+-------+ similar clients > whole firm > keyword rules
                                    |
              +---------------------+----------------------+
              | >= 0.80             | weak, backed by      | unknown payee,
              v                     v the books            v or looks personal
         applied, with        accountant review       client question
         reason + evidence    (approve / change)      (one click, suggested answer)
              |                     |                      |
              +----------+----------+----------------------+
                         |                 every human decision:
                    +----v-----+           audit log (hash chained) -> payee memory
                    | validate |           -> re-run undecided lines
                    +----+-----+
                         |  debits = credits, trial balance preserved,
                    +----v------+ no rows lost, opening balances tie out
                    | readiness |
                    +-----------+ Ready / Needs accountant / Needs client / Blocked
                                  report.html, report.json, local review app
```

The synthetic firm is "Harbor & Pine CPAs" (fictional): 12 small businesses, a year of activity each, with
problems seeded on purpose and written to a separate answer key. Some transactions are miscategorized, some
entries are duplicated, one client is three months behind, bank fees are missing, two transfers are booked on one
side only, the same merchant means different things to different clients, a few payees have never been seen,
personal purchases run through the business, some legacy account names are ambiguous, and one client's opening
entry does not balance.

## Quickstart

Python 3.11. The pipeline, the review app and the tests use the standard library only.

```
python3.11 -m handover demo        # generate the firm, run the pipeline, score it
python3.11 -m handover serve       # review app at http://127.0.0.1:8765
python3.11 -m unittest discover -s tests
```

To include the AI stage from Claude's saved answers (no network, no credentials, no cost):

```
python3.11 -m handover demo --ai --offline
```

To call Claude live (for a new file layout or a changed run), install the SDK and sign in or set
`ANTHROPIC_API_KEY`: `python3.11 -m venv .venv && .venv/bin/pip install -r requirements-ai.txt`, then use
`.venv/bin/python` in place of `python3.11` and drop `--offline`.

`demo` writes everything under `runs/demo/`: `input/` (what the pipeline reads), `truth/` (the answer key, read
only by `evaluate`), and `out/` (the SQLite database, `report.html`, `report.json`, `eval.json`). Other commands:
`synth`, `run`, `evaluate`, `audit verify`, and `review list|approve|change|dismiss` for working the queue from a
terminal. `examples/` has a short excerpt of each layout if you only want to look.

## Results

This is the output of `evaluate` on the committed code with the default seed. The generator was not tuned to
flatter the results; the only change I made to it after seeing numbers was to reduce transaction volume. I did
fix three pipeline design mistakes that the first evaluation exposed: usage evidence overriding a perfectly clear
account name, check numbers being categorized from other clients' checks, and other clients outvoting a client's
own inconsistent history.

```
handover evaluation  (seed 7, auto-accept threshold 0.80)
12 clients, 13768 ledger lines, 6996 bank lines, 296 bank lines with no ledger entry

ACCOUNT MAPPING                        n  correct  accuracy
  all legacy accounts                408      403     98.8%
  auto-accepted                      391      390     99.7%
  sent to review (best guess)         17       13     76.5%

CATEGORIZATION OF UNBOOKED LINES       n  correct  accuracy
  any suggestion                     274      259     94.5%
  auto-accepted (>= threshold)       217      214     98.6%
  below threshold (not applied)       57       45     79.0%
  no suggestion at all                22
    auto via firm                      9        9    100.0%
    auto via history                 196      193     98.5%
    auto via transfer                 12       12    100.0%

ROUTING  auto 217 (73.3%), accountant review 11 (3.7%), client question 68 (23.0%)

SEEDED PROBLEMS           seeded  flagged  found  precision   recall
  duplicate                    9        9      9     100.0%   100.0%
  one_sided_transfer           2        2      2     100.0%   100.0%
  unrecorded_fee              37       37     37     100.0%   100.0%
  miscategorized              78       65     59      90.8%    75.6%
  personal_expense            14       26     14      53.8%   100.0%
  behind                       3        3      3     100.0%   100.0%
  opening_imbalance            1        1      1     100.0%   100.0%
  unmatched_ledger             0        0      0        n/a      n/a

INVARIANTS FAILED  c06 opening_balanced

LEARNING CURVE  (simulated reviewer answers the top of the queue correctly)
  review items answered          open review  open client Qs  settled  settled acc.  ready
  0                                      130              64      217         98.6%      0
  10                                     113              71      217         98.6%      0
  25                                      98              71      217         98.6%      2
  50                                      73              71      219         98.6%      2
  100                                     10              70      223         98.7%      2
  107                                      0              70      224         98.7%      2
  107 + 62 client clicks                  25               0      273         98.9%      3
  129 + 62 client clicks                   0               0      298         99.0%     11
```

How I read it:

- The claim I wanted to test holds on this data. Categories applied automatically were right 98.6% of the time
  (214 of 217). The suggestions the pipeline declined to apply were right 79% of the time, so holding them back
  was correct. The three wrong automatic answers all came from the client's own history, where a payee that is
  usually one thing was occasionally another.
- About three quarters of unbooked lines needed nobody. The rest split between the accountant and the client.
  Almost half of the client questions come from the one client that is three months behind.
- Account mapping was 98.8% overall. One automatic mapping was wrong (1 of 391), which is the number I would
  watch most closely on real data, because a wrong mapping moves many lines at once.
- Miscategorized entries are the weak spot: 76% recall. The detector only catches an entry when the same payee
  is booked consistently elsewhere, so a one-off vendor booked wrong is invisible to it.
- Personal expense precision is 54%. Half the flags are a restaurant's music subscription, which is a legitimate
  business cost. One dismissal clears all of them, but it is still a false alarm.
- Duplicates, missing fees, one-sided transfers and the behind months score 100%. I do not read much into that.
  Those problems are structurally easy to see in clean synthetic data and would be harder with real bank feeds.
- The learning curve is modest. 107 reviewer answers cleared 130 review items. Payee answers do clear siblings,
  but most review items here are single odd entries that each need their own look.
- 11 of 12 clients end up Ready once the queues are worked. The twelfth stays Blocked because its opening entry
  is off by $1,250.00, and no amount of review fixes that. It needs a corrected opening trial balance.

## Design decisions

**A cascade with reasons instead of one model call.** An accountant has to sign off on these books. "The model
said so" is not something they can check. "This client booked this payee to Shop Supplies 11 of 12 times, here
are three of the rows" is. Each stage of the cascade is simple enough to explain in one sentence, the first
confident stage wins, and the stage, reason, evidence and confidence are stored with the decision. It also makes
the failure modes legible: I can see in the table above exactly which stage produced the wrong answers.

**Nothing below the threshold is applied.** A weak suggestion is still useful, as a pre-filled answer for a
person. It goes to the accountant when it rests on booking history, and to the client when the payee is unknown
or the purchase looks personal. The threshold is one number (`--threshold`, default 0.80).

**Invariants gate cutover.** Review quality does not matter if the migration itself lost something. Five checks
run per client: every entry balances, the migrated trial balance equals the legacy trial balance rolled up
through the mapping to the cent, every source row is in the store exactly once with matching control totals,
opening balances sum to zero and agree with the first bank statements, and every bank
statement is there, adds up and carries on from the one before. A failed invariant marks the client
Blocked no matter how empty its queues are. The row check re-reads the source files with its own small parser so
it does not inherit a bug from the ingest code.

**A missing statement is not evidence.** Old firms leave files out. When a month's statement is missing, or its
transactions do not add up to its own ending balance, the entries booked around it are held back instead of being
listed as "the bank never saw this", because approving those would void good entries. The client is Blocked, and the
report names the account and month to ask for. Only that client stops; the rest of the firm runs as usual.

**Client-scoped memory before firm-wide memory.** In the synthetic firm Costco is ingredients for the bakery,
meals for the law office and office supplies for most others. A correction is remembered for that client first.
It becomes firm-wide only when people have confirmed the same answer for at least two clients and nobody has
confirmed a different one, and it is withdrawn if that stops being true. When a client's own books split a
payee across categories, the pipeline stops and asks about each transaction instead of letting other clients
outvote the client's own history.

**Legacy data is preserved; corrections are layered on top.** Migrated lines keep the category the mapping gave
them. A reviewer's reclassification goes into a separate column and a voided duplicate is flagged, not deleted.
That keeps the trial balance check meaningful after review starts, and it matches "change as little as possible".

**A hash-chained audit log.** Every approval, override, dismissal and client answer is appended with who, what,
before, after and why, plus the SHA-256 of the previous entry. Editing or deleting history breaks every later
hash, and `audit verify` reports the first broken entry. For books that a licensed CPA is responsible for, being
able to show that the decision history has not been rewritten seemed worth one small module.

**Money is integer cents.** No floats anywhere near an amount.

## Where the AI model is, and what it is allowed to do

Claude (`claude-opus-5-5`) is used in two places. In both, it proposes and code or a person decides.

### 1. Reading a file in a layout nobody wrote a parser for

Acquired firms export from whatever software they used. `handover/ai_layout.py` shows Claude the header and a
sample of about 40 rows, never the whole file, and asks for a mapping: which column is the date and in what
format, where the amount is and what its sign means, which column is the account, which rows are subtotals.
Deterministic code then applies that mapping to every row and validates it: every row parses or is skipped by a
stated rule, every date fits the stated format, and debits equal credits to the cent. A file with debits and credits
swapped still balances, so one more check looks at which side each account lands on: income should net to a credit and
expenses to a debit, and a swap turns all of them around. It uses the client's chart of accounts if you pass one with
`--coa`, and account numbers and names if not. The model never touches an amount.

```bash
.venv/bin/python -m handover.ai_layout examples/layout_d/ledger_layout_d.csv
```

| Layout | Rows | Matched the known answer |
| --- | --- | --- |
| A, B, C (the three hand-written parsers, full client ledgers) | 3,506 | 3,506 |
| D (new: title rows, 31.01.2026 dates, DR/CR column, subtotals) | 192 | 192 |
| E (new: one signed amount, 2-digit years, account names only) | 192 | 192 |

On two 12-row excerpts where every date fell in the first week of January, validation refused the file: nothing
in it could tell month-first from day-first. That refusal is the behaviour I wanted.

### 2. Proposing answers for what the rules could not settle

After the rule cascade runs, 79 bank lines and 17 account mappings are still open. `handover/ai.py` sends Claude
what an accountant would look at (the client's industry, the standard chart, the bank line, how this client and
other clients booked that payee) and gets back an account, a confidence and a one-sentence reason for each. It
is not shown the rules' own guess, so that agreement between the two means something.

Nothing Claude proposes is applied because Claude said so. A proposal is applied only when Claude and the rules
independently pick the same account and Claude is at least 80% sure. Everything else goes on the accountant's
card with both suggestions and both reasons side by side. Mapping proposals are never applied automatically,
because one mapping moves many ledger lines. Every proposal is written to the audit log with actor `claude`.

```bash
.venv/bin/python -m handover demo --ai --offline
```

`--offline` uses Claude's saved answers in `ai_cache/`, so this costs nothing and needs no credentials.

```
CLAUDE CATEGORIZATION PROPOSALS                   n  correct  accuracy
  all lines sent                                 79       59     74.7%
  rules had a below-threshold guess              57       47     82.5%
    the rules' guess on those same lines         57       45     79.0%
  rules had no guess                             22       12     54.5%
AGREEMENT GATE
  applied: agree and Claude >= 0.80               3        3    100.0%
  agree, Claude unsure (to accountant)           47       40     85.1%
  disagree (to accountant)                        7   Claude right 4, rules right 2, neither 1
MAPPINGS SENT TO REVIEW (none auto-applied)
  Claude's proposal                              17       17    100.0%
  rules' best guess                              17       13     76.5%
CLIENT QUESTIONS   64 without AI, 33 with AI
ACCOUNTANT QUEUE   130 open review items without AI, 161 with AI
```

What I take from these numbers:

- **Account mapping is where the model clearly wins**: 17 of 17 against the rules' 13 of 17. Matching "Office
  Stuff" to Office Supplies from a name and a few example transactions is a language problem.
- **On bank lines it is only a little better than the rules** (82.5% against 79.0%) and poor where the rules had
  nothing to go on (54.5%). A payee string and an amount are often not enough for anyone.
- **It did not get more automated; it changed who is asked.** Only 3 more lines were applied automatically. The
  real effect is that 31 questions no longer go to the client, and land on the accountant's card with a
  suggestion instead. The accountant's queue grew from 130 to 161. Whether that is a good trade depends on whose
  time is scarcer.
- **Claude was cautious**: it gave only 3 answers at 80% or more, all correct. That is a small number to call a
  gate safe on, and I did not tune the prompt to raise it after seeing the results.

The deterministic core still comes first. The invariants, the reconciliation and the audit trail do not get
better with a model, and having the rule-only baseline is what makes it possible to say what the model added.

## Limitations

- The data is synthetic and I wrote both the generator and the pipeline. The answer key lives in `truth/`, the
  pipeline does not read it, and a test runs the pipeline with the folder deleted, but I still chose which
  problems to seed. Real books will have problems I did not think of.
- All five layouts are invented. The layout reader inferred each one correctly. If it ever swapped debits and
  credits, the direction check would stop the file, and it catches a forced swap on all 12 synthetic clients. But it
  needs income or expense accounts it can recognize. Without any it says so and passes the file. Without a chart it
  also assumes 4000s are income and 5000s and up are expenses, which some charts do not follow.
- Claude's answers were scored on one synthetic firm with one seed. The saved answers in `ai_cache/` go stale if
  the generator, the rules or the prompts change.
- Bank descriptions here are noisier than a toy but cleaner than real ones. Payee matching is exact after
  normalization plus a word-prefix fallback. There is no fuzzy matching.
- Each legacy entry has one bank side and one offset. Split transactions, accrual entries, payroll journals with
  many lines, and loan payments split into principal and interest are not modeled.
- Reconciliation matches on exact amount within three days, then small subset sums for batched deposits. It does
  not handle partial payments, bank corrections or foreign currency.
- Confidence values are hand-built formulas, not calibrated probabilities. The threshold behaves sensibly on
  this data, which is not the same as being calibrated.
- A payee-level answer is applied to every open line from that payee. In the simulation that caused a few wrong
  categories even with a reviewer who always answers correctly, because the payee was not as consistent as it
  looked.
- The review app has no login and binds to localhost. It is a single-user demo.
- Per-client transaction volume runs a little over 600 bank lines a year for some clients.

## What I would do next with real data

1. Write a parser for one real export format and run the invariants on real books before anything else. If the
   trial balance does not survive ingest, nothing downstream matters.
2. Measure calibration: bucket automatic decisions by confidence and compare with what accountants actually
   approve. Set the threshold per stage from that instead of by hand.
3. Track reviewer overrides by stage and by client. A stage that gets overridden often should lose its right to
   decide alone.
4. Handle splits and multi-line entries, then accounts receivable and payable, which this demo ignores.
5. Add the model-based payee stage behind the same interface and evaluate it against the keyword rules on the
   lines the current cascade sends to people.
6. Send the client questions through whatever single channel the firm already uses, and measure how many are
   answered with one click.

## Layout of the repo

```
handover/            the package (synth, ingest, coa, reconcile, categorize, questions, queues, learn,
                     validate, readiness, audit, store, evaluate, server, cli, pipeline)
handover/data/       standard_coa.json (47 typed accounts), rules.json (keyword rules)
handover/web/        index.html, the single-file review app
tests/               178 unittest tests, none of which call the API
ai_cache/            Claude's saved answers, so the AI stage reproduces offline
examples/            a short excerpt of each invented layout
runs/                generated data and output (gitignored)
```

MIT license. See `LICENSE`.

Built by Milan Gupta
