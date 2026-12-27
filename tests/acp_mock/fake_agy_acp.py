#!/usr/bin/python3
"""Credential-free ACP v1 peer. Only this executable is allowed by offline runner."""
import asyncio
import json
import os
from pathlib import Path
import sys
import time

_prefix = ["acp", "--disable-telemetry"]
_suffix = ["--gemini-dir", str(Path(os.environ["HOME"]) / ".gemini"), "--app-data-dir", "antigravity-acp"]
assert sys.argv[1:] in ([*_prefix, *_suffix], [*_prefix, "--dangerously-skip-permissions", *_suffix]), sys.argv[1:]
TRACE = Path(os.environ["AGY_MOCK_TRACE"])
MODE = os.environ.get("AGY_MOCK_MODE", "normal")
HOME = Path(os.environ["HOME"])
assert not list(HOME.rglob("*token*")), "fake profile must contain no credentials"
active = set()
cancel = {}
costs = {}
client_requests = {}
permission_serial = 0
current_models = {}
current_thoughts = {}


def trace(method, **extra):
    with TRACE.open("a") as f:
        f.write(json.dumps({"pid": os.getpid(), "method": method, "time": time.monotonic(), **extra}) + "\n")


def emit(value):
    print(json.dumps({"jsonrpc": "2.0", **value}), flush=True)


def result(request, value):
    emit({"id": request["id"], "result": value})


def update(sid, update_kind, **extra):
    emit({"method": "session/update", "params": {
        "sessionId": sid, "update": {"sessionUpdate": update_kind, **extra}}})


def models(sid):
    if MODE == "g1-fixed":
        return {"sessionId":sid,"models":{"currentModelId":"gemini-pro-orchestrator-g1-pro",
            "availableModels":[{"modelId":"gemini-pro-orchestrator-g1-pro","name":"G1 Pro"}]}}
    if MODE.startswith("split-"):
        family = current_models.get(sid,"gemini-4-argon")
        thought = current_thoughts.get(sid,"low" if family=="gemini-4-argon" else "high")
        levels = ["low"] if family=="gemini-4-argon" else ["low","medium","high"]
        if MODE=="split-no-level":levels=["high"]
        options=[{"id":"model","category":"model","type":"select","currentValue":family,
            "options":[{"value":m,"name":m} for m in ("gemini-4-argon","gemini-4-hydrogen","gpt-oss-120b-medium")]}]
        if family!="gpt-oss-120b-medium" and MODE!="split-no-selector":
            options.append({"id":"thought_level","category":"thought_level","type":"select","currentValue":thought,
                "options":[{"value":level,"name":level} for level in levels]})
        value={"sessionId":sid,"configOptions":options}
        if MODE in {"split-legacy","split-conflict","split-new-only-conflict"} and (MODE!="split-new-only-conflict" or sid not in current_models):
            ids=["gemini-4-argon-low","gemini-4-hydrogen-high","gpt-oss-120b-medium"]
            if MODE not in {"split-conflict","split-new-only-conflict"}:ids.append("gemini-4-hydrogen-medium")
            value["models"]={"currentModelId":family+"-"+thought,"availableModels":[{"modelId":m} for m in ids]}
        return value
    if MODE == "only-argon":
        return {"sessionId":sid,"models":{"currentModelId":"gemini-4-argon-medium",
            "availableModels":[{"modelId":"gemini-4-argon-medium","name":"Argon"}]}}
    if MODE.startswith("config-"):
        return {"sessionId": sid, "configOptions": [{"id": "choose-model", "category": "model",
            "name": "Model", "type": "select", "currentValue": current_models.get(sid, "gemini-4-argon-medium" if MODE != "config-options" else "gemini-4-carbon-medium"),
            "options": [{"group": "Gemini", "options": [
                {"value": m, "name": m} for m in ("gemini-4-carbon-medium", "gemini-4-argon-medium")]}]}]}
    if MODE=="effort-variants":
        return {"sessionId":sid,"models":{"currentModelId":"gemini-4-carbon-medium","availableModels":[{"modelId":m,"name":m} for m in ("gemini-4-carbon-medium","gemini-4-carbon-high")]}}
    return {"sessionId": sid, "models": {"currentModelId": "gemini-4-carbon-medium",
        "availableModels": [{"modelId": m, "name": m} for m in
                            ("gemini-4-carbon-medium", "gemini-4-argon-medium")]}}


