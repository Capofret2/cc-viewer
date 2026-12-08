"""垃圾回收冻结。

查看器常驻的调用表等缓存有两三百万个对象，Python 的全量垃圾回收每次都把它们挨个查一遍：一次能有两秒多、
几十秒一次，回收时拿着全局锁，事件循环和所有请求、推送一起停着。
这些对象大多一直活着、也不成环，查了也白查；gc.freeze 把当时已有的对象挪出回收器的检查范围，之后的全量回收只查新来的。

冻住的对象照样按引用计数释放，只有成环的垃圾要靠回收器：驱动（chat.Driver）把自己的方法挂在 options 上，本来就成环，
冻结那一刻还活着的驱动，以后结束了冻着就回收不掉。所以每次都先 unfreeze、全量回收一次、再 freeze：
上一个周期里变成垃圾的在这一步清掉，最多晚一个周期，不会越积越多。代价是这一次回收照旧卡一下（和不冻时的一次一样长），一个周期一次。

分阶段策略：
- 调用表启动时先恢复热块（calls.preload_all），其余由 calls-rest 起来 REST_DELAY 秒后补读，大头在那里；
  因此补读完成后再增量冻一次新进来的对象（top_up），避免补读对象在首个周期内被全量回收反复扫描。
- 每小时只回收并冻住新来的对象（top_up，已冻住的不再查），放回全部冻结对象的全量回收改为每天一次，挑 UTC+8 凌晨 QUIET_HOUR 点执行
  （错过了也最多隔 FULL_MAX_GAP 做一次）。代价：冻着期间结束的驱动这类成环垃圾最多晚一天清理。
- 只要离上次全量（含启动时那次）超过 FULL_MIN_GAP 一个半小时，到凌晨 4 点那一趟就执行，保证日常全量回收稳定落在凌晨低峰时段。
"""
import gc
import threading
import time

EVERY_SECS = 3600   # 隔多久冻一次新来的（top_up）：期间新读进来的照常被查、停顿慢慢长回来
WAIT_MAX = 900      # 第一次冻之前最多等调用表预读多久：预读卡住了也照样冻
REST_WAIT_MAX = 1800   # 热块之外的补读（calls-rest）最多等多久再冻一次：补读卡住了也照样冻
QUIET_HOUR = 4         # 每天放回冻着的、全量回收一次挑 UTC+8 这个钟点（人最少；这一下要卡几秒）
FULL_MIN_GAP = 5400       # 离上次全量（含启动时那次）不到这么久，4 点那一趟不做：凌晨三点多刚重启过不再卡一次。
                          # 每小时一趟的间隔是整小时，取一个半小时不会卡在边上；不能取长（原来 20 小时，下午重启就跳过了第二天的 4 点）
FULL_MAX_GAP = 26 * 3600   # 最多隔这么久就做一次（每小时那一趟偶尔恰好跨过整个 4 点钟）：成环的垃圾最多晚这么久才清


def refreeze(why: str) -> None:
    """放回上次冻住的、全量回收一次、把现在活着的冻住；日志里写清卡了多久。"""
    t = time.perf_counter()
    gc.unfreeze()
    n = gc.collect()
    gc.freeze()
    print(f"垃圾回收冻结（{why}）：清掉 {n} 个，冻住 {gc.get_freeze_count()} 个，"
          f"这次卡了 {time.perf_counter() - t:.1f} 秒", flush=True)


def top_up(why: str) -> None:
    """只回收、冻住上次冻结以后新来的，冻着的不放回：只查新来的那些，冻着的几百万个不再挨个查一遍。日志写法同 refreeze。"""
    t = time.perf_counter()
    n = gc.collect()
    gc.freeze()
    print(f"垃圾回收冻结（{why}）：清掉 {n} 个，冻住 {gc.get_freeze_count()} 个，"
          f"这次卡了 {time.perf_counter() - t:.1f} 秒", flush=True)


def _quiet_now(t: float | None = None) -> bool:
    return time.gmtime((time.time() if t is None else t) + 8 * 3600).tm_hour == QUIET_HOUR


def _full_due(gap: float, t: float | None = None) -> bool:
    """这一趟要不要放回冻着的全量回收：gap 是离上次全量多少秒，t 是此刻（测试拿来模拟，缺省是现在）。"""
    return (_quiet_now(t) and gap > FULL_MIN_GAP) or gap > FULL_MAX_GAP


def _try(fn, why: str) -> None:
    try:
        fn(why)
    except Exception as e:   # 出了错也只是回到不冻的老样子，记一行、下个周期再来
        print(f"垃圾回收冻结出错：{type(e).__name__}: {e}", flush=True)


def _loop(after: threading.Thread | None, rest=None):
    if after is not None:
        after.join(WAIT_MAX)
    if after is None:
        why = "启动"
    elif after.is_alive():
        why = f"调用表预读过了 {WAIT_MAX} 秒还没完，先冻"
    else:
        why = "调用表预读完了"
    _try(refreeze, why)
    # 热块之外的补读（calls-rest）读进来的才是大头：读完再冻一次新来的，不等一小时后的定时
    t = rest() if rest is not None else None
    if t is not None:
        t.join(REST_WAIT_MAX)
        _try(top_up, "调用表补读完了" if not t.is_alive() else f"调用表补读过了 {REST_WAIT_MAX} 秒还没完，先冻")
    full = time.monotonic()
    while True:
        time.sleep(EVERY_SECS)
        if _full_due(time.monotonic() - full):
            _try(refreeze, "每天一次，放回冻着的全量回收")
            full = time.monotonic()
        else:
            _try(top_up, "定时，只冻新来的")


def start(after: threading.Thread | None = None, rest=None) -> None:
    """起后台线程：等 after（调用表预读线程）读完先冻一次；rest() 给出热块之外的补读线程（calls.rest_thread，没有是 None），
    等它读完再冻一次新来的；之后每 EVERY_SECS 只冻新来的，每天 QUIET_HOUR 点那一趟放回冻着的全量回收一次。"""
    threading.Thread(target=_loop, args=(after, rest), name="gc-freeze", daemon=True).start()
