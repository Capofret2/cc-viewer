"""重启前替实例预写调用表和花费存盘：实例启动后第一次打开「全部会话」、大会话的花费视图就直接读存盘，不用冷读。
存盘只认文件内容和代码版本，不在乎是谁写的（见 calls.py、spendmap.py「存盘」），所以可以趁实例还在跑旧代码时先写好：
旧进程不认这两个目录，不冲突；写完到重启之间新增的内容，启动后按增量接着读。代码（调用表：calls.py、peak.py 整个文件；
花费：spendmap.DISK_CODE，codever.py 算版本）预写以后又改过，存盘就整份作废、退回冷读（不会算错），所以放在代码不再改、准备重启之前跑。
重启脚本（restart.sh）重启前先跑它：存盘本来就对得上时只是接着读，几秒就完；
代码改过才真的从头读一遍（几千个会话约 45 秒），这期间旧实例照常服务。
总览卡片（每个会话的标题、是不是第一句话就被拦下的空会话，cardcache.py）也在这里预写：重启后第一次打开「全部会话」不用把每个会话文件的末尾读一遍。
它按文件的修改时间和大小一项项校验、代码（整个 cardcache.py）改过整份不用，对不上的服务器照旧现读，读回来的和现读的一模一样，所以不抽查。
调用表读完以后写热块（calls.write_hot：最近动过的整批一份，查看器启动时只读它、成批核对），去掉会话已经没了的条目（calls.retain）。
最后写逐会话拆分结果（ledger/spentdisk.py）：每个会话全部时间的花费合计和号主收入每个会话那一项，重启后第一次全部会话、算账不用从头拆。

以实例的运行用户、指着它的数据目录跑（不导入 server.py：对着真数据目录不加载索引、用户这些，只读会话记录、只写两个存盘目录）：
  cd <代码目录>; CC_VIEWER_DATA=<数据目录> nice -n 10 python3 prewarm_cache.py
共用环境和数据目录里登记的每个独立环境都写（isolation.roots）：独立环境的文件和服务器一样经那个环境的小助手读，
存盘的键带着运行身份，和服务器读到的是同一份。哪个环境清点不成，就按路径一个个找；读不了的文件跳过，最后列出来，重启后那些照旧冷读。
花费只拆大会话（主文件超过 --spend-mb，或子代理超过 --spend-subs 个），其余冷拆本来就快；只有半小时没动过的文件会存下（spendmap.STABLE_SECS）。
出错（导入失败、登记损坏）退出码不是 0，重启脚本看到就不重启。

抽查（调用表直接进账本，要谨慎）：从存盘读回来的调用表里随机挑一批（最多 --audit-files 个、合计 --audit-gb GB），
用现在的代码从头读到存下的位置，逐条比；有一个对不上，就说明存盘的版本没认出该作废的改动，把两种存盘整份删掉、全部从头读一遍再存，
日志里写明哪些对不上。--audit-all 每个都比（全量对照用，要把全部会话记录读一遍）。
"""
import argparse
import json
import os
import random
import threading
import time

from core import calls
from core import cardcache
from core import compacts
from core import hostfs
from private import isolation
from convo import spendmap
from core.instance import DATA
from ledger import spentdisk   # 导入失败（新代码坏了）就在这里报错退出，重启脚本不重启

ap = argparse.ArgumentParser()
ap.add_argument("--spend-mb", type=float, default=100)
ap.add_argument("--spend-subs", type=int, default=100)
ap.add_argument("--audit-files", type=int, default=300)
ap.add_argument("--audit-gb", type=float, default=2)
ap.add_argument("--audit-all", action="store_true")
args = ap.parse_args()

restored: list = []   # 这次从存盘读回来的文件（抽查从里面挑）
_restore_many = calls._restore_many


def _counting_restore(paths):
    got = _restore_many(paths)
    restored.extend(got)
    return got


calls._restore_many = _counting_restore   # 批量和单条恢复都经过这里，抽查不能漏掉批量读回的文件


def audit() -> list:
    """抽查从存盘读回来的调用表，返回对不上的 [(文件, 原因)]。"""
    pool = [p for p in restored if p in calls._files]
    random.shuffle(pool)
    budget, n, bad = (float("inf") if args.audit_all else args.audit_gb * 1e9), 0, []
    t = time.perf_counter()
    for p in pool:
        if not args.audit_all and n >= args.audit_files:
            break
        st = calls._files[p]
        if st["off"] > budget:
            continue
        budget -= st["off"]
        n += 1
        cold, off, meta = calls._scan(p, 0, st["off"])
        if meta is None or meta["ino"] != st.get("ino"):
            continue   # 读不了、或者文件刚换掉：不是存盘的问题（下次读到时 file_calls 自己会从头来）
        if off != st["off"]:
            bad.append((p, f"从头读到 {off}，存下的读到 {st['off']}"))
        elif cold != st["calls"]:
            diff = sum(1 for k in cold.keys() | st["calls"].keys() if cold.get(k) != st["calls"].get(k))
            bad.append((p, f"{diff} 次调用不一样"))
    print(f"抽查存盘：{len(restored)} 个从存盘读回来的文件里比了 {n} 个，{len(bad)} 个对不上，{time.perf_counter() - t:.1f} 秒", flush=True)
    return bad


