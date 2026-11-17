#!/usr/bin/env python3
"""入口转发：实现搬到了 accounts/quota_statusline.py。各号共用的 Claude Code 设置里状态栏命令按路径跑 quota_statusline.py，所以原位留这个入口；被 import 时交出同一个模块对象，直接运行时照原样跑它的 __main__。"""
import os
import sys

_ROOT = os.path.dirname(os.path.realpath(__file__))
if _ROOT not in sys.path:   # 以 python3 -I 运行时脚本所在目录不在 sys.path 里，包就找不到
    sys.path.insert(0, _ROOT)
if __name__ == "__main__":
    import runpy
    runpy.run_module("accounts.quota_statusline", run_name="__main__", alter_sys=True)
else:
    from accounts import quota_statusline as _impl
    sys.modules[__name__] = _impl
