"""这个查看器实例是谁的：运行时数据放在哪、能用哪些号、界面上怎么称呼用它的人。

同一份代码可以以不同的系统用户跑成几个实例（查看器和 Claude 可以是同一个用户，也可以分开，见下面的 run_as），
各实例不一样的地方都集中在这里，别处一律从这里取：
- 数据目录：环境变量 CC_VIEWER_DATA 指定；不设时，以代码目录的主人运行、家目录下有 .cc_viewer/instance.json 就用 ~/.cc_viewer，
  否则是代码目录（开源版刚拿到手、还没建数据目录时；别的系统用户一律显式设环境变量）。所有运行时小文件
  （标签、选的号和模式、额度、调用记录……）都写在这里。用环境变量而不用命令行参数，是因为状态栏脚本
  由 Claude Code 拉起，只能从环境里拿到它。
- 账号表、不能用的号、称呼：数据目录里有 instance.json 就按它来，没有就用下面 else 里的默认值（单用户、只有一个用默认配置目录的号）。它长这样：
    {"accounts": {"cc1": "~/.claude-1", "cc2": "~/.claude-2"}, "banned": {"cc2": "已被封"}, "call": "用户",
     "users": true, "admins": ["小明"], "free": ["cc1"]}
  accounts 的值是这个号的 Claude Code 配置目录（null 表示不设 CLAUDE_CONFIG_DIR 的默认目录），顺序就是界面上的顺序。
  CLI 经 claude_via_bashrc.sh 启动：~/.bashrc 里有和号同名的别名就用别名，没有就直接运行 claude，配置目录按这里设。
- 用户（见 users.py）：users 为 true 是多用户实例，网页上能注册登录、不登录就是游客；不写就是单用户，
  谁打开都是同一个人（界面上的称呼见 call）。admins 是查看器账号的用户名。
  admins_only 写一串号：只有查看器账号看得到、用得了，别人的选号下拉、额度面板、自动挑号里都没有，指名要用也拦下（ADMINS_ONLY）。
  no_auto 写一串号：自动挑号一律不挑（新建会话、冷了回来、压缩后、被拦下切号、子会话、派活、对外接口），账号表里照样列着、指名照样能用（NO_AUTO）。限量号是额度有限、按点数记账的号（不一定是花钱买的；用它的调用记进会话归属用户的账本）：
  accounts 里的号默认都是限量号，只有写进 free 的才是免费号；
  free 必须写（没有免费号就写 []），旧配置没写 free、又有不在 paid 里的号时启动就报错，免得它们以前免费的花费被补扣。
  paid 写成 {"cc2": "2026-10-10T16:47:25+08:00", "cc3": null}：值是从什么时候起算限量号（null 是一直都是，新号不写进来也一样）。
  账本每次都按名单把全部历史重算一遍，免费号改成限量号时要从 free 里拿掉、在 paid 里写上这个时刻，
  不写的话它以前免费时的花费就会被补记进账本。
  terminal_owner 写一个用户名：没记主人的会话（终端里建的）都算他的、只有他自己看得到，
  后台循环再把它们正式记到他名下（账本按记下的主人找会话）。运行 Claude 的系统用户只有一个人在用时才写；
  好几个人共用一个运行 Claude 的系统用户时，终端里建的会话认不出是谁的，不写，照旧是无主会话。
- 上游代理（必填）：proxy_port 写本机一个 HTTP 代理的端口（比如 7890），查看器拉起的 CLI、刷新额度、查平台余额都经它出网，所有号走同一个。
  没写就拒绝启动，不会悄悄直连。确实要直连，得在 instance.json 里亲手写上 "allow_direct": true（模板里是 false），
  像开服前签 EULA 一样，表示知道直连时服务商会直接看到这台机器的出口地址；打开了也是写了 proxy_port 就照样经代理。
  号多、要分开走不同代理时，proxy_table 写一张端口表的路径：每行「系统用户 号 端口」，号写 * 是这一组的默认端口，
  系统用户是 run_as（没写就是跑查看器的用户）。表里有的号走自己的端口，没有的走这一组的默认端口，表里没有默认端口再看 proxy_port。
  proxy_info 写一份 {"端口": {"tag": 节点名, "region": 地区}} 的 JSON 的路径，账号面板上照它写节点和地区。
  环境变量 CC_PROXY_TABLE 能临时换一张端口表（测试用）。
- 机器在界面上的叫法：host_name 写成 "实验室服务器" 这样，界面和报错里提到查看器所在的机器时用它；不写是「服务器」。
- 只准经别名启动：alias_only 写 true 时，~/.bashrc 里没有和号同名的别名就拒绝启动 CLI；不写是没有别名就直接运行 claude，
  配置目录按 accounts 设。别名里管着代理、账号这些启动约束时打开，免得哪个号漏配别名就绕了过去。
- 看板娘：xxlb 写 true 表示已经自己放好了 static/live2d/xxlb/ 的模型和 Live2D 运行库（开源版不带，见 static/js/xxlb.js），
  新会话页才画她；不写就不去请求这些文件。
- Antigravity 入口：antigravity 写 true 时网页上显示 Antigravity 的入口（只读模式照旧不显示）；不写就不显示。
- 网页图标：icon_theme 写 "pink" 这样（make_icons.py 的 THEMES 里有的、static/icons/ 下有那一套），标签页和装到桌面的图标用换了发色的那套，
  同一台机器上开着几个实例时一眼分得清；不写或那套不在就用原来的。
- 电脑通路：pc_setup_url 写装电脑脚本、卸载脚本对外的地址（比如 "https://example.com"，不带结尾的斜杠），
  设备页给的卸载命令从这里下；不写就用打开设备页时的地址。
- 分享链接的地址：share_url 写成 "https://example.com" 这样（不带结尾的斜杠），主动分享时签发的只读链接在它后面接 /share/<随机凭证>。
  不写就用复制的人当时打开页面的地址；局域网地址发给校外的人是打不开的，所以给别人用的实例要写公网入口。
- 额度换算：quota 写成 {"pts_per_five": 1.96, "five_in_week": 0.133}。pts_per_five 是这组号 5 小时额度的 1% 合多少点
  （点数单价见 points_rates.json；关了计费标记时，同样的 token 只扣一半 5 小时额度，要另写这个数），
  five_in_week 是 5 小时窗口的 1% 约合本周额度的百分之几。血条按本周砍短、预定额度的定价和折算、预测拦截都用这两个数；
  不写就是 1 和 0.071。
  查看器里所有 Claude 号的 1% 都是一个 Pro 号的 1%。个别号的套餐比 Pro 大（比如升成 Max 5x），按号写名义倍数在 quota_of 里：
  {"cc2": {"scale": 5}}（five_in_week 也可以单写，没写按 quota 的）。这个号的官方读数乘上倍数，满额是 500%（plan_scale、server.quota 的 cap），
  预定、拦截、挑号都按这个单位，5 小时 1% 照旧合 pts_per_five 那么多点。热重读当场换上（reload），
  这个号上还没过期的预定由 server 列进日志（reserve.conversion_report）。token 单价和账本不看这些数；GPT 号照旧写在 gpt 里。
  没有 5 小时限额、只有本周额度的套餐（Max 20x 现在的政策：只有周限额，是 Pro 的 10 倍）再写 "week_only": true，
  比如 {"cc5": {"scale": 10, "week_only": true}}：它和 GPT 的周限额号一起进 WEEK_ONLY，官方接口照样报的 5 小时读数不算数（server.quota 去掉），
  血条画本周的、只能周预定、拦截只看本周、开窗服务不给它开窗；计价单位照旧是 Pro 的 5 小时 1%（pts_per_five、five_in_week 按 quota 的）。
  两种窗口倍数不一样的套餐（Max 20x：5 小时是 Pro 的 20 倍、周额度是 10 倍）再写 "week_scale"，比如 {"cc5": {"scale": 20, "week_scale": 10}}：
  scale 只管 5 小时，本周读数乘 week_scale、满额 100 × week_scale（week_scale、server.quota、reserve.plan 的 weekCap）；不写就和 scale 一样。
- 运行 Claude 的系统用户：run_as 写成 "claude-runner" 这样。会话记录、各号的配置目录、工作目录都在他名下，查看器拉起 CLI、
  读写那边的文件都换成他的身份（见 hostfs.py）；不写就是跑查看器的这个用户自己。多人共用时让查看器以专用用户运行、
  Claude 以 run_as 运行，大家的 Claude 就碰不到查看器的数据。
  账号表里的 ~ 按这个用户的家目录展开（HOME）。
- Claude 那边的数据目录：guest_data 写成 "~/.cc_viewer"。状态栏脚本跟着 Claude 以 run_as 的身份跑，记的额度和调用
  写在这里，查看器定时收进自己的数据目录（inbox.py）；刷新额度用的空目录（.usage_cwd，各号都信任过）也在这里。
  不写就是数据目录本身。
- 登录 cookie 的名字：cookie 写成 "ccv_5464fb36" 这样。不写就按数据目录的路径算（users.COOKIE）；数据目录搬了家
  （比如换了运行查看器的系统用户），要写上搬家前的名字，浏览器里已有的登录才照样认得，不用都重新登录。
- ssh 门卫的套接字：gw_socket，见下面 GW_SOCKET 和 sshgw.py。
- 注入的说明（代替 Claude 那边的全局 CLAUDE.md）：instructions 写一个文件的路径，
  共用环境的网页会话拉起 CLI 时现读、接在系统提示词后面；不写就不注入。人设卡接口 ccpersona 的套接字：persona_socket，
  不写就放在数据目录里按端口起名；数据目录别人进不去时（分了 run_as）要写一个运行 Claude 的用户进得去的地方。都见 personas.py。
- GPT 号：gpt 写成 {"gpt1": {"codex_home": "~/.codex", "five_in_week": 0.155}}。GPT 号照样是 Claude Code，
  只是别名里把 ANTHROPIC_BASE_URL 指到本机的翻译层（翻译层自备，不在本仓库里；bridge_port 写它的端口，不写是 18765），
  由它转到 ChatGPT 的 Codex 后端，用的是 codex_home 里 Codex 的 ChatGPT 登录（额度也拿这份登录去查，见 usage_probe.py）。
  登录和翻译层都在查看器自己这边（分了 run_as 时 Claude 那边读不到），所以 codex_home 的 ~ 按查看器自己的家目录展开。
  five_in_week 是这个号自己的换算（ChatGPT Plus 的 5 小时窗口用满约合本周的 15.5%，按 Codex 历史记录估的），
  pts_per_five 也可以单写；不写就按周额度同价算（GPT 号用满一周和这组的 Claude 号用满一周一样贵），
  即 PTS_PER_FIVE × 这个号的 five_in_week ÷ FIVE_IN_WEEK。GPT 模型的单价表写的是「GPT 号 5 小时额度的 1%」，
  读单价时乘这个数换成点（GPT_SCALE、rates.load）。
  每个 GPT 号有自己的 ChatGPT 登录，翻译层也是一个号一份：bridge_port 可以写在号里，不写就用实例的 bridge_port。
  没有 5 小时限额、只有本周额度的号（比如 ChatGPT Pro）写 "week_only": true。
  所有 GPT 号用同一套 token 单价，所以它的 5 小时 1% 只是个计价单位，合的点数和别的 GPT 号的一样（GPT_SCALE），
  five_in_week 写这个单位约合它本周额度的百分之几（必须写）。预测拦截、预定都按本周额度算，血条画本周的。
  display_scale 只管展示（正数，可以不写）：选号卡片上这个号的百分比乘它给人看，用在计价单位和套餐实际大小对不上、又不想动计费的号上；
  计费、预定、拦截、排序一概不用它（/api/quota 的 displayScaleOf，quota.js 的 gptDisplay）。
- 网页对话的默认权限模式：default_mode 写成 "bypassPermissions" 这样，用在没选过权限模式的会话和新会话标签页上；不写是 auto。
  （auto 在 GPT 号上按 dontAsk 跑，用户在聊天里说「允许」不生效，多人共用时可以考虑 bypassPermissions。）
- 网页对话的默认思考强度：default_effort 写成 "high"。会话没选过强度、CLI 读的那份 Claude Code 设置里
  也没给这个模型写强度时，拉起 CLI 就带 --effort 这一档；设置里写了的照设置（CLI 自己的默认是 medium）。
- 每人一个工作目录：user_dirs 写 true，共用环境的新会话页上次停在家目录或没选过时，工作区填 家目录/<账号目录>（没有就当场建），
  账号目录就是网页账号名，带 @ 的取 @ 前面那段（见 server.user_dir）。Claude Code 的自动记忆按工作目录分，大家都在家目录里开会话，
  记忆就全堆进同一份、每个会话都读进来，所以分人开。
- 网页对话的默认模型：default_model 写成 "claude-opus-5-5"。Claude 号的会话没选过模型、CLI 读的那份设置里也没写 model 时，
  拉起 CLI 就带 --model 这个模型，界面上也照它写；设置里写了的照设置。
- 限时特惠：promo 写成 {"gpt2": {"from": "2026-10-13T22:24:00+08:00", "until": "2026-10-16T21:55:03+08:00",
  "factor": 0.1, "label": "特惠 1折"}}。这段时间里在这个号上发的调用，花费照单价算，只有 factor 那几成进账本（界面上红的，有预定就由预定付、变蓝），
  其余免掉（绿的，不扣钱也不扣预定）；预定按原价收，不受特惠影响。
  额度本身（预测拦截、预定能订多少、拟合）照旧，不打折。到点自动恢复，网页上的标签也跟着消失。
  一个号有好几段时写成一串：{"gpt3": [{...第一段...}, {...第二段...}]}，几段重叠取低的。
  免掉的那几成要有绿条（大家共用的额度）来出，绿条不够就少免、用完了就不免（见 reserve._settle）。
- 自动特惠：auto_promo 写成 {"since": "2026-10-18T05:00:00+08:00", "hours": 24, "factor": 0.5, "label": "特惠半价"}，
  Claude 限量号（AUTO_ACCOUNTS）在本周额度重置前 hours 小时里自动按 factor 进账本，规矩和限时特惠一样，两个都在取低的（reserve.promo_factor）。
  再写 "official_since": "2026-10-23T..." 的话，从这一刻起自动特惠只给号主是查看器账号的号（官方号），
  别人名下的号由号主自己在预定面板里定折扣（reserve.set_owner_promo）；这一刻以前已经免掉的照旧算，不补扣。
  也可以按时间分成好几段写成一串：[{"since": ..., "until": "2026-11-13T18:30:00+08:00", ...}, {"since": "2026-11-13T18:30:00+08:00", "factor": 0.7, ...}]，
  每段 since 起、until 止（不写 until 是一直往后），各段各管各的时间，重叠的取低的；only / except 写一串号，这一段只给这些号 / 不给这些号。
  过去的段原样留着、以前免掉的不补扣：要关就给当前这段写上 until，要调整就从某一刻起另开一段。热重读认，但只认不改到已经过去的时间的改动（reload）。
- 号的到期时间：expires 写成 {"cc3": "2026-11-08T15:26:00+08:00"}，到期以后才开始的周和窗口不能预定（见下面 EXPIRES）。
- 号主：owners 写成 {"gpt3": {"user": "小明", "since": "2026-10-21T03:00:00+08:00"}, "cc1": {"user": "admin"}}。
  从 since 起（不写就是从头），谁在这个号上花了钱，同样的数记进号主的收入（见 users.earnings）；号主自己用就是先扣后收。
- 远端回环：remote_loops 写成 {"cc2（API回环）": {"account": "cc2", "url": "http://127.0.0.1:8787",
  "key_file": "/绝对路径"}}。用同一台机器上另一个实例的回环时，每个入口一把只开那个号的密钥，网页端选哪个入口就带哪把钥匙；
  请求直接打那个实例的本机接口，不读那边的登录文件，也不让那边的 API 端自动换号。remote_gpt 写一个 GPT 号列表，
  表示翻译层在本机、直接经闸门连（不靠 .bashrc 别名）。
- 个人记忆：memory 写 true，共用环境的网页会话不管工作目录在哪，都拼进会话所属用户自己的用户级记忆（查看器保管，相当于他自己的
  用户级 CLAUDE.md），会话里用 ccmem 读写（convo/memory.py）；原生自动记忆、项目的 CLAUDE.md 照常。独立环境没有这一段。
- 回忆搜索：recall 写 true，共用环境里查看器账号的网页会话在系统提示词里多一段 sessions.py grep 的用法（chat.VIEWER_RECALL）。
  这个脚本要读查看器的数据目录，默认的写法（本机直接运行 sessions.py）只有 Claude 以跑查看器的这个用户运行时才能用。
  分了 run_as 的实例要另写 recall_cmd：会话里运行的回忆命令（到 sessions.py 为止，后面接 grep 和参数），
  比如 "ssh <查看器账号在设备页登记的、以跑查看器的用户登录本机的连接> /路径/python /路径/sessions.py"。门卫只让登记这条连接的账号用它，
  别的用户的会话照旧读不到。
- 普通用户回忆：recall_users 写 true，共用环境里会话主人不是查看器账号的网页会话在系统提示词里多一段 ccrecall 的用法
  （chat.VIEWER_RECALL_USER），ccrecall 经人设卡接口的套接字由查看器以自己的身份只搜本实例里主人是他的会话（sessions.serve_request）。
  不写就不给说明，普通用户敲 ccrecall 会被拒；查看器账号敲 ccrecall 不受它限制（搜本实例全部会话），系统提示词里照旧只有上面那段。
- 待办共用：todos_shared 写成 {"file": "/绝对路径/todos.json", "users": {"网页账号": "共用文件里的名字"}}，
  这几个网页账号的待办不存本实例的数据目录，存进那份共用文件里右边那个名字底下；两个实例写同一个文件、同一个名字，就是同一份（见 todos.py）。
- 频道：channels 写成 {"file": "/绝对路径/channels.json"}，会话之间的群聊存在这份文件里；两个实例写同一份就互通
  （目录要给两边的系统用户开 ACL，见 channels.py）。不写就不开频道。
- 吃什么：eat 写成 {"dir": "/绝对路径/目录", "center": {"lat", "lng", "name"}, "amap": {"key", "code"}}，店铺、点评、照片存在这个目录里；
  两个实例写同一个目录就互通（目录给两边的系统用户开 ACL，见 tools/eat.py）。center 是拿不到定位时按哪儿算距离（高德坐标），
  amap 是高德开放平台的 Key 和安全密钥（还没有就不写）。不写 eat 就不开。
只用标准库：状态栏脚本、只读模式下都能放心导入。
"""
import json
import re
import os
import pwd
import sys
from datetime import datetime
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
def _default_data() -> Path:
    """不设 CC_VIEWER_DATA 时的数据目录：以代码目录的主人运行时，家目录的 .cc_viewer 里有 instance.json 就是它，否则是代码目录。
    只认代码目录的主人：别的系统用户家目录里也可能有 .cc_viewer/instance.json，但那是别的实例的服务定义、状态栏命令、
    crontab 显式指过去的，不设环境变量的进程照旧认代码目录，不悄悄认到别的实例的数据上。
    以 instance.json 在不在为准、不看目录在不在：挪数据目录时新目录先建好（服务定义的输出文件要先有地方写），
    instance.json 最后才挪进去，那一刻所有不设环境变量的进程（状态栏、回忆、开窗服务、重启脚本）一起换过去。"""
    home = Path.home() / ".cc_viewer"
    if os.getuid() == CODE.stat().st_uid and (home / "instance.json").is_file():
        if (CODE / "instance.json").is_file() and home.resolve() != CODE:
            # 两边都有说明挪了一半：照新位置走，但要说出来，不能悄悄有两份数据
            print(f"注意：{home} 和代码目录 {CODE} 里都有 instance.json，用的是 {home}；代码目录里那份是挪数据目录剩下的，核对后挪走",
                  file=sys.stderr)
        return home
    return CODE


