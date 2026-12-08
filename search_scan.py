"""找话在「全部会话」里读回忆的正文索引找词（core/routes.py 的 index_hits 调它）。

查看器主进程里线程较多时抢全局锁，开文件、读文件每次都要放开全局锁、再排队抢回来，
搜常见词时大部分时间停在文件读写等待上；把同样的扫描放到单独的子进程里，避免与主进程争抢全局锁。
所以查看器另起一个进程跑这个文件：python3 -I search_scan.py，请求从标准输入给（{"q", "since", "files"}），结果打在标准输出上；
子进程起不来、出错时查看器在自己进程里调同一个 scan，结果一样，只是慢。
只用标准库，不导入查看器的模块（-I 下也导入不了），子进程几十毫秒就起来。
"""
import json
import sys


def scan(q: str, since: str, files: list) -> dict:
    """files：[[索引正文文件, 只读到这个长度], …]（长度是索引状态里记的 blen，别的搜索正在写的那截不算）。
    索引一行是 json.dumps({"t": 时间, "w": u/a, "x": 文字}, ensure_ascii=False)：词照转义后的样子先按字节筛，含它的行再解析核对，
    一条气泡算一处；给了 since（ISO UTC 时间串，精确到秒）只算那之后的，行首的时间早于它的不用解析就跳过。
    返回 {"hits": [[下标, 用户说的处数, 回复处数], …]（只列有命中的）, "lost": 读不出来的会话数, "bad": 读不出来的行数}"""
    needle = json.dumps(q, ensure_ascii=False)[1:-1].encode()
    lo = since.encode()
    hits, lost, bad = [], 0, 0
    for i, (path, blen) in enumerate(files):
        try:
            with open(path, "rb") as g:
                data = g.read(blen)
        except OSError:
            lost += 1
            continue
        if needle not in data:
            continue
        u = a = 0
        at = data.find(needle)
        while at >= 0:
            start, end = data.rfind(b"\n", 0, at) + 1, data.find(b"\n", at)
            end = len(data) if end < 0 else end
            # 行首是 {"t": "YYYY-MM-DDTHH:MM:SS..."：截到秒按字节比就是按时间比（同 sessions._iso），早于范围的整行不解析
            if lo and data.startswith(b'{"t": "', start) and data[start + 7:start + 26] < lo:
                at = data.find(needle, end)
                continue
            try:
                row = json.loads(data[start:end])
            except ValueError:
                bad += 1
            else:
                if q in row.get("x", "") and (not since or row.get("t", "") >= since):
                    if row.get("w") == "u":
                        u += 1
                    else:
                        a += 1
            at = data.find(needle, end)
        if u or a:
            hits.append([i, u, a])
    return {"hits": hits, "lost": lost, "bad": bad}


if __name__ == "__main__":
    req = json.load(sys.stdin)
    json.dump(scan(req["q"], req["since"], req["files"]), sys.stdout)
