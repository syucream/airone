"""Pins the verdicts of the models in tools/formal. Needs no database."""

import unittest
from dataclasses import replace

from tools.formal import acl_model, job_model
from tools.formal.job_model import ALL_FIXES, LEGACY, SCENARIOS, WITH_CANCEL_REQUEST

NONE: set[str] = set()


class JobModelTest(unittest.TestCase):
    # The design before Job.transition and Job._has_unfinished_predecessor.
    BEFORE = {
        "1 job": NONE,
        "1 job + cancel": {"cancel_is_not_lost", "terminal_is_final"},
        "1 job, duplicate delivery": {"handler_runs_at_most_once", "terminal_is_final"},
        "3 jobs, sequential create": {"one_job_at_a_time"},
        "2 jobs, concurrent create": {"one_job_at_a_time"},
        "2 jobs + cancel first": {
            "cancel_is_not_lost",
            "one_job_at_a_time",
            "terminal_is_final",
        },
    }
    # The implementation. What is left all involves cancel: the API decides on
    # a status it read earlier, a handler that finishes overwrites CANCELED,
    # and CANCELED releases the next job while the canceled handler may still
    # be running.
    # job/tests/test_formal_counterexamples.py replays these on the real code.
    IMPLEMENTED = {name: NONE for name in BEFORE} | {
        "1 job + cancel": {"cancel_is_not_lost", "terminal_is_final"},
        "2 jobs + cancel first": {
            "cancel_is_not_lost",
            "one_job_at_a_time",
            "terminal_is_final",
        },
    }
    # Proposal 1: the cancel API only cancels an unfinished job, atomically,
    # and a result is only recorded while the job is still PROCESSING.
    ATOMIC_CANCEL = {name: NONE for name in BEFORE} | {
        "2 jobs + cancel first": {"one_job_at_a_time"}
    }
    # Proposal 2: also record the request as CANCELING until the worker stops.
    CANCELING_STATE = {name: NONE for name in BEFORE}

    def _assert_verdicts(self, switches: dict[str, bool], expected: dict[str, set[str]]) -> None:
        self.assertEqual(set(SCENARIOS), set(expected))
        for name, config in SCENARIOS.items():
            with self.subTest(name):
                violated = job_model.run(replace(config, **switches)).violated()
                self.assertEqual(violated, expected[name])

    def test_before_the_fixes(self):
        self._assert_verdicts(LEGACY, self.BEFORE)

    def test_implemented_design(self):
        self._assert_verdicts({}, self.IMPLEMENTED)

    def test_proposed_atomic_cancel(self):
        self._assert_verdicts(ALL_FIXES, self.ATOMIC_CANCEL)

    def test_proposed_canceling_state(self):
        self._assert_verdicts(WITH_CANCEL_REQUEST, self.CANCELING_STATE)

    def test_each_fix_is_needed(self):
        """Dropping any one fix brings a violation back somewhere."""
        for dropped in ALL_FIXES:
            switches = {**ALL_FIXES, dropped: False}
            regressed = any(
                job_model.run(replace(config, **switches)).violated() - self.ATOMIC_CANCEL[name]
                for name, config in SCENARIOS.items()
            )
            self.assertTrue(regressed, f"{dropped} repairs nothing in these scenarios")


class ACLModelTest(unittest.TestCase):
    def test_specification_properties(self):
        self.assertEqual(acl_model.check_properties(), [])