DATA = Path(os.environ.get("CC_VIEWER_DATA") or _default_data()).expanduser().resolve()

_file = DATA / "instance.json"
# 自助加的号（accounts/selfadd.py）：用户在网页上把自己的 Amazon Quick 订阅接进来，登记不进原稿
# （原稿归管理员，查看器写不了），写在数据目录的 selfadd/accounts.json 里，读配置时并进 accounts、api、owners、paid、banned，
# 之后和原稿里写的号一模一样地参与号表、计价、号主、下架和热重读。只有配置里写了 self_add 才读这份；原稿里已有同名的号以原稿为准。
SELF_FILE = DATA / "selfadd" / "accounts.json"


def _with_self_added(conf: dict) -> dict:
    if not (conf.get("self_add") or conf.get("native_self_add")) or not SELF_FILE.exists():
        return conf
    saved = json.loads(SELF_FILE.read_text())
    conf = dict(conf)
    for name, entry in (saved.get("native_accounts") or {}).items():
        if name in conf.get("accounts", {}) or name in (conf.get("native_accounts") or {}):
            continue
        conf["native_accounts"] = {**(conf.get("native_accounts") or {}), name: entry["config"]}
        conf["owners"] = {**(conf.get("owners") or {}), name: entry["owner"]}
    extra = saved.get("accounts") or {}   # 在却读不了就报错停下，和配置文件一样
    conf = dict(conf)
    for name, e in extra.items():
        if name in conf.get("accounts", {}):
            print(f"自助加的号 {name} 和配置原稿里的同名号撞了，以原稿为准", file=sys.stderr, flush=True)
            continue
        conf["accounts"] = {**conf["accounts"], name: e["dir"]}
        conf["api"] = {**(conf.get("api") or {}), name: e["api"]}
        conf["owners"] = {**(conf.get("owners") or {}), name: e["owner"]}
        if isinstance(conf.get("paid"), dict):
            conf["paid"] = {**conf["paid"], name: None}
        elif isinstance(conf.get("paid"), list):
            conf["paid"] = [*conf["paid"], name]
        if e.get("banned"):
            conf["banned"] = {**(conf.get("banned") or {}), name: e["banned"]}
    return conf


_conf: dict = {}
if _file.exists():
    # 文件在却读不了、格式不对，就直接报错停下：不能悄悄当成默认配置，拿错号去用
    _conf = _with_self_added(json.loads(_file.read_text()))
    _accounts, BANNED, CALL = _conf["accounts"], _conf.get("banned", {}), _conf.get("call", "用户")
    _paid = _conf.get("paid", [])
    MULTI, ADMINS = bool(_conf.get("users")), set(_conf.get("admins", []))
    # 号默认是限量号，只有写进 free 的才免费（老版本反过来，加号漏写 paid 就悄悄成了免费号）。
    # 没写 free 的旧配置里，不在 paid 里的号原来是免费的，照新规矩会变成限量号、账本按全部历史补扣，所以直接报错停下，要写清楚
    if "free" not in _conf and (_old_free := [a for a in _accounts if a not in _paid]):
        raise ValueError(f"instance.json 没写 free：号默认是限量号，{'、'.join(_old_free)} 以前按免费号算，"
                         "照旧免费就写进 free，要收钱就写进 paid 并写上起算时刻")
    FREE: set[str] | None = set(_conf.get("free", []))
    if _bad := [a for a in FREE if a not in _accounts or a in _paid]:
        raise ValueError(f"instance.json 的 free 里 {'、'.join(_bad)} 不在 accounts 里，或者同时写进了 paid")
    # 号 → 从这个 unix 秒起才是限量号；不在表里的一直都是
    PAID_SINCE = {a: datetime.fromisoformat(t).timestamp() for a, t in _paid.items() if t} if isinstance(_paid, dict) else {}
    SHARE_URL = _conf.get("share_url")
    _quota = _conf.get("quota", {})
else:
    # 没有 instance.json 时的默认值：单用户，只有一个号，用 Claude Code 的默认配置目录（~/.claude）
    _accounts = {"claude": None}
    BANNED = {}   # 不能用的号和原因，列出来但不许选
    CALL = "用户"
    # 单用户：只有一个人，没有限量号（FREE 为 None 表示全部免费）
    MULTI, ADMINS, FREE, PAID_SINCE = False, set(), None, {}
    SHARE_URL = None   # 自己发给自己的设备，用当时打开页面的地址就行
    _quota = {}