def read_cwd(path) -> str:
    """和 server.read_cwd 一样：第一条写了工作目录的行（花费存盘的键带着它，得和服务器算的一样）。"""
    with path.open("rb") as f:
        for line in f:
            if b'"cwd"' in line:
                try:
                    cwd = json.loads(line).get("cwd")
                except ValueError:
                    continue
                if cwd:
                    return cwd
    return ""


def listing(root) -> dict[str, list]:
    """这个根目录底下的会话和子代理文件 → [大小, 修改时间]：和服务器一样先一趟清点（calls.snapshot 的做法），
    小助手不认清点（独立环境装的旧拷贝）就按式样找、一个个查。"""
    try:
        return hostfs.tree(root, calls.TREE)
    except OSError as e:
        print(f"  清点没成（{e}），改成一个个查", flush=True)
    out = {}
    for pattern in calls.TREE:
        for p in root.glob(pattern):
            try:
                st = p.stat()
            except OSError:
                continue
            out[str(p)] = [st.st_size, st.st_mtime]
    return out


calls.enable_disk(DATA / "calls_cache")
spendmap.enable_disk(DATA / "spend_cache")
cardcache.enable_disk(DATA / "card_cache", saver=False)   # 读回上次存的：没变的文件不用再读
print(f"存盘版本：调用表 {calls.VERSION[:12]}，花费 {spendmap.VERSION[:12]}，总览卡片 {cardcache.VERSION[:12]}", flush=True)
roots = list(isolation.roots(internal=True))   # 共用环境在最前；登记损坏在这里就报错退出
skipped: list[str] = []
t0 = time.perf_counter()
listed = []   # [(根目录, 运行身份, 清点结果, Snapshot, 路径字符串 → 带身份的路径)]
for root in roots:
    who = getattr(root, "run_as", None)
    t = time.perf_counter()
    try:
        stats = listing(root)
    except OSError as e:
        print(f"{root}（{who}）：列不出来，跳过：{e}", flush=True)
        skipped.append(f"{root}：{e}")
        continue
    snap = calls.Snapshot()
    snap.add(stats)
    paths = {s: calls.Path(s, run_as=who) for s in stats}   # 带上运行身份：存盘的键是「身份 + 路径」，要和服务器读到的一样
    print(f"{root}（{who}）：{len(stats)} 个会话和子代理文件，{sum(s for s, _ in stats.values()) / 1e9:.1f}GB，"
          f"清点 {time.perf_counter() - t:.1f} 秒", flush=True)
    listed.append((root, who, stats, snap, paths))


def read_calls():
    for root, who, stats, _, paths in listed:
        t = time.perf_counter()
        calls.prefetch(paths.values())   # 按整个根目录成批恢复：同一块只解一次，核对也走现成批量接口
        with calls._lock:   # file_calls 的缓存不是线程安全的（同 calls_of）
            for s, (size, _) in stats.items():
                calls.file_calls(paths[s], size)   # 读不了的文件 file_calls 自己当作没有调用，存盘时也不会写它
        n = calls.save_dirty()
        print(f"{root}（{who}）：读调用表 {time.perf_counter() - t:.1f} 秒，存盘 {n} 个文件", flush=True)


def wipe(folder):
    """存盘目录里除了认领文件以外全删（调用表是分块的块文件和热块，花费是一份份的 .pkl）"""
    gone = 0
    with os.scandir(folder) as it:
        for e in it:
            if e.is_file() and e.name != calls.CLAIM:
                os.remove(e.path)
                gone += 1
    print(f"  删掉了 {folder} 里的 {gone} 份", flush=True)


read_calls()
if bad := audit():
    print(f"抽查对不上 {len(bad)} 个：存盘的版本没认出该作废的改动，两种存盘整份删掉、全部从头读一遍再存。对不上的（最多列 20 个）：", flush=True)
    for p, why in bad[:20]:
        print(f"  {p}：{why}", flush=True)
    wipe(DATA / "calls_cache")
    wipe(DATA / "spend_cache")
    with calls._lock:
        calls._files.clear()
        calls._dirty.clear()
    restored.clear()
    read_calls()

