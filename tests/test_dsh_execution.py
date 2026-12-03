import json
import unittest
import urllib.error
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch
from astrbot_host.dsh.execution import classify_execution, fetch_goal, goal_url, read_execution
from astrbot_host.dsh.report_gate import prepare_end_report
import test_dsh_service as fixtures
from test_dsh_service import OWNER_UMO, turn_end
import test_dsh_report_gate as gate_fixtures


def goal(phase="active", activation="armed"):
    return {"known": True, "present": True, "id": "goal-one", "revision": 1,
            "phase": phase, "activation": activation}


class ExecutionRules(unittest.IsolatedAsyncioTestCase):
    def test_idle_does_not_mean_stopped(self):
        self.assertEqual(classify_execution("idle", goal())["state"], "auto_continue")
        self.assertEqual(classify_execution("idle", {"known": False})["state"], "unknown")
        for value in [goal("paused", "disarmed"), goal("blocked", "disarmed"),
                      goal("complete", "disarmed"), goal("active", "disarmed"),
                      {"known": True, "present": False}]:
            self.assertEqual(classify_execution("idle", value)["state"], "stopped")
            self.assertEqual(classify_execution("running", value)["state"], "running")
        self.assertEqual(classify_execution("waiting_approval", goal("paused", "disarmed"))["state"], "waiting_input")

    def test_goal_endpoint_is_fixed_local_read_only(self):
        self.assertEqual(goal_url("http://127.0.0.1:14012/"), "http://127.0.0.1:14012/api/goals/get")
        for url in ["http://example.com", "http://192.168.1.5", "http://user:pass@127.0.0.1",
                    "http://127.0.0.1/other", "http://127.0.0.1?token=test", "file:///tmp"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                goal_url(url)

    def test_read_envelope_and_minimal_projection(self):
        requests = []
        def open_request(request, timeout):
            body = json.loads(request.data)
            requests.append((request.full_url, request.method, body))
            value = {**goal("paused", "disarmed"), "objective": "private task text"}
            document = {"rpcId": body["rpcId"], "result": {"ok": True, "value": value}}
            response = Mock()
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            response.read.return_value = json.dumps(document).encode()
            return response
        with patch("astrbot_host.dsh.execution.urllib.request.build_opener",
                   return_value=NS(open=open_request)):
            result = fetch_goal("http://127.0.0.1:14012", "task-one")
        self.assertEqual(result["phase"], "paused")
        self.assertNotIn("objective", result)
        _, method, body = requests[0]
        self.assertEqual(method, "POST")
        self.assertEqual(body["method"], "goals/get")
        self.assertEqual(body["payload"], {"args": {"agentId": "task-one"}})

    def test_browser_denial_is_unknown_without_retry_or_toggle(self):
        error = urllib.error.HTTPError("http://127.0.0.1", 403, "disabled", None, None)
        open_mock = Mock(side_effect=error)
        with patch("astrbot_host.dsh.execution.urllib.request.build_opener", return_value=NS(open=open_mock)):
            self.assertEqual(fetch_goal("http://127.0.0.1:14012", "task")["reason"], "browser_access_denied")
        self.assertEqual(open_mock.call_count, 1)

    async def test_unconfigured_and_failed_reads_do_not_guess(self):
        client = NS(request=AsyncMock())
        self.assertEqual((await read_execution(client, {}, {}))["state"], "unknown")
        client.request.assert_not_called()
        client.request.side_effect = TimeoutError
        result = await read_execution(client, {"sessionId": "s", "externalSessionId": "task"},
                                      {"goal_read_url": "http://127.0.0.1:14012"})
        self.assertEqual(result["state"], "unknown")

    async def test_resume_during_goal_read_takes_precedence(self):
        client = NS(request=AsyncMock(side_effect=[{"status": "idle"}, {"status": "running"}]))
        session = {"sessionId": "native-task", "externalSessionId": "task"}
        with patch("astrbot_host.dsh.execution.fetch_goal", return_value=goal("paused", "disarmed")):
            result = await read_execution(client, session, {"goal_read_url": "http://127.0.0.1:14012"})
        self.assertEqual(result["state"], "running")
        self.assertEqual(client.request.await_count, 2)


class StopGate(unittest.IsolatedAsyncioTestCase):
    setUp = gate_fixtures.ReportGateTests.setUp
    tearDown = gate_fixtures.ReportGateTests.tearDown
    report = gate_fixtures.ReportGateTests.report

    async def test_stopped_notifies_without_claiming_completion(self):
        report = self.report("stop")
        with patch("astrbot_host.dsh.execution.read_execution", AsyncMock(return_value=classify_execution("idle", goal("paused", "disarmed")))), patch("astrbot_host.dsh.report_gate.judge_completion", AsyncMock(return_value={"notify": False, "completion": "partial"})):
            material, ids = await prepare_end_report(self.service, self.session, report)
        self.assertEqual(material["completion_assessment"]["completion"], "partial")
        self.assertEqual(material["completion_assessment"]["notification"], "execution_stopped")
        self.assertEqual(material["execution"]["reason"], "goal_paused")

    async def test_auto_continue_and_unknown_still_honor_denial(self):
        for state in [classify_execution("idle", goal()), classify_execution("idle", {"known": False})]:
            report = self.report("end-" + state["state"])
            with patch("astrbot_host.dsh.execution.read_execution", AsyncMock(return_value=state)), patch("astrbot_host.dsh.report_gate.judge_completion", AsyncMock(return_value={"notify": False})):
                self.assertIsNone(await prepare_end_report(self.service, self.session, report))


class StopPolling(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.DshServiceTests.setUp
    asyncTearDown = fixtures.DshServiceTests.asyncTearDown

    async def test_pause_after_denied_end_requeues_once_without_new_turn(self):
        self.client.items = [turn_end("same-end")]
        self.service.options["goal_read_url"] = "http://127.0.0.1:14012"
        auto = classify_execution("idle", goal())
        stopped = classify_execution("idle", goal("paused", "disarmed"))
        with patch("astrbot_host.dsh.execution.read_execution", AsyncMock(return_value=auto)):
            await self.service._poll(OWNER_UMO, self.session)
        self.client.items = [turn_end("new-end")]
        with patch("astrbot_host.dsh.execution.read_execution", AsyncMock(return_value=auto)):
            await self.service._poll(OWNER_UMO, self.session)
        report = self.service.store.pending_reports()[0]
        self.service.store.report_state(report["id"], "suppressed")
        with patch("astrbot_host.dsh.execution.read_execution", AsyncMock(return_value=stopped)):
            await self.service._poll(OWNER_UMO, self.session)
            self.assertEqual(len(self.service.store.pending_reports()), 1)
            self.service.store.report_state(report["id"], "suppressed")
            await self.service._poll(OWNER_UMO, self.session)
            self.assertEqual(self.service.store.pending_reports(), [])
        self.service.store.report_state(report["id"], "unknown")
        self.assertFalse(self.service.store.requeue_suppressed(report["id"]))
        self.service.store.report_state(report["id"], "sent")
        self.assertFalse(self.service.store.requeue_suppressed(report["id"]))

    async def test_error_end_keeps_urgent_routing_when_goal_stops(self):
        auto = classify_execution("idle", goal())
        stopped = classify_execution("error", goal("blocked", "disarmed"))
        self.client.items = [turn_end("before-error")]
        with patch("astrbot_host.dsh.execution.read_execution", AsyncMock(return_value=auto)):
            await self.service._poll(OWNER_UMO, self.session)
        failed = turn_end("failed-end", status="error")
        failed["content"]["reason"]["kind"] = "error"
        self.client.items = [failed]
        with patch("astrbot_host.dsh.execution.read_execution", AsyncMock(return_value=stopped)):
            await self.service._poll(OWNER_UMO, self.session)
        self.assertEqual(self.service.store.pending_reports()[0]["payload"]["kind"], "error")
