"""开源版不含对外 API，也就没有网关那边看到的外部用量，账本只按本机的会话记录结算。这里一律按「没有外部用量」返回。"""


class _Store:
    """外部用量的记录：开源版一条都没有，版本号一律是 0，刷新什么也不做。"""

    def __init__(self):
        self.rows = {}
        self.versions = {}

    def refresh(self):
        pass

    def version_total(self, sids):
        return 0


STORE = _Store()


def ready(mid):
    return True


def external_sessions(user=None):
    return {}


def merge_for(sid, original):
    return dict(original)


def merge_many(originals):
    """几个会话一起 merge_for：{会话编号: 原来的调用表} → {会话编号: 合并后的}。"""
    return {sid: dict(original) for sid, original in originals.items()}


def billable_for(sid, original):
    return merge_for(sid, original)


def version(sid):
    return 0


def version_total(sids):
    return 0


def session(sid):
    return {}


def owner_of(sid):
    return None


def extra(sid, have):
    return []
