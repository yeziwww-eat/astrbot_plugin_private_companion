"""Exercise the real delivery path when native execution resumes."""
import sys
import types
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import test_dsh_report_gate as fixtures
from astrbot_host.dsh.reply import deliver_report


class StopDeliveryRaces(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.ReportGateTests.setUp
    tearDown = fixtures.ReportGateTests.tearDown
    report = fixtures.ReportGateTests.report

    async def attempt_delivery(self, states):
        report = self.report("stop-race")
        self.service.context = NS()
        self.service.live_report_binding = Mock(return_value=self.session)
        self.service.check_binding = Mock()
        self.service._locks = {}
        event = NS(send=AsyncMock(), plain_result=Mock(), set_result=Mock())
        target = object()
        prepared = {"context": NS(key="role")}
        staging = NS(
            session=NS(runtime=object()),
            target_for_event=Mock(return_value=target),
            prepare_core_reply=AsyncMock(return_value=NS(failure=None, unwrap=lambda: prepared)),
            authorize_core_reply=AsyncMock(return_value=NS(failure=None)))
        self.service.plugin = NS(
            staging=staging,
            _core_reply_delivery_callbacks=Mock(return_value={}),
            _core_reply_owner_token=Mock(return_value=object()))
        modules = {}
        def module(name, **values):
            item = types.ModuleType(name)
            item.__dict__.update(values)
            modules[name] = item
        async def reset():
            pass
        async def steps(_limit):
            if False:
                yield None
        async def build_agent(**kwargs):
            return NS(reset_coro=reset(), provider_request=NS(),
                      agent_runner=NS(step_until_done=steps,
                                      get_final_llm_resp=lambda: NS(completion_text="已停在检查阶段")))
        build = AsyncMock(side_effect=build_agent)
        finish = Mock()
        module("astrbot.core.agent.tool", ToolSet=list)
        module("astrbot.core.astr_main_agent", MainAgentBuildConfig=lambda **kw: NS(**kw),
               _get_session_conv=AsyncMock(return_value=NS(history="")), build_main_agent=build)
        module("astrbot.core.provider.entities", ProviderRequest=NS)
        module("astrbot.core.message.message_event_result", ResultContentType=NS(LLM_RESULT="llm"))
        module("astrbot.core.pipeline.context", call_event_hook=AsyncMock(return_value=False))
        module("astrbot.core.star.star_handler", EventType=NS(OnLLMRequestEvent="request"))
        module("companion_v2.conversation.native_turns",
               end_inflight_turn=finish, has_inflight_turn=Mock(return_value=False))
        module("astrbot_host.core_reply", prepare_core_reply_event=Mock(),
               finish_core_reply_presence=Mock())
        module("astrbot_host.core_reply_segmentation", prepare_core_reply_segmentation=Mock())
        with patch.dict(sys.modules, modules), patch(
                "astrbot_host.dsh.execution.read_execution", AsyncMock(side_effect=states)), patch(
                "astrbot_host.dsh.report_gate.judge_completion",
                AsyncMock(return_value={"notify": False, "completion": "partial"})), patch(
                "astrbot_host.dsh.reply.make_event", Mock(return_value=event)):
            await deliver_report(self.service, self.session, report)
        event.send.assert_not_called()
        event.plain_result.assert_not_called()
        self.assertEqual(self.store.pending_reports(), [])
        state = self.store.db.execute("SELECT state FROM reports WHERE id=?", (report["id"],)).fetchone()[0]
        self.assertEqual(state, "suppressed")
        finish.assert_called_once()
        self.assertFalse(self.service._locks[("report", "role")].locked())
        return build

    async def test_resume_before_chat_avoids_chat_model(self):
        build = await self.attempt_delivery([{"state": "stopped"}, {"state": "auto_continue"}])
        build.assert_not_called()

    async def test_resume_during_chat_never_sends_stale_stop(self):
        build = await self.attempt_delivery([
            {"state": "stopped"}, {"state": "stopped"}, {"state": "running"}])
        build.assert_awaited_once()
