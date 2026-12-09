"""Replays of counterexamples found by the model checker in tools/formal/job_model.py.

Each test drives the real code (Job, _handle_task, the cancel API) through an
interleaving the checker reported, in a single thread, and asserts the property
the model checks.

JobFixedCounterexampleTest holds the traces that used to violate a property and
were repaired by Job.transition / Job._has_unfinished_predecessor; they are now
ordinary regression tests. JobOpenCounterexampleTest holds the ones the model
still reports for the implementation. Those are wrapped in ``counterexample``:
the test passes only while its final assertion fails with the named violation,
which confirms that the model describes the implementation. When the behaviour
changes the test fails, and the model should be updated with it.

JobClaimRaceTest runs the claim with real threads (MySQL only).
"""

import functools
import os
import threading
import unittest
from typing import Any, Callable
from unittest import mock

from django.db import connection
from django.test import TransactionTestCase

from airone.lib.job import _handle_task
from airone.lib.test import AironeViewTest
from entity.models import Entity
from entry.models import Entry
from job.api_v2.views import JobAPI
from job.models import Job, JobStatus
from user.models import User

PARAMS = {"entry_name": "entry", "attrs": []}


def counterexample(violation: str) -> Callable[[Callable[..., None]], Callable[..., None]]:
    """Expect the test to fail on the assertion whose message names ``violation``.

    Unlike unittest.expectedFailure this does not accept any other failure, so
    a broken setup or a rejected cancel request is not mistaken for the replay.
    FORMAL_SHOW_COUNTEREXAMPLES=1 runs the tests unwrapped, to read the failures.
    """

    def decorator(test: Callable[..., None]) -> Callable[..., None]:
        if os.environ.get("FORMAL_SHOW_COUNTEREXAMPLES"):
            return test

        @functools.wraps(test)
        def wrapper(self: Any) -> None:
            with self.assertRaises(AssertionError) as caught:
                test(self)
            self.assertIn(violation, str(caught.exception))

        return wrapper

    return decorator


class _Base(AironeViewTest):
    def setUp(self):
        super().setUp()
        self.user = self.guest_login()
        self.entity = Entity.objects.create(name="entity", created_user=self.user)
        self.entry = Entry.objects.create(name="entry", created_user=self.user, schema=self.entity)

    def _cancel(self, job: Job) -> None:
        response = self.client.delete(f"/job/api/v2/{job.id}/")
        self.assertEqual(response.status_code, 204)

    def _status(self, job: Job) -> int:
        return Job.objects.get(id=job.id).status


class JobFixedCounterexampleTest(_Base):
    # scenario "3 jobs, sequential create" -> one_job_at_a_time
    def test_third_job_does_not_bypass_the_queue(self):
        job0 = Job.new_edit(self.user, self.entry, params=PARAMS)
        job1 = Job.new_edit(self.user, self.entry, params=PARAMS)
        self.assertEqual(job1.dependent_job, job0)

        # worker[0.0].start: this bumps job0.updated_at past job1's
        job0.update(JobStatus.PROCESSING)

        # create[2]: "latest job on the target" is chosen by updated_at
        job2 = Job.new_edit(self.user, self.entry, params=PARAMS)
        job0.update(JobStatus.DONE)

        # Both waiters now see their dependency finished. Start job2's worker
        # while job1's handler is still running and record what overlaps.
        running: list[int] = []
        overlaps: list[tuple[int, ...]] = []

        def handler(kls: object, job: Job) -> None:
            running.append(job.id)
            overlaps.append(tuple(running))
            if job.id == job1.id:
                _handle_task(None, handler, Job.objects.get(id=job2.id))
            running.remove(job.id)

        with mock.patch("job.models.time.sleep"), mock.patch.object(Job, "run") as requeue:
            _handle_task(None, handler, Job.objects.get(id=job1.id))
        self.assertEqual(overlaps, [(job1.id,)], "two jobs on one entry ran at the same time")
        requeue.assert_called_once()  # job2 went back to the queue to wait for job1

    # scenario "1 job, duplicate delivery" -> handler_runs_at_most_once
    def test_two_deliveries_run_the_handler_once(self):
        job = Job.new_create(self.user, self.entry, params=PARAMS)
        runs: list[int] = []

        def handler(kls: object, job: Job) -> None:
            runs.append(job.id)

        first, second = Job.objects.get(id=job.id), Job.objects.get(id=job.id)
        real_proceed = Job.proceed_if_ready

        def proceed_after_other_delivery_checked(self_job: Job) -> bool:
            # worker[0.1].ready:ok happens before worker[0.0].start
            if self_job is first:
                self.assertTrue(real_proceed(second))
            return real_proceed(self_job)

        with mock.patch.object(Job, "proceed_if_ready", proceed_after_other_delivery_checked):
            _handle_task(None, handler, first)
        # worker[0.1] continues from where it was: it already passed the check
        with mock.patch.object(Job, "proceed_if_ready", lambda self_job: True):
            _handle_task(None, handler, second)

        self.assertEqual(len(runs), 1, "the handler ran once per delivery")

    # scenario "1 job + cancel" -> cancel_is_not_lost (shortest trace)
    def test_cancel_before_start_is_kept(self):
        job = Job.new_create(self.user, self.entry, params=PARAMS)
        runs: list[int] = []
        real_proceed = Job.proceed_if_ready

        def proceed_then_cancel(self_job: Job) -> bool:
            ready = real_proceed(self_job)
            self._cancel(self_job)  # cancel[0] lands between the check and the start
            return ready

        with mock.patch.object(Job, "proceed_if_ready", proceed_then_cancel):
            _handle_task(None, lambda kls, job: runs.append(job.id), job)

        self.assertEqual(runs, [], "a canceled job still ran its handler")
        self.assertEqual(self._status(job), JobStatus.CANCELED)