# 5 小时额度的 1% 合多少点；5 小时窗口的 1% 约合本周额度的百分之几。默认 1 点按定义就是 5 小时的 1%；
# 0.071 是从 quota_history.jsonl 估的（23 组，单组 0.049～0.090）
PTS_PER_FIVE: float = float(_quota.get("pts_per_five", 1.0))
FIVE_IN_WEEK: float = float(_quota.get("five_in_week", 0.071))
RUN_AS: str | None = _conf.get("run_as")
DEFAULT_MODE: str = _conf.get("default_mode") or "auto"   # 网页对话没选过权限模式时用它（server.py 启动时核对是不是认得的模式）
# 网页对话没选过思考强度、Claude Code 设置里也没给这个模型写强度时，拉起 CLI 带的 --effort（server.launch_effort）；
# 不写就不带，按 CLI 自己的默认（medium）。server.py 启动时核对是不是认得的一档
DEFAULT_EFFORT: str | None = _conf.get("default_effort")
# Claude 号的网页对话没选过模型、Claude Code 设置里也没写默认模型时，拉起 CLI 带的 --model（server.launch_model）；
# 不写就不带，按 CLI 自己的默认。GPT 号的默认模型由启动脚本定（GPT_MODELS 的第一个），不归它管。server.py 启动时核对
DEFAULT_MODEL: str | None = _conf.get("default_model")
USER_DIRS: bool = bool(_conf.get("user_dirs"))
# 自助加号（accounts/selfadd.py）：写成 {"names": {"prefix": "aws", "from": 4, "to": 20}, "ports": [18900, 18999], "proxy_port": 7894,
#  "quickproxy": 程序路径, "gateway": CLIProxyAPI 路径, "register_url": 注册网址, "rates": {in, out, cr, cw, cw1h},
#  "judge": {url, key_file, model}（可选，quickproxy 判上游是不是拒绝调工具用的便宜模型，见 accounts/selfadd.py 的 _judge_env）}。
# names 是管理员预先在 Claude 那边备好号目录、别名、启动脚本名单和代理端口表的号名，查看器只在这里面挑；不写就不开放
SELF_ADD: dict | None = _conf.get("self_add") or None
if SELF_ADD:
    _need = ("names", "ports", "proxy_port", "quickproxy", "gateway", "rates")
    if _miss := [k for k in _need if k not in SELF_ADD]:
        raise ValueError(f"instance.json 的 self_add 缺了 {'、'.join(_miss)}")
    if not all(k in SELF_ADD["rates"] for k in ("in", "out", "cr", "cw")):
        raise ValueError("instance.json 的 self_add.rates 要写 in、out、cr、cw（元/百万 token）")   # 每人一个工作目录（server.user_dir），见开头
COOKIE: str | None = _conf.get("cookie")
# 终端里建的会话归谁（见开头 users 的说明）。只在多用户实例里有意义，写错了地方就报错停下，不能当成那些会话有人管着
TERMINAL_OWNER: str | None = _conf.get("terminal_owner")
if TERMINAL_OWNER and not MULTI:
    raise ValueError("instance.json 写了 terminal_owner，却没开 users：单用户实例里所有会话本来就是那一个人的")
# ssh 门卫（sshgw.py）的 Unix 套接字，gw_socket 写成 "/srv/cc-viewer/gw/ssh.sock" 这样；不写就不开门卫。
# 套接字所在的目录要让运行 Claude 的那个用户进得去（一路 711），里面只放套接字（人设卡接口的 persona.sock 也可以放在那里）
GW_SOCKET: str | None = _conf.get("gw_socket")
INSTRUCTIONS: str | None = _conf.get("instructions")       # 共用环境注入的说明（见开头）
PERSONA_SOCKET: str | None = _conf.get("persona_socket")   # ccpersona 的套接字（见开头）
RECALL: bool = bool(_conf.get("recall"))                    # 提示词里给不给回忆搜索的用法（见开头）
MEMORY: bool = bool(_conf.get("memory"))                    # 查看器代管每个用户的用户级记忆（见开头，memory.py）
RECALL_CMD: str | None = _conf.get("recall_cmd")            # 会话里运行回忆的命令，不写是本机直接运行 sessions.py（见开头）
RECALL_USERS: bool = bool(_conf.get("recall_users"))        # 普通用户能不能用 ccrecall 回忆自己的会话（见开头）
TODOS_SHARED: dict | None = _conf.get("todos_shared")       # 待办共用的文件和账号对应（见开头）
CHANNELS: dict | None = _conf.get("channels")               # 频道存在哪份文件（见开头）
EAT: dict | None = _conf.get("eat")                         # 吃什么存在哪个目录（见开头）
# 群聊会话（groupchat.py）开放给哪些网页账号：写 true 是所有人，写成列表只给这几个，
# 写空列表或 false 就谁都不开，不写也是谁都不开
_group_users = _conf.get("group_users", [])
GROUP_USERS: bool | list = True if _group_users is True else list(_group_users or [])
# 运行 Claude 的那个用户的家目录。没分 run_as 时按环境变量 HOME 来
HOME: str = pwd.getpwnam(RUN_AS).pw_dir if RUN_AS else str(Path.home())


def expand(p: str) -> str:
    """~ 开头的路径按运行 Claude 的那个用户的家目录展开（查看器自己不一定是这个用户）。"""
    return HOME + p[1:] if p == "~" or p.startswith("~/") else str(Path(p).expanduser())


GUEST_DATA = Path(expand(_conf["guest_data"])) if _conf.get("guest_data") else DATA
ACCOUNTS: dict[str, str | None] = {a: expand(d) if d else None for a, d in _accounts.items()}

# 原生号不混进Claude启动目录表；收费仍复用PAID/PAID_SINCE和账号专属人民币价。
NATIVE: dict[str, dict] = _conf.get('native_accounts') or {}
if not isinstance(NATIVE, dict):raise ValueError('native_accounts 必须是对象')
for _a, _n in NATIVE.items():
    if not isinstance(_a,str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,59}',_a) or _a in ('native-unassigned','native-history') or _a.startswith('native-unpriced-') or _a in ACCOUNTS:
        raise ValueError('原生账号名称不合法或与普通账号重复')
    if not isinstance(_n,dict) or not isinstance(_n.get('rates'),dict) or not _n['rates']:
        raise ValueError(f'原生号 {_a} 必须配置独立人民币单价')
    try:
        _since=datetime.fromisoformat(_n['since'])
        if _since.tzinfo is None:raise ValueError('缺时区')
    except (KeyError,TypeError,ValueError):raise ValueError(f'原生号 {_a} 必须明确含时区的定价生效时刻') from None
    PAID_SINCE[_a]=_since.timestamp()
    for _m,_r in _n['rates'].items():
        if not isinstance(_m,str) or '@' in _m or not isinstance(_r,dict) or any(type(_r.get(k)) not in (int,float) or not 0<=_r[k]<1e9 for k in ('in','cw','cr','out')):
            raise ValueError(f'原生号 {_a} 的单价必须完整且为有限非负数')

# 回环只是同一订阅的另一个入口，不增加号池容量，也不能指向另一个回环。
API_ENTRIES: dict[str, dict] = _conf.get("api_entries") or {}
for _name, _entry in API_ENTRIES.items():
    _base = _entry.get("account") if isinstance(_entry, dict) else None
    if _name in ACCOUNTS or _base not in ACCOUNTS or _base in API_ENTRIES:
        raise ValueError(f"API入口 {_name} 必须使用独立名称并指向现有底层账号")
    if _base in (_conf.get("gpt") or {}) or _base in (_conf.get("api") or {}):
        raise ValueError(f"API回环 {_name} 当前只支持Claude订阅账号")
    ACCOUNTS[_name] = ACCOUNTS[_base]
    if _base in PAID_SINCE:
        PAID_SINCE[_name] = PAID_SINCE[_base]
    if _base in BANNED:
        BANNED[_name] = BANNED[_base]
    elif not (_conf.get("api_gateway") or {}).get("enabled") or _base not in (_conf.get("api_gateway") or {}).get("accounts", []):
        BANNED[_name] = "API回环未开放"


# 隐藏原生入口只影响网页选号；底层号仍供网关、认证和历史记账使用。
WEB_ENTRIES: dict[str, str] = {}
for _name, _entry in API_ENTRIES.items():
    if _entry.get("hide_base"):
        _base = _entry["account"]
        if _base in WEB_ENTRIES:
            raise ValueError(f"{_base} 只能指定一个替代原生入口的API回环")
        WEB_ENTRIES[_base] = _name


def web_account(account):
    return WEB_ENTRIES.get(account, account)


def base_account(account):
    return (API_ENTRIES.get(account) or {}).get("account", account)


# 查看器账号专属的号（instance.json 的 admins_only，比如查看器账号自己拿来测东西的号）：
# 只有 admins 里的网页账号看得到、用得了。不按号主做，是因为号主那套（替他订满额度）别人照样看得到这个号
ADMINS_ONLY: set[str] = set(_conf.get("admins_only") or [])
if _bad := [a for a in ADMINS_ONLY if a not in ACCOUNTS and a not in NATIVE]:
    raise ValueError(f"instance.json 的 admins_only 里 {'、'.join(_bad)} 不在 accounts 里")


def admins_only(account) -> bool:
    """这个号（连同它的回环入口）是不是只给查看器账号。"""
    return base_account(account) in ADMINS_ONLY


# 远端回环：把同一台机器上另一个实例已经做成回环的号当成本地账号用。每个入口一把只开那个号的密钥，
# 网页端选哪个入口就带哪把钥匙发请求，那边没有可换的号；请求直接打那个实例的本机接口，不碰那边的登录文件。
# remote_loops 写成 {"cc2（API回环）": {"account": "cc2", "url": "http://127.0.0.1:8787", "key_file": "/绝对/路径"}}。
# 账号表里加的这份用默认的 ~/.claude 配置目录，计价、模型和会话都照 Claude 号走。
_remote = _conf.get("remote_loops") or {}
if not isinstance(_remote, dict):
    raise ValueError("instance.json 的 remote_loops 必须是对象")
REMOTE: dict[str, dict] = {}
for _name, _r in _remote.items():
    _r = _r if isinstance(_r, dict) else {}
    _url, _key = _r.get("url"), _r.get("key_file")
    _upstream = _r.get('billing') == 'upstream'
    # 远端统一结算的号沿用本机同名的 API 号或 GPT 号配置（模型、历史单价），所以可以和账号表同名
    _metered = _name in (_conf.get('api') or {}) or _name in (_conf.get('gpt') or {})
    if (_name in ACCOUNTS and not (_upstream and _metered)) or not isinstance(_url, str) or not re.fullmatch(r'http://127\.0\.0\.1:[0-9]+', _url):
        raise ValueError(f"远端回环 {_name} 名称重复，或者 url 不是本机 http 地址")
    if _upstream:
        if not _metered or _name in (_conf.get('remote_gpt') or []) or not _r.get('account') or not _r.get('user'):
            raise ValueError(f'{_name} 远端结算必须是 API 号或 GPT 号（不能同时写在 remote_gpt 里），并指定固定账号和本地使用者')
    if not isinstance(_key, str) or not _key.startswith("/"):
        raise ValueError(f"远端回环 {_name} 的 key_file 必须是绝对路径")
    REMOTE[_name] = {"account": str(_r.get("account") or ""), "url": _url, "key_file": _key,
                     **({'billing': 'upstream', 'user': str(_r['user'])} if _upstream else {})}
    ACCOUNTS.setdefault(_name, None)


def remote_billed(account):
    """当前路由是否在上游结算；历史归属按每条调用的来源判断，不能靠安装配置的时刻划线。"""
    return REMOTE.get(account, {}).get('billing') == 'upstream'


# 限量号：没写进 free 的号全是（回环跟着底层的号走）
PAID: set[str] = (set() if FREE is None else {a for a in ACCOUNTS if base_account(a) not in FREE}) | set(NATIVE)

