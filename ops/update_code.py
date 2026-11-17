#!/usr/bin/env python3
# 本机部署入口；不把独立口令放进参数或输出。没有此框架的旧实例明确报错，不绕过。
import argparse
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def main():
    p = argparse.ArgumentParser(description="一次性代码引导：prepare/apply/rollback；正式源码必须先完整更新")
    p.add_argument("action", choices=["status", "inspect", "prepare", "apply", "rollback", "acknowledge"])
    p.add_argument("patch", nargs="?")
    p.add_argument("--digest")
    p.add_argument("--reason", default="", help="仅 acknowledge：旧进程异常记录的人工核对结果")
    p.add_argument("--module")
    p.add_argument("--function")
    p.add_argument("--port", required=True, type=int)
    p.add_argument("--data")
    p.add_argument("--wait", action="store_true", help="最多等待60秒，不重复提交")
    a = p.parse_args()
    if a.action in ("prepare", "apply", "rollback", "acknowledge") and (not a.patch or not a.digest):
        p.error("变更操作必须给补丁编号和 --digest 清单摘要")
    if a.action == "inspect" and (not a.module or not a.function):
        p.error("inspect 必须给 --module 和 --function")
    if a.data or os.environ.get("CC_VIEWER_DATA"):
        data = Path(a.data or os.environ["CC_VIEWER_DATA"]).expanduser()
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from core.instance import DATA
        data = DATA
    try:
        token = (data / f".code_update_token.{a.port}").read_text().strip()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        def call(path="", body=None):
            req = urllib.request.Request(f"http://127.0.0.1:{a.port}/api/admin/code-updates" + path,
                data=json.dumps(body).encode() if body is not None else None,
                headers={"X-Code-Update-Token": token, "Content-Type": "application/json"})
            with opener.open(req, timeout=8) as r:
                return json.load(r)
        if a.action == "status":
            result = call()
        elif a.action == "inspect":
            result = call("/function?" + urllib.parse.urlencode({"module": a.module, "name": a.function}))
        else:
            result = call("/" + a.action, {"patch": a.patch, "digest": a.digest, "reason": a.reason})
            job_id = result["id"]
            end = time.monotonic() + 60
            while a.wait and result.get("state") == "running" and time.monotonic() < end:
                time.sleep(.25)
                result = call().get("job") or {}
                if result.get("id") != job_id:
                    raise RuntimeError("另一操作已开始，请按补丁编号查看持久化结果，未重复执行")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result.get("state") == "failed" or result.get("result", {}).get("state") in ("rollback_failed", "prepare_failed"):
            return 1
        if a.action == "apply" and result.get("result", {}).get("state") == "rolled_back":
            return 1
        return 2 if result.get("state") == "running" else 0
    except (OSError, ValueError, RuntimeError) as exc:
        print("代码更新未完成：" + str(exc) + "；旧实例没有入口时须按批准的流程安装框架，不会借配置接口执行。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
