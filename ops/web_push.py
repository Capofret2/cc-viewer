"""前端热推送：改完前端以后运行一次，已打开的页面无需刷新即可自动换上新样式与模板。
给页面用到的文件各算一个指纹（index.html 拆成外壳和 #app 模板两份，css/、js/、vendor/ 下的样式和脚本），写进 static/web-push.json；
页面（static/js/web-push.js）每 30 秒取一次这份文件，和打开时取到的那份比：只变了样式当场换样式表，只变了模板当场换模板，
别的变了（脚本、库、页面外壳）不替用户刷新，开着的页面停在原来的版本，等用户自己刷新。两个实例共用这个代码目录，推一次两边都收到。改到一半别推：推出去的就是开着的页面马上要换上的。
用法：python3 ops/web_push.py [--note 说明] [--dry-run]（--dry-run 只打印这次开着的页面会怎么更新，不写）"""
import argparse
import hashlib
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "static"
OUT = STATIC / "web-push.json"
APP_OPEN = '<div id="app"'
APP_END = "<script>window.__boot && __boot.html()</script>"   # #app 整段到了以后的那一行，在它前面的都算模板
KINDS = {"css": (".css",), "js": (".js",), "vendor": (".js", ".css")}


def digest(b: bytes) -> str:
    return hashlib.sha1(b).hexdigest()[:12]


def manifest() -> dict:
    files = {}
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    a, b = html.find(APP_OPEN), html.find(APP_END)
    if a < 0 or b < a:   # 认不出 #app 那段：整份算外壳，开着的页面只会重新加载
        files["index.html#shell"] = digest(html.encode())
    else:
        files["index.html#app"] = digest(html[a:b].encode())
        files["index.html#shell"] = digest((html[:a] + html[b:]).encode())
    for sub, exts in KINDS.items():
        for p in sorted((STATIC / sub).rglob("*")):
            if p.is_file() and p.suffix in exts and not p.name.startswith("."):
                files[p.relative_to(STATIC).as_posix()] = digest(p.read_bytes())
    return files


def write(data: dict):
    tmp = OUT.with_name(f".web-push.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        # 8778 的查看器以 ccviewer 跑：新文件的访问控制列表照 index.html 抄一份，不然它可能读不到（xedit.py 同样这么做）
        acl = subprocess.run(["getfacl", "-p", "--", str(STATIC / "index.html")], capture_output=True, text=True, check=True).stdout
        subprocess.run(["setfacl", "--set-file=-", "--", str(tmp)], input=acl, capture_output=True, text=True, check=True)
        os.replace(tmp, OUT)
    finally:
        if tmp.exists():
            tmp.unlink()


def main():
    ap = argparse.ArgumentParser(description="把改好的前端推给开着的页面")
    ap.add_argument("--note", default="", help="这次改了什么（记在 web-push.json 里）")
    ap.add_argument("--dry-run", action="store_true", help="只打印开着的页面会怎么更新，不写")
    args = ap.parse_args()
    old = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else None
    files, prev = manifest(), (old or {}).get("files", {})
    changed = sorted(k for k in set(prev) | set(files) if prev.get(k) != files.get(k))
    if old and not changed:
        print("和上次推的一样，没有要推的")
        return
    css = [k for k in changed if k.startswith("css/")]
    hard = [k for k in changed if not k.startswith("css/") and k != "index.html#app"]
    if not old:
        print("第一次推：已经开着的页面还是旧代码、不认它，刷新过一次以后，之后的推送才会自动更新")
    elif hard:
        print("开着的页面换不上，要用户自己刷新（不替用户刷新，这一页之后的推送也不再换）：" + "、".join(hard))
        if css or "index.html#app" in changed:
            print("同一次还改了样式或模板，也等用户刷新时一起换上")
    else:
        if css:
            print("开着的页面当场换样式：" + "、".join(css))
        if "index.html#app" in changed:
            print("开着的页面当场换模板（index.html 的 #app），不刷新")
    if args.dry_run:
        print("（试运行，没写）")
        return
    data = {"v": (old or {}).get("v", 0) + 1,
            "at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
            "note": args.note, "files": files}
    write(data)
    print(f"已推送第 {data['v']} 版（{data['at']}，北京时间）")


if __name__ == "__main__":
    main()