# 上游代理（见开头的说明）：写了 proxy_port 就经本机这个 HTTP 代理出网，所有号走同一个。
# 没写又没亲手打开 allow_direct 时，server 启动就退出（server.py 解析完参数先查），proxy_port() 也抛错：
# 出网的地方都从 proxy_port() 取端口，哪一处漏了检查也拿不到「直连」这个结果
# 端口表（proxy_table）：这一组（run_as，没写是跑查看器的用户）的号各走各的端口，号写 * 的是这一组的默认端口
_table = os.environ.get("CC_PROXY_TABLE") or _conf.get("proxy_table")
PROXY_TABLE: Path | None = Path(_table).expanduser() if _table else None
_group = RUN_AS or pwd.getpwuid(os.getuid()).pw_name
_ports: dict[str, int] = {}
_table_default: int | None = None
if PROXY_TABLE:
    for _line in PROXY_TABLE.read_text().splitlines():   # 写了表却读不了就直接报错停下，不能当成没配代理
        _f = _line.split()
        if len(_f) >= 3 and not _f[0].startswith("#") and _f[0] == _group:
            if _f[1] == "*":
                _table_default = _table_default or int(_f[2])
            elif _f[1] in ACCOUNTS:
                _ports[_f[1]] = int(_f[2])
DEFAULT_PROXY_PORT: int | None = _table_default or (int(_conf["proxy_port"]) if _conf.get("proxy_port") else None)
ALLOW_DIRECT: bool = _conf.get("allow_direct") is True
NO_PROXY = ("没配上游代理，拒绝启动：在数据目录的 instance.json 里写上 proxy_port（本机 HTTP 代理的端口），号多时也可以写 proxy_table（见 instance.py 开头）。"
            f"还没有 instance.json 就先把代码目录里的 instance.example.json 复制成 {_file} 再改。"
            "确实要不经代理直连，在 instance.json 里亲手把 allow_direct 改成 true（服务商会直接看到这台机器的出口地址）")


def proxy_port(account: str) -> int | None:
    """这个号的网络通讯走本机哪个代理端口；None 是直连，只有 instance.json 亲手打开了 allow_direct 才会这样，没打开就抛错。
    原生 Antigravity 号（原生号表里的，以及自助登记还没核对完、照 native_self_add.names 起名的）不在号表里，端口表读不到它们那一行，
    写了 native_self_add.proxy_port 就走它，没写才退回这一组的默认端口。
    登录、查额度、开会话都经 convo.antigravity.profile 从这里取，同一个号始终一个端口；每次现读 _conf，热重读改了马上生效。"""
    a = base_account(account)
    port = _ports.get(a)
    if port is None and a not in ACCOUNTS:
        ns = _conf.get("native_self_add") or {}
        names = ns.get("names") or {}
        hit = re.fullmatch(re.escape(names["prefix"]) + r"(\d+)", a) if names.get("prefix") else None
        if ns.get("proxy_port") and (a in NATIVE or (hit and int(names.get("from", 0)) <= int(hit.group(1)) <= int(names.get("to", 10 ** 9)))):
            port = int(ns["proxy_port"])
    if port is None:
        port = DEFAULT_PROXY_PORT
    if port is None and not ALLOW_DIRECT:
        raise RuntimeError(NO_PROXY)
    return port


# 账号面板上显示的：代理端口（打开了 allow_direct 又没配代理时是 None，界面上写「直连」）
# 节点名和地区照 proxy_info 写，没写或读不了就空着（只是显示用）
_info_file = _conf.get("proxy_info")
try:
    _info = json.loads(Path(_info_file).expanduser().read_text()) if _info_file else {}
except (OSError, ValueError):
    _info = {}


def _proxy_row(account: str) -> dict | None:
    port = _ports.get(base_account(account), DEFAULT_PROXY_PORT)
    if port is None:
        return None
    i = _info.get(str(port)) or {}
    return {"port": port, "tag": i.get("tag"), "region": i.get("region", "")}


PROXIES: dict[str, dict | None] = {a: _proxy_row(a) for a in ACCOUNTS}

# 机器在界面上的叫法、只准经别名启动、看板娘、Antigravity 入口、电脑通路的对外地址（见开头的说明）
HOST_NAME: str = _conf.get("host_name") or "服务器"
ALIAS_ONLY: bool = _conf.get("alias_only") is True
XXLB: bool = _conf.get("xxlb") is True
ANTIGRAVITY: bool = _conf.get("antigravity") is True
ICON_THEME: str | None = _conf.get("icon_theme") if re.fullmatch(r"[a-z]+", str(_conf.get("icon_theme") or "")) else None
PC_SETUP_URL: str | None = (_conf.get("pc_setup_url") or "").rstrip("/") or None

# GPT 号 → {codex_home, bridge_port, five_in_week, pts_per_five, week_only, display_scale}（见开头的说明）；bridge_port 是这个号的翻译层在本机哪个端口
_bridge_port = int(_conf.get("bridge_port") or 18765)
GPT: dict[str, dict] = {a: {**g, "codex_home": str(Path(g.get("codex_home") or "~/.codex").expanduser()),
                            "bridge_port": int(g.get("bridge_port") or _bridge_port)}
                        for a, g in (_conf.get("gpt") or {}).items() if a in ACCOUNTS}
# 没有 5 小时限额、只有本周额度的 GPT 号
WEEK_ONLY: set[str] = {a for a, g in GPT.items() if g.get("week_only")}
for _a in WEEK_ONLY:
    if not GPT[_a].get("five_in_week"):
        raise ValueError(f"{_a} 没有 5 小时限额，要在 instance.json 里写 five_in_week（一个计价单位约合它本周的百分之几）")
for _a, _g in GPT.items():   # 只管展示的倍数：写错了在启动、热重读时就说清楚，免得前端拿到怪数
    _v = _g.get("display_scale")
    if _v is not None and (isinstance(_v, bool) or not isinstance(_v, (int, float)) or _v <= 0):
        raise ValueError(f"gpt 里 {_a} 的 display_scale 要写正数，现在是 {_v!r}")
GPT_MODELS = ("gpt-6-astra", "gpt-6-sol", "gpt-6.1-sol", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6-luna",   # 网页上给 GPT 号列的模型；第一个是别名里的默认模型
              # 快速档：翻译层认 -fast 后缀，按优先处理发给 ChatGPT，单价见 points_rates.json
              "gpt-6-astra-fast", "gpt-6-sol-fast", "gpt-6.1-sol-fast", "gpt-6.2-sol-fast", "gpt-6.2-astra-fast", "gpt-6-luna-fast")

# 远端 GPT 号：翻译层是本机服务，直接连它，不靠 .bashrc 里的别名。
_bad_remote_gpt = [a for a in (_conf.get("remote_gpt") or []) if a not in GPT]
if _bad_remote_gpt:
    raise ValueError(f"remote_gpt 里有不是 GPT 号的账号：{'、'.join(_bad_remote_gpt)}")
REMOTE_GPT: set[str] = set(_conf.get("remote_gpt") or [])


def is_gpt_model(model: str | None) -> bool:
    return bool(model) and model.startswith("gpt-")


# 套餐比 Pro 大的 Claude 号（见开头的说明）：号 → {scale 名义倍数, five_in_week}，five_in_week 没写就按实例的
QUOTA_OF: dict[str, dict] = {}
for _a, _q in (_conf.get("quota_of") or {}).items():
    if _a not in ACCOUNTS:
        raise ValueError(f"quota_of 里的 {_a} 不在号表里")
    if _a in GPT:
        raise ValueError(f"quota_of 里的 {_a} 是 GPT 号，它的换算写在 gpt 里")
    if not isinstance(_q, dict) or "scale" not in _q or set(_q) - {"scale", "five_in_week", "week_only", "week_scale"}:
        raise ValueError(f"quota_of 里的 {_a} 要写 scale（是 Pro 的几倍），另外只能写 five_in_week、week_only、week_scale")
    if not isinstance(_q.get("week_only", False), bool):
        raise ValueError(f"quota_of 里 {_a} 的 week_only 要写 true 或 false，现在是 {_q['week_only']!r}")
    for _k, _v in _q.items():
        if _k != "week_only" and (isinstance(_v, bool) or not isinstance(_v, (int, float)) or _v <= 0):
            raise ValueError(f"quota_of 里 {_a} 的 {_k} 要写正数，现在是 {_v!r}")
    if _q["scale"] < 1:
        raise ValueError(f"quota_of 里 {_a} 的 scale 不能小于 1（比 Pro 小的套餐没有）")
    if _q.get("week_scale", 1) < 1:
        raise ValueError(f"quota_of 里 {_a} 的 week_scale 不能小于 1（比 Pro 小的套餐没有）")
    # week_only 只在写了 true 时留下，false 和不写是一回事（热重读按整项比有没有变）
    QUOTA_OF[_a] = {k: v if k == "week_only" else float(v) for k, v in _q.items() if k != "week_only" or v}
# 只有周限额的 Claude 号（quota_of 的 week_only）和 GPT 的一起进 WEEK_ONLY：各处判断「没有 5 小时限额」都看这一个集合
WEEK_ONLY.update(a for a, q in QUOTA_OF.items() if q.get("week_only"))


def plan_scale(account: str | None) -> float:
    """这个号的额度是 Pro 的几倍（quota_of 的 scale，名义倍数，比如 Max 5x 是 5）。查看器里所有号的 1% 都是一个 Pro 号的 1%：
    官方读数（这个号自己满额的百分比）在 server.quota 乘上它，满额 cap = 100 × 它；没写就是 1。"""
    return (QUOTA_OF.get(account or "") or {}).get("scale", 1.0)


def week_scale(account: str | None) -> float:
    """这个号的周额度是 Pro 的几倍（quota_of 的 week_scale，没写就和 plan_scale 一样）。Max 20x 的 5 小时是 20 倍、周额度是 10 倍，
    server.quota 给本周读数乘它、满额 100 × 它；five_in_week 两头都是 Pro 的 1%，不受影响。"""
    return (QUOTA_OF.get(account or "") or {}).get("week_scale", plan_scale(account))


def five_in_week(account: str | None) -> float:
    """这个号 5 小时窗口的 1% 约合本周额度的百分之几：GPT 号、quota_of 里写了的号各写各的，其余按实例的。
    两头都按 Pro 的 1% 算，倍数约掉了，Max 号不写就和 Pro 一样。"""
    if account and "#" in account:   # 反重力号的额度池（accounts/agy_pool.py）各有各的换算
        from accounts import agy_pool
        if agy_pool.is_pool(account):
            return agy_pool.five_in_week(account)
    if account in QUOTA_OF and "five_in_week" in QUOTA_OF[account]:
        return QUOTA_OF[account]["five_in_week"]
    return float((GPT.get(account or "") or {}).get("five_in_week") or FIVE_IN_WEEK)


def pts_per_five(account: str | None) -> float:
    """这个号 5 小时额度的 1% 合多少点。GPT 号按周额度同价：它本周的 1% 和这组 Claude 号本周的 1% 一样多点。
    没有 5 小时限额的 GPT 号（WEEK_ONLY）和别的 GPT 号同一套 token 单价，它的「5 小时 1%」就是 GPT_SCALE 这么多点。
    Claude 号一律是 Pro 的 1%（套餐更大的号读数已经乘过 plan_scale），不再按号乘倍数，免得乘两遍。"""
    if account and "#" in account:   # 反重力号的额度池（accounts/agy_pool.py）各有各的换算
        from accounts import agy_pool
        if agy_pool.is_pool(account):
            return agy_pool.pts_per_five(account)
    if account in GPT:
        if GPT[account].get("pts_per_five"):
            return float(GPT[account]["pts_per_five"])
        if account in WEEK_ONLY:
            return GPT_SCALE
        return PTS_PER_FIVE * five_in_week(account) / FIVE_IN_WEEK
    return PTS_PER_FIVE


# GPT 模型的单价表（points_rates.json）按「GPT 号 5 小时额度的 1%」写，乘这个数才是点（rates.load 里乘）。
# 单价表按模型不按号，各 GPT 号的换算不一样就没法都按周同价，直接报错停下，不能挑一个凑合。
# 价钱由有 5 小时窗口的 GPT 号定；只有本周额度的号跟着用同一个数
_gpt_scales = {round(pts_per_five(a), 6) for a in GPT if a not in WEEK_ONLY or GPT[a].get("pts_per_five")}
if len(_gpt_scales) > 1:
    raise ValueError(f"GPT 号的 5 小时 1% 合点数不一样（{sorted(_gpt_scales)}），单价表只有一份，先把单价表改成按号分开")
if WEEK_ONLY & set(GPT) and not _gpt_scales:
    raise ValueError(f"{sorted(WEEK_ONLY & set(GPT))} 没有 5 小时限额，单价要跟着别的 GPT 号定，可这个实例里没有别的 GPT 号，也没写 pts_per_five")
