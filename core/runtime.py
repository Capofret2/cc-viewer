"""启动时定下的运行状态：配置 config、对话 SDK 的 Driver、权限模式、号表、不能用的号、uvicorn 服务器、子会话的事件循环、代码目录 HERE，和登记点 hooks（2026-11 从 server.py 拆出）。
main 在 --mode full 时改这里的属性，别的模块一律按 runtime.X 现取：from-import 拿到的是启动前的空值"""
import argparse
import asyncio
import re
import uvicorn
from pathlib import Path
from accounts.usage_probe import CWD as USAGE_CWD


# 对话用的 SDK 只在 --mode full 时才加载（见 main），只读模式下连导入都不导入
Driver = None
MODES: tuple[str, ...] = ()
ACCOUNTS: dict[str, str | None] = {}
BANNED: dict[str, str] = {}   # 不能用的号 → 原因（暂时用不了 / 已被封 / 已搬走）
# 登记点：core 或下层的域要调、却归上层某个域的函数，由那个域被 import 时登记进来（hooks.名字 = 函数），调的一方不反过来 import 它。
# default_account：没选过号的会话用哪个号（挑号归 accounts，Tab 和配置接口要用）
# speak：替人往会话里发一句话（convo；accounts 的拦下后复核要发切号提示）
# group_event：分身组里一个用完额度、整组一起停（family；accounts 的 used_up 要调）
hooks = argparse.Namespace(default_account=None, speak=None, group_event=None)
HERE = Path(__file__).parent.parent
# 刷新额度在专用空目录里开 CLI 跑 /usage，CLI 2.1.296 起每跑一次都在这里留下一个只有这条命令、没有标题的会话
# （会话列表里出现过一串文件名当标题、最近几分钟才更新的空会话）。这些不是对话，会话列表和找话都跳过它；
# 浏览文件夹是用户自己点进去的，照样列。目录名照 CLI 的编法：工作目录里字母数字以外的字符都换成 -
PROBE_PROJECT = re.sub(r"[^A-Za-z0-9]", "-", str(USAGE_CWD))
EFFORTS =["low", "medium", "high", "xhigh", "max"]   # 思考强度（CLI 的 --effort）；没选过的会话不传，按 CLI 自己的设置


# GPT 号上用不了的两样，怎么处理：
# - auto 权限模式要 Claude Code 拿一个 Claude 模型审核每个动作，GPT 号没有 Claude 凭据，审核一律失败、动作全被拒。
#   那边就用 dontAsk：会话记着的照旧是选的 auto（换回 Claude 号还是 auto），GPT 号上实际按 dontAsk 跑，界面上写明（runMode）。
# - 模型分两家：Claude 号只能用 Claude 模型，GPT 号只能用 GPT 模型。会话选的模型和号不是一家的，这个号上就按它自己的默认模型跑
#   （不传 --model：Claude 号按设置里的，GPT 号按别名里的），选的照旧记着，换回去还是它
GPT_AUTO_MODE = "dontAsk"
server: uvicorn.Server | None = None   # main 里建好；推送连接靠它知道服务器是不是要关了
config = argparse.Namespace(interval=0.2, root=None, readonly=True, account=None, gate_port=None, port=None)


WATCH_SLOW_SECS = 3.0   # 推送循环一圈超过这么多秒就记一笔（见 watch_took）


AUTO = "auto"
RESUME_TAG = "viewer-restart"   # 和 session.RESTART_TAG 一致
# 额度用完后切号接着干（照着重启后自动续上写）：Claude 干到一半，当前的号被预测拦截拦下（钩子、请求刚发出那两层），
# 或者预测没拦住、上游自己报了限额（chat.Driver._upstream_limit 同样记成拦下），
# 等这一轮停下，按自动挑号的排法换一个过得去的号，替会话主人发一句提示让 Claude 接着做。包在同一个标签里（session.RESTART_TAG），
# 记录里是 restart 条目，页面上不显示，和续上提示一样把前后分成两轮。说明 AI 看得到，所以不提查看器、号和换号（同 limit_block）
SWITCH_TEXT = (f"<{RESUME_TAG}>刚才因为用量到了上限被停下，现在可以接着用了（这条是自动发给你的，用户看不到）。"
               "如果你手上的工作被打断了，就接着做；如果没有打断什么，忽略这条就好。"
               "被停下那一刻正在跑的工具调用会显示成被用户拒绝（The user doesn't want to take this action right now…），"
               f"那不是用户拒绝，该重做就重做。</{RESUME_TAG}>")


sub_loop: asyncio.AbstractEventLoop | None = None