async def prompt(request):
    p = request["params"]
    sid = p["sessionId"]
    text = p["prompt"][-1]["text"]
    max_active = int(os.environ.get("AGY_MOCK_MAX_ACTIVE", "3"))
    assert sid not in active, "same session overlapped itself"
    assert not max_active or len(active) < max_active, f"profile-wide concurrency exceeded {max_active}"
    active.add(sid)
    cancel[sid] = asyncio.Event()
    trace("prompt_start", session=sid, text=text, active_count=len(active),
          role=p["prompt"][0]["text"] if len(p["prompt"]) > 1 else "")
    if text.endswith("STEER_VOICE_BLOCK"):
        await cancel[sid].wait()
        await asyncio.sleep(.03)
        active.discard(sid)
        trace("prompt_end", session=sid)
        result(request, {"stopReason": "cancelled"})
        return
    if text == "STEER_SILENT":
        update(sid, "user_message_chunk", content={"type": "text", "text": text})
        await asyncio.Event().wait()
    if text == "STEER_ACTIVITY_PAUSE":
        update(sid, "agent_thought_chunk", content={"type": "text", "text": "synthetic progress"})
        await asyncio.sleep(.35)
        active.discard(sid)
        trace("prompt_end", session=sid)
        result(request, {"stopReason": "end_turn"})
        return
    if text.endswith("FG_LIVE_THOUGHT"):
        update(sid,"agent_thought_chunk",content={"type":"text","text":"live thought segment"})
        await cancel[sid].wait()
        result(request,{"stopReason":"cancelled"});active.discard(sid);trace("prompt_end",session=sid);return
    if text.endswith("FG_LATE_INPUT"):
        update(sid,"tool_call",toolCallId="late-args",name="run_command",status="in_progress",rawInput={})
        update(sid,"tool_call_update",toolCallId="late-args",rawInput={"CommandLine":"echo late synthetic"},rawOutput="A")
        update(sid,"tool_call_update",toolCallId="late-args",rawOutput="AB")
        update(sid,"tool_call_update",toolCallId="late-args",status="completed")
        result(request,{"stopReason":"end_turn"});active.discard(sid);trace("prompt_end",session=sid);return
    if text.endswith("FG_TRANSCRIPT"):
        update(sid,"agent_message_chunk",content={"type":"text","text":"before tool "})
        update(sid,"agent_thought_chunk",content={"type":"text","text":"checking"})
        update(sid,"tool_call",toolCallId="fg-command",name="run_command",title="Analyze: source",kind="execute",status="in_progress",rawInput={"CommandLine":"echo synthetic"})
        update(sid,"tool_call_update",toolCallId="fg-command",content=[{"type":"content","content":{"type":"text","text":"early output"}}])
        update(sid,"tool_call_update",toolCallId="fg-command",status="completed")
        for _ in range(2):update(sid,"tool_call_update",toolCallId="fg-command",status="completed",content=[{"type":"content","content":{"type":"text","text":"late output"}}])
        update(sid,"tool_call",toolCallId="fg-mcp",name="call_mcp_tool",title="Read task",kind="read",status="failed",rawInput={"ServerName":"orchestra","ToolName":"task_get","Arguments":{"id":"synthetic"}},content=[{"type":"diff","path":"synthetic.txt","oldText":"a","newText":"b"},{"type":"content","content":{"type":"resource","resource":{"uri":"file:///synthetic","text":"resource preview"}}}])
        update(sid,"agent_message_chunk",content={"type":"text","text":"after "})
        update(sid,"agent_message_chunk",content={"type":"text","text":"tool"})
        update(sid,"usage_update",used=200,size=1000)
        result(request,{"stopReason":"end_turn"});active.discard(sid);trace("prompt_end",session=sid);return
    if "FG_PERMISSION" in text or text.endswith("FG_ALLOW_ALWAYS_ONLY") or text.endswith("FG_SPAWN_PERMISSION") or text.endswith("FG_QUESTION") or text.endswith("FG_NATIVE_EOF"):
        global permission_serial
        count=2 if text.endswith("FG_PERMISSION_TWO") else 1
        waiting=[]
        for i in range(count):
            permission_serial+=1;rid="native-"+str(permission_serial)
            future=asyncio.get_running_loop().create_future();client_requests[rid]=future;waiting.append(future)
            tool_id=("interaction_" if text.endswith("FG_QUESTION") else "native-tool-")+str(permission_serial)
            options=([{"optionId":"always-"+str(i),"kind":"allow_always","name":"Allow always"},{"optionId":"deny-"+str(i),"kind":"reject_once","name":"Deny"}]
                     if text.endswith("FG_ALLOW_ALWAYS_ONLY") else
                     [{"optionId":"allow-"+str(i),"kind":"allow_once","name":"Allow once"},{"optionId":"deny-"+str(i),"kind":"reject_once","name":"Deny"}])
            if text.endswith("FG_PERMISSION_BAD"):options[1]["optionId"]=options[0]["optionId"]
            method="unknown/native_request" if text.endswith("FG_PERMISSION_UNKNOWN") else "session/request_permission"
            tool={"toolCallId":tool_id,"title":"Synthetic choice "+str(i),"rawInput":{"command":"echo synthetic"}}
            if text.endswith("FG_SPAWN_PERMISSION"):
                tool.update(name="mcp__orchestra__spawn_worker",rawInput={"ServerName":"orchestra","ToolName":"spawn_worker",
                    "Arguments":{"name":"stand-calc-worker","model":"gpt-6-luna","role":"worker","repo_path":str(HOME.parent)}})
                if MODE=="spawn-flat-permission":
                    tool.update(name="mcp_orchestra_spawn_worker",rawInput=tool["rawInput"]["Arguments"])
            emit({"id":rid,"method":method,"params":{"sessionId":sid,"toolCall":tool,"options":options}})
            if text.endswith("FG_PERMISSION_DUPLICATE") or text.endswith("FG_PERMISSION_MUTATED"):
                emit({"id":rid,"method":method,"params":{"sessionId":sid,"toolCall":{"toolCallId":tool_id,"title":"Synthetic choice "+str(i),"rawInput":{"command":"changed" if text.endswith("FG_PERMISSION_MUTATED") else "echo synthetic"}},"options":options}})
            update(sid,"agent_thought_chunk",content={"type":"text","text":"reader remains responsive"})
        if text.endswith("FG_NATIVE_EOF"):
            await asyncio.sleep(.05);os._exit(19)
        replies=await asyncio.gather(*waiting)
        trace("native_responses",session=sid,replies=replies)
        update(sid,"agent_message_chunk",content={"type":"text","text":"continued after native response"})
        result(request,{"stopReason":"end_turn"});active.discard(sid);trace("prompt_end",session=sid);return
    if text == "PERMISSION":
        future = asyncio.get_running_loop().create_future()
        client_requests["permission-request"] = future
        emit({"id":"permission-request", "method":"session/request_permission", "params":{
            "sessionId":sid, "toolCall":{"toolCallId":"restricted-tool", "title":"synthetic write"},
            "options":[{"optionId":"allow", "kind":"allow_once", "name":"Allow"}]}})
        reply = await future
        assert reply == {"outcome":{"outcome":"cancelled"}}
        trace("permission_denied", session=sid)
        result(request, {"stopReason":"cancelled"})
        active.discard(sid); trace("prompt_end", session=sid)
        return
    if text == "CONFIG":
        update(sid, "config_option_update", configOptions=[{"id":"choose-model", "category":"model",
            "type":"select", "currentValue":"gemini-4-argon-medium", "options":[
            {"value":"gemini-4-carbon-medium", "name":"Carbon"}, {"value":"gemini-4-argon-medium", "name":"Argon"}]}])
    if text == "MULTI":
        for chunk in ("hello ", "complete ", "reply"):
            update(sid, "agent_message_chunk", content={"type":"text", "text":chunk})
        result(request, {"stopReason":"end_turn"})
        active.discard(sid); trace("prompt_end", session=sid)
        return
    if text.endswith("HTTP_RPC_MODEL"):
        emit({"id":request["id"],"error":{"code":-32602,"message":"Synthetic model refused after prompt write"}})
        active.discard(sid); trace("prompt_end",session=sid); return
    if text == "WAVE38_CANCEL":
        update(sid, "agent_thought_chunk", content={"type": "text", "text": "a" * 24})
        await cancel[sid].wait()
        result(request, {"stopReason": "cancelled", "usage": {
            "input_tokens": 40, "output_tokens": 16, "cache_read_tokens": 20, "thinking_tokens": 11,
        }})
        active.discard(sid)
        trace("prompt_end", session=sid)
        return
    if text.startswith("WAVE38_USAGE_"):
        total = int(text.rsplit("_", 1)[-1])
        update(sid, "agent_thought_chunk", content={"type": "text", "text": "a" * 24})
        usage = {"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 50}
        if total >= 0:
            usage["thinking_tokens"] = total + 1
            update(sid, "usage_update", used=200, size=1000, usage=usage)
            terminal = {"reasoning_tokens": total}
        else:
            terminal = usage
        result(request, {"stopReason": "end_turn", "usage": terminal})
        active.discard(sid)
        trace("prompt_end", session=sid)
        return
    if text == "AUDIT_TOKENS":
        update(sid, "usage_update", used=200, size=1000, usage={
            "input_tokens":100, "output_tokens":20, "cache_read_tokens":50})
        result(request, {"stopReason":"end_turn"})
        active.discard(sid); trace("prompt_end",session=sid); return
    if text == "AUDIT_DUP_PERMISSION":
        rid = "audit-repeat-permission"
        params = {"sessionId":sid, "toolCall":{"toolCallId":"audit-tool","title":"Synthetic permission"},
                  "options":[{"optionId":"yes","kind":"allow_once","name":"Allow"}]}
        replies = []
        for _ in range(2):
            future = asyncio.get_running_loop().create_future()
            client_requests[rid] = future
            emit({"jsonrpc":"2.0","id":rid,"method":"session/request_permission","params":params})
            replies.append(await future)
        assert replies[0] == replies[1]
        result(request, {"stopReason":"end_turn"})
        active.discard(sid); trace("prompt_end",session=sid); return
    if text.startswith("RPC_") or text.startswith("BAN_"):
        ban = "This service has been disabled in this account for violation of Terms of Service. synthetic-secret-never-persist"
        payloads = {
            "BAN_ROOT": {"code":403, "message":ban},
            "BAN_NESTED": {"code":-32603, "message":"Internal error", "data":{"error":{"message":ban}}},
            "BAN_LIST": {"code":-32603, "data":{"errors":[{"message":ban}]}},
            "BAN_CAUSE": {"code":-32603, "data":{"cause":{"innerError":{"detail":ban}}}},
            "RPC_AUTH": {"code":-32000, "message":"Authentication required"},
            "RPC_QUOTA": {"code":429, "data":{"error":{"message":"Quota exhausted"}}},
            "RPC_MODEL": {"code":-32602, "message":"Invalid model"},
            "RPC_INTERNAL": {"code":-32603, "message":"Internal error", "data":{"response":ban}},
        }
        emit({"id":request["id"], "error":payloads[text]})
        active.discard(sid); trace("prompt_end", session=sid); return
    if MODE == "ack-error" and text.endswith("Acknowledge briefly."):
        active.discard(sid); trace("prompt_end", session=sid)
        emit({"id":request["id"], "error":{"code":-32603, "message":"Synthetic ACK refusal"}})
        return
    if text == "BAN":
        update(sid, "agent_message_chunk", content={"type":"text", "text":"partial before ban"})
        emit({"id": request["id"], "error":{"code":403,
            "message":"This service has been disabled in this account for violation of Terms of Service. synthetic-secret-never-persist"}})
        active.discard(sid); return
    if text == "DIE":
        os._exit(17)
    if text == "MALFORMED":
        print("not-json", flush=True)
        return
    if text in {"PARTIAL_ERROR", "PARTIAL_CANCEL", "RECOVERED", "COST", "COST_ERROR", "COST_CREDITS", "INVALID_CONTEXT"}:
        update(sid, "agent_message_chunk", content={"type": "text", "text": "partial-output"})
    if text == "COST_RESET":
        costs[sid] = 0.005
        update(sid, "usage_update", used=200, size=1000, cost={"amount":0.005,"currency":"USD"})
    if text.startswith("COST_INVALID_"):
        invalid = {"NULL":None,"BOOL":True,"NEGATIVE":-1,"TEXT":"not-a-cost"}[text.removeprefix("COST_INVALID_")]
        update(sid, "usage_update", used=200, size=1000, cost={"amount":invalid,"currency":"USD"})
    if text in {"COST", "COST_ERROR", "COST_CREDITS", "COST_BLOCK"}:
        costs[sid] = round(costs.get(sid, 0.0) + 0.01, 8)
        update(sid, "usage_update", used=200, size=1000,
               cost={"amount": costs[sid], "currency": "credits" if text == "COST_CREDITS" else "USD"})
    if text == "RECOVERED":
        update(sid, "tool_call", toolCallId="retry-tool", title="first attempt", status="in_progress")
        update(sid, "tool_call_update", toolCallId="retry-tool", title="transient tool failure", status="failed", content=[{"type":"content", "content":{"type":"text", "text":"synthetic failure details"}}], rawOutput={"exitCode":1})
        update(sid, "tool_call_update", toolCallId="retry-tool", title="retry succeeded", status="completed")
    if text == "PARTIAL_CANCEL":
        result(request, {"stopReason": "cancelled"})
        active.discard(sid)
        trace("prompt_end", session=sid)
        return
    if text in {"ERROR", "PARTIAL_ERROR", "COST_ERROR"} or MODE == "all-error":
        emit({"id": request["id"], "error": {"code": -32000,
            "message": "synthetic-secret-must-not-leak"}})
        active.discard(sid)
        return
    if text in {"WATCHDOG_ACTIVE", "WATCHDOG_OTHER_SESSION"}:
        observed_sid = sid if text == "WATCHDOG_ACTIVE" else "other-session"
        for index in range(10):
            update(observed_sid, "agent_thought_chunk", content={"type": "text", "text": str(index)})
            try:
                await asyncio.wait_for(cancel[sid].wait(), .055)
            except TimeoutError:
                continue
            result(request, {"stopReason": "cancelled"})
            active.discard(sid)
            return
        result(request, {"stopReason": "end_turn"})
        active.discard(sid)
        return
    if text in {"BLOCK", "IGNORE_CANCEL", "COST_BLOCK"} or text.endswith("HTTP_BLOCK"):
        if text == "IGNORE_CANCEL":
            await asyncio.Event().wait()
        else:
            await cancel[sid].wait()
        active.discard(sid)
        trace("prompt_end", session=sid)
        result(request, {"stopReason": "cancelled"})
    else:
        # Deliberately interleave an unrelated session update to prove routing.
        update("wrong-session", "agent_message_chunk", content={"type": "text", "text": "WRONG"})
        update(sid, "agent_thought_chunk", content={"type": "text", "text": "thinking:" + sid})
        update(sid, "tool_call", toolCallId="tool-1", name="mock-tool", title="mock-tool", status="in_progress")
        await asyncio.sleep(0.03)
        update(sid, "tool_call_update", toolCallId="tool-1", status="in_progress", content=[{"type":"content", "content":{"type":"text", "text":"tool progress"}}])
        update(sid, "tool_call_update", toolCallId="tool-1", title="mock-result", status="completed")
        if not (MODE == "ack-unknown" and text.endswith("Acknowledge briefly.")):
            update(sid, "usage_update", used=True if text == "INVALID_CONTEXT" else (700 if "INITIAL_CONTEXT" in text and not text.endswith("Acknowledge briefly.") else 200), size=1000)
        update(sid, "agent_message_chunk", content={"type": "text", "text": sid + ":" + text})
        active.discard(sid)
        trace("prompt_end", session=sid)
        result(request, {"stopReason": "end_turn"})


async def main():
    trace("spawn", home=str(HOME), argv=sys.argv[1:])
    tasks = []
    number = 0
    while line := await asyncio.to_thread(sys.stdin.readline):
        request = json.loads(line)
        if "method" not in request:
            future = client_requests.pop(request.get("id"), None)
            if future and not future.done():
                trace("native_reply",request_id=request.get("id"),result=request.get("result"))
                future.set_result(request.get("result"))
            continue
        method = request.get("method")
        trace(method, params=request.get("params", {}) if method != "session/prompt" else {})
        if method == "initialize":
            if MODE == "init-death":
                os._exit(18)
            result(request, {"protocolVersion": 2 if MODE=="wire-v2" else 1,
                "agentCapabilities": {"sessionCapabilities": {"resume": {}, **({"close": {}} if MODE == "close-support" else {})}} if MODE != "no-resume" else {},
                "authMethods": [{"id": "oauth-personal", "name": "Synthetic cached OAuth", **({"type":"oauth"} if MODE=="auth-oauth-type" else {})}]})
        elif method == "authenticate":
            if MODE == "auth-error":
                emit({"id": request["id"], "error": {"code": -32000, "message": "synthetic-auth-error"}})
            else:
                result(request, {})
        elif method in {"session/new", "session/resume"}:
            number += 1
            if MODE == "resume-refusal" and method == "session/resume":
                emit({"id": request["id"], "error": {"code": -32602, "message": "no checkpoint"}})
                continue
            sid = request["params"].get("sessionId", "mock-session-" + str(1 if MODE == "collision" else number))
            for server in request["params"].get("mcpServers", []):
                if "--require-active-acp-turn" in server.get("args", []):
                    directory = HOME / ".gemini" / "antigravity-acp" / "mcp" / server["name"]
                    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                    current = directory
                    while current != HOME and HOME in current.parents:
                        os.chmod(current, 0o700)
                        current = current.parent
                    schema_path = directory / "send_message.json"
                    fd = os.open(schema_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        json.dump({
                            "name": "send_message", "parameters": {"type": "object"},
                        }, handle)
                    os.chmod(schema_path, 0o600)
            result(request, models(sid))
        elif method in {"session/set_model", "session/set_config_option"}:
            sid = request["params"]["sessionId"]
            wanted = request["params"].get("value", request["params"].get("modelId"))
            if method == "session/set_config_option":
                if MODE.startswith("split-"):
                    if request["params"]["configId"]=="model":
                        current_models[sid]="gemini-4-argon" if MODE=="split-family-mismatch" else wanted
                        current_thoughts.pop(sid,None)
                    else:
                        current_thoughts[sid]="high" if MODE=="split-thought-mismatch" else wanted
                    result(request, {} if MODE=="split-empty-ack" else models(sid))
                elif MODE == "config-unknown":
                    result(request, {})
                else:
                    current_models[sid] = "gemini-4-argon-medium" if MODE == "config-mismatch" else wanted
                    result(request, models(sid))
            else:
                current_models[sid] = wanted
                result(request, {})
        elif method == "session/close":
            result(request, {})
        elif method == "session/prompt":
            tasks.append(asyncio.create_task(prompt(request)))
        elif method == "session/cancel":
            sid = request["params"]["sessionId"]
            if sid in cancel:
                cancel[sid].set()
        else:
            emit({"id": request.get("id"), "error": {"code": -32601, "message": "Unknown method"}})
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


asyncio.run(main())