GPT_SCALE: float = _gpt_scales.pop() if _gpt_scales else 1.0   # 没有 GPT 号就不会有 GPT 模型的调用


def bridge_port(account: str) -> int:
    """这个 GPT 号的翻译层在本机哪个端口。"""
    return GPT[account]["bridge_port"]


# 按 token 付费的 API 号（比如 DeepSeek）：api 写成
# {"ds1": {"vendor": "deepseek", "key_file": "~/.config/cc_viewer/ds1.key"}}。照样跑 Claude Code，只是请求经网络闸门转到这家的
# Anthropic 兼容接口（api_relay.py）。密钥只放在查看器自己这边（key_file 按查看器自己的家目录展开、只有它能读），由闸门转发时补上：
# CLI 手里只有占位的令牌：多人共用 RUN_AS 时，会话里的工具读得到 CLI 的环境，密钥放进去谁都能拿走。
# 没有 5 小时、本周额度，用多少扣多少钱：不开窗、不能预定、没有按额度的预测拦截，账号面板上写这家平台查到的余额（usage_probe.api_balance）。
# 单价按官方价写成元（points_rates.json，rates.load 换成点），收钱就是官方价，不乘 rates.PRICE；高峰、空闲两个价见 peak.py。
API: dict[str, dict] = {a: {**g, "key_file": str(Path(g["key_file"]).expanduser())}
                        for a, g in (_conf.get("api") or {}).items() if a in ACCOUNTS}
# 各家的号在网页上能选的模型，第一个是默认（启动时 ANTHROPIC_MODEL 设的，api_relay.launch_env）。
# DeepSeek 只接了 Flash；[1m] 让 Claude Code 按 1M 上下文算（官方接入说明就这样写），记录里回的模型名不带它
# 智谱接 GLM-5.4（默认）和 GLM-5.3：子代理、后台小模型用默认的那个（不用 Flash）
API_MODELS: dict[str, tuple[str, ...]] = {"deepseek": ("deepseek-flash[1m]",), "glm": ("glm-5.4[1m]", "glm-5.3[1m]")}
# 中转站：Anthropic 兼容接口的转发平台，加一个新站只写配置、不改代码。号的配置里写
# {"vendor": "<站名，小写字母开头>", "relay": {"name": 界面上的平台名, "host": 主站域名, "prefix": 接口路径前缀（没有就不写）,
#  "models": [能选的模型，第一个是默认], "labels": {模型: 下拉里的名字}}, "key_file", "rates", 需要时再写 model_overrides、cache_ttl、cost_audit}。
# vendor 同时是这个号的「家」（account_family）：同一家的号之间才能换，不同站的号互不顶替，和订阅号也不混。
# 一个站可以接好几家的模型：Claude、Gemini、GPT 模型都认，下拉里一律写模型本来的名字，不写站内渠道（渠道名只在 model_overrides 里）
RELAY_MODEL_PREFIXES = ("claude-", "gemini-", "gpt-")
RELAY: dict[str, dict] = {}   # 中转站的号 → {name, host, prefix, models, labels}
for _a, _g in API.items():
    _v = _g.get("vendor")
    if not isinstance(_v, str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,31}", _v) or _v in ("claude", "gpt"):
        raise ValueError(f"{_a} 的 vendor 写的是 {_v!r}：要写小写字母开头的站名（不能是 claude、gpt）")
    if _v in API_MODELS:
        if "relay" in _g:
            raise ValueError(f"{_a} 是 {_v}，不是中转站，不能写 relay")
        continue
    _r = {"prefix": "", "labels": {}, **(_g.get("relay") or {})}
    if not _r.get("name") or not _r.get("host"):
        raise ValueError(f"{_a} 的 vendor {_v!r} 不是内置的平台，要在 relay 里写 name 和 host（只认得 {sorted(API_MODELS)} 和中转站）")
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", _r["host"]):
        raise ValueError(f"{_a} 的 relay.host 写的是 {_r['host']!r}，只写域名（不带 https:// 和路径）")
    # 本机的订阅代理（比如经 CLIProxyAPI 把别家订阅转成的 Anthropic 接口）：host 写 127.0.0.1、local_port 写端口，
    # 闸门明文直连本机这个端口（api_relay.forward），不经号的代理、不走 TLS；127.0.0.1 不写 local_port 会去连本机 443，不许
    if "local_port" in _r or _r["host"] == "127.0.0.1":
        if _r["host"] != "127.0.0.1" or type(_r.get("local_port")) is not int or not 1024 <= _r["local_port"] <= 65535:
            raise ValueError(f"{_a} 的 relay.local_port 只给本机代理用：host 写 127.0.0.1，local_port 写 1024～65535 的整数")
    if _r["prefix"] and not re.fullmatch(r"(/[A-Za-z0-9_.-]+)+", _r["prefix"]):
        raise ValueError(f"{_a} 的 relay.prefix 写的是 {_r['prefix']!r}，要以 / 开头、结尾不带 /")
    if not _r.get("models") or not all(isinstance(m, str) and m.startswith(RELAY_MODEL_PREFIXES) for m in _r["models"]):
        raise ValueError(f"{_a} 的 relay.models 要写至少一个模型，只认 {' 或 '.join(RELAY_MODEL_PREFIXES)} 开头的")
    # 没有单价的模型不许用（rates.unpriced），加号时漏写单价就在启动时说清楚，不等到发话才拦
    if _missing := [m for m in _r["models"] if m.split("[")[0] not in (_g.get("rates") or {})]:
        raise ValueError(f"{_a} 的 rates 里没有 {'、'.join(_missing)} 的单价")
    if _v == "awsquick":
        # Amazon Quick 的模型名（claude-quick-smart）Claude Code 不认识、又是 claude- 开头，按 200K 算，只有带 [1m] 才是 1M
        # （CLAUDE_CODE_MAX_CONTEXT_TOKENS 对它无效）。照 DeepSeek 的 deepseek-flash[1m]：网页能选的、
        # 拉起时给的模型名都带 [1m]，计价、标签按去掉后缀的名字查；登记里存的照旧不带，在这里补，不用改各号的登记
        _r["models"] = [m if "[" in m else f"{m}[1m]" for m in _r["models"]]
        _r["labels"] = {(m if "[" in m else f"{m}[1m]"): v for m, v in _r["labels"].items()}
    RELAY[_a] = {k: _r[k] for k in ("name", "host", "prefix", "models", "labels", "local_port") if k in _r}
# 同一站的第二把令牌（比如同一个中转站里不同的分组）：站内分组隔开模型目录，一把钥匙进不了两个组，只能一站两个号。
# present_as 把并进来的号藏到主号名下（选号列表、账号面板都不列），主号的 model_keys 把某些模型指到拿另一把钥匙的号上，
# 闸门按模型换钥匙（api_relay.model_body），计价、对账、统计都只认发起的那个号，用户看到的始终是一家。
PRESENT_AS: dict[str, str] = {a: g["present_as"] for a, g in API.items() if g.get("present_as")}
for _a, _p in PRESENT_AS.items():
    if _p not in API or _p in PRESENT_AS or API[_a]["vendor"] != API[_p]["vendor"]:
        raise ValueError(f"{_a} 的 present_as 指到 {_p}：要指同一家（vendor 相同）的另一个号，不能互相指或指自己")
for _a, _g in API.items():
    for _m, _h in (_g.get("model_keys") or {}).items():
        if PRESENT_AS.get(_h) != _a and PRESENT_AS.get(_a) != _h \
           or _m not in RELAY.get(_a, {}).get("models", []) or _m not in RELAY.get(_h, {}).get("models", []):
            raise ValueError(f"{_a} 的 model_keys 把 {_m} 指到 {_h}：{_h} 和 {_a} 要用 present_as 并成一家，两边的 relay.models 都要有这个模型")


def api_models(account: str) -> tuple[str, ...]:
    """这个 API 号在网页上能选的模型，第一个是默认：中转站按号的配置，DeepSeek、智谱按 API_MODELS。"""
    return tuple(RELAY[account]["models"]) if account in RELAY else API_MODELS[API[account]["vendor"]]


def relay_model(account: str, model: str | None) -> str | None:
    """用户写的模型名（ccmodel set、ccsub --model、网页换模型）换成中转站号上登记的那个：Amazon Quick 号的模型名带 [1m]
    （见上面读中转站配置那段），写 claude-quick-fast 也认成 claude-quick-fast[1m]，不拒绝。号上没有同名的就原样返回，由调用的地方照常核对。"""
    if not model or account not in RELAY or model in RELAY[account]["models"]:
        return model
    return next((m for m in RELAY[account]["models"] if m.split("[")[0] == model.split("[")[0]), model)


def model_family(model: str | None) -> str:
    """模型是哪一家的：gpt、deepseek、glm（智谱）、gemini，其余都算 claude。号只能用自家的模型（server.run_model）。
    API 号的家名就是 instance.json 里 vendor 写的那个（account_family）。Gemini 模型只经中转站用（中转站按号接了哪几个认，不看这里），
    单列一家是为了别的号不会把它当成 Claude 模型带上：从中转站换到订阅号时，选着的 Gemini 会退回订阅号的默认模型"""
    m = model or ""
    return ("gpt" if m.startswith("gpt-") else "deepseek" if m.startswith("deepseek-") else "glm" if m.startswith("glm-")
            else "gemini" if m.startswith("gemini-") else "claude")


def account_family(account: str | None) -> str:
    """号是哪一家的，和 model_family 同一套说法。"""
    return "gpt" if account in GPT else API[account]["vendor"] if account in API else "claude"


def is_api_model(model: str | None) -> bool:
    """是不是按 token 付费的 API 号的模型（单价表写的是元，见 rates.load）。"""
    return model_family(model) in API_MODELS


# 限时特惠：号 → [{from, until（unix 秒）, factor, label}]（见开头的说明）。一个号可以有好几段（配置里写一条或一串都认）：
# 账本按全部历史重算，给号加新的一段时不能把以前那段换掉，不然以前免掉的会被补扣
PROMO: dict[str, list[dict]] = {a: [{**p, "from": datetime.fromisoformat(p["from"]).timestamp(),
                                     "until": datetime.fromisoformat(p["until"]).timestamp(), "factor": float(p["factor"])}
                                    for p in (ps if isinstance(ps, list) else [ps])]
                                for a, ps in (_conf.get("promo") or {}).items() if a in ACCOUNTS}


# 自动特惠（instance.json 的 auto_promo）：Claude 限量号本周额度离重置不到 hours 小时，花费就只有 factor 那几成进账本，
# since 以前的调用不算；时段按额度历史算（reserve.promo_factor）。不写就没有。
# 一段（对象，旧写法）或按时间分好几段（数组）：以前只能整段删，一删账本从头重算、以前免掉的全被补收，所以关不掉也调不了；
# 分段以后过去的段原样留着，关掉是给当前这段写 until，调整是从某一刻起另开一段
def _auto_segments(ap) -> list[dict]:
    out = []
    for i, p in enumerate(ap if isinstance(ap, list) else [ap] if ap else []):
        where = f"instance.json 的 auto_promo 第 {i + 1} 段"
        seg = {"since": datetime.fromisoformat(p["since"]).timestamp(),
               "until": datetime.fromisoformat(p["until"]).timestamp() if p.get("until") else float("inf"),
               "hours": float(p.get("hours", 24)), "factor": float(p["factor"]), "label": p.get("label") or "特惠",
               # 从这一刻起只给官方号（号主是查看器账号的号）；不写就是所有 Claude 限量号，和以前一样
               "official_since": datetime.fromisoformat(p["official_since"]).timestamp() if p.get("official_since") else None,
               # 这一段只给哪些号（None 是不限）、不给哪些号
               "only": frozenset(p["only"]) if p.get("only") is not None else None, "except": frozenset(p.get("except") or ())}
        if not seg["since"] < seg["until"]:
            raise ValueError(f"{where}的 until 要晚于 since")
        if not 0 <= seg["factor"] <= 1 or seg["hours"] <= 0:
            raise ValueError(f"{where}的 factor 要在 0 到 1 之间、hours 要大于 0")
        if bad := sorted(a for a in (seg["only"] or frozenset()) | seg["except"] if a not in ACCOUNTS):
            raise ValueError(f"{where}的 only / except 里 {'、'.join(bad)} 不在 accounts 里")
        out.append(seg)
    return out


