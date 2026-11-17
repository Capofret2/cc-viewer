#!/usr/bin/env python3
"""让正在跑的查看器重读 instance.json（加号、下号不用重启，见 instance.reload 和 server.reload_config）。
同步脚本装好配置以后调它；要以运行这个实例的系统用户跑（口令在数据目录里，只有它读得到）：

    python3 reload_config.py --port <端口> --data <数据目录>     # 数据目录和代码目录分开的实例，以运行它的系统用户跑（同步脚本最后会调）
    python3 reload_config.py --port <端口>                         # 不另设数据目录的实例（照 core/instance.py 的规矩认）

只用标准库。打印认下了什么、没认的（要重启才生效的）有哪些。退出码：0 全认下了；2 有没认的；1 没重读成（配置有错、实例没在跑、旧代码没有这个接口）。"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent


def _default_data() -> Path:
    """照 core/instance.py 的规矩认数据目录，不在这里另写一套（只在没给 --data、没设环境变量时才导入它）"""
    sys.path.insert(0, str(CODE))
    from core import instance
    return instance.DATA


def main() -> int:
    ap = argparse.ArgumentParser(description="让正在跑的查看器重读 instance.json")
    ap.add_argument("--port", type=int, required=True, help="实例的端口")
    ap.add_argument("--data", help="实例的数据目录，不给就照环境变量 CC_VIEWER_DATA，再没有就照 core/instance.py 的规矩认（家目录的 .cc_viewer 或代码目录）")
    a = ap.parse_args()
    data = Path(a.data or os.environ.get("CC_VIEWER_DATA") or _default_data()).expanduser()
    token_file = data / f".reload_token.{a.port}"
    try:
        token = token_file.read_text().strip()
    except OSError as e:
        print(f"没重读：读不了口令 {token_file}（{e}）。要以运行这个实例的系统用户跑；实例还是旧代码时没有这个口令，要重启才会读到新配置")
        return 1
    req = urllib.request.Request(f"http://127.0.0.1:{a.port}/api/admin/config/reload", method="POST", data=b"{}",
                                 headers={"Content-Type": "application/json", "X-Reload-Token": token})
    # 不经代理：本机的环境里多半设着 http_proxy，连 127.0.0.1 也会被转出去
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=60) as resp:
            r = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        why = "实例还是旧代码，没有重读接口，要重启才会读到新配置" if e.code in (404, 405) else body
        print(f"没重读：{a.port} 回了 {e.code}（{why}）")
        return 1
    except (OSError, ValueError) as e:
        print(f"没重读：连不上 {a.port}（{e}）")
        return 1
    if not r.get("ok"):
        print(f"没重读，{a.port} 照旧用原来的配置：{r.get('error')}")
        return 1
    print(f"{a.port} 重读了配置（版本 {r.get('version')}）")
    for x in r.get("applied") or []:
        print(f"  认下：{x}")
    if not r.get("applied"):
        print("  没有能热改的改动")
    for x in r.get("rejected") or []:
        print(f"  没认，要重启才生效：{x}")
    return 2 if r.get("rejected") else 0


if __name__ == "__main__":
    sys.exit(main())
