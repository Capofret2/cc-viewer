"""垃圾回收冻结。

查看器常驻的调用表等缓存有两三百万个对象，Python 的全量垃圾回收每次都把它们挨个查一遍：一次能有两秒多、
几十秒一次，回收时拿着全局锁，事件循环和所有请求、推送一起停着。
这些对象大多一直活着、也不成环，查了也白查；gc.freeze 把当时已有的对象挪出回收器的检查范围，之后的全量回收只查新来的。

冻住的对象照样按引用计数释放，只有成环的垃圾要靠回收器：驱动（chat.Driver）把自己的方法挂在 options 上，本来就成环，
冻结那一刻还活着的驱动，以后结束了冻着就回收不掉。所以每次都先 unfreeze、全量回收一次、再 freeze：
上一个周期里变成垃圾的在这一步清掉，最多晚一个周期，不会越积越多。代价是这一次回收照旧卡一下（和不冻时的一次一样长），一个周期一次。
"""
import gc
import threading
import time

EVERY_SECS = 3600   # 隔多久重新冻一次：期间新读进来的照常被查、停顿慢慢长回来；成环的垃圾最多也晚这么久才回收
WAIT_MAX = 900      # 第一次冻之前最多等调用表预读多久：预读卡住了也照样冻


def refreeze(why: str) -> None:
    """放回上次冻住的、全量回收一次、把现在活着的冻住；日志里写清卡了多久。"""
    t = time.perf_counter()
    gc.unfreeze()
    n = gc.collect()
    gc.freeze()
    print(f"垃圾回收冻结（{why}）：清掉 {n} 个，冻住 {gc.get_freeze_count()} 个，"
          f"这次卡了 {time.perf_counter() - t:.1f} 秒", flush=True)


def _loop(after: threading.Thread | None):
    if after is not None:
        after.join(WAIT_MAX)
    if after is None:
        why = "启动"
    elif after.is_alive():
        why = f"调用表预读过了 {WAIT_MAX} 秒还没完，先冻"
    else:
        why = "调用表预读完了"
    while True:
        try:
            refreeze(why)
        except Exception as e:   # 出了错也只是回到不冻的老样子，记一行、下个周期再来
            print(f"垃圾回收冻结出错：{type(e).__name__}: {e}", flush=True)
        time.sleep(EVERY_SECS)
        why = "定时"


def start(after: threading.Thread | None = None) -> None:
    """起后台线程：等 after（调用表预读线程，读进来的那批是大头）读完先冻一次，之后每 EVERY_SECS 重新冻。"""
    threading.Thread(target=_loop, args=(after,), name="gc-freeze", daemon=True).start()
