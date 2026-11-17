"""挑号的推荐规则：每个号算预测余量 H 和作废压力 U，排出先后。
这里只放不碰查看器状态的算法：额度读数、号上有哪些会话、各自闲了多久，由 server.auto_ranked 算好交进来。
量一律用这个号 5 小时额度的百分点（本周剩的除以 five_in_week 换过来），时间用分钟和小时。"""
import json
from bisect import bisect_right
from pathlib import Path

# 会话预计用量表（从历史调用估的，和评估推荐规则时用的是同一种表）：
# 按会话闲了多久分档（edges，分钟）×「离号的 5 小时窗口重置还有几分钟」（hs），之后这段时间平均花多少点；
# new 是新会话开头这么久平均花多少点。表准不准对挑号影响很小（离线评估里，完美预测也只少拦 0.1～0.5 个百分点）
TABLE = json.loads((Path(__file__).parent.parent / "routing_table.json").read_text())
EDGES, HS = TABLE["edges"], TABLE["hs"]
LOAD_SECS = 12 * 3600   # 号上的会话只算 12 小时内在这个号上调用过的：闲过 12 小时的预计用量按 0 算（EDGES 的最后一档）
RHO = 0.3               # 作废压力的门槛：本周剩的平均每小时至少要用掉满速的这么多倍才用得完，才算快作废
FULL = 100 / 5          # 满速：一个 5 小时窗口用满，每小时 20 个百分点
WINDOW_MIN = 300        # 窗口还没开（或已过重置时刻）时按整整一个窗口算
# 此刻能用的不到这么多（5 小时百分点）就算用光了，排在所有能用的号后面：模型里用光的号根本不参加挑，
# 只比 H 的话，号上会话多的号 H 可能比用光的号还低，会挑到用光的号上（本周剩 0% 的号也可能排到最前）
USED_UP = 1.0


def _at(row: list, tau: float) -> float:
    """表里一行在 tau 分钟处的值，HS 之间线性插值，超出两头按两头算。"""
    tau = min(max(tau, HS[0]), HS[-1])
    j = min(bisect_right(HS, tau) - 1, len(HS) - 2)
    f = (tau - HS[j]) / (HS[j + 1] - HS[j])
    return row[j] * (1 - f) + row[j + 1] * f


def need(idle_min: float | None, tau_min: float, pts_per_five: float) -> float:
    """一个会话从现在到 tau_min 分钟以后预计用掉多少（这个号 5 小时额度的百分点）。
    idle_min 是它最后一次调用到现在闲了多少分钟，None 是还没调用过的新会话（查 new 那一行）。"""
    if idle_min is None:
        row = TABLE["new"]
    elif idle_min >= EDGES[-1]:
        return 0.0
    else:
        row = TABLE["idle"][max(bisect_right(EDGES, idle_min) - 1, 0)]
    return max(_at(row, tau_min), 0.0) / pts_per_five


def pressure(week_left5: float, week_hours: float) -> float:
    """作废压力 U：本周剩的（5 小时百分点）平均每小时至少要用掉多少，到本周额度到头时才不白白作废。"""
    return week_left5 / max(week_hours, 1 / 60)


def rank(rest5: float, load: float, own: float, week_left5: float, week_hours: float, scale: float = 1.0) -> tuple[tuple, str]:
    """一个号的排序键（越小越先挑）和依据（只写进日志）。
    rest5 是此刻能用的（5 小时剩的和本周剩的取小的），load 是号上别的会话到这个号窗口重置前预计用掉的，own 是正在挑号的这个会话自己的；
    week_left5 是本周剩的，week_hours 是离本周额度到头还有几小时。
    预测余量 H = rest5 − load − own 不为负、作废压力 U 不低于 RHO 倍满速的号整组在前，组里 U 大的先（它的额度最急着用掉）；
    其余按 H 大的先；用光了的（rest5 不到 USED_UP）排在这些后面。
    量都是 Pro 的 1%（套餐更大的号读数在 server.quota 已经乘过倍数），号和号之间直接比，不再乘；
    只有满速跟着这个号自己的满额走：scale 是它的名义倍数（instance.plan_scale），Max 5x 一小时能烧掉的是 Pro 的五倍。"""
    if rest5 < USED_UP:
        return (2, round(-rest5, 4)), "额度用光了，排在能用的号后面"
    H = rest5 - load - own
    U = pressure(week_left5, week_hours)
    why = f"预测余量 {H:.0f}%（号上其他会话预计用 {load:.0f}%，这个会话 {own:.0f}%），作废压力每小时 {U:.1f}%"
    if scale != 1.0:
        why += f"（Pro 的 {scale:g} 倍，满速每小时 {FULL * scale:g}%）"
    if H >= 0 and U >= RHO * FULL * scale:
        return (0, round(-U, 4)), why + "，余量够、本周额度急着用掉，优先"
    return (1, round(-H, 4)), why