# 调用表热块（公共存盘缓存层，calls.write_hot）：最近动过的那些整批写一份，查看器启动时只读它、成批核对；
# 每个环境都清点成了，再把块里会话已经没了的条目去掉（calls.retain）
t = time.perf_counter()
try:
    since = time.time() - calls.RECENT_DAYS * 86400
    recent = sorted(((s, who, m) for _, who, stats, _, _ in listed for s, (_, m) in stats.items() if m >= since), key=lambda r: r[2], reverse=True)
    n_h = calls.write_hot([(s, who) for s, who, _ in recent])
    gone = calls.retain([(s, getattr(paths[s], "run_as", None)) for _, _, stats, _, paths in listed for s in stats]) if len(listed) == len(roots) else 0
    print(f"调用表热块：最近 {calls.RECENT_DAYS} 天动过的 {len(recent)} 个文件写了 {n_h} 个；去掉会话已经没了的 {gone} 条，"
          f"{time.perf_counter() - t:.1f} 秒", flush=True)
except OSError as e:
    print(f"调用表热块没写成（启动时用到才读）：{e}", flush=True)
    skipped.append(f"{calls._disk_dir}（热块）：{e}")

for root, who, stats, snap, paths in listed:
    big = [paths[s] for s in stats if "/subagents/" not in s
           and (stats[s][0] > args.spend_mb * 1e6 or len(calls.files_of(paths[s], snap)) - 1 > args.spend_subs)]
    for p in big:
        t = time.perf_counter()
        try:
            spendmap.SessionSpend(read_cwd(p)).refresh(p, {})   # 只为把拆好的存下去，调用给空的（存的状态不依赖它）
        except OSError as e:
            print(f"  花费没拆成 {p}：{e}", flush=True)
            skipped.append(f"{p}：{e}")
            continue
        print(f"  拆花费 {p}：{time.perf_counter() - t:.1f} 秒", flush=True)
for th in [x for x in threading.enumerate() if x.name == "spend-save"]:
    th.join()


def workflow_sids() -> set:
    """工作流任务的会话（不进总览，见 server.overview 的 workflows.is_run）：按数据目录的会话登记认，读不了就一个都不跳（多写几项而已）。"""
    try:
        with open(DATA / "session_owners.json") as f:
            return {sid for sid, rec in json.load(f).items() if isinstance(rec, dict) and rec.get("workflow")}
    except (OSError, ValueError) as e:
        print(f"会话登记读不了（{e}），工作流任务的会话也一起预写总览卡片", flush=True)
        return set()


# 总览卡片：和 server.overview 一样按主会话文件、用清点到的修改时间和大小去查（cardcache.title、blocked），没变的直接是读回来的
wf = workflow_sids()
cards = []
for root, who, stats, _, paths in listed:
    t, read0 = time.perf_counter(), cardcache.stats["read"]
    mains = [s for s in stats if "/subagents/" not in s and os.path.basename(s)[:-len(".jsonl")] not in wf]
    for s in mains:
        size, mtime = stats[s]
        try:
            cardcache.blocked(paths[s], mtime, size)
            cardcache.title(paths[s], mtime, size)
        except OSError as e:   # 读不了的跳过：服务器那边照旧现读（或者照旧读不了）
            skipped.append(f"{s}：{e}")
            continue
        cards.append(paths[s])
    print(f"{root}（{who}）：总览卡片 {len(mains)} 个会话，现读 {cardcache.stats['read'] - read0} 次，"
          f"{time.perf_counter() - t:.1f} 秒", flush=True)
if len(listed) == len(roots):   # 每个环境都清点成了才扔掉清点里没有的（删掉了的会话）；有没清点成的，那边的项先留着
    cardcache.retain(cards)
print(f"总览卡片存盘：写了 {cardcache.save(force=True)} 项", flush=True)

# 压缩位置（core/compacts.py，公共存盘缓存层）：共用环境每个主会话文件接着读到末尾、整批存进分块存盘，最近 calls.RECENT_DAYS 天动过的写进热块，
# 重启后冷热、预测拦截第一次用不用把记录从头扫一遍。上次存下的先整批读回（compacts.prefetch），只读新增的部分；
# 旧版整张存的 compact_pos.json 在这里搬进来（compacts.migrate_old），写成以后删掉，免得几十 GB 的记录再从头扫一遍。
# 独立环境的不写（查看器读回时按运行身份认）
cp_mains, cp_recent = {}, []
try:
    compacts.enable_disk(writer=True)
except OSError as e:
    print(f"压缩位置存盘开不了：{e}", flush=True)
    skipped.append(f"{compacts.FOLDER}：{e}")
