"""反重力号的额度定时轮询脚本（调用 convo.antigravity.quota_poll，做法同智谱的 accounts/quota_poll.py）。
不归实例管，可由运行查看器的系统用户在 crontab 中每分钟拉起（用 flock 防重叠，并按需配置代理环境变量）。
最新读数写入数据目录 antigravity/quota/<号编号>.json，读数没变、离上次记不到 10 分钟就不往 quota_history.jsonl 追加；查不到只写日志。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from convo import antigravity  # noqa: E402

if __name__ == '__main__':
    antigravity.quota_poll()
