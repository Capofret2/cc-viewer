"""操作日志：会话里的 cc 命令（personas.serve 的 _log）和网页上会改东西的请求（server.SlowRequests）
各记一行 jsonl 进数据目录，便于排查谁在什么时候执行了什么操作、是否成功以及被拒原因。
只记谁、做什么、参数的样子、结果和耗时：参数里短的值原样记（会话编号开头、名字、模型这类），长的、多行的只记有多少字，
键名像凭据的不记值；回给客户端、网页的正文不记。写盘交给 diskq 的后台线程，事件循环不等磁盘，写不进去由它在服务输出里说。"""
import json
import re
import time

from core import diskq
from core.instance import DATA

CMD_LOG = DATA / "cmd_log.jsonl"   # 会话里的 cc 命令，一条一行
WEB_LOG = DATA / "web_log.jsonl"   # 网页上 GET 以外的请求，一个一行（太密的几个不记，见 server.OPLOG_SKIP）
SHORT = 64   # 不超过这么多字、又不换行的字符串原样记
SECRET = re.compile(r"token|secret|passw|cookie|credential|api_?key", re.I)   # 这些键的值不记


def stamp(t: float) -> str:
    """北京时间：跟用户说的、网页上显示的时刻都是北京时间，机器本身是洛杉矶时间。"""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t + 8 * 3600))


def brief(v, depth: int = 0):
    """参数的样子：短的原样，长的只留字数，嵌套只展开两层。"""
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, str):
        return v if len(v) <= SHORT and "\n" not in v else f"<{len(v)} 字>"
    if isinstance(v, (list, tuple)):
        return [brief(x, depth + 1) for x in v] if len(v) <= 40 and depth < 2 else f"<{len(v)} 项>"
    if isinstance(v, dict):
        if depth >= 2:
            return f"<{len(v)} 个键>"
        return {str(k): ("<不记>" if SECRET.search(str(k)) else brief(x, depth + 1)) for k, x in v.items()}
    return f"<{type(v).__name__}>"


def write(path, rec: dict):
    """排进写盘线程，马上返回。"""
    diskq.append(path, json.dumps(rec, ensure_ascii=False, default=str) + "\n")
