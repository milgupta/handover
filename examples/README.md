# Example inputs

Small excerpts of the synthetic legacy exports, one folder per invented layout, so you can see what the
pipeline reads without running anything. They are cut from `python3.11 -m handover synth` with seed 7.

| Folder     | Client (fictional)    | Ledger layout                                                   |
|------------|-----------------------|-----------------------------------------------------------------|
| `layout_a` | Kowalski Auto Repair  | GL export, separate Debit and Credit columns, MM/DD/YYYY dates  |
| `layout_b` | Maple Grove Dental    | Journal export, one signed Amount (credits in parentheses), DD-Mon-YYYY dates, "610 · Name" accounts |
| `layout_c` | Third Street Bakery   | Bank-register style, Payment and Deposit columns, category names instead of account numbers, M/D/YY dates |

Each folder has the first rows of `ledger.csv` and of one bank statement, plus the full `coa.csv`,
`opening_balances.csv` and `client.json`. The excerpts are truncated, so they are for reading, not for running.
