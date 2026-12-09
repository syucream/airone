"""Executable model of the Job lifecycle (job/models.py, airone/lib/job.py).

Each action below is one database read or one database write of the real
code, so the model checker explores every interleaving of concurrent Celery
workers, API requests that create jobs and API requests that cancel them.

What is modelled (file:function it abstracts):

* ``create``   Job._create_new_job            read "latest job on the target",
                                               then INSERT with dependent_job
* ``ready``    Job.proceed_if_ready            refresh status, give up when
                                               finished or PROCESSING
* ``dep``      Job.may_schedule                requeue while dependent_job runs
* ``start``    _handle_task: update(PROCESSING)
* ``body``     the task handler                returns a status or None
* ``finish``   _handle_task: final update      blind write of a returned status,
                                               or "DONE unless canceled"
* ``cancel``   JobAPI.destroy                  read status, reject DONE,
                                               write CANCELED

What is deliberately left out: job timeouts, parameter validation, operations
in PARALLELIZABLE_OPERATIONS (they skip the dependency wait by design) and the
``on_cancelled`` hook. All jobs share one target and one operation, which is
the case the dependency mechanism exists for.

``Config.fix_*`` switches model candidate repairs, so a design change can be
checked before it is implemented.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Callable, Iterator, NamedTuple, TypeVar, cast

from tools.formal.modelcheck import Result, check

# Job.status values. ERROR stands for every non-DONE result a handler can
# return (ERROR, WARNING); None means the row does not exist yet.
PREPARING, PROCESSING, DONE, ERROR, CANCELED = "PREP", "PROC", "DONE", "ERR", "CANC"
# Only exists with Config.fix_cancel_request: cancel was requested, the handler
# has not stopped yet. Not terminal, so dependent jobs keep waiting.
CANCELING = "CANCELING"
TERMINAL = (DONE, ERROR, CANCELED)


@dataclass(frozen=True)
class Config:
    jobs: int = 1
    # Number of Celery deliveries per job. 1 is at-most-once delivery; 2 models
    # a redelivered or doubly-sent message.
    deliveries: int = 1
    # Which jobs a user tries to cancel (one request each).
    cancel: tuple[int, ...] = ()
    # True: creation requests may overlap. False: one request at a time.
    concurrent_create: bool = False

    # --- design switches --------------------------------------------------
    # Defaults describe the implementation. fix_cas_start and
    # fix_wait_for_older were verified here and then implemented
    # (Job.transition, Job._has_unfinished_predecessor); LEGACY below is the
    # design before that. The other switches are proposals.
    # PREPARING -> PROCESSING as a compare-and-set
    # (UPDATE ... WHERE status = PREPARING), instead of read-then-write.
    fix_cas_start: bool = True
    # The final write only applies while the row is still PROCESSING.
    # Not implemented on its own: it keeps CANCELED on a job whose handler
    # ran to completion, and the model does not cover what that means for the
    # handler's side effects (CREATE_ENTRY deletes the entry of a canceled
    # job on redelivery). It needs fix_cancel_request to be coherent.
    fix_cas_finish: bool = False
    # Cancel only applies to a non-terminal row, atomically.
    fix_cas_cancel: bool = False
    # Wait for every unfinished job with a smaller id on the same target and
    # operation, instead of the single stored dependent_job.
    fix_wait_for_older: bool = True
    # Canceling a PROCESSING job only records the request (CANCELING); the
    # worker turns it into CANCELED when its handler has returned. Builds on
    # fix_cas_cancel and fix_cas_finish.
    fix_cancel_request: bool = False


class Job(NamedTuple):
    status: str | None = None
    updated_at: int = 0  # logical clock; Job.update() and INSERT bump it
    dep: int | None = None  # dependent_job
    runs: int = 0  # how many times the handler body was entered


class Proc(NamedTuple):
    pc: str
    local: object = None  # what this process last read / decided


class State(NamedTuple):
    jobs: tuple[Job, ...]
    creators: tuple[Proc, ...]
    workers: tuple[tuple[Proc, ...], ...]  # workers[job][delivery]
    cancellers: tuple[Proc, ...]  # aligned with Config.cancel
    clock: int = 0


def initial(config: Config) -> State:
    return State(
        jobs=tuple(Job() for _ in range(config.jobs)),
        creators=tuple(Proc("idle") for _ in range(config.jobs)),
        workers=tuple(
            tuple(Proc("none") for _ in range(config.deliveries)) for _ in range(config.jobs)
        ),
        cancellers=tuple(Proc("idle") for _ in config.cancel),
    )


T = TypeVar("T")


def _set(items: tuple[T, ...], index: int, value: T) -> tuple[T, ...]:
    return items[:index] + (value,) + items[index + 1 :]


def _write_status(state: State, j: int, status: str) -> State:
    """Job.update(status=...): writes status and bumps updated_at."""
    clock = state.clock + 1
    job = state.jobs[j]._replace(status=status, updated_at=clock)
    return state._replace(jobs=_set(state.jobs, j, job), clock=clock)


def _worker(state: State, j: int, d: int, proc: Proc) -> State:
    return state._replace(workers=_set(state.workers, j, _set(state.workers[j], d, proc)))


def next_states(config: Config) -> Callable[[State], Iterator[tuple[str, State]]]:
    def step(state: State) -> Iterator[tuple[str, State]]:
        jobs = state.jobs

        # ---- job creation: Job._create_new_job ---------------------------
        for j, creator in enumerate(state.creators):
            # ids are handed out in order, so job j is created after job j-1
            # *started* being created (not necessarily after it finished).
            previous_started = j == 0 or state.creators[j - 1].pc != "idle"
            previous_done = j == 0 or state.creators[j - 1].pc == "done"
            if creator.pc == "idle" and (
                previous_started if config.concurrent_create else previous_done
            ):
                # Job.objects.filter(target, operation).order_by("updated_at").last()
                existing = [i for i, job in enumerate(jobs) if job.status is not None]
                latest = max(existing, key=lambda i: jobs[i].updated_at, default=None)
                yield (
                    f"create[{j}].read_latest",
                    state._replace(creators=_set(state.creators, j, Proc("insert", latest))),
                )
            elif creator.pc == "insert" and (j == 0 or jobs[j - 1].status is not None):
                clock = state.clock + 1
                job = Job(PREPARING, clock, creator.local, 0)  # type: ignore[arg-type]
                yield (
                    f"create[{j}].insert",
                    state._replace(
                        jobs=_set(jobs, j, job),
                        creators=_set(state.creators, j, Proc("done")),
                        workers=_set(
                            state.workers, j, tuple(Proc("queued") for _ in state.workers[j])
                        ),
                        clock=clock,
                    ),
                )

        # ---- Celery worker: airone.lib.job._handle_task -------------------
        for j, deliveries in enumerate(state.workers):
            job = jobs[j]
            for d, worker in enumerate(deliveries):
                name = f"worker[{j}.{d}]"
                if worker.pc == "queued":
                    # proceed_if_ready(): refresh status
                    if job.status in TERMINAL or job.status in (PROCESSING, CANCELING):
                        yield f"{name}.ready:skip", _worker(state, j, d, Proc("end"))
                    else:
                        yield f"{name}.ready:ok", _worker(state, j, d, Proc("dep"))
                elif worker.pc == "dep":
                    # may_schedule(): requeue while the dependency is unfinished
                    if config.fix_wait_for_older:
                        blocked = any(jobs[i].status not in TERMINAL for i in range(j))
                    else:
                        blocked = job.dep is not None and jobs[job.dep].status not in TERMINAL
                    if blocked:
                        yield f"{name}.dep:requeue", _worker(state, j, d, Proc("queued"))
                    else:
                        yield f"{name}.dep:free", _worker(state, j, d, Proc("start"))
                elif worker.pc == "start":
                    # job.update(JobStatus.PROCESSING)
                    if config.fix_cas_start and job.status != PREPARING:
                        yield f"{name}.start:lost_cas", _worker(state, j, d, Proc("end"))
                    else:
                        after = _write_status(state, j, PROCESSING)
                        after = after._replace(
                            jobs=_set(after.jobs, j, after.jobs[j]._replace(runs=job.runs + 1))
                        )
                        yield f"{name}.start", _worker(after, j, d, Proc("body"))
                elif worker.pc == "body":
                    # The handler finishes, returning a status or nothing.
                    for returned in (DONE, ERROR, None):
                        yield (
                            f"{name}.body:return {returned}",
                            _worker(state, j, d, Proc("finish", returned)),
                        )
                elif worker.pc in ("finish", "finish_none") and job.status == CANCELING:
                    # UPDATE ... SET status = CANCELED WHERE status = CANCELING
                    after = _write_status(state, j, CANCELED)
                    yield f"{name}.finish:ack_cancel", _worker(after, j, d, Proc("end"))
                elif worker.pc == "finish":
                    result = cast("str | None", worker.local)
                    if result is None:
                        # elif not job.is_canceled(): -- a read, then a write
                        yield (
                            f"{name}.finish:read_canceled",
                            _worker(state, j, d, Proc("finish_none", job.status == CANCELED)),
                        )
                    elif config.fix_cas_finish and job.status != PROCESSING:
                        yield f"{name}.finish:lost_cas", _worker(state, j, d, Proc("end"))
                    else:
                        after = _write_status(state, j, result)
                        yield f"{name}.finish:write {result}", _worker(after, j, d, Proc("end"))
                elif worker.pc == "finish_none":
                    saw_canceled = worker.local
                    if saw_canceled or (config.fix_cas_finish and job.status != PROCESSING):
                        yield f"{name}.finish:keep", _worker(state, j, d, Proc("end"))
                    else:
                        after = _write_status(state, j, DONE)
                        yield f"{name}.finish:write DONE", _worker(after, j, d, Proc("end"))

        # ---- cancel request: JobAPI.destroy -------------------------------
        for c, canceller in enumerate(state.cancellers):
            j = config.cancel[c]
            job = jobs[j]
            name = f"cancel[{j}]"
            if canceller.pc == "idle" and job.status is not None:
                # self.get_object(): the view's own copy of the row
                yield (
                    f"{name}.read",
                    state._replace(
                        cancellers=_set(state.cancellers, c, Proc("decide", job.status))
                    ),
                )
            elif canceller.pc == "decide":
                done = state._replace(cancellers=_set(state.cancellers, c, Proc("end")))
                if config.fix_cas_cancel:
                    if job.status in TERMINAL or job.status == CANCELING:
                        yield f"{name}.reject", done
                    elif config.fix_cancel_request and job.status == PROCESSING:
                        yield f"{name}.write CANCELING", _write_status(done, j, CANCELING)
                    else:
                        yield f"{name}.write CANCELED", _write_status(done, j, CANCELED)
                elif canceller.local == DONE:
                    yield f"{name}.reject", done
                else:
                    yield f"{name}.write CANCELED", _write_status(done, j, CANCELED)

    return step


# ---- properties ------------------------------------------------------------


def _in_body(state: State, j: int) -> bool:
    return any(w.pc in ("body", "finish", "finish_none") for w in state.workers[j])


def one_job_at_a_time(state: State) -> bool:
    """Jobs on the same target and operation never run their handlers together."""
    return sum(_in_body(state, j) for j in range(len(state.jobs))) <= 1


def handler_runs_at_most_once(state: State) -> bool:
    return all(job.runs <= 1 for job in state.jobs)


def terminal_is_final(before: State, action: str, after: State) -> bool:
    """A finished job (DONE / ERROR / CANCELED) never changes status again."""
    return all(
        b.status == a.status for b, a in zip(before.jobs, after.jobs) if b.status in TERMINAL
    )


def cancel_is_not_lost(before: State, action: str, after: State) -> bool:
    """Once a job is CANCELED (or CANCELING) it never goes back."""
    return all(
        a.status == CANCELED or (b.status == CANCELING and a.status == CANCELING)
        for b, a in zip(before.jobs, after.jobs)
        if b.status in (CANCELED, CANCELING)
    )


def all_finished(state: State) -> bool:
    return all(job.status in TERMINAL for job in state.jobs)


INVARIANTS = {
    "one_job_at_a_time": one_job_at_a_time,
    "handler_runs_at_most_once": handler_runs_at_most_once,
}
STEPS = {
    "terminal_is_final": terminal_is_final,
    "cancel_is_not_lost": cancel_is_not_lost,
}
GOALS = {"every_job_can_finish": all_finished}


def run(config: Config) -> Result[State]:
    return check(
        initial(config),
        next_states(config),
        invariants=INVARIANTS,
        steps=STEPS,
        goals=GOALS,
    )


def show(state: State) -> str:
    return " ".join(
        f"J{j}={job.status or '-'}" + (f"(dep=J{job.dep})" if job.dep is not None else "")
        for j, job in enumerate(state.jobs)
    )


SCENARIOS: dict[str, Config] = {
    "1 job": Config(jobs=1),
    "1 job + cancel": Config(jobs=1, cancel=(0,)),
    "1 job, duplicate delivery": Config(jobs=1, deliveries=2),
    "3 jobs, sequential create": Config(jobs=3),
    "2 jobs, concurrent create": Config(jobs=2, concurrent_create=True),
    "2 jobs + cancel first": Config(jobs=2, cancel=(0,)),
}

LEGACY = dict(fix_cas_start=False, fix_wait_for_older=False)
ALL_FIXES = dict(
    fix_cas_start=True, fix_cas_finish=True, fix_cas_cancel=True, fix_wait_for_older=True
)
# ALL_FIXES still lets the next job start while a canceled handler is running.
WITH_CANCEL_REQUEST = dict(ALL_FIXES, fix_cancel_request=True)


def main() -> None:
    def out(line: str) -> None:
        sys.stdout.write(line + "\n")

    for label, fixes in (
        ("BEFORE THE FIXES", LEGACY),
        ("IMPLEMENTED", {}),
        ("PROPOSED: ATOMIC CANCEL", ALL_FIXES),
        ("PROPOSED: ATOMIC CANCEL + CANCELING STATE", WITH_CANCEL_REQUEST),
    ):
        out(f"=== {label} ===")
        for name, base in SCENARIOS.items():
            config = Config(**{**base.__dict__, **fixes})
            result = run(config)
            verdict = "ok" if result.ok else "VIOLATED: " + ", ".join(sorted(result.violated()))
            out(f"{name:<28} states={result.states:<7} {verdict}")
            for violation in result.violations:
                out(violation.format(show))
        out("")


if __name__ == "__main__":
    main()
