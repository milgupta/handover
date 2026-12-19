# handover

A migration kit for an acquired accounting practice. Legacy client books go in. A standardized ledger per client,
a review queue for the accountant, plain-language questions for the client, a reconciliation and a cutover
readiness report come out.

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

Python 3.11, standard library only. Nothing to install.

```
python3.11 -m handover demo        # generate the firm, run the pipeline, score it
python3.11 -m handover serve       # review app at http://127.0.0.1:8765
python3.11 -m unittest discover -s tests
```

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

**Invariants gate cutover.** Review quality does not matter if the migration itself lost something. Four checks
run per client: every entry balances, the migrated trial balance equals the legacy trial balance rolled up
through the mapping to the cent, every source row is in the store exactly once with matching control totals,
and opening balances sum to zero and agree with the first bank statements. A failed invariant marks the client
Blocked no matter how empty its queues are. The row check re-reads the source files with its own small parser so
it does not inherit a bug from the ingest code.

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

## Where an LLM would slot in

Two places, both at the edges:

1. **Payee understanding.** `normalize_payee` is regular expressions, and the rules stage is a keyword list. A
   language model would be better at reading "SQ *RVRBND SPLY 0423" and saying it is probably a supply house.
   It would enter the cascade as one more stage with its own confidence and a reason string, after client
   history and firm memory, next to the keyword rules. It would not be allowed to outrank what the books say.
2. **Question wording.** The questions are templates. A model could make them read more naturally and adapt to
   what the client has already answered, with the options and their account codes still fixed by the code.

The deterministic core comes first because it is the part that has to be right and has to be checkable. The
invariants, the reconciliation and the audit trail do not get better with a model, and I wanted a baseline that
measures what the simple approach already achieves before adding anything that is harder to evaluate. This repo
contains no model calls.

## Limitations

- The data is synthetic and I wrote both the generator and the pipeline. The answer key lives in `truth/`, the
  pipeline does not read it, and a test runs the pipeline with the folder deleted, but I still chose which
  problems to seed. Real books will have problems I did not think of.
- The three layouts are invented. A real export would need its own parser. The normalized schema and everything
  after it would not change.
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
tests/               98 unittest tests
examples/            a short excerpt of each invented layout
runs/                generated data and output (gitignored)
```

MIT license. See `LICENSE`.

Built by Milan Gupta
