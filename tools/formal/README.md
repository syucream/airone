# Lightweight formal methods (proof of concept)

Small executable models of two pieces of Pagoda whose rules are easy to state
and easy to get subtly wrong, each tied back to the real code by a test.

| Model | What it specifies | How it is tied to the code |
| --- | --- | --- |
| `job_model.py` | Job lifecycle under concurrency: workers, cancel requests, dependent jobs | `job/tests/test_formal_counterexamples.py` replays each counterexample on the real code |
| `acl_model.py` | The ACL decision of `User.has_permission` | `acl/tests/test_formal_model.py` compares the implementation with the model over every small configuration |

`modelcheck.py` is the engine for the first one: a breadth-first explicit-state
model checker (invariants, per-transition properties, and "can always still
finish"). It reports a shortest counterexample trace.

## Running

```bash
# The job model: prints each violated property with a trace. No database.
python -m tools.formal.job_model

# Pinned verdicts of both models. No database.
python -m unittest tools.tests.test_formal_models

# The ties to the implementation.
tools/lite.sh test job.tests.test_formal_counterexamples acl.tests.test_formal_model

# Show which assertion each counterexample replay trips.
FORMAL_SHOW_COUNTEREXAMPLES=1 tools/lite.sh test job.tests.test_formal_counterexamples
```

## Working with the job model

1. Each action in `job_model.py` is one database read or write of the real
   code, named after the function it abstracts. When that code changes, change
   the action with it.
2. `Config.fix_*` flags are design switches whose defaults describe the
   implementation. Add a switch for a proposed change, check it here first,
   implement it once the checker is satisfied, then make it the default.
3. A counterexample the checker reports is a claim about the model. It becomes
   a claim about Pagoda when a replay test reproduces it on the real code.
4. When a replay test starts passing (reported as an unexpected success), the
   behaviour changed: make that the model's default, update the pinned
   verdicts in `tools/tests/test_formal_models.py`, and move the replay to
   `JobFixedCounterexampleTest`.

## What the job model found

Found in the design before `Job.transition` and
`Job._has_unfinished_predecessor`, and repaired by them (model first, then
code). Each is now a regression test in `JobFixedCounterexampleTest`.

| Property | Was violated when |
| --- | --- |
| `one_job_at_a_time` | a third job was created while the first ran: its dependency was picked by `updated_at`, so it waited for the first job, not the second |
| `one_job_at_a_time` | two jobs were created at the same moment and read the same "latest job" (model only, no replay) |
| `cancel_is_not_lost` | cancel landed between the readiness check and the PROCESSING write, so a canceled job still ran |
| `handler_runs_at_most_once` | the same job was delivered twice |

Still reported for the implementation, replayed in `JobOpenCounterexampleTest`.
Each is a decision about what cancel means rather than a mechanical fix:

| Property | Violated when | Proposal in the model |
| --- | --- | --- |
| `cancel_is_not_lost` | the handler returns a result after the cancel request | `fix_cas_finish`: record a result only while the job is still PROCESSING |
| `terminal_is_final` | a failed job is canceled, or a job finishes between the cancel view's read and its write | `fix_cas_cancel`: cancel only an unfinished job, atomically (rejects canceling ERROR/WARNING jobs, which the API accepts today) |
| `one_job_at_a_time` | a running job is canceled: CANCELED releases the next job while the canceled handler is still running | `fix_cancel_request`: a CANCELING status that the worker confirms |

`fix_cas_finish` was implemented and withdrawn. It satisfies the property, but
leaves CANCELED on a job whose handler completed, and `CREATE_ENTRY` deletes
the entry of a canceled job when the task is delivered again. The model has no
notion of a handler's side effects, so it could not see that; review did. The
three proposals belong together, as one change to the cancel contract.

## Limits

* The models are bounded (a few jobs, one or two roles). They show the presence
  of a problem with a trace; passing shows its absence only within that bound.
* The job model leaves out timeouts, parameter validation, operations in
  `PARALLELIZABLE_OPERATIONS`, and what handlers do to anything other than the
  job status. A property that holds here can still be the wrong property.
* The model treats each read and write as atomic and immediately visible. A
  job row inserted in a transaction that has not committed is invisible to
  `_has_unfinished_predecessor`.
* The replays run in one thread on SQLite. `JobClaimRaceTest` uses real threads
  and needs MySQL.
* The ACL comparison covers Entity and Entry, direct role membership, and the
  read-only flag. EntityAttr, Attribute and group membership are not covered.
