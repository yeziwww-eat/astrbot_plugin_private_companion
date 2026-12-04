import unittest
from unittest.mock import AsyncMock, patch
import test_dsh_service as fixtures
from test_dsh_service import OWNER_UMO, turn_end


class PollAvailabilityTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.DshServiceTests.setUp
    asyncTearDown = fixtures.DshServiceTests.asyncTearDown

    async def test_archived_binding_skips_reads_logs_once_and_recovers(self):
        self.client.state = {"status": "blocked", "sourceState": {
            "availability": "archived", "reason": "archived_in_dsh"}}
        with patch("astrbot_host.dsh.service.logger.info") as log:
            await self.service._poll(OWNER_UMO, self.session)
            await self.service._poll(OWNER_UMO, self.session)
            self.assertEqual(log.call_count, 1)
            self.assertEqual(log.call_args.args[-1], "archived_in_dsh")
            self.assertEqual([method for method, _ in self.client.calls],
                             ["session.getState", "session.getState"])
            self.assertEqual(len(self.service.store.bindings()), 1)
            self.assertIsNone(self.service.store.observation(OWNER_UMO,
                self.session["externalSessionId"], "last_end"))
            self.client.state = {"status": "idle", "sourceState": {"availability": "available"}}
            self.client.items = [turn_end("baseline")]
            await self.service._poll(OWNER_UMO, self.session)
            self.assertEqual(log.call_count, 2)
        self.assertIn("session.getSnapshot", [method for method, _ in self.client.calls])
        self.assertIn("session.getNotices", [method for method, _ in self.client.calls])
        self.assertEqual(self.service.store.pending_reports(), [])
        self.client.items = [turn_end("new-turn")]
        await self.service._poll(OWNER_UMO, self.session)
        self.assertEqual(len(self.service.store.pending_reports()), 1)

    async def test_missing_and_unavailable_sources_are_isolated(self):
        for availability in ["missing", "unavailable"]:
            self.client.calls.clear()
            self.client.state = {"status": "blocked", "sourceState": {
                "availability": availability, "reason": "private upstream text"}}
            await self.service._poll(OWNER_UMO, self.session)
            source = self.service.store.observation(OWNER_UMO,
                self.session["externalSessionId"], "poll_source")
            self.assertEqual(source, {"available": False, "reason": "unavailable"})
            self.assertEqual([method for method, _ in self.client.calls], ["session.getState"])

    async def test_unavailable_binding_defers_pending_report_without_model_or_send(self):
        sid = self.session["externalSessionId"]
        self.service.store.observe(OWNER_UMO, sid, "poll_source", {"available": False})
        report = {"id": "pending", "owner": OWNER_UMO, "payload": {"kind": "turn_ended"}}
        self.service.store.enqueue("pending", OWNER_UMO, sid, report["payload"])
        with patch("astrbot_host.dsh.reply.deliver_report", AsyncMock()) as deliver:
            await self.service._deliver_pending(self.session, report)
            deliver.assert_not_called()
            self.assertEqual(len(self.service.store.pending_reports()), 1)
            self.service.store.observe(OWNER_UMO, sid, "poll_source", {"available": True})
            await self.service._deliver_pending(self.session, report)
            deliver.assert_awaited_once()