AUTO_PROMOS: list[dict] = _auto_segments(_conf.get("auto_promo"))   # 热重读原地换（reload），reserve 手里的还是这一个
# 能有自动特惠的号（Claude 限量号）；哪一段给不给它再看那一段的 only / except、official_since
AUTO_ACCOUNTS: set[str] = {a for a in PAID if a in ACCOUNTS and a not in GPT and a not in API and a not in API_ENTRIES}

# 按时间生效的调价（instance.json 的 price_steps）：
# [{"since": "2026-11-01T00:00:00+08:00", "factor": 1.1, "accounts": "cc\\d+", "label": "说明"}]。
# since 以后在号名开头对得上 accounts（正则，re.match，所以「cc1（API回环）」也算 cc1）的号上发的、模型名开头对得上 models
# （正则，re.match；不写就是 claude，所以老配置照旧只管 Claude 模型）的调用，
# 进账本的那份（users._charge_rows 的 paid、blue，前端 points.js 的 callCharge）乘 factor，几段都对得上就连乘。
# models 用于按模型名筛选：同一个账号混用不同模型族时，可只对匹配模型的调用应用调价倍数。
# 账本按全部历史重算，since 以前的照旧按原价，所以调价不追溯。额度本身（预测拦截、预定能订多少、拟合）不受影响。
# 预定的价格按下单那一刻已生效的倍数乘（reserve.step_of），记进那一批，下过的单不跟着以后的调价变。改了要重启
PRICE_STEPS: list[dict] = [{**s, "since": datetime.fromisoformat(s["since"]).timestamp(), "factor": float(s["factor"]),
                            "accounts": s.get("accounts") or ".*"} for s in (_conf.get("price_steps") or [])]   # models 没写就不给，前端照老样子认
# 账本每次按全部历史重算、每条调用都要问一次：正则在这里编译一次，号对得上哪几段按号记住（号就几十个），之后每条只剩查表
# 预编译规则与按号匹配的缓存表
_STEP_RULES = [(s["since"], s["factor"], re.compile(s["accounts"]), re.compile(s.get("models") or "claude")) for s in PRICE_STEPS]
_STEP_CACHE: dict[str, tuple] = {}


def price_step(account: str | None, model: str | None, t: float | None) -> float:
    """这次调用进账本的那份按原价的几倍收（PRICE_STEPS）：号和模型名都对得上的那几段连乘（models 不写的段只管 Claude 模型），
    号或时刻不知道的按原价"""
    if not _STEP_RULES or not account or t is None:
        return 1.0
    steps = _STEP_CACHE.get(account)
    if steps is None:
        steps = _STEP_CACHE[account] = tuple((since, f, mrx) for since, f, rx, mrx in _STEP_RULES if rx.match(account))
    k, m = 1.0, str(model or "")
    for since, f, mrx in steps:
        if t >= since and mrx.match(m):
            k *= f
    return k

# 不开放预定的号（instance.json 的 no_reserve）：打开预定面板、下单都由 reserve.plan 拦下
# API 号没有额度窗口，用多少扣多少，本来就没有可订的，不用另外写进 no_reserve
NO_RESERVE: set[str] = {a for a in (_conf.get("no_reserve") or []) if a in ACCOUNTS} | set(API) | set(NATIVE)

# 不参加自动挑号的号（instance.json 的 no_auto）：
# 所有自动挑号都经 accounts.routes.auto_ranked，在那里跳过；账号表的排序、指名要用都不管。热重读认（reload）
NO_AUTO: set[str] = set(_conf.get("no_auto") or [])
if _bad := [a for a in NO_AUTO if a not in ACCOUNTS]:
    raise ValueError(f"instance.json 的 no_auto 里 {'、'.join(_bad)} 不在 accounts 里")

# 号的到期时间（instance.json 的 expires）：号 → unix 秒。到期以后才开始的周和 5 小时窗口不能预定，预定面板里也不列（reserve.plan）。
# 建议的填法：Claude 号是官方订阅开通时间往后一个自然月，GPT 号是登录令牌里这一期订阅的到期时刻；还没验证过准不准。没写的号不限
EXPIRES: dict[str, float] = {a: datetime.fromisoformat(t).timestamp()
                             for a, t in (_conf.get("expires") or {}).items() if a in ACCOUNTS}


def week_end(account: str, resets_at: float) -> float:
    """这个号本周额度用到哪一刻为止：订阅在本周重置之前就到期，重置时刻没有意义，按到期时刻算。
    挑号排序、自动特惠、预定都按它；读数里的 resets_at 不改，过了它就当额度已重置的那些判断照旧看真的重置时刻。
    到期时间是估的（见上面 EXPIRES），没验证过，先这样用"""
    return min(resets_at, EXPIRES.get(account, resets_at))


def expired(account: str, now: float | None = None) -> bool:
    """这个号已经过了登记的到期时刻（EXPIRES）：订阅停了，额度读数的窗口过了也不是「已重置」，不能挑、不能用。
    挑号（server.route_rows）跳过它，账号弹窗（server.account_cells、前端 quotaCells）写「已到期」。没写到期时间的号不算到期。
    不这样认的话，号到期以后会一直显示「已重置」、照样参加自动挑号"""
    t = EXPIRES.get(account)
    return t is not None and t <= (datetime.now().timestamp() if now is None else now)


# 号主（instance.json 的 owners，见开头的说明）：号 → (用户名, 从这个 unix 秒起算)；没写号主的号，花的钱不流向谁
OWNERS: dict[str, tuple[str, float]] = {a: (o["user"], datetime.fromisoformat(o["since"]).timestamp() if o.get("since") else 0.0)
                                        for a, o in (_conf.get("owners") or {}).items() if a in ACCOUNTS or a in NATIVE}


def owns(user: str | None, account: str) -> bool:
    """这个人是不是这个号的号主。号主用自己的号花的钱又流回自己（users.earnings），所以发话、下预定都不按余额拦
    （users.paid_why、server.can_pay）；号主还能关掉别人在这个号上的预定、撤销自己在这个号上的单。"""
    return user is not None and (OWNERS.get(base_account(account)) or (None,))[0] == user


# 热会话名额（instance.json 的 hot_limit，见 accounts/hot_slots.py）：大号上同一时间缓存热着的会话有上限，满了直接不让发。
# 没写就一个号都不限。写法 {"public": 5, "personal": 1, "owner_extra": {"cc5": 3}, "min_scale": 5, "tiers": ["ultra"], "ultra_min_scale": 20}，
# 都能省（省了是这里的默认值）：public 每个号大家共用几个，personal 每人自己几个，owner_extra 号 → 号主另加几个（0～5，出资者暂按号主算），
# min_scale 套餐倍数（plan_scale）到多少的 Claude 号才限，tiers 反重力号检测出的档位是哪几种才限，
# ultra_min_scale Ultra 号买的档（5 或 20，accounts/agy_scale.py）到多少才限。热重读认（reload，原地换）
_HOT_KEYS = {"public": 5, "personal": 1, "min_scale": 5, "tiers": ["ultra"], "ultra_min_scale": 20, "owner_extra": {},
             "public_of": {}, "admin_extra": {}}   # admin_extra：查看器账号在这些号上一共另加几个（合用）{号: 个数}；public_of：按号单写公共名额 {号: 个数}，没写的号照 public


def _hot_limit(c: dict) -> dict:
    h = c.get("hot_limit")
    if h is None:
        return {}
    if not isinstance(h, dict):
        raise ValueError("instance.json 的 hot_limit 要写成一个对象")
    if bad := sorted(set(h) - set(_HOT_KEYS)):
        raise ValueError(f"instance.json 的 hot_limit 里没有 {'、'.join(bad)} 这一项（只认 {'、'.join(_HOT_KEYS)}）")
    out = {k: h.get(k, v) for k, v in _HOT_KEYS.items()}
    for k in ("public", "personal"):
        if type(out[k]) is not int or out[k] < 0:
            raise ValueError(f"instance.json 的 hot_limit 的 {k} 要写不小于 0 的整数")
    for k in ("min_scale", "ultra_min_scale"):
        if type(out[k]) not in (int, float) or out[k] < 1:
            raise ValueError(f"instance.json 的 hot_limit 的 {k} 要写不小于 1 的数")
    if not isinstance(out["tiers"], list) or not all(isinstance(t, str) for t in out["tiers"]):
        raise ValueError("instance.json 的 hot_limit 的 tiers 要写一串档位名（比如 [\"ultra\"]）")
    if not isinstance(out["owner_extra"], dict):
        raise ValueError("instance.json 的 hot_limit 的 owner_extra 要写成 {号: 个数}")
    for a, n in out["owner_extra"].items():
        if a not in ACCOUNTS and a not in NATIVE:
            raise ValueError(f"instance.json 的 hot_limit 的 owner_extra 里 {a} 不在 accounts 里")
        if type(n) is not int or not 0 <= n <= 5:
            raise ValueError(f"instance.json 的 hot_limit 的 owner_extra 里 {a} 要写 0～5 的整数")
    if not isinstance(out["admin_extra"], dict):
        raise ValueError("instance.json 的 hot_limit 的 admin_extra 要写成 {号: 个数}")
    for a, n in out["admin_extra"].items():
        if a not in ACCOUNTS and a not in NATIVE:
            raise ValueError(f"instance.json 的 hot_limit 的 admin_extra 里 {a} 不在 accounts 里")
        if type(n) is not int or not 0 <= n <= 5:
            raise ValueError(f"instance.json 的 hot_limit 的 admin_extra 里 {a} 要写 0～5 的整数")
    if not isinstance(out["public_of"], dict):
        raise ValueError("instance.json 的 hot_limit 的 public_of 要写成 {号: 个数}")
    for a, n in out["public_of"].items():
        if a not in ACCOUNTS and a not in NATIVE:
            raise ValueError(f"instance.json 的 hot_limit 的 public_of 里 {a} 不在 accounts 里")
        if type(n) is not int or n < 0:
            raise ValueError(f"instance.json 的 hot_limit 的 public_of 里 {a} 要写不小于 0 的整数")
    return {**out, "tiers": list(out["tiers"]), "owner_extra": dict(out["owner_extra"]), "public_of": dict(out["public_of"]), "admin_extra": dict(out["admin_extra"])}


HOT_LIMIT: dict = _hot_limit(_conf)


def hot_limit_text(h: dict) -> str:
    """热重读日志里的一句：现在的热会话名额怎么定的。"""
    if not h:
        return "不限"
    extra = "，".join([f"{a} 的号主另加 {n} 个" for a, n in sorted(h["owner_extra"].items()) if n]
                     + [f"{a} 公共 {n} 个" for a, n in sorted((h.get("public_of") or {}).items())]
                     + [f"{a} 的管理员合用另加 {n} 个" for a, n in sorted((h.get("admin_extra") or {}).items()) if n])
    return (f"套餐 {h['min_scale']:g} 倍及以上的 Claude 号、档位 {'/'.join(h['tiers']) or '无'} 的反重力号，"
            f"每个号公共 {h['public']} 个，每人自己 {h['personal']} 个" + (f"，{extra}" if extra else ""))


def promo_factor(account: str | None, t: float | None) -> float:
    """t 这一刻在这个号上花的钱按原价的几成收：在特惠时段里是 factor（几段重叠取低的），别的都是 1。不知道时刻的按原价（取不到不能当成打折）。"""
    if t is None:
        return 1.0
    return min((p["factor"] for p in PROMO.get(account or "", ()) if p["from"] <= t < p["until"]), default=1.0)


