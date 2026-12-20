"""模型名 `@挡位` 后缀的离线测试。

不连真号池：把 gateway.http 换成假客户端，直接检查真正发往上游的请求体。
跑法： .venv\\Scripts\\python.exe tools\\test_effort_suffix.py
"""
import asyncio
import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from starlette.requests import Request  # noqa: E402

from core import gateway  # noqa: E402

ROW = {"id": 1, "name": "test-key", "enabled": True}


class FakeResponse:
    status_code = 200
    headers = {"content-type": "application/json"}

    async def aiter_bytes(self):
        yield b"{}"

    async def aread(self):
        return b"{}"

    async def aclose(self):
        return None


class FakeClient:
    def __init__(self):
        self.captured = []

    def build_request(self, method, url, headers=None, content=None):
        self.captured.append((method, url, content))
        return {"method": method, "url": url, "content": content}

    async def send(self, req, stream=True):
        return FakeResponse()


class FakeFallback:
    at = 0.0
    wake = SimpleNamespace(set=lambda: None)

    async def decide(self, cfg, row, model, path, force=False):
        return {"reason": "", "mode": "", "actual": model, "account": "", "file": ""}


def make_request(path, body):
    payload = json.dumps(body).encode()

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    app = SimpleNamespace(state=SimpleNamespace(plus_fallback=FakeFallback()))
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/" + path,
        "raw_path": ("/" + path).encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"content-type", b"application/json"),
                    (b"authorization", b"Bearer qk-test")],
        "client": ("127.0.0.1", 51234),
        "server": ("127.0.0.1", 8327),
        "app": app,
    }
    return Request(scope, receive=receive)


async def run_case(path, body, allowed=True):
    client = FakeClient()
    gateway.http = lambda: client
    gateway.keys.find_by_secret = lambda secret: dict(ROW)
    checked = []

    def _allowed(row, model):
        checked.append(model)
        return allowed

    gateway.keys.allowed = _allowed
    logged = []
    gateway.keys.log = lambda *a, **k: logged.append((a, k))
    resp = await gateway._forward(path, make_request(path, body))
    return SimpleNamespace(
        resp=resp,
        sent=json.loads(client.captured[-1][2]) if client.captured else None,
        url=client.captured[-1][1] if client.captured else "",
        note=str(logged[-1][0][6]) if logged and len(logged[-1][0]) > 6 else "",
        checked=checked,
    )


async def main():
    fails = []

    def check(name, cond, detail=""):
        print(("OK   " if cond else "FAIL ") + name + ("" if cond else " -> " + str(detail)))
        if not cond:
            fails.append(name)

    # 1) chat + @high：拆名、注入 reasoning_effort、日志记账
    r = await run_case("v1/chat/completions",
                       {"model": "plus-gpt-6.2-sol@high",
                        "messages": [{"role": "user", "content": "hi"}]})
    check("chat/@high 返回 200", r.resp.status_code == 200, r.resp.status_code)
    check("chat/@high 上游模型去掉后缀", r.sent and r.sent.get("model") == "plus-gpt-6.2-sol", r.sent)
    check("chat/@high 注入 reasoning_effort", r.sent and r.sent.get("reasoning_effort") == "high", r.sent)
    check("chat/@high 请求体不残留 @", r.sent and "@" not in json.dumps(r.sent), r.sent)
    check("chat/@high 白名单按基础名校验", r.checked == ["plus-gpt-6.2-sol"], r.checked)
    check("chat/@high 日志记 effort=high", "effort=high" in r.note, r.note)

    # 2) chat 无后缀：请求体原样不动
    r = await run_case("v1/chat/completions",
                       {"model": "plus-gpt-6.2-sol",
                        "messages": [{"role": "user", "content": "hi"}]})
    check("chat/无后缀 返回 200", r.resp.status_code == 200, r.resp.status_code)
    check("chat/无后缀 不注入挡位", r.sent and "reasoning_effort" not in r.sent, r.sent)
    check("chat/无后缀 无 effort 日志", "effort=" not in r.note, r.note)

    # 3) 未授权模型带后缀：按基础名判权后仍 403
    r = await run_case("v1/chat/completions",
                       {"model": "xxx@high", "messages": [{"role": "user", "content": "hi"}]},
                       allowed=False)
    body = json.loads(r.resp.body)
    check("未授权 xxx@high 返回 403", r.resp.status_code == 403, r.resp.status_code)
    check("未授权报 model_not_allowed", (body.get("error") or {}).get("code") == "model_not_allowed", body)
    check("未授权不发上游", r.sent is None, r.sent)

    # 4) responses + @medium：写进 reasoning.effort
    r = await run_case("v1/responses", {"model": "plus-gpt-6.2-sol@medium", "input": "hi"})
    check("responses/@medium 注入 reasoning.effort",
          r.sent and (r.sent.get("reasoning") or {}).get("effort") == "medium", r.sent)
    check("responses/@medium 日志 effort=medium", "effort=medium" in r.note, r.note)

    # 5) 请求体里的显式挡位优先于后缀
    r = await run_case("v1/chat/completions",
                       {"model": "plus-gpt-6.2-sol@high", "messages": [],
                        "reasoning_effort": "low"})
    check("显式 low 不被 @high 覆盖", r.sent and r.sent.get("reasoning_effort") == "low", r.sent)
    check("显式挡位日志记 low", "effort=low" in r.note, r.note)

    # 6) 非法后缀：整体不拆，按原样走鉴权
    r = await run_case("v1/chat/completions",
                       {"model": "plus-gpt-6.2-sol@bogus", "messages": []}, allowed=False)
    check("非法后缀不拆（原样 403）", r.resp.status_code == 403, r.resp.status_code)
    check("非法后缀白名单收到原名", r.checked == ["plus-gpt-6.2-sol@bogus"], r.checked)

    # 7) 大小写归一化
    r = await run_case("v1/chat/completions",
                       {"model": "plus-gpt-6.2-sol@XHIGH", "messages": []})
    check("大写挡位归一化", r.sent and r.sent.get("reasoning_effort") == "xhigh", r.sent)

    # 7b) 最高档 @max：chat 与 responses 都要透传
    r = await run_case("v1/chat/completions",
                       {"model": "plus-gpt-6.2-sol@max", "messages": []})
    check("chat/@max 上游模型去后缀", r.sent and r.sent.get("model") == "plus-gpt-6.2-sol", r.sent)
    check("chat/@max 注入 reasoning_effort=max", r.sent and r.sent.get("reasoning_effort") == "max", r.sent)
    check("chat/@max 日志 effort=max", "effort=max" in r.note, r.note)
    r = await run_case("v1/responses", {"model": "plus-gpt-6.2-sol@max", "input": "hi"})
    check("responses/@max 注入 reasoning.effort=max",
          r.sent and (r.sent.get("reasoning") or {}).get("effort") == "max", r.sent)
    check("responses/@max 日志 effort=max", "effort=max" in r.note, r.note)

    # 8) 非生成入口不受影响（messages 有自己的路由名映射，不参与 @挡位 拆分）
    r = await run_case("v1/messages", {"model": "plus-gpt-6.2-sol@high", "messages": []},
                       allowed=False)
    check("/v1/messages 不拆后缀", r.checked == ["plus-gpt-6.2-sol@high"], r.checked)

    print()
    if fails:
        print("失败", len(fails), "项:", fails)
        raise SystemExit(1)
    print("全部通过")


asyncio.run(main())
