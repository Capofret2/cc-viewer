"""入口转发：实现搬到了 ops/guest_files.py。说明里教人在代码目录敲 python3 guest_files.py，重启脚本也这样跑，所以原位留这个入口；被 import 时交出同一个模块对象，直接运行时照原样跑它的 __main__。"""
import os
import sys

_ROOT = os.path.dirname(os.path.realpath(__file__))
if _ROOT not in sys.path:   # 以 python3 -I 运行时脚本所在目录不在 sys.path 里，包就找不到
    sys.path.insert(0, _ROOT)
if __name__ == "__main__":
    import runpy
    runpy.run_module("ops.guest_files", run_name="__main__", alter_sys=True)
else:
    from ops import guest_files as _impl
    sys.modules[__name__] = _impl