else:
    cp_since = time.time() - calls.RECENT_DAYS * 86400
    for root, who, stats, _, paths in listed:
        if who != getattr(calls.Path(str(root)), "run_as", None):
            continue
        cp_mains[root] = [s for s in stats if "/subagents/" not in s]
        compacts.prefetch([paths[s] for s in cp_mains[root]])
        cp_recent += [(stats[s][1], paths[s]) for s in cp_mains[root] if stats[s][1] >= cp_since]
    print(f"压缩位置：从旧存盘搬来 {compacts.migrate_old()} 个文件", flush=True)
    for root, who, stats, _, paths in listed:
        if root not in cp_mains:
            continue
        t = time.perf_counter()
        for s in cp_mains[root]:
            compacts.last(paths[s])   # 读不了的它自己跳过（照旧返回读到的），那个文件重启后照旧现读
        print(f"{root}（{who}）：压缩位置 {len(cp_mains[root])} 个会话，{time.perf_counter() - t:.1f} 秒", flush=True)
    cp_recent.sort(key=lambda r: r[0], reverse=True)
    # 每个环境都清点成了，才把块里会话已经没了的去掉（同调用表、卡片）
    cp_keep = [l[4][s] for l in listed if l[0] in cp_mains for s in cp_mains[l[0]]] if len(listed) == len(roots) else None
    try:
        print(f"压缩位置存盘：写了 {compacts.save([p for _, p in cp_recent], cp_keep)} 个文件（热块 {len(cp_recent)} 个）", flush=True)
        compacts.OLD_FILE.unlink(missing_ok=True)
    except OSError as e:
        print(f"压缩位置存盘没写成：{e}", flush=True)
        skipped.append(f"{compacts.FOLDER}：{e}")
# 冷热摘要（core/heatsum.py，公共存盘缓存层）：共用环境每个主会话冷热要的「最后一次调用」那几样算好、整份写进热块，
# 查看器起来就读回，侧边栏翻到旧会话不用把调用表的整块解开。要用上面读好的调用表和压缩位置，所以排在它们后面；没写成不影响重启（起来以后照旧现算）
if cp_mains:
    t = time.perf_counter()
    try:
        from core import heatsum
        hs_paths = [l[4][s] for l in listed if l[0] in cp_mains for s in cp_mains[l[0]]]
        hs_pre = []
        for i in range(0, len(hs_paths), 2000):   # 一次问一批此刻的大小、修改时间、inode
            hs_pre += hostfs.stat_many(hs_paths[i:i + 2000])
        n_hs = heatsum.save([(p, st) for p, st in zip(hs_paths, hs_pre) if st is not None])
        print(f"冷热摘要存盘：{len(hs_paths)} 个主会话写了 {n_hs} 个，{time.perf_counter() - t:.1f} 秒", flush=True)
    except Exception as e:
        print(f"冷热摘要存盘没写成（起来以后侧边栏照旧现算）：{type(e).__name__}: {e}", flush=True)
        skipped.append(f"heat_cache：{e}")
# 屏幕时间（ledger/screentime.py、screenclock.py「存盘」）：补索引、把最近一个月动过的会话拆好、浏览器实测按天算好，整份存下；
# 上次存下的先读回来，只拆变了的。重启后屏幕时间第一趟就不用从头拆。没写成不影响重启（重启后照原来的路拆）
t = time.perf_counter()
try:
    from ledger import screentime
    screentime.enable_disk(DATA)
    screentime.refresh()
    print(f"屏幕时间存盘：写了 {screentime.save_dirty()} 个会话，{time.perf_counter() - t:.1f} 秒", flush=True)
except Exception as e:
    print(f"屏幕时间存盘没写成：{e!r}", flush=True)
    skipped.append(f"屏幕时间：{e!r}")
# 逐会话拆分结果（ledger/spentdisk.py）：冻住调用索引、回环记录、特惠时段这些状态，拆全部会话、算每个号主的收入，整份存下。
# 重启后第一次打开全部会话、算账直接读回合计，依据按内容逐项对得上才用。上面已经把调用表读进来了，这里只是拆和加（几万个会话约半分钟）。
# 没写成不影响重启（重启后照原来的路拆），列进最后的「没写成」
t = time.perf_counter()
try:
    n_spent, n_earn = spentdisk.prewarm(lambda s: print(s, flush=True))
    print(f"拆分存盘：写了 {n_spent} 个会话、号主收入 {n_earn} 项，{time.perf_counter() - t:.1f} 秒", flush=True)
except Exception as e:
    print(f"拆分存盘没写成：{e!r}", flush=True)
    skipped.append(f"{spentdisk.FILE}：{e!r}")
print(f"预写完了：{len(roots)} 个环境，共 {time.perf_counter() - t0:.0f} 秒", flush=True)
if skipped:
    print(f"有 {len(skipped)} 处没写成，重启后那些照旧冷读：", flush=True)
    for s in skipped:
        print("  " + s, flush=True)