class JobOpenCounterexampleTest(_Base):
    # scenario "1 job + cancel" -> cancel_is_not_lost (handler returns a status)
    @counterexample("cancel_is_not_lost")
    def test_cancel_during_handler_is_overwritten_by_result(self):
        job = Job.new_create(self.user, self.entry, params=PARAMS)

        def handler(kls: object, job: Job) -> tuple[JobStatus, str, None]:
            self._cancel(job)
            return JobStatus.DONE, "finished", None

        _handle_task(None, handler, job)
        self.assertEqual(self._status(job), JobStatus.CANCELED, "cancel_is_not_lost")

    # scenario "1 job + cancel" -> terminal_is_final
    @counterexample("terminal_is_final")
    def test_cancel_rewrites_a_failed_job(self):
        job = Job.new_create(self.user, self.entry, params=PARAMS)
        job.update(JobStatus.ERROR)
        self._cancel(job)
        self.assertEqual(self._status(job), JobStatus.ERROR, "terminal_is_final")

    # scenario "1 job + cancel" -> terminal_is_final (the trace the model prints)
    @counterexample("terminal_is_final")
    def test_cancel_rewrites_a_job_that_finished_meanwhile(self):
        job = Job.new_create(self.user, self.entry, params=PARAMS)
        job.update(JobStatus.PROCESSING)
        read_by_the_view = Job.objects.get(id=job.id)  # cancel[0].read
        job.update(JobStatus.DONE)  # worker[0.0].finish:write DONE

        with mock.patch.object(JobAPI, "get_object", return_value=read_by_the_view):
            self._cancel(job)  # cancel[0].write CANCELED
        self.assertEqual(self._status(job), JobStatus.DONE, "terminal_is_final")

    # scenario "2 jobs + cancel first" -> one_job_at_a_time
    @counterexample("one_job_at_a_time")
    def test_canceled_job_releases_the_next_one_while_still_running(self):
        job0 = Job.new_create(self.user, self.entry, params=PARAMS)
        job1 = Job.new_create(self.user, self.entry, params=PARAMS)
        running: list[int] = []
        overlaps: list[tuple[int, ...]] = []

        def handler(kls: object, job: Job) -> None:
            running.append(job.id)
            overlaps.append(tuple(running))
            if job.id == job0.id:
                self._cancel(job0)
                _handle_task(None, handler, Job.objects.get(id=job1.id))
            running.remove(job.id)

        with mock.patch("job.models.time.sleep"), mock.patch.object(Job, "run"):
            _handle_task(None, handler, Job.objects.get(id=job0.id))
        self.assertEqual(overlaps, [(job0.id,)], "one_job_at_a_time")


@unittest.skipUnless(connection.vendor == "mysql", "needs row-level locking")
class JobClaimRaceTest(TransactionTestCase):
    """handler_runs_at_most_once with real threads instead of a replayed order.

    MySQL only: the in-memory SQLite test database is shared between threads
    through one cache, where a reader fails with "table is locked" instead of
    waiting for a writer, which says nothing about the claim.
    """

    THREADS = 8

    def test_concurrent_deliveries_run_the_handler_once(self):
        user = User.objects.create(username="racer")
        entity = Entity.objects.create(name="entity", created_user=user)
        entry = Entry.objects.create(name="entry", created_user=user, schema=entity)
        for _ in range(20):
            job = Job.new_create(user, entry, params=PARAMS)
            # Keep this round independent of the jobs of earlier rounds.
            Job.objects.exclude(id=job.id).update(status=JobStatus.DONE)

            runs: list[int] = []
            errors: list[BaseException] = []
            checked = threading.Barrier(self.THREADS)
            real_proceed = Job.proceed_if_ready

            def proceed_then_wait(self_job: Job) -> bool:
                ready = real_proceed(self_job)
                checked.wait(timeout=10)  # every delivery passes the check first
                return ready

            def deliver() -> None:
                try:
                    _handle_task(None, lambda kls, j: runs.append(j.id), Job.objects.get(id=job.id))
                except BaseException as e:
                    errors.append(e)
                finally:
                    connection.close()

            with mock.patch.object(Job, "proceed_if_ready", proceed_then_wait):
                threads = [threading.Thread(target=deliver) for _ in range(self.THREADS)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()

            self.assertEqual(errors, [])
            self.assertEqual(runs, [job.id])
            self.assertEqual(Job.objects.get(id=job.id).status, JobStatus.DONE)
