#!/usr/bin/env python3
"""改工具名单、重启之前的提醒（会话冷热，heat.py）：现在热着的会话有几个，要是改了工具名单让它们一起变冷、下一次说话整段重写，一共大约多少钱。
只是报价：不检查工具名单到底变没变。
只读：读数据目录里查看器存下的冷热快照（heat.FILE，查看器每 30 秒存一次），不碰会话记录。

    CC_VIEWER_DATA=<实例的数据目录> python3 heat_report.py [--list]

不另设数据目录的实例（照 core/instance.py 的规矩认）不设 CC_VIEWER_DATA；数据目录另设、以别的系统用户运行的实例，要以那个用户跑（重启脚本里已经带上）。
重启查看器本身不让会话变冷；工具名单变了（禁用、放开某个工具，网页会话的 disallowed_tools、
MCP 之类）才会：工具排在请求最前面，一变整段都命中不了，之前的思考块也会被丢掉。所以改这些之前先跑它，看清要花多少再改。
--list 逐个列出热着的会话（编号开头、号、上下文、冷了要花多少）。"""
import sys
import time

from convo import heat
from core import instance


def main():
    snap = heat.load(instance.DATA)
    if snap is None:
        sys.exit(f"{instance.DATA / heat.FILE} 没有、读不出来，或者 {heat.STALE} 秒没更新了（查看器没在跑、是旧代码，或者是只读实例），算不出来")
    now = time.time()
    hot = sorted(((sid, h) for sid, h in ((s, heat.aged(h, now)) for s, h in snap["sessions"].items() if "err" not in h)
                  if h["warm"] and h.get("ago") is not None), key=lambda kv: -(kv[1].get("cold") or 0))
    bad = sum(1 for h in snap["sessions"].values() if "err" in h)
    total = sum(h.get("cold") or 0 for _, h in hot)
    unknown = sum(1 for _, h in hot if h.get("cold") is None)
    # 这里只报价、不检查工具名单变没变，两个重启脚本每次都无条件跑它：写成条件句，免得读成「检测到改了」
    print(f"数据目录 {instance.DATA}：现在热着的会话 {len(hot)} 个，上下文一共约 {heat.kilo(sum(h['ctx'] for _, h in hot))}。"
          f"重启本身不让它们变冷；要是这次带着工具名单的改动（这里不检查有没有），它们下一次说话都要整段重写，一共约 {heat.money(total)}"
          + (f"（另有 {unknown} 个模型没有单价，没算进去）" if unknown else "") + "；已经冷了的不受影响。"
          + (f"有 {bad} 个会话这一趟冷热没算出来，没算进去。" if bad else ""))
    if "--list" in sys.argv[1:]:
        for sid, h in hot:
            print(f"  {sid[:8]} 号 {h.get('account') or '不知道'} · 上下文 {heat.kilo(h['ctx'])} · 冷了要 {heat.money(h.get('cold'))}"
                  f" · 不动它还热 {heat.span(h['left'])}")


if __name__ == "__main__":
    main()