# ---------- 热重读：加号、下号不用重启 ----------
# 别的模块都是 from instance import 把上面的字典、集合拿过去用的，拿到的是同一个对象，所以重读时不换对象、原地增删，
# 各处自然就看到新号。新配置先整份照上面的代码在一份独立的副本里读一遍（_fresh），校验不过就一项不动、照旧用旧的。
# 只认下面几种改动，别的一律记进 rejected、照旧要重启才生效：
# - 新加的 Claude 订阅号，连同它自己的收钱、号主、到期、特惠、端口、集中登录这几项（新号没有历史调用，账本不会变）；
# - 任何号的下架名单（banned），保底号（protect，实例启动用的号）不许下架；
# - 已有号的到期时间（自动特惠的时段要照新到期时间从头重算，见 server.reload_config 调的 reserve.rehistory）；
# - 只给查看器账号的号（admins_only）、不开放预定的号（no_reserve）、不参加自动挑号的号（no_auto）：只管能不能看、能不能订、自动挑不挑，不碰账本；
# - 自动特惠（auto_promo）：只认不改到已经过去的时间的改动（关掉当前这段、从以后某一刻另开一段），以前的折扣不变，账本不变；
#   改到过去的列进 rejected，照旧要重启才生效。认下以后 server.reload_config 调 reserve.rehistory 重算时段；
# - 升了套餐的号的倍数和只有周限额的标记（quota_of）：只管额度显示和以后的预定结算、拦截、挑号，不碰账本；改了哪些号放在 quotaChanged 里，已有预定由 server 列进日志；
# - 新加的 GPT 号：翻译层是查看器外面的服务，由加号的人先起好；闸门里它的固定口令和翻译层端口
#   由 server 在重读以后调 gate.refresh_bridges 补登记。单价表按 GPT_SCALE 换算、启动时就乘好了，加了它换算会变的不认；
#   翻译层端口和别的 GPT 号撞了的、远端的（remote_gpt）不认。
# 已有号的收钱起算、免费号、号主、特惠会让整段历史重算（写错了要有重启前的机会发现），
# 配置目录、端口、集中登录、已有 GPT 号的设置（翻译层端口、登录、换算）换了要和正在跑的 CLI、账本对得上，
# API 号、回环和已有远端路由仍不热改；既有网关的专用导出名单、
# 全新同名上游结算 GPT 入口可热加（钥匙须提前经源端正式接口创建且验证）。
import hashlib  # noqa: E402
import importlib.util  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from datetime import timedelta, timezone  # noqa: E402

_CN = timezone(timedelta(hours=8))   # 重读结果里写的时刻按北京时间，和网页上一致


def _clock(t: float) -> str:
    return datetime.fromtimestamp(t, _CN).strftime("%m-%d %H:%M")

VERSION = 0   # 重读认下过改动就加一：/api/quota 带给前端（configVersion），变了前端重新要号表，不用刷新页面
_reload_lock = threading.Lock()
# 按号的几项：新号的照收；已有号的分项核对（见 reload）。isolation 只有 shared_only 是按号的，别的子项照整项比
_PER_ACCOUNT = ("accounts", "banned", "paid", "free", "owners", "expires", "promo", "oauth_accounts", "admins_only", "no_reserve", "no_auto", "quota_of", "gpt")


def disk_stamp() -> str:
    """配置文件和端口表现在的内容指纹：开窗服务每圈比一次，变了就换成新进程（keeper.py）。读不了的照读不了记，不当成没变"""
    h = hashlib.sha256()
    for p in (_file, PROXY_TABLE, SELF_FILE if SELF_ADD else None):
        if p is not None:
            try:
                h.update(p.read_bytes())
            except OSError as e:
                h.update(f"读不了：{e}".encode())
        h.update(b"\0")
    return h.hexdigest()


STAMP: str = disk_stamp()   # 这个进程导入时读进来的那一份（开窗服务拿它比；查看器热重读不改它）


def _fresh():
    """照这个文件的代码把磁盘上现在的配置整份读一遍，得到一份独立的模块（不登记进 sys.modules），校验不过就把错误往外抛。
    配置文件不在的话，上面会退回单用户的默认配置，那不是这份配置，直接报错；读之前、读之后各取一次内容，
    中途被改了（同步脚本正在写）就再读，三次都对不上才报错"""
    for _ in range(3):
        before = _file.read_bytes()   # 不在就是 FileNotFoundError，不能当成默认配置
        json.loads(before)            # 写了一半的先在这里报出来
        spec = importlib.util.spec_from_file_location("instance_candidate", __file__)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        if _file.read_bytes() == before:
            return m
    raise RuntimeError("配置文件一直在变，三次都没读到一份完整的，稍后再试")


def _slot(a: str, m) -> dict:
    """一个号在这几张表里的样子：比较已有号改了什么用"""
    iso = ((m._conf.get("isolation") or {}).get("shared_only") or [])
    return {"配置目录": m.ACCOUNTS.get(a), "收钱": (a in m.PAID, m.PAID_SINCE.get(a)), "号主": m.OWNERS.get(a), "特惠": m.PROMO.get(a),
            "端口": m._ports.get(a), "集中登录": (m._conf.get("oauth_accounts") or {}).get(a), "只给共用环境": a in iso,
            "GPT 设置": m.GPT.get(a)}


