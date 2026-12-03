"""Official read-only goal state: distinguish idle gaps from stopped execution."""
import asyncio
import datetime
import ipaddress
import json
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def goal_url(base):
    parsed = urllib.parse.urlsplit(str(base or ""))
    if (parsed.scheme not in {"http", "https"} or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.path not in {"", "/"}):
        raise ValueError("invalid goal read URL")
    if not ipaddress.ip_address(parsed.hostname or "").is_loopback:
        raise ValueError("goal URL must be a literal loopback address")
    if parsed.port is not None and not 0 < parsed.port < 65536:
        raise ValueError("invalid goal read port")
    return str(base).rstrip("/") + "/api/goals/get"


def project_goal(value):
    if value is None:
        return {"known": True, "present": False}
    if not isinstance(value, dict):
        raise ValueError("invalid goal response")
    if (value.get("phase") not in {"active", "paused", "blocked", "complete"}
            or value.get("activation") not in {"armed", "disarmed"}
            or not isinstance(value.get("id"), str) or not 1 <= len(value["id"]) <= 128
            or type(value.get("revision")) is not int or value["revision"] < 1):
        raise ValueError("invalid goal state")
    return {"known": True, "present": True, **{k: value[k] for k in
            ("id", "revision", "phase", "activation")}}


def fetch_goal(base, sid):
    request_id = str(uuid4())
    body = {"type": "client-request", "rpcId": request_id, "method": "goals/get",
            "payload": {"args": {"agentId": sid}}}
    request = urllib.request.Request(goal_url(base), data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=4) as response:
            raw = response.read(16385)
            if len(raw) > 16384:
                raise ValueError("goal response too large")
            document = json.loads(raw)
        result = document.get("result")
        if document.get("rpcId") != request_id or not isinstance(result, dict):
            raise ValueError("uncorrelated goal response")
        if result.get("ok") is not True:
            return {"known": False, "reason": "native_goal_unavailable"}
        return project_goal(result.get("value"))
    except urllib.error.HTTPError as error:
        return {"known": False, "reason": "browser_access_denied" if error.code in {401, 403} else "native_goal_http_error"}


def classify_execution(status, goal):
    result = {"source": "dsh_native_goal_service", "session_status": status, "goal": goal,
              "state": "unknown", "observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    if status == "running":
        result.update(state="running", reason="turn_running")
    elif status in {"waiting_approval", "waiting_input"}:
        result.update(state="waiting_input", reason="native_notice")
    elif status in {"idle", "error", "interrupted"} and goal.get("known") is True:
        if goal.get("present") is False:
            result.update(state="stopped", reason="no_goal")
        elif goal.get("phase") == "active" and goal.get("activation") == "armed":
            result.update(state="auto_continue", reason="active_armed")
        else:
            reason = "goal_" + goal["phase"] if goal["phase"] != "active" else "goal_disarmed"
            result.update(state="stopped", reason=reason)
    return result


async def read_execution(client, session, options):
    """No commands, cold-agent resume, browser enabling or goal mutations."""
    base = options.get("goal_read_url")
    if not base:
        return classify_execution("unknown", {"known": False, "reason": "goal_read_not_configured"})
    try:
        state = await asyncio.wait_for(client.request("session.getState",
            {k: session[k] for k in ("sessionId", "externalSessionId")}), timeout=6)
        if state.get("status") in {"running", "waiting_approval", "waiting_input"}:
            return classify_execution(state["status"], {"known": False, "reason": "turn_not_idle"})
        goal = await asyncio.to_thread(fetch_goal, base, session["externalSessionId"])
        if goal.get("known") is True:
            # HTTP may take seconds. Recheck that the session did not resume
            # while reading its goal before declaring execution stopped.
            state = await asyncio.wait_for(client.request("session.getState",
                {k: session[k] for k in ("sessionId", "externalSessionId")}), timeout=6)
        return classify_execution(state.get("status", "unknown"), goal)
    except asyncio.CancelledError:
        raise
    except Exception:
        return classify_execution("unknown", {"known": False, "reason": "goal_read_failed"})
