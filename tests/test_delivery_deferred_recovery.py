"""Offline regression tests for persisted direct-delivery recovery."""

import asyncio
import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from app import db, message_deliveries, report_holds
from app.events import MessageProvenance


SETTLING_ERROR = {
    "code": "DELIVERY_OUTCOME_UNKNOWN",
    "details": {
        "exception_type": "DeliveryDeferred",
        "phase": "PROVIDER_CALL_STARTED",
    },
    "message": (
        "Provider acceptance may have occurred: DeliveryDeferred: "
        "Codex turn is settling; queue this message"
    ),
}
HISTORICAL_ERROR = {**SETTLING_ERROR, "outcome_unknown": True, "retryable": False}
TARGETS = {
    "target": ("worker", "scope"),
    "neighbor": ("neighbor", "scope"),
    "other-target": ("worker", "other-scope"),
}


class DeferredDeliveryRecovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        offline = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(db, "DB_PATH", offline / "deliveries.db"))
        db.init_db()
        with db._conn() as connection:
            connection.executemany(
                """INSERT INTO sessions(id, name, scope, cwd, model, status, created_at)
                   VALUES (?, ?, ?, ?, 'test-model', 'idle', '2026-01-01T00:00:00+00:00')""",
                [
                    ("source", "sender", "scope", str(offline)),
                    *[(sid, name, scope, str(offline)) for sid, (name, scope) in TARGETS.items()],
                ],
            )
        self.enterContext(patch.object(report_holds, "ensure_runner"))
        self.enterContext(patch.object(message_deliveries, "_target_runner_tasks", {}))
        self.enterContext(patch.object(message_deliveries, "_target_delivery_locks", {}))
        from app import deps

        self.enterContext(patch.object(deps, "manager", self))
        self.attempts = []
        self.next_id = 100

    async def send_message_delivery(self, target, message, *, delivery, **_kwargs):
        """Acknowledge at the provider boundary and capture the history passed to it."""
        await delivery.before_submit()
        self.attempts.append(
            (target, delivery.delivery_id, message, delivery.history_user_message)
        )
        await delivery.mark_submitted(provider_ref=f"turn-{delivery.delivery_id}")

    async def accept(self, target, message, *, delivery_id=None):
        if delivery_id is None:
            # Reverse UUID order so it cannot accidentally match FIFO.
            delivery_id = str(UUID(int=self.next_id))
            self.next_id -= 1
        name, scope = TARGETS[target]
        receipt, status = await message_deliveries.accept_message_delivery(
            delivery_id=delivery_id,
            source_session_id="source", source_name="sender", source_scope="scope",
            target_session_id=target, target_name=name, target_scope=scope,
            target_generation=f"session={target}|task=|branch=|needs_switch=0",
            message=message, rendered_message=f"[from:sender] {message}",
            provenance=MessageProvenance(
                origin="agent", senders=("sender",), subtype="direct_message", ref=delivery_id,
            ),
            wake=False,
        )
        self.assertEqual(status, 202)
        return receipt

    async def dispatching_head(self, target, message):
        receipt = await self.accept(target, message)
        delivery_id = receipt["delivery_id"]
        message_deliveries.prepare_message_delivery(delivery_id)
        message_deliveries.mark_message_delivery_dispatching(delivery_id)
        return delivery_id

    def persist(self, delivery_id, error_json, *, state="DELIVERY_UNKNOWN", provider_ref=None):
        # Write the legacy representation directly so the current classifier
        # cannot change the restart fixture while it is being constructed.
        with db._conn() as connection:
            connection.execute(
                """UPDATE message_deliveries SET state=?, error_json=?, provider_ref=?
                   WHERE delivery_id=?""",
                (state, error_json, provider_ref, delivery_id),
            )

    async def deferred_queue(self, target, error, *messages):
        head = await self.dispatching_head(target, messages[0])
        self.persist(head, json.dumps(error))
        followers = [await self.accept(target, message) for message in messages[1:]]
        return [head, *(row["delivery_id"] for row in followers)]

    def row(self, delivery_id):
        with db._conn() as connection:
            return dict(connection.execute(
                "SELECT * FROM message_deliveries WHERE delivery_id=?", (delivery_id,),
            ).fetchone())

    def history(self, target):
        _, rows = db.get_history_logs(target)
        return [(row["id"], row["content"]) for row in rows if row["type"] == "user_message"]

    async def recover(self, **kwargs):
        settled = await message_deliveries.recover_message_deliveries(**kwargs)
        # Join the tasks recovery scheduled. Nothing in the test wakes a runner.
        tasks = list(message_deliveries._target_runner_tasks.values())
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
        return settled

    def assert_drained(self, target, delivery_ids, original):
        rows = [self.row(delivery_id) for delivery_id in delivery_ids]
        attempts = [attempt for attempt in self.attempts if attempt[0] == target]
        self.assertEqual(attempts, [
            (target, row["delivery_id"], row["rendered_message"], row["rendered_message"])
            for row in rows
        ])
        self.assertEqual(rows[0]["user_log_id"], original["user_log_id"])
        self.assertEqual(rows[0]["accept_seq"], original["accept_seq"])
        self.assertEqual(rows[0]["payload_hash"], original["payload_hash"])
        for row in rows:
            self.assertEqual(row["state"], "SUBMITTED")
            self.assertEqual(row["provider_ref"], f"turn-{row['delivery_id']}")
            self.assertIsNone(row["error_json"])
        self.assertEqual(self.history(target), [
            (row["user_log_id"], row["rendered_message"]) for row in rows
        ])

    async def test_startup_recovers_legacy_head_with_followers_and_head_alone(self):
        first = await self.deferred_queue("target", SETTLING_ERROR, "head", "second", "third")
        second = await self.deferred_queue("neighbor", HISTORICAL_ERROR, "head alone")
        originals = [self.row(first[0]), self.row(second[0])]
        self.assertTrue(all(row["user_log_id"] is not None for row in originals))
        advanced = await self.dispatching_head("other-target", "dispatch with a new outcome")
        # Older revisions run the same recovery entry point without the boot fence.
        capture_boot = getattr(message_deliveries, "snapshot_pending_dispatches", dict)
        boot_scope = getattr(message_deliveries, "startup_recovery_scope", nullcontext)
        snapshot = await asyncio.to_thread(capture_boot)
        message_deliveries.mark_message_delivery_unknown(advanced, TimeoutError("late response lost"))
        live = await self.dispatching_head("other-target", "dispatch started during boot")
        current_rows = [self.row(advanced), self.row(live)]
        live_history = self.history("other-target")

        with boot_scope(snapshot):
            settled = await self.recover()

        self.assert_drained("target", first, originals[0])
        self.assert_drained("neighbor", second, originals[1])
        self.assertEqual(settled, 0)
        self.assertEqual([self.row(advanced), self.row(live)], current_rows)
        self.assertEqual(self.history("other-target"), live_history)
        self.assertEqual({attempt[0] for attempt in self.attempts}, {"target", "neighbor"})
        rows = [self.row(delivery_id) for delivery_id in first + second]
        attempts = self.attempts.copy()

        with boot_scope(snapshot):
            self.assertEqual(await self.recover(), 0)

        self.assertEqual(self.attempts, attempts)
        self.assertEqual([self.row(delivery_id) for delivery_id in first + second], rows)
        self.assertEqual([self.row(advanced), self.row(live)], current_rows)
        self.assert_drained("target", first, originals[0])
        self.assert_drained("neighbor", second, originals[1])

    async def test_targeted_recovery_only_drains_the_requested_session(self):
        queue = await self.deferred_queue("target", HISTORICAL_ERROR, "head", "follower")
        original = self.row(queue[0])
        neighbor_queue = await self.deferred_queue(
            "neighbor", SETTLING_ERROR, "other name", "follower",
        )
        other_scope_queue = await self.deferred_queue(
            "other-target", SETTLING_ERROR, "other scope", "follower",
        )
        untouched = neighbor_queue + other_scope_queue
        untouched_before = [self.row(delivery_id) for delivery_id in untouched]
        untouched_history = [self.history(target) for target in ("neighbor", "other-target")]

        # This is the scoped reconciliation used after CLI teardown.
        settled = await self.recover(target_session_id="target")

        self.assert_drained("target", queue, original)
        self.assertEqual(settled, 0)
        replay = await self.accept("target", "head", delivery_id=queue[0])
        self.assertEqual(replay["acceptance"], "ALREADY_ACCEPTED")
        self.assertEqual(replay["delivery_state"], "SUBMITTED")
        self.assertEqual(await self.recover(target_session_id="target"), 0)
        self.assert_drained("target", queue, original)
        self.assertEqual([self.row(delivery_id) for delivery_id in untouched], untouched_before)
        self.assertEqual(
            [self.history(target) for target in ("neighbor", "other-target")], untouched_history,
        )
        self.assertTrue(all(attempt[0] == "target" for attempt in self.attempts))

    async def test_shutdown_runner_cancellation_keeps_prepared_head_and_fifo(self):
        entered = asyncio.Event()

        async def pending_send(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        head = (await self.accept("target", "first"))["delivery_id"]
        second = (await self.accept("target", "second"))["delivery_id"]
        with patch.object(self, "send_message_delivery", pending_send):
            message_deliveries.ensure_target_runner("target", manager=self)
            runner = message_deliveries._target_runner_tasks["target"]
            await asyncio.wait_for(entered.wait(), 3)
            original = self.row(head)
            message_deliveries.pause_delivery_runners(True)
            runner.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await runner
        self.assertEqual(self.row(head), original)
        self.assertEqual(self.row(second)["state"], "QUEUED")
        message_deliveries.pause_delivery_runners(False)
        self.assertEqual(await self.recover(), 0)
        self.assert_drained("target", [head, second], original)

    async def test_shutdown_after_dispatch_never_replays_even_when_ack_is_missing(self):
        from app.antigravity_acp import AcpShutdown

        async def shutdown_after_dispatch(target, message, *, delivery, **kwargs):
            await delivery.before_submit()
            raise AcpShutdown("server shutdown")

        key = (await self.accept("target", "in flight"))["delivery_id"]
        with patch.object(self, "send_message_delivery", shutdown_after_dispatch):
            with self.assertRaises(AcpShutdown):
                await message_deliveries.run_message_delivery(key, manager=self)
        self.assertEqual(self.row(key)["state"], "DELIVERY_UNKNOWN")
        self.assertEqual(await self.recover(), 1)
        self.assertEqual(self.row(key)["state"], "DELIVERY_UNKNOWN_ORPHANED")
        self.assertEqual(await self.recover(), 0)
        self.assertEqual(self.attempts, [])

    async def test_ordinary_orphan_policy_keeps_uncertain_payloads_out_of_the_drain(self):
        ambiguous = await self.dispatching_head("target", "provider response lost")
        message_deliveries.mark_message_delivery_unknown(ambiguous, TimeoutError("response lost"))
        in_flight = await self.dispatching_head("target", "in flight during teardown")
        self.persist(in_flight, json.dumps(SETTLING_ERROR), state="DISPATCHING")
        follower = await self.accept("target", "follower")
        old_history = self.history("target")

        self.assertEqual(await self.recover(), 2)

        for delivery_id in (ambiguous, in_flight):
            row = self.row(delivery_id)
            self.assertEqual(row["state"], "DELIVERY_UNKNOWN_ORPHANED")
            error = json.loads(row["error_json"])
            self.assertEqual(error["code"], "DELIVERY_OUTCOME_UNKNOWN")
            self.assertIs(error["outcome_unknown"], True)
            self.assertIs(error["retryable"], False)
        row = self.row(follower["delivery_id"])
        self.assertEqual(row["state"], "SUBMITTED")
        self.assertEqual([attempt[1] for attempt in self.attempts], [follower["delivery_id"]])
        self.assertEqual(self.history("target"), [
            *old_history, (row["user_log_id"], row["rendered_message"]),
        ])

    async def test_malformed_and_nonmatching_records_remain_orphaned(self):
        minimal_json = json.dumps(SETTLING_ERROR)
        records = {
            "invalid JSON": "{",
            "deep JSON": "[" * 1500 + "null" + "]" * 1500,
            "non-object": json.dumps([SETTLING_ERROR]),
            "invalid details": json.dumps({**SETTLING_ERROR, "details": "DeliveryDeferred"}),
            "wrong phase": json.dumps({
                **SETTLING_ERROR, "details": {**SETTLING_ERROR["details"], "phase": "PREPARING"},
            }),
            "wrong exception": json.dumps({
                **SETTLING_ERROR,
                "details": {**SETTLING_ERROR["details"], "exception_type": "RuntimeError"},
            }),
            "wrong code": json.dumps({**SETTLING_ERROR, "code": "DIFFERENT_ERROR"}),
            "wrong message": json.dumps({
                **SETTLING_ERROR, "message": SETTLING_ERROR["message"] + " (wrapped error)",
            }),
            "extra key": json.dumps({**SETTLING_ERROR, "unexpected": True}),
            "extra details key": json.dumps({
                **SETTLING_ERROR, "details": {**SETTLING_ERROR["details"], "ambiguous": True},
            }),
            "only retryable flag": json.dumps({**SETTLING_ERROR, "retryable": False}),
            "only outcome flag": json.dumps({**SETTLING_ERROR, "outcome_unknown": True}),
            "contradictory retryable flag": json.dumps({**HISTORICAL_ERROR, "retryable": True}),
            "contradictory outcome flag": json.dumps({**HISTORICAL_ERROR, "outcome_unknown": False}),
            "numeric flags": json.dumps({**HISTORICAL_ERROR, "retryable": 0, "outcome_unknown": 1}),
            "duplicate code": '{"code": "DIFFERENT_ERROR", ' + minimal_json[1:],
            "duplicate nested phase": minimal_json.replace(
                '"details": {', '"details": {"phase": "PREPARING", ', 1,
            ),
        }
        ids = {}
        for label, raw in records.items():
            delivery_id = await self.dispatching_head("target", label)
            self.persist(delivery_id, raw)
            ids[label] = delivery_id
        valid = await self.deferred_queue("neighbor", HISTORICAL_ERROR, "valid head")
        valid_original = self.row(valid[0])
        old_history = self.history("target")

        settled = await self.recover()

        for label, delivery_id in ids.items():
            with self.subTest(label=label):
                self.assertEqual(self.row(delivery_id)["state"], "DELIVERY_UNKNOWN_ORPHANED")
        self.assertEqual(self.history("target"), old_history)
        self.assertTrue(all(attempt[0] == "neighbor" for attempt in self.attempts))
        self.assert_drained("neighbor", valid, valid_original)
        self.assertEqual(settled, len(records))

    async def test_provider_reference_and_submitted_receipt_prevent_replay(self):
        referenced = await self.dispatching_head("target", "uncertain with reference")
        self.persist(referenced, json.dumps(SETTLING_ERROR), provider_ref="existing-turn")
        submitted = await self.dispatching_head("target", "already submitted")
        self.persist(submitted, json.dumps(SETTLING_ERROR), state="SUBMITTED")
        submitted_before = self.row(submitted)
        history_before = self.history("target")

        self.assertEqual(await self.recover(target_session_id="target"), 1)
        self.assertEqual(await self.recover(target_session_id="target"), 0)

        self.assertEqual(self.row(referenced)["state"], "DELIVERY_UNKNOWN_ORPHANED")
        self.assertEqual(self.row(referenced)["provider_ref"], "existing-turn")
        self.assertEqual(self.row(submitted), submitted_before)
        self.assertEqual(self.attempts, [])
        self.assertEqual(self.history("target"), history_before)