def reload(protect=()) -> dict:
    """把磁盘上的配置重读进来，能热改的原地换上（见上面这一节开头）。返回
    支持专用导出和新增远端 GPT、全新的 API 号。
    {ok, error, applied: [认下了什么], rejected: [没认的、要重启才生效的], version, expiresChanged: 到期时间改了的已有号}。
    ok 为假时一项都没动。protect 是不许下架的号（实例启动用的保底号）。"""
    global VERSION, _conf
    me = sys.modules[__name__]   # 自己这几张表和新读的副本用同一个 _slot 比
    with _reload_lock:
        out = {"ok": False, "error": "", "applied": [], "rejected": [], "version": VERSION, "expiresChanged": [], "quotaChanged": [],
               "promoChanged": False}
        try:
            new = _fresh()
        except Exception as e:   # 文件不在、写了一半、校验不过：照旧用旧的，原因原样交出去
            out["error"] = f"{type(e).__name__}: {e}"
            return out
        applied, rejected = out["applied"], out["rejected"]
        old_c, new_c = _conf, new._conf
        for k in sorted(set(old_c) | set(new_c)):
            if k in _PER_ACCOUNT or k in ("auto_promo", "relay_export", "remote_loops", "api", "native_accounts", "native_self_add", "hot_limit"):   # 下面分别核对
                continue
            a, b = old_c.get(k), new_c.get(k)
            if k == "isolation":   # shared_only 下面按号核对，别的子项照整项比
                a = {x: y for x, y in (a or {}).items() if x != "shared_only"}
                b = {x: y for x, y in (b or {}).items() if x != "shared_only"}
            if a != b:
                rejected.append(f"配置项 {k} 改了，要重启才生效")
        # 原生新号从官方授权后登记的完整价表接入；已有号历史价格/号主不热改。
        native_added = {a: n for a, n in new.NATIVE.items() if a not in NATIVE}
        for a in NATIVE:
            if new.NATIVE.get(a) != NATIVE[a] or new.OWNERS.get(a) != OWNERS.get(a):
                rejected.append(f"原生号 {a} 的既有价格、起算时间或号主改了，要重启才生效")
        for a in list(native_added):
            if a in ACCOUNTS or a not in new.OWNERS:
                rejected.append(f"原生新号 {a} 重名或缺少号主，未加载")
                del native_added[a]
        old_self, new_self = old_c.get("native_self_add") or {}, new_c.get("native_self_add") or {}
        native_self_changed = old_self != new_self
        if native_self_changed and (old_self.get("enabled") is not True or new_self.get("enabled") is not True):
            rejected.append("首次启停原生网页登录需加载接口，不能只热改开关")
            native_self_changed = False
        if new.DEFAULT_PROXY_PORT != DEFAULT_PROXY_PORT:
            rejected.append(f"这一组的默认代理端口从 {DEFAULT_PROXY_PORT} 改成了 {new.DEFAULT_PROXY_PORT}，要重启才生效")
        # 回环入口、并号的 API 号仍需启动流程；全新的 API 号（api_new）、全新远端 GPT 在下面单独核验，既有路由不热换。
        special = (set(new.API) | set(new.REMOTE) | set(new.API_ENTRIES) | set(new.REMOTE_GPT)
                   | set(API) | set(REMOTE) | set(API_ENTRIES) | set(REMOTE_GPT))
        # 只热加全新的、同名上游结算 GPT 入口；已有路由的去向和钥匙不热换。
        remote_new = {a for a, route in new.REMOTE.items() if a not in ACCOUNTS and a in new.GPT
                      and a not in new.API and a not in new.API_ENTRIES and a not in new.REMOTE_GPT
                      and route.get("billing") == "upstream" and route.get("account") == a}
        for a in sorted(set(REMOTE) | set(new.REMOTE)):
            if a not in remote_new and REMOTE.get(a) != new.REMOTE.get(a):
                rejected.append(f"{a} 的远端路由改了，要重启才生效")
        special -= remote_new
        # API 号：已有号的 api 设置照旧不热换，整项新加的全新号可以热加。
        # 并号（present_as、model_keys）牵扯主号的选号列表和按模型换钥匙，不热加，照旧要重启
        old_api, new_api = old_c.get("api") or {}, new_c.get("api") or {}
        for a in sorted(set(old_api) | set(new_api)):
            if a in old_api and old_api.get(a) != new_api.get(a):
                rejected.append(f"{a} 的 API 设置改了，要重启才生效")
            elif a not in old_api and a in ACCOUNTS:
                rejected.append(f"已有号 {a} 改成了 API 号，要重启才生效")
        api_new = {a for a in new.API if a not in ACCOUNTS and a not in new.GPT and a not in new.REMOTE and a not in new.API_ENTRIES
                   and a not in new.REMOTE_GPT and a not in new.PRESENT_AS and a not in set(new.PRESENT_AS.values())
                   and not new.API[a].get("model_keys")}
        special -= api_new
        bridges = {g["bridge_port"]: a for a, g in GPT.items()}   # 翻译层端口 → 哪个 GPT 号，新号不许和它们撞
        added = []
        for a in new.ACCOUNTS:
            if a in ACCOUNTS:
                continue
            g = new.GPT.get(a)
            if a in remote_new:
                # 校验完才入表。只读导出钥匙，不碰订阅登录，错误不带钥匙内容。
                import stat
                try:
                    key_path = Path(new.REMOTE[a]["key_file"])
                    info = key_path.lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                        raise ValueError("导出钥匙必须是本用户所有、权限 0600 的普通文件")
                    if not key_path.read_text().strip().startswith("ccv-api-"):
                        raise ValueError("不是导出钥匙")
                    if round(new.GPT_SCALE, 6) != round(GPT_SCALE, 6):
                        raise ValueError("新增后 GPT 单价换算会变")
                    if g["bridge_port"] in bridges:
                        raise ValueError("翻译层端口与已有号重复")
                except (OSError, ValueError) as exc:
                    rejected.append(f"新远端号 {a} 没认：{type(exc).__name__}（请检查钥匙文件、换算和端口）")
                    continue
                bridges[g["bridge_port"]] = a
                added.append(a)
            elif a in api_new:
                # 钥匙每次转发时现读（api_relay.key），这里先读一遍：读不到的号不进表，免得列出来、一发话就报错。只看格式，不交出内容
                try:
                    if not re.fullmatch(r"[\x21-\x7e]{8,}", Path(new.API[a]["key_file"]).read_text().strip()):
                        raise ValueError("钥匙文件里不是一个密钥")
                except (OSError, ValueError) as exc:
                    rejected.append(f"新 API 号 {a} 没认：钥匙文件 {new.API[a]['key_file']} 用不了（{type(exc).__name__}: {exc}）")
                    continue
                added.append(a)
            elif a in special:
                rejected.append(f"新号 {a} 是并号的 API 号、回环或远端的号，要重启才生效")
            elif g and round(new.GPT_SCALE, 6) != round(GPT_SCALE, 6):
                rejected.append(f"新号 {a} 是 GPT 号，加上它 GPT 模型的单价换算会从 {GPT_SCALE:g} 变成 {new.GPT_SCALE:g}，要重启才生效")
            elif g and new._bridge_port != _bridge_port and not ((new._conf.get("gpt") or {}).get(a) or {}).get("bridge_port"):
                rejected.append(f"新号 {a} 是 GPT 号，没写自己的 bridge_port，而实例默认的翻译层端口改了，要重启才生效（或者给它写上 bridge_port）")
            elif g and g["bridge_port"] in bridges:
                rejected.append(f"新号 {a} 的翻译层端口 {g['bridge_port']} 和 {bridges[g['bridge_port']]} 撞了，没认：一个 GPT 号要一份自己的翻译层")
            else:
                if g:
                    bridges[g["bridge_port"]] = a
                added.append(a)
        for a in ACCOUNTS:
            if a not in new.ACCOUNTS:
                rejected.append(f"{a} 从配置里删掉了，要重启才生效（只是不让用的话写进 banned）")
            else:
                was, now = _slot(a, me), _slot(a, new)
                rejected.extend(f"{a} 的{k}改了，要重启才生效" for k in was if was[k] != now[k])
        # 下架名单：任何号都认（回环入口跟着底层号，新配置里已经算好了），保底号不许下架
        banned, kept = {}, set()
        for a in set(BANNED) | set(new.BANNED):
            if a not in ACCOUNTS and a not in added:
                continue
            if a in protect and a in new.BANNED and a not in BANNED:
                rejected.append(f"{a} 是这个实例启动用的保底号，不能下架：先换保底号再重启，或者别把它写进 banned")
                kept.add(a)
                continue
            if BANNED.get(a) != new.BANNED.get(a):
                banned[a] = new.BANNED.get(a)
        expires = {a: new.EXPIRES.get(a) for a in ACCOUNTS if a in new.ACCOUNTS and EXPIRES.get(a) != new.EXPIRES.get(a)}
        have = set(ACCOUNTS) | set(added) | set(NATIVE) | set(native_added)   # 原生号只复用权限/账本，不进入Claude启动表
        # 原生收费配置不热改；别的号热重读时也不能丢掉原生号的禁止预定。
        new.NO_RESERVE.update(set(NATIVE) | set(native_added))
        admins_only, no_reserve, no_auto = new.ADMINS_ONLY & have, new.NO_RESERVE & have, new.NO_AUTO & have
        # 先全部算好再一口气换上：中途出错不能只换了一半
        merged = dict(old_c)
        if native_added:
            merged["native_accounts"] = {**(old_c.get("native_accounts") or {}), **native_added}
        if native_self_changed:
            merged["native_self_add"] = new_self
            applied.append("原生网页登录的新增号规则已更新")
        accepted_remote = {a: new.REMOTE[a] for a in added if a in remote_new}
        if accepted_remote:
            merged["remote_loops"] = {**(old_c.get("remote_loops") or {}),
                                      **{a: new_c["remote_loops"][a] for a in accepted_remote}}
        # 导出名单每次请求现读 _conf。只改名单，不热改用户权限、peer 或 API 开关；
        # 首次装网关仍须启动流程，已有网关的扩展/撤回可以在线生效。
        old_export, new_export = old_c.get("relay_export") or {}, new_c.get("relay_export") or {}
        if old_export != new_export:
            names = new_export.get("accounts", []) if isinstance(new_export, dict) else None
            if (not isinstance(old_export, dict) or not old_export or not isinstance(new_export, dict)
                    or {k: v for k, v in old_export.items() if k != "accounts"}
                    != {k: v for k, v in new_export.items() if k != "accounts"}):
                rejected.append("relay_export 的权限或网关启用方式改了，要重启才生效")
            elif (not isinstance(names, list) or any(not isinstance(a, str) for a in names)
                  or len(names) != len(set(names))
                  or any(a not in have or a not in (set(API) | set(GPT) | set(added) & set(new.GPT))
                         or a in REMOTE or a in accepted_remote or a in REMOTE_GPT for a in names)):
                rejected.append("relay_export.accounts 只能列已接入的本机 API/GPT 号，不许重复或再导出远端入口")
            else:
                merged["relay_export"] = new_export
                applied.append("专用导出名单改成：" + ("、".join(names) or "无"))
        if added_api := [a for a in added if a in api_new]:
            merged["api"] = {**old_api, **{a: new_api[a] for a in added_api}}
        for k in ("accounts", "owners", "expires", "promo", "oauth_accounts", "gpt"):
            src = dict(old_c.get(k) or {})
            src.update({a: v for a, v in (new_c.get(k) or {}).items() if a in added or (k == "owners" and a in native_added)})
            if k == "expires":
                src.update({a: v for a, v in (new_c.get(k) or {}).items() if a in expires})
                for a in expires:
                    if a not in (new_c.get(k) or {}):
                        src.pop(a, None)
            if src or k in old_c:
                merged[k] = src
        raw = {a: why for a, why in (new_c.get("banned") or {}).items() if a not in kept and (a in have)}
        raw.update({a: why for a, why in (old_c.get("banned") or {}).items() if a in kept})
        merged["banned"] = raw
        if "admins_only" in new_c or "admins_only" in old_c:
            merged["admins_only"] = sorted(admins_only)
        if "no_reserve" in new_c or "no_reserve" in old_c:
            merged["no_reserve"] = [a for a in new_c.get("no_reserve") or [] if a in have]
        if "no_auto" in new_c or "no_auto" in old_c:
            merged["no_auto"] = sorted(no_auto)
        # 热会话名额（hot_limit）：只管放不放行，不碰账本，原地换（hot_slots 每次现读 HOT_LIMIT）
        if new.HOT_LIMIT != HOT_LIMIT:
            HOT_LIMIT.clear()
            HOT_LIMIT.update(new.HOT_LIMIT)
            applied.append(f"热会话名额改成：{hot_limit_text(HOT_LIMIT)}")
        if "hot_limit" in new_c:
            merged["hot_limit"] = new_c["hot_limit"]
        else:
            merged.pop("hot_limit", None)
        # 按号的额度换算（升了套餐的 Claude 号）：当场换，预定、拦截、挑号下一次取就是新的；已有的预定由调用的地方列进日志
        quota_of = {a: q for a, q in new.QUOTA_OF.items() if a in have}
        quota_changed = sorted(a for a in set(QUOTA_OF) | set(quota_of) if QUOTA_OF.get(a) != quota_of.get(a))
        if "quota_of" in new_c or "quota_of" in old_c:
            merged["quota_of"] = {a: (new_c.get("quota_of") or {})[a] for a in quota_of}
        # 自动特惠：截到此刻，过去那部分一模一样才认（关掉、调整的时刻都要在此刻之后），不然以前算过的折扣会变
        promo_changed = old_c.get("auto_promo") != new_c.get("auto_promo")
        if promo_changed:
            now_t = time.time()

            def past(segs):
                return [(s["since"], min(s["until"], now_t), s["hours"], s["factor"], s["label"], s["official_since"], s["only"], s["except"])
                        for s in segs if s["since"] < now_t]
            if past(AUTO_PROMOS) != past(new.AUTO_PROMOS):
                rejected.append("自动特惠 auto_promo 的改动会改到已经过去的时间（以前算过的折扣会变），没认：关掉是给当前这段写上 until，"
                                "调整是从某一刻起另开一段，这两个时刻都要写在重读之后（往后留几分钟）；确实要改过去的，要重启才生效")
                promo_changed = False
            elif new_c.get("auto_promo"):
                merged["auto_promo"] = new_c["auto_promo"]
            else:
                merged.pop("auto_promo", None)
        iso_new = (new_c.get("isolation") or {}).get("shared_only") or []
        if any(a in iso_new for a in added):
            merged["isolation"] = {**(old_c.get("isolation") or {}),
                                   "shared_only": list((old_c.get("isolation") or {}).get("shared_only") or []) + [a for a in iso_new if a in added]}
        # 换上：原地增删，别的模块手里的还是这几个对象。先放路由再公开新号，不能短暂落到直连。
        REMOTE.update(accepted_remote)
        for a, row in native_added.items():
            PAID_SINCE[a] = new.PAID_SINCE[a]
            OWNERS[a] = new.OWNERS[a]
            PAID.add(a)
            NO_RESERVE.add(a)
            NATIVE[a] = row
            applied.append(f"加了原生号 {a}（独立价格、号主及起算时间已加载）")
        for a in added:
            if a in api_new:   # 先放 API 设置和中转站去向再进号表：号表里一有它，发话、计价就会来查这两张表
                API[a] = new.API[a]
                if a in new.RELAY:
                    RELAY[a] = new.RELAY[a]
            ACCOUNTS[a] = new.ACCOUNTS[a]
            for table, src in ((PAID_SINCE, new.PAID_SINCE), (OWNERS, new.OWNERS), (EXPIRES, new.EXPIRES), (PROMO, new.PROMO),
                               (_ports, new._ports), (PROXIES, new.PROXIES)):
                if a in src:
                    table[a] = src[a]
            for table, src in ((PAID, new.PAID), (AUTO_ACCOUNTS, new.AUTO_ACCOUNTS)):
                if a in src:
                    table.add(a)
            if FREE is not None and a in (new.FREE or ()):
                FREE.add(a)
            if a in new.GPT:   # 闸门里的口令和端口由 server 接着调 gate.refresh_bridges 补
                GPT[a] = new.GPT[a]
                if a in new.WEEK_ONLY:
                    WEEK_ONLY.add(a)
            applied.append(f"加了 {a}（{'GPT 号，翻译层 ' + str(new.GPT[a]['bridge_port']) + '，' if a in new.GPT else ''}"
                           + (f"API 号（{new.API[a]['vendor']}，模型 {'、'.join(api_models(a))}），" if a in api_new else "")
                           + f"{'限量号' if a in new.PAID else '免费号'}"
                           + (f"，号主 {new.OWNERS[a][0]}" if a in new.OWNERS else "")
                           + (f"，{_clock(new.EXPIRES[a])} 到期" if a in new.EXPIRES else "")
                           + f"，端口 {new._ports.get(a, new.DEFAULT_PROXY_PORT)}）")
        for a, why in banned.items():
            if why is None:
                BANNED.pop(a, None)
                applied.append(f"{a} 不再下架")
            else:
                BANNED[a] = why
                applied.append(f"{a} 下架：{why}")
        for a, t in expires.items():
            if t is None:
                EXPIRES.pop(a, None)
                applied.append(f"{a} 不再写到期时间")
            else:
                EXPIRES[a] = t
                applied.append(f"{a} 的到期时间改成 {_clock(t)}")
            out["expiresChanged"].append(a)
        for table, want, what in ((ADMINS_ONLY, admins_only, "只给查看器账号"), (NO_RESERVE, no_reserve, "不开放预定"),
                                  (NO_AUTO, no_auto, "不参加自动挑号")):
            if table != want:
                gone, more = table - want, want - table
                table.difference_update(gone)
                table.update(more)
                applied.append(f"{what}的号：" + "，".join([f"加上 {'、'.join(sorted(more))}"] * bool(more) + [f"去掉 {'、'.join(sorted(gone))}"] * bool(gone)))
        for a in quota_changed:
            if a in quota_of:
                QUOTA_OF[a] = quota_of[a]
            else:
                QUOTA_OF.pop(a, None)
            # 只有周限额的标记原地跟着换（GPT 号不会在 quota_of 里，它们的照旧）
            if QUOTA_OF.get(a, {}).get("week_only"):
                WEEK_ONLY.add(a)
            elif a not in GPT:
                WEEK_ONLY.discard(a)
            applied.append(f"{a} 的额度改成 Pro 的 {plan_scale(a):g} 倍（满额 {100 * plan_scale(a):g}%）"
                           + (f"、周额度是 Pro 的 {week_scale(a):g} 倍（满额 {100 * week_scale(a):g}%）" if week_scale(a) != plan_scale(a) else "")
                           + ("、没有 5 小时限额，只看本周" if a in WEEK_ONLY else f"、5 小时 1% 合本周 {five_in_week(a):g}%"))
        out["quotaChanged"] = quota_changed
        if promo_changed:
            AUTO_PROMOS[:] = new.AUTO_PROMOS
            out["promoChanged"] = True
            applied.append("自动特惠改成：" + ("；".join(
                f"{_clock(s['since'])} 起" + (f"到 {_clock(s['until'])}" if s["until"] != float("inf") else "")
                + f"，本周重置前 {s['hours']:g} 小时收原价的 {s['factor'] * 10:g} 成"
                + (f"，只给 {'、'.join(sorted(s['only']))}" if s["only"] is not None else "")
                + (f"，不给 {'、'.join(sorted(s['except']))}" if s["except"] else "") for s in AUTO_PROMOS) or "没有"))
        _conf = merged
        if added_api or native_added:
            # 单价表按单价文件的修改时间缓存，号自己的单价是建表时从 API 表读的（rates._build）：不清掉，新 API 号就是「没有单价」、发不了话
            from core import rates
            rates._tables.clear()
        if applied:
            VERSION += 1
        out.update(ok=True, version=VERSION)
        return out

