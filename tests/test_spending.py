import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from langchain_core.messages import SystemMessage

import providers
import rate_limiter
import spending
from tests.test_regressions import OfflineTest, reply


def reserve(run, amount, hold=0):
    return spending.reserve(run, "pro", 1, 1, providers.SPEAKER, amount, hold)


class SpendingTests(OfflineTest):
    def test_policy_in_dollars(self):
        self.assertEqual([v / spending.USD for v in (
            spending.DAY_LIMIT, spending.WEEK_LIMIT, spending.MONTH_LIMIT)], [.25, .5, 1])

    def test_concurrent_exact_boundary_and_restart(self):
        def submit(i):
            try:
                reserve(str(i), 10)
                return True
            except spending.BudgetBlocked:
                return False
        with patch.object(spending, "DAY_LIMIT", 30), patch.object(spending, "MAX_ACTIVE_RUNS", 100):
            with ThreadPoolExecutor(max_workers=10) as workers:
                self.assertEqual(sum(workers.map(submit, range(20))), 3)
            with self.assertRaisesRegex(spending.BudgetBlocked, "daily"):
                reserve("new", 1)

    def test_calendar_resets_and_overlapping_windows(self):
        # Sunday Jan 31, 2027 ends the day, Monday-based week and month.
        for name, cutoff in (("DAY_LIMIT", "2027-01-28"), ("WEEK_LIMIT", "2027-02-01"),
                             ("MONTH_LIMIT", "2027-02-01")):
            with self.subTest(name=name), patch.object(spending, name, 10), patch.object(
                rate_limiter, "_DB_PATH", self.tmp / name
            ), patch.object(spending, "_now") as now:
                boundary = datetime.fromisoformat(cutoff).replace(tzinfo=timezone.utc)
                now.return_value = datetime(2027, 1, 27, tzinfo=timezone.utc)
                reserve("first", 10)
                now.return_value = boundary - timedelta(microseconds=1)
                with self.assertRaises(spending.BudgetBlocked):
                    reserve("second", 1)
                now.return_value = boundary
                reserve("second", 10)

    def test_judge_headroom_is_protected_across_runs_and_consumed_once(self):
        with patch.object(spending, "DAY_LIMIT", 100):
            reserve("first", 10, 70)
            with self.assertRaises(spending.BudgetBlocked):
                reserve("second", 21)
            reserve("second", 20)
            spending.reserve("first", "judge", 3, 1, providers.JUDGE, 70)

    def test_expiring_slot_never_refunds_pending_call(self):
        with patch.object(spending, "_now") as now, patch.object(spending, "DAY_LIMIT", 100):
            now.return_value = datetime(2027, 1, 1, tzinfo=timezone.utc)
            reserve("first", 40)
            reserve("second", 40)
            with self.assertRaisesRegex(spending.BudgetBlocked, "busy"):
                reserve("third", 20)
            now.return_value += timedelta(minutes=6)
            with self.assertRaisesRegex(spending.BudgetBlocked, "daily"):
                reserve("third", 21)
            reserve("third", 20)
            self.assertEqual(spending.summary("first")["uncertain"], 1)

    def test_timeout_charged_and_duplicate_blocked(self):
        llm = Mock()
        llm.invoke.side_effect = TimeoutError("private error")
        args = (llm, [], "run", "pro", 1, providers.SPEAKER)
        with self.assertRaises(TimeoutError):
            providers.request(*args)
        spending.release("run")
        with self.assertRaises(spending.BudgetBlocked):
            providers.request(*args)
        llm.invoke.assert_called_once()
        call, = spending.attempts("run")
        self.assertEqual(call["outcome"], "provider_error")
        self.assertGreater(call["charged"], 0)
        self.assertNotIn("private error", str(call))

    def test_repair_needs_fresh_funds(self):
        llm = Mock()
        llm.invoke.return_value = reply("partial", "length")
        messages = [SystemMessage(content="judge")]
        amount = spending.upper_cost(providers.JUDGE, providers.input_bound(messages, True), providers.JUDGE_LIMIT)
        with patch.object(spending, "DAY_LIMIT", amount):
            value, _ = providers.request(llm, messages, "run", "judge", 3, providers.JUDGE)
        self.assertIsNone(value)
        llm.invoke.assert_called_once()
        self.assertEqual(spending.attempts("run")[0]["outcome"], "truncated")

    def test_ledger_failure_prevents_dispatch(self):
        llm = Mock()
        with patch.object(rate_limiter, "_DB_PATH", self.tmp / "absent" / "db"):
            with self.assertRaises(sqlite3.Error):
                providers.request(llm, [], "run", "pro", 1, providers.SPEAKER)
        llm.invoke.assert_not_called()

    def test_failed_settlement_remains_pending(self):
        spending.preflight(1)
        with closing(sqlite3.connect(rate_limiter._DB_PATH)) as db:
            db.execute("CREATE TRIGGER fail BEFORE UPDATE ON model_calls BEGIN SELECT RAISE(ABORT,'full'); END")
        llm = Mock()
        llm.invoke.return_value = reply("valid")
        with self.assertRaises(sqlite3.Error):
            providers.request(llm, [], "run", "pro", 1, providers.SPEAKER)
        call, = spending.attempts("run")
        self.assertEqual(call["outcome"], "pending")
        self.assertGreater(call["charged"], 0)
