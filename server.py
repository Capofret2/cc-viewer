"""Claude Code 会话查看器后端：后台增量解析被订阅会话的 .jsonl，有新内容就推送给前端。

用法：python3 server.py [--port 8765] [--root ~/.claude/projects] [--mode readonly|full]

默认是只读模式：只读会话记录、渲染出来，不加载 Claude SDK，也不调用它的任何接口
（不能发话、不查上下文和账号信息）。要在网页里和 Claude 对话，用 --mode full 启动，
可以再加 --account 指定默认账号（账号表见 instance.py）、--proxy 指定 server 自己环境里的代理（默认是 instance.json 的 proxy_port，没写就拒绝启动，除非亲手打开了 allow_direct；配了代理而代理连不上就拒绝对话）。
运行时数据写在环境变量 CC_VIEWER_DATA 指定的目录（不设就是代码目录），见 instance.py。
"""
import argparse
import asyncio
import atexit
import hashlib
import hmac
import os
import concurrent.futures
import itertools
import json
import math
import mimetypes
import re
import secrets
import signal
import sys
import threading
import time
import traceback
import uuid
from collections import Counter, defaultdict
import contextlib
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.requests import ClientDisconnect

from core.session import Session, last_uuid, resets_at
from core import api_calls
from core import runtime   # 启动时定下的运行状态和登记点（main 改它的属性，各模块按 runtime.X 现取，见 core/runtime.py）
from core import side   # 侧边栏：heat_now 由它的后台一趟整份换掉，别处按 side.heat_now 现取
from core import push   # main 里给 Driver 挂推送回调（push.notify_live 等），要模块级导入
from core import cardcache   # 总览卡片的标题、空会话这两样冷读和它们的存盘（重启前预写，见 cardcache.py）
from convo import ctxmap   # 上下文里装着什么，拆到每个文件、每个气泡（上下文药丸的环形图）
from convo import ctxedit   # 上下文管理：把思考、工具调用、工具结果从往后的上下文里隐藏（下一次发话时生效）
from convo import spendmap   # 会话花了多少、花在哪（同一张卡片的花费视角）
from core import calls   # 会话记录里每次调用的 token 数，全查看器只此一处
from core import gcfreeze   # 常驻对象挪出垃圾回收的检查范围，全量回收不再每次卡两秒（见 gcfreeze.py）
from core import iocg   # 会话按用户分盘（cgroup io.weight，见 iocg.py）
from accounts import routing   # 挑号的推荐规则：预测余量、作废压力、会话预计用量表
from core import diskq   # 数据目录的小文件交给后台写盘线程写，事件循环不等磁盘
from core import oplog   # 会话命令和网页操作的日志（见 oplog.py）
# Claude 那边的路径（会话记录、工作目录、各号的配置目录，以及用户和 CLI 交过来的路径）一律用 hostfs.Path，
# 配了 run_as 的实例以那个系统用户的身份读写；pathlib.Path 只给查看器自己的数据目录和代码目录用（见 hostfs.py）
from core import hostfs
from private import isolation
from remote import devices   # 「设备」页：每人自己的设备列表、添加电脑和服务器（见 devices.py）
from convo import personas  # 人设卡和注入的说明（见 personas.py）
from convo import naming    # 会话的名字是谁起的、会话里的 AI 给自己的会话起名（见 naming.py）
from family import subsessions  # 子会话：会话里的 AI 用 ccsub 在自己下面开会话，停下时汇报发回来（见 subsessions.py、下面的 spawn_child）
from family import groupchat    # 群聊会话：会话组当成一个群聊，@ 谁叫醒谁、汇报进群（见 groupchat.py、下面的 say_in、sub_tick）
from family import groups    # 会话分组：侧边栏里各人自己的文件夹，会话里的 ccgroup 也能挪（见 groups.py、下面的 side_page）
from convo import heat      # 会话冷热：现在给会话说一句要花多少（见 heat.py、下面的 heat_of）
from tools import todos     # 待办清单，网页上的待办页和会话里的 cctodo 改同一份（见 todos.py）
from tools import eat       # 吃什么，网页上的吃什么页和会话里的 cceat 改同一份（见 eat.py）
from convo import voice     # 讯飞语音输入：各人的服务和密钥、给浏览器签连接地址（见 voice.py）
from convo import summaries  # 会话摘要：闲了 45 分钟从主会话分叉出去写（见 summaries.py、下面的 summary_loop）
from convo import keepwarm  # 会话保温：闲下来每 45 分钟从主会话分叉出去续缓存，不落盘（见 keepwarm.py、下面的 warm_candidates）
from tools import review_board  # 自动审稿会话的审稿看板（见 review_board.py）
from tools import workflows  # 本机工作流：任务归属、队列和执行，复用人设卡套接字认人
from remote import sshgw
from remote import workdev   # 会话勾选的工作设备（见 workdev.py）
from core import inbox   # Claude 那边的状态栏脚本记下的额度和调用，收进自己的数据目录
from core import rates   # 点数单价
from ledger import users   # 用户、会话的主人和可见范围、额度账本
from ledger import stats   # 账号页的余额曲线、我的号、用量统计（只读，见 stats.py）
from ledger import agg   # 统一增量汇总（agg.py）：全部会话一次请求钉住一份（agg.pinned）
from ledger import screenclock   # 屏幕时间实测：浏览器报上来的前台、操作、正在看什么（见 screenclock.py、js/screen-clock.js）
from ledger import reserve   # 预定额度、预测拦截要用的算法
from convo import gate   # 网络闸门：预测拦截拦下以后，CLI 一次请求都发不出去
from accounts import api_relay   # API 号（DeepSeek）：哪一家、接口在哪
from ledger import platform_costs   # 后台取得平台实扣后替换预估，不改原始会话记录
from extapi import api_gateway   # 对外API与网页回环，共用选号、额度、预定和账本
from core.instance import API_ENTRIES, WEB_ENTRIES, REMOTE, REMOTE_GPT, base_account, web_account
from core import peak   # 按时段计价的模型此刻是高峰还是空闲
from ledger.users import Who
from datetime import datetime, timedelta
from core.instance import CALL, DATA, HOST_NAME, ICON_THEME, PC_SETUP_URL, XXLB, FIVE_IN_WEEK, PAID, PROXIES, SHARE_URL   # 运行时小文件一律写在 DATA（见 instance.py），代码目录只放代码和前端
from core.instance import QUOTA_OF, plan_scale, week_scale   # 套餐更大的 Claude 号：读数乘名义倍数（server.quota），所有号的 1% 都是 Pro 的 1%
from core.instance import GPT, GPT_MODELS, WEEK_ONLY, five_in_week, is_gpt_model   # GPT 号（经本机翻译层用 ChatGPT 订阅的 Claude Code）
from core.instance import pts_per_five   # 5 小时额度的 1% 合几点：挑号把会话预计用量（点）换成各号 5 小时的百分点
# API 号（DeepSeek，按 token 付费，请求经闸门补上密钥，见 api_relay.py）；模型分几家，号只能用自家的
from core.instance import API, API_MODELS, PRESENT_AS, RELAY, account_family, api_models, model_family
from core.instance import NO_RESERVE   # 不开放预定的号：号主打开面板只给折扣（reserve_plan）
from core.instance import EXPIRES, expired, week_end   # 号的到期时间，额度接口一并给前端（倒计时取重置和到期里早的那个）；挑号按 week_end 排
from core.instance import owns   # 号主用自己的号不按余额拦，还能关掉别人的预定、撤销自己的单
from core.instance import OWNERS   # 号主：替专属号的号主订满额度（fill_for_owner）
from core import instance   # 配置热重读（instance.reload、VERSION）：VERSION 是数，要现取 instance.VERSION，不能 from 进来
from core.instance import ADMINS_ONLY, admins_only   # 只给查看器账号的号：别人列表里没有、挑号不挑、指名也拦（hidden_from）
# 网页对话没选过权限模式时用它，新建的会话和打开的已有会话都一样；各实例自己定（instance.json 的 default_mode，不写是 auto）
from core.instance import DEFAULT_MODE
# 没选过思考强度、设置里也没写这个模型的强度时带的 --effort（instance.json 的 default_effort，见 launch_effort）
from core.instance import DEFAULT_EFFORT
# Claude 号没选过模型、设置里也没写默认模型时带的 --model（instance.json 的 default_model，见 launch_model）
from core.instance import DEFAULT_MODEL
from accounts.usage_probe import CWD as USAGE_CWD
# 拆到各域的接口和共用的东西：这里按原名导入一遍，留在这里的代码照旧按原名用，外面（插件、脚本）取 server.X 也照旧
from core.runtime import (  # noqa: F401
    Driver, MODES, ACCOUNTS, BANNED, hooks, HERE, PROBE_PROJECT, EFFORTS, GPT_AUTO_MODE, server, config,
    WATCH_SLOW_SECS, AUTO, RESUME_TAG, SWITCH_TEXT, sub_loop,
)
from core.files import (  # noqa: F401
    _env_effort, ENV_EFFORT_SECS, settings_effort, _read_effort, side_touched, tab_id, tab_path,
    project_roots, project_dirs, private_call, _cwd_found, read_cwd, _read_cwd, _listing, children,
    mtime_size,
)
from core.tabs import (  # noqa: F401
    settings_level, launch_effort, launch_model, run_mode, run_model, stamp, SPENT_GAP, SPENT_RECHECK,
    SPENT_POOL, Tab, held_driver, new_driver, tabs, tid_sid, LIMITS_FILE, limits, TITLES_FILE, titles,
    ACCOUNTS_FILE, accounts, MODES_FILE, modes, EFFORTS_FILE, efforts, MODELS_FILE, chosen_models,
    SETTINGS_FILE, settings, STAGED_FILE, staged, save_staged, TAGS_FILE, tags, QUOTA_FILE, QUOTA_KEEP,
    quota_log, record_limit, TAG_COLORS_FILE, tag_colors, THINK_FILE, think, think_ver, LAP_FILE, record_lap,
    record_lap_marks, record_think, clean_tags, remember_tags, remember_limit, save_titles, said_in,
    AUTO_GO_FILE, auto_go, LIMIT_TEXT, limit_stop, auto_go_state, sub_interim, remember_account, saved,
    remember_mode, remember_effort, remember_model, _add_sp, spend_fields, spend_view, spend_raw, _kids_spent,
    kids_spending,
)
from core.quota import (  # noqa: F401
    QUOTA_DIR, LIMIT_KEYS, RECENT_SECS, FIVE_SECS, history_five, history_pos, history_lock, read_history,
    LANE_STEP, LANE_SHARE_GUESS, lane_rows, lane_min, lane_note, lane_shares, five_recent, _quota_files,
    _quota_log_win, _quota_cache_lock, _quota_reads, _quota_log_winners, quota, limit_until, cooling_until,
    LANE_PREFIX, LANE_RE, lane_until, lane_of, lane_out, can_pay, live_uses, _since_of, estimated,
    estimate_tables, room_for, _room_for,
)
from core.web import (  # noqa: F401
    full_only, get_tab, who, check_see, check_alive, seen_tab, used_tab, hidden_from, check_paid, plain_sub,
    check_web_account, ACG_SPENT_FEN, used_features, my_features, todo_call,
)
from core.push import (  # noqa: F401
    PROJECTS_DIR, EVICT_SECS, subs, conn_who, delta_conns, DELTA_TABLES, deny_hidden, send, publish,
    watch_took, WATCH_ORDER, WATCH_STEPS, watch_step, WatchState, WatchRound, watch, watch_calls, watch_tabs,
    new_tab, open_tab, BG_OPEN_AT_ONCE, bg_open, opening, parse_once, open_tab_async, open_target, busy_sid,
    births, draft_conns, push_draft,
)
from core.side import (  # noqa: F401
    side_conns, side_sent, watch_live, watch_heat, watch_side, family_of, heat_last, heat_short, heat_of,
    tab_heat, HEAT_GAP, heat_now, heat_err, heat_scan, heat_tick, HEAT_SIDE, side_heat, side_heat_map,
    side_heat_many, read_title, TEST_WORKSPACES, is_test_cwd, session_card, blocked_empty, kids_spend,
    card_of, recent_since, overview_dirs, _ov_paths, _ov_path, OV_SNAP_FRESH, recent_snapshot, _listings,
    _listings_lock, _shared_listing, _overview, SIDE_PAGE_MAX, SIDE_FILTERS, side_rows, side_root, SIDE_RANK,
    SEEN_FILE, _seen, turn_done, seen_at, save_seen, report_seen, report_seen_backfill, side_state, side_scan,
    side_states, side_states_many, SIDE_FEED_GAP, SIDE_BUSY_GAP, side_prev, side_user_last, side_busy_at,
    side_feed_msgs, side_feed_tick, side_feed_safe, LIVE_FILE, LIVE_BEAT, LIVE_GAP, live_last, note_live,
    Seen, PINS_FILE, pins, Pin, session_titles,
)
from core import routes as core_routes
from core.routes import (  # noqa: F401
    HEARTBEAT_SECS, NewTab, get_config, get_settings, ShowTestsBody, set_show_tests, set_vibrate, FeatureBody,
    set_feature, SettingsBody, set_settings, add_tab, stream, TagsBody, set_tags, tag_session,
    PUBLIC_SHARES_FILE, public_shares, PUBLIC_TOKEN, share_manager, share_record, create_public_share,
    revoke_public_share, share_link, open_share, ShareBody, set_share, OwnerBody, set_owner, all_tags,
    TagColorBody, set_tag_color, get_items, PushGap, push_gap, snippet, SEARCH_GROUPS, KIND_GROUP,
    BLOCK_GROUP, line_group, file_hits, search, get_image, IMAGE_FILES, get_file, UPLOADS, upload_dir,
    download_file, browse, overview, side_page, side_tags, side_status, side_seen, side_pin, manifest,
    ICON_NAMES, icon,
)
from accounts import routes as accounts_routes
from accounts import selfadd   # 自助加号：用户在网页上接入自己的 Amazon Quick 订阅（见 selfadd.py）
from accounts.routes import (  # noqa: F401
    watch_busy_probe, watch_route, NO_ACCOUNT, STALE_SECS, room, route_load, route_last, route_rows,
    auto_ranked, web_ranked, auto_account, switched_n, may_switch, compact_pick, default_account,
    quota_round, get_quota, quota_lock, probe_locks, last_probe, probe_waiting,
    AUTO_PROBE_GAP, probe_account, coef_check_safe, after_turn, note_mid, auto_probe, limit_hits, LIMIT_AVOID,
    LIMIT_UNKNOWN, cool, LANE_HIT_RE, lane_of_text, lane_rest, lane_head, drv_model, upstream_limit, upstream_broken,
    refresh_quota, en_time, pct, limit_head, limit_block, COMPACT_OUT, guard, check, QUOTA_KINDS,
    RECHECK_FRESH, recheck_probes, SEND_BLOCK_QUIET, send_block_logged, log_send_block, limit_line, on_block,
    used_up, fresh_reading, recheck_probe, recheck_tick, COEF_MIN, COEF_RANGE, COEF_SAY_GAP, coef_said,
    coef_ratio, coef_check, BUSY_PROBE_GAP, busy_probe, ROUTE_GAP, route_errs, route_note,
    route_scan, next_pick, route_preview, route_tick,
)
from convo import routes as convo_routes
from convo.routes import (  # noqa: F401
    watch_auto_go, watch_switch, watch_working, watch_say_tick, watch_names, watch_births, switch_target,
    VoiceBody, put_voice, delete_voice, sign_voice, Say, NewSession, TitleBody, set_title, rename_in_log,
    append_title, last_custom_title, name_title, name_nudge, NAME_GAP, apply_names, SUMMARY_GAP, SUMMARY_TAIL,
    summary_running, summary_tasks, _iso_ts, summary_tail, summary_candidates, SummaryDriver,
    summary_driver_class, summary_claim, summary_run, warm_running, warm_tails, warm_candidates, warm_run,
    summary_loop, session_summary, ModeBody, set_mode, say, say_in, qun_route, rejected_n, speak_later,
    prepare_speak, hand_over, apply_ctx_edit, speak, SAY_FILE, SAY_GAP, SAY_LOST, SAY_TRIES, SAY_BACKOFF,
    SAY_WHAT, say_watch, save_say_watch, watch_say, unwatch_say, say_fate, say_tick, say_one, say_again,
    say_failed, AUTO_GO_TEXT, AUTO_GO_GAP, AUTO_GO_SLACK, AUTO_GO_MIN_GAP, save_auto_go, resets_of,
    plan_auto_go, auto_go_tick, AutoGoBody, set_auto_go, RESUME_FILE, resume_todo, STARTED, resume_why,
    resume_sent, resume_last, RESUME_TEXT, RESUME_SETTLE, RESUME_GAP, RESUME_GIVE_UP, NOT_LANDED, DROPPED,
    PERCENT, note_working, touched_since, landed, RESUME_PARALLEL, resume_round, resume_one, bg_lost,
    switch_text, switch_tick, switch_go, watch_rewrite, rewrite_owner, rewrite_auto, rewrite_tick, rewrite_go, StageBody, add_staged, drop_staged, STOPPED_TEXT,
    INTERRUPT_SHOW_SECS, interrupt, force_stop, Birth, BIRTH_KEEP_SECS, publish_birth, new_session, ENTRY_CLI,
    ENTRY_SDK, mark_as_cli, EffortBody, set_effort, AccountBody, set_account, ModelBody, session_info,
    COMMANDS_FILE, slash_seen, _commands_of, slash_commands, tab_heat_api, context_map, CtxHide, ctx_items_of,
    ctx_items, ctx_hide, ctx_unhide, with_seq, spend_map, spend_runs, set_model, MODEL_NAMES, model_refused,
    MODEL_SWITCH_WAIT, model_choices, model_cmd, model_switch, MAX_UPLOAD, NAME_BYTES, size_text, clean_name,
    open_new, upload, upload_note, persona_call, PersonaFile, PersonaScript, PersonaBody, PersonaDefault,
    persona_list, persona_new, persona_get, persona_default, persona_edit, persona_delete,
)
from family import routes as family_routes
from family.routes import (  # noqa: F401
    watch_recheck, watch_subs, ArchivedBody, DeletedBody, archive_family, archive_tids, tid_to_sid,
    set_archived, set_deleted, say_confirm, group_pending, live_driver, group_event, group_tick, HANDOFF_WAIT,
    handoff, SUB_GAP, install_subsessions, sub_state, sub_title, sub_spawn, child_check, child_account,
    child_choices, account_cells, chosen_account, sub_accounts, SUB_TTL, _sub_cache, _sub_lock, spawn_child,
    SUB_PARALLEL, sub_tick_safe, sub_tick, qun_wake_tick, RELAY_WAIT, RELAY_SLACK, sub_relay, relay_target,
    move_target, sub_warmth, sub_quota, relay, QunBody, QunCheck, set_qun, get_qun, get_qun_full, check_qun,
    tab_family, family_cards, GroupName, GroupMove, group_call, group_user, group_new, group_rename,
    group_delete, group_move, group_who, group_listing, group_target, group_tags, sub_cold, group_archive,
    group_archived,
)
from ledger import routes as ledger_routes
from ledger.routes import (  # noqa: F401
    adopt_new, settle_once, watch_settle, SETTLE_SECS, green_left, ReserveBody, reserve_ctx, reserve_plan,
    make_reservation, _make_reservation, CancelBody, cancel_reservation, FillBody, fill_for_owner,
    cancel_own_reservation, OpenBody, set_reserve_open, PromoBody, set_owner_promo, do_cancel, Cred,
    with_login, get_me, get_avatar, put_avatar, delete_avatar, register, login, logout, PasswordBody,
    change_password, list_users, with_titles, my_ledger, balance_history, owned_accounts, usage_stats,
    screen_report, screen_time, balance_board, admin_users, TRAFFIC_ALERT_PER_HOUR, cost_audit_access,
    get_platform_costs, refresh_platform_costs, platform_costs_page, admin_traffic, admin_ledger, GrantBody,
    admin_grant, GrantPlanBody, admin_grant_plan, PlanIdBody, admin_revoke_plan, admin_password, NewUserBody,
    admin_newuser,
)
from ops import routes as ops_routes
from ops import code_updates
from ops.routes import (  # noqa: F401
    RELOAD_HEADER, _reload_token, reload_token_file, write_reload_token, reload_config,
)
from private import routes as private_routes
from private.routes import (  # noqa: F401
    get_environments, user_dir, create_environment,
)
from remote import routes as remote_routes
from remote.routes import (  # noqa: F401
    WorkDevicesBody, set_work_devices, PC_SETUP_NAME, PC_SETUP_LOG, PC_SETUP_FILE, PC_SETUP_SECS,
    PC_SETUP_REPORT_SECS, PC_SETUP_LOG_MAX, PC_SETUP_JUNK, pc_setup_error, pc_setup_note, pc_setup_ip,
    pc_setup, pc_setup_report, device_user, device_call, device_list, device_new_link, device_link,
    ServerBody, device_add_server, device_edit_server, device_test, device_history, DeviceEdit, device_edit,
    device_delete,
)
from tools import routes as tools_routes
from tools.routes import (  # noqa: F401
    review_family, review_ws, recent_said, review_cost, review_board_get, review_board_diff,
    review_board_notes, todo_tag, todo_me, TodoBody, todo_view, todo_list, todo_new, todo_edit,
)


ROOT_CANDIDATES = ["~/.claude/projects"]
THREADS = 200       # 接口线程池最多几个线程（同步接口、静态文件都在里面跑；默认 40，见 lifespan）
LOOP_LAG_SECS = 1.0   # 事件循环晚醒超过这么多秒就记一笔
SLOW_SECS = 3.0       # 请求过了这么多秒才回响应头就记一笔


LOOP_BEAT = 0.25      # 事件循环多久报一次平安，看门线程也按这个间隔看
loop_beat = time.monotonic()   # 事件循环最近一次报平安的时刻（看门线程读）


async def watch_loop_lag():
    """每 LOOP_BEAT 秒醒一次，报平安给看门线程（watchdog）；醒晚了说明事件循环被什么卡住了（有同步的慢操作占着它），
    这段时间所有请求和推送都停着。出过两个实例的推送一起断了三分多钟的事，事后分不清是查看器卡住还是通路卡住，所以记下来。
    这一行在卡完以后才写得出来，卡在哪一行由看门线程当场记。"""
    global loop_beat
    t = loop_beat = time.monotonic()
    while True:
        await asyncio.sleep(LOOP_BEAT)
        # 醒来先报平安再写日志：写日志也要抢全局锁，晚报的话看门线程会把写这一行的那一刻当成还卡着、记一份没用的调用栈
        now = loop_beat = time.monotonic()
        if (late := now - t - LOOP_BEAT) > LOOP_LAG_SECS:
            print(f"事件循环卡了 {late:.1f} 秒：这段时间所有请求和推送都停着", flush=True)
        t = now


# 线程最里面的那一帧是这些（文件名, 函数名）时算闲着：在等任务、等锁、等网络、等计时，不可能占着全局锁
IDLE_FRAMES = {("threading.py", "wait"), ("threading.py", "_wait_for_tstate_lock"), ("thread.py", "_worker"),
               ("queue.py", "get"), ("selectors.py", "select"), ("hostfs.py", "_recv")}
WATCH_THREAD_FRAMES = 14   # 其他线程每个只记最里面这么多帧


def watchdog(loop_thread: int, stop: threading.Event):
    """看门线程：事件循环超过 LOOP_LAG_SECS 秒没报平安，就把它这时正在执行的调用栈记进日志，一次卡顿只记一份。
    卡完以后才知道卡了多久（watch_loop_lag 那一行），卡在哪一行只能趁它卡着的时候看，所以单独开一个线程。
    只读调用栈，不碰事件循环里的任何东西；每 LOOP_BEAT 秒醒一次比一下时间，开销可以忽略。
    同时记下其他正在干活的线程（闲着的按 IDLE_FRAMES 跳过）：事件循环自己没做慢事、却被线程池里解析大文件的线程抢走了全局锁时
    （比如对一行几十 MB 的记录做 json.loads，整段不放锁），它的栈只停在等锁的那一行，看不出原因，原因在别的线程栈里
    （测试实例上记到过一次 1 秒的卡顿，栈停在写日志那一行，就是这样）。
    占着锁的是一整段 C 调用时，看门线程自己也抢不到锁，要等那段做完才记得下来，所以记到的是它刚做完、还没离开调用它的那几行
    （拿故意卡住事件循环的测试接口试过：栈里照样看得到 json.loads 那一行和调用它的函数；线程名可能已经取不到，只写编号）。"""
    # 已经记过的那次卡顿是从哪次报平安以后开始的。起头当成记过了：线程起来时 watch_loop_lag 可能还没轮上，
    # 手上的报平安时刻还是导入模块那一刻的，不能当成卡顿
    dumped = loop_beat
    me = threading.get_ident()
    snapped = 0.0   # 最近一次因为请求等太久抓快照的时刻（pending_snap）
    while not stop.wait(LOOP_BEAT):
        try:
            snapped = pending_snap(me, snapped)
        except Exception as e:   # 只是记日志的，出错不能把看门线程带走
            print(f"请求等太久时抓线程快照出错：{type(e).__name__}: {e}", flush=True)
            snapped = time.monotonic()
        beat = loop_beat
        if time.monotonic() - beat <= LOOP_LAG_SECS or beat == dumped:
            continue
        dumped = beat
        # 先把各线程的栈一口气抽出来再慢慢排版：抽的时候别的线程还在跑，拖久了看到的就是它们后来走到的地方
        names = {t.ident: t.name for t in threading.enumerate()}
        frames = sys._current_frames()
        frame = frames.get(loop_thread)
        loop_stack = traceback.extract_stack(frame)[-25:] if frame else None
        busy_stacks = [(ident, traceback.extract_stack(f)[-WATCH_THREAD_FRAMES:]) for ident, f in frames.items()
                       if ident not in (loop_thread, me)
                       and (f.f_code.co_filename.rsplit("/", 1)[-1], f.f_code.co_name) not in IDLE_FRAMES]
        del frames, frame
        stack = "".join(traceback.format_list(loop_stack)) if loop_stack else "（取不到事件循环线程的调用栈）\n"
        others = [f"--- 线程 {names.get(ident, ident)}\n" + "".join(traceback.format_list(s)).rstrip() for ident, s in busy_stacks]
        busy = ("\n其他正在干活的线程（事件循环自己没做慢事时，多半是它们占着全局锁）：\n" + "\n".join(others)) if others \
            else "\n没有别的线程在干活"
        print(f"事件循环已经卡了 {time.monotonic() - beat:.1f} 秒，它这时正在执行（最里面的在最后）：\n{stack.rstrip()}{busy}", flush=True)


PENDING_SNAP_SECS = 10   # 有请求过了这么多秒还没回响应头，就抓一份线程快照（pending_snap）
PENDING_SNAP_GAP = 60    # 两份之间至少隔这么多秒
in_flight: dict[int, tuple[float, str]] = {}   # 还没回响应头的请求：编号 → (开始的时刻, 方法和路径)，SlowRequests 记


def pending_snap(me: int, last: float) -> float:
    """看门线程每圈调：事件循环没卡、请求却等了好久时（比如重启后轻接口也要等几十秒，事件循环却一次都没卡过，
    看门线程没抓快照，看不出线程池里在等什么），把干活的线程按最里面几帧归类、数个数记进日志。返回最近一次抓的时刻。"""
    now = time.monotonic()
    if now - last < PENDING_SNAP_GAP or not in_flight:
        return last
    old = [(now - t, r) for t, r in list(in_flight.values()) if now - t > PENDING_SNAP_SECS]
    if not old:
        return last
    frames = sys._current_frames()
    groups: dict[str, int] = Counter()
    for ident, f in frames.items():
        if ident == me or (f.f_code.co_filename.rsplit("/", 1)[-1], f.f_code.co_name) in IDLE_FRAMES:
            continue
        groups["".join(traceback.format_list(traceback.extract_stack(f)[-6:])).rstrip()] += 1
    del frames
    waits = Counter(r for _, r in old)
    head = "，".join(f"{r} {n} 个" for r, n in waits.most_common(8))
    body = "\n".join(f"--- {n} 个线程停在：\n{s}" for s, n in groups.most_common(8))
    print(f"有 {len(old)} 个请求等了 {PENDING_SNAP_SECS} 秒以上还没回（最久 {max(o[0] for o in old):.0f} 秒；{head}），"
          f"事件循环没卡，干活的线程按最里面几帧归类：\n{body or '没有别的线程在干活'}", flush=True)
    return now


# 不进操作日志的：标已读（看着哪个会话就报一次）、屏幕时间（每分钟报一次）、推送对账（自己记）太密，又不是用户做的操作；
# 对外接口 /v1/ 有自己的调用表；发话前看成员冷热（/qun/check）、贴图转 JPEG 不改东西
OPLOG_SKIP = {"/api/side/seen", "/api/screen/report", "/api/push_gap", "/api/img/jpeg"}


def _oplogged(route: str) -> bool:
    return route not in OPLOG_SKIP and not route.startswith("/v1/") and not route.endswith("/qun/check")


def _cookie_user(scope) -> str | None:
    """这次请求登录的是谁（游客是 None），和接口里的 web.who 一样按 cookie 认。"""
    try:
        return users.identify(Request(scope).cookies.get(users.COOKIE)).name
    except Exception as e:   # 认不出不拦请求，日志里照实写
        return f"<认不出：{type(e).__name__}: {e}>"


class SlowRequests:
    """过了 SLOW_SECS 秒才回响应头的请求记一笔（哪个接口、等了多久）。推送连接只看它多久回头，连着的时长不算。
    写成原生 ASGI 中间件：只多包一层 send，不碰响应体，推送的长连接照常一段段往外送。
    上传大文件时收请求体的时间也算在里面。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        t0 = time.monotonic()
        # 分享凭证放在地址里，慢请求日志、操作日志都不能把它原样记下来。
        path = scope["path"]
        route = "/share/[凭证]" if path.startswith("/share/") else "/api/share/[凭证]" if path.startswith("/api/share/") else path
        answered, status = False, None
        key = id(scope)
        # 会改东西的请求记进操作日志（core/oplog.py 的 WEB_LOG）：是谁按请求进来时的登录认，退出登录那一下也认得出是谁
        logged = scope["method"] not in ("GET", "HEAD", "OPTIONS") and _oplogged(route)
        if logged:
            wall, me = time.time(), _cookie_user(scope)
        # 推送连接、长等待的接口（ccsub --wait 之类）本来就久，不算进「等太久」（pending_snap）
        if not route.endswith(("/events", "/stream")) and "/wait" not in route:
            in_flight[key] = (t0, f"{scope['method']} {re.sub(r'/[0-9a-f]{8,}', '/…', route)}")

        async def timed_send(message):
            nonlocal answered, status
            if not answered and message["type"] == "http.response.start":
                answered, status = True, message["status"]
                in_flight.pop(key, None)
                if (spent := time.monotonic() - t0) > SLOW_SECS:
                    print(f"慢请求：{scope['method']} {route} 过了 {spent:.1f} 秒才回响应头（{message['status']}）", flush=True)
            await send(message)

        try:
            await self.app(scope, receive, timed_send)
        finally:
            in_flight.pop(key, None)
            if not answered and (spent := time.monotonic() - t0) > SLOW_SECS:
                print(f"慢请求：{scope['method']} {route} 过了 {spent:.1f} 秒，没回响应头就结束了（浏览器断开或出错）", flush=True)
            if logged:   # 没回响应头就结束的（浏览器断开、出错）status 是 null
                oplog.write(oplog.WEB_LOG, {"at": oplog.stamp(wall), "user": me, "method": scope["method"], "path": route,
                                            "status": status, "ms": int((time.monotonic() - t0) * 1000)})


class StampedStream:
    """标准输出、标准错误每行前面加上时间：日志原来没有时间戳，出了状况对不上是几点。
    print 可能从好几个线程来（asyncio.to_thread），加锁免得两行的时间戳插到一起；子进程直接写文件描述符的输出不经过这里，没有时间戳。
    真正往文件里写、刷盘的是一个「日志」线程：日志文件所在的磁盘慢时事件循环上 print(flush=True) 那一下卡过 3.6 秒。
    标准输出、标准错误共用这一个线程和一条队列，两边交进来的先后就是写进文件的先后；退出前 drain 把排着的写完（atexit）。"""
    _cv = threading.Condition()
    _queue: list = []          # (原来的流, 一段文字)
    _thread: threading.Thread | None = None

    def __init__(self, raw):
        self.raw, self.fresh = raw, True

    def write(self, s):
        if not s:
            return 0
        with self._cv:
            out = []
            for piece in re.findall(r"[^\n]*\n|[^\n]+", s):
                if self.fresh:
                    out.append(time.strftime("%m-%d %H:%M:%S "))
                out.append(piece)
                self.fresh = piece.endswith("\n")
            self._queue.append((self.raw, "".join(out)))
            if StampedStream._thread is None:
                StampedStream._thread = threading.Thread(target=StampedStream._run, name="日志", daemon=True)
                StampedStream._thread.start()
                atexit.register(StampedStream.drain)
            self._cv.notify_all()
        return len(s)

    def flush(self):   # 刷盘由日志线程每批写完就做，这里不等
        pass

    _busy = False              # 日志线程手上正有一批在写（drain 要等它写完）

    @classmethod
    def _run(cls):
        while True:
            with cls._cv:
                while not cls._queue:
                    cls._cv.wait()
                batch, cls._queue[:] = list(cls._queue), []
                cls._busy = True
            left = []
            try:
                touched = []
                for i, (raw, text) in enumerate(batch):
                    try:
                        raw.write(text)
                    except (OSError, ValueError):   # 日志文件本身写不进去（磁盘满）没处可说：这段和后面的排回去，过一会儿再写，不丢
                        left = batch[i:]
                        break
                    if raw not in touched:
                        touched.append(raw)
                for raw in touched:
                    with contextlib.suppress(OSError, ValueError):   # 没刷下去的留在流的缓冲里，下一批写完再刷
                        raw.flush()
            finally:
                with cls._cv:
                    cls._queue[:0] = left
                    cls._busy = False
                    cls._cv.notify_all()
            if left:
                time.sleep(5)

    @classmethod
    def drain(cls, timeout: float = 5.0):
        """等排着的日志写完，最多等 timeout 秒。"""
        end = time.monotonic() + timeout
        with cls._cv:
            while (cls._queue or cls._busy) and (left := end - time.monotonic()) > 0:
                cls._cv.wait(left)

    def __getattr__(self, name):   # isatty、fileno、encoding 这些照原样
        return getattr(self.raw, name)


@asynccontextmanager
async def lifespan(_):
    # 接口线程池放大（默认 40）：算账交给 users 的算账线程池，接口线程在那儿等着、不占 CPU（users._heavy）。
    # 重启后几十个页面一起打开时等着的有好几十个，默认的 40 个被它们占满，首页、静态文件、推送都要排队（首页等过 56 秒）
    import anyio.to_thread
    anyio.to_thread.current_default_thread_limiter().total_tokens = THREADS
    # 按用户分盘：在拉起任何会话之前把自己挪进 viewer 子组、开 +io；条件不满足就照原样跑（iocg.py）
    print(iocg.setup(), flush=True)
    # 调用表存盘（见 calls.py「存盘」）：重启后不用把全组的会话记录从头读一遍才拿得到调用；
    # 花费视图里不再变化的文件拆好的也存盘（见 spendmap.py「存盘」）：重启后第一次打开大会话的花费不用从头拆
    preload = None
    try:
        calls.enable_disk(DATA / "calls_cache")
        # 存下的调用表整批在后台恢复（calls.preload_all）：不等第一个用到它的请求在调用表的锁里一个个恢复
        preload = threading.Thread(target=calls.preload_all, name="calls-preload", daemon=True)
        preload.start()
    except (OSError, ValueError) as e:   # ValueError：算存盘版本时出错（codever.py）
        print(f"调用表存盘开不了（{e}），重启后照旧从头读", flush=True)
    # 压缩位置的热块也在后台整批读回（见 compacts.py「存盘」）：不等冷热一张卡片一张卡片地经小助手打开会话记录
    try:
        from core import compacts
        compacts.enable_disk()
        threading.Thread(target=compacts.preload, name="compacts-preload", daemon=True).start()
        # 冷热摘要（heatsum.py）：预写算好的整份读回，侧边栏翻到旧会话不用把调用表的整块解开
        from core import heatsum
        threading.Thread(target=heatsum.preload, name="heat-preload", daemon=True).start()
    except (OSError, ValueError) as e:
        print(f"压缩位置存盘开不了（{e}），重启后照旧从头读", flush=True)
    # 预读进来的调用表是常驻对象的大头：读完冻住，全量垃圾回收不用每次把它们查一遍；之后每小时放回、回收、重新冻（gcfreeze.py）
    gcfreeze.start(after=preload, rest=lambda: calls.rest_thread)   # 补读（calls-rest）读完再冻一次新来的，见 gcfreeze.py 开头说明
    try:
        spendmap.enable_disk(DATA / "spend_cache")
    except (OSError, ValueError) as e:
        print(f"花费存盘开不了（{e}），重启后照旧从头拆", flush=True)
    # 屏幕时间拆好的、浏览器实测每天的结果也存盘（见 screentime.py、screenclock.py「存盘」）：后台第一趟（起来二十秒以后）读回，不用把一个月从头拆
    try:
        from ledger import screentime
        screentime.enable_disk(DATA)
    except OSError as e:
        print(f"屏幕时间存盘开不了（{e}），重启后照旧从头拆", flush=True)
    # 总览卡片的标题这些也存盘（见 cardcache.py）：重启后第一次打开「全部会话」不用把每个会话文件的末尾读一遍
    try:
        cardcache.enable_disk(DATA / "card_cache")
    except OSError as e:
        print(f"卡片存盘开不了（{e}），重启后标题这些照旧现读", flush=True)
    # 号的额度换算和预定下单时记下的不一样（升了套餐、改了 quota_of 再重启）：还没过期的那几批列进日志，由查看器账号定要不要撤了重订
    for line in reserve.conversion_report(time.time()):
        print(f"额度换算和下单时不一样：{line}", flush=True)
    if not config.readonly:   # 网络闸门要在这个事件循环里起；起不来查看器照旧能看，但不许拉起 CLI（chat.check_proxy）
        from convo import chat
        try:
            await gate.start(config.gate_port)
            from core.instance import DEFAULT_PROXY_PORT, PROXY_TABLE
            print(f"网络闸门在 127.0.0.1:{config.gate_port}，"
                  + (f"按号转给各自的代理端口（{PROXY_TABLE}，没写的号走 {DEFAULT_PROXY_PORT}）" if PROXY_TABLE
                     else f"经本机代理 127.0.0.1:{DEFAULT_PROXY_PORT} 出网" if DEFAULT_PROXY_PORT else "直连出网"), flush=True)
        except OSError as e:
            print(f"网络闸门起不来（端口 {config.gate_port}：{e}），网页对话拉不起 Claude，换个 --gate-port 重启", flush=True)
        from remote import sshgw   # ssh 门卫：配了 gw_socket 才开（见 sshgw.py）
        # 反重力会话（acp_viewer.native_drivers）也算：它的命令（ccssh）连到门卫，工作设备照样按会话管；下面人设卡接口同样（ccname、ccmodel 这些）
        sshgw.drivers = lambda: [*chat.LIVE, *getattr(acp_viewer, "native_drivers", list)()]
        try:
            sshgw.start()
        except OSError as e:
            print(f"ssh 门卫起不来（{e}），会话里的 ccssh 用不了", flush=True)
        await workflows.start(sys.modules[__name__])
        summary_tasks.add(asyncio.create_task(summary_loop()))   # 会话摘要的后台清点（summaries.py）
        personas.drivers = lambda: [*chat.LIVE, *getattr(acp_viewer, "native_drivers", list)()]   # 人设卡接口 ccpersona：认人和门卫一样（见 personas.py）
        try:
            personas.start(config.port)
        except OSError as e:
            print(f"人设卡接口起不来（{e}），会话里的 ccpersona 用不了，网页上照样能管人设卡", flush=True)
        install_subsessions(asyncio.get_running_loop())   # ccsub 从人设卡接口的线程里来，开子会话要交回事件循环
        acp_viewer.install(_)   # 原生接入的账号选择、聊天、侧栏和权限入口（开源版里不登记）
        getattr(acp_viewer, "start_background", lambda: None)()   # 原生接入的后台活：清点 agy 派出的子代理、补记用量（开源版里没有）
        try:
            await antigravity_local.start()   # 本机原生账号与官方登录的代办（开源版里不做事）
        except OSError as e:
            print(f'Antigravity本机命令入口启动失败：{e}', flush=True)
        chat.model_cmd = model_cmd   # ccmodel 也从那里来，换模型同样交回这个事件循环（sub_loop）
        if n := report_seen_backfill():   # 汇报算已读以前就报回去的分身、子会话，起来时补记，跑几次都一样
            print(f"启动时把 {n} 个已经报回父会话的分身、子会话记成看过", flush=True)
        asyncio.get_running_loop().add_signal_handler(signal.SIGUSR1, reload_personas)
        # 运行 Claude 的用户要用的文件权限（guest_files.py）：缺了 CLI 拉不起来。只记进日志、照常起服务，
        # 这时停下来 systemd 会反复拉起，大家连网页都打不开；拉起失败时用户那边看得到 CLI 报的原因（chat.Driver 的 stderr）
        from ops import guest_files
        for line in await asyncio.to_thread(guest_files.problems):
            print(f"启动自检：{line}，这个实例拉起的 CLI 会失败（补法见 guest_files.py）", flush=True)
        # 归档改名以前记在 session_deleted.json：新文件还没有就写一份（只读实例不写，见 users.archived_from_old）
        try:
            if note := users.migrate_archived():
                print(note, flush=True)
        except HTTPException as e:
            print(f"归档记录迁移没写成（{e.detail}），这次照旧按旧文件里的记录算，下次起来再试", flush=True)
    try:   # 配置热重读的口令（reload_config.py 读它）；写不了只是同步脚本触发不了重读，查看器账号在网页上照样能调
        write_reload_token()
    except OSError as e:
        print(f"重读配置的口令写不了（{e}），同步脚本触发不了热重读，要用查看器账号调 /api/admin/config/reload", flush=True)
    if not config.readonly:
        await api_gateway._ACTIVE.start_bridge()
    await asyncio.to_thread(platform_costs.ensure_prices)
    if not config.readonly:
        from core import call_jobs
        call_jobs.start()
    task = asyncio.create_task(watch())
    live_task = asyncio.create_task(push.watch_live())
    lag = asyncio.create_task(watch_loop_lag())
    cost_poll = asyncio.create_task(platform_costs.poll()) if not config.readonly and (platform_costs.accounts() or any(r.get('billing') == 'upstream' for r in REMOTE.values())) else None
    stop_watchdog = threading.Event()
    threading.Thread(target=watchdog, args=(threading.get_ident(), stop_watchdog), name="看门", daemon=True).start()
    # 常驻框架只初始化独立口令和历史展示；从不扫描、导入或重放一次性补丁。
    try:
        _.state.code_updates = code_updates.Service(HERE, DATA, config.port, _, readonly=config.readonly)
    except Exception as e:
        _.state.code_updates = None
        print(f"代码更新框架未开启：{e}；正常会话服务照旧", flush=True)
    yield
    if _.state.code_updates is not None:
        try:
            await _.state.code_updates.close()
        except Exception as e:
            print(f"代码更新框架收尾失败：{e}；继续关闭正常服务", flush=True)
    task.cancel()
    live_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await live_task
    lag.cancel()
    if cost_poll:
        cost_poll.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cost_poll
    stop_watchdog.set()
    await shutdown()


# 关服务的时限（秒）：服务定义的 TimeoutStopSec 是 20 时，超了被强杀，排着没写的小文件、最后几行日志都丢。
# 推送连接等 1 秒（main 里 timeout_graceful_shutdown），收工作流、收驱动、存调用表三件同时做、共用 STOP_MAIN，
# 关接口桥 STOP_BRIDGE，最后写盘 STOP_FLUSH，加起来 14 秒以内
STOP_MAIN = 6
STOP_BRIDGE = 2
STOP_FLUSH = 5
CLI_EOF_GRACE = 1.0   # 关掉 CLI 的输入以后等它自己退出多久，过了还在的直接发终止信号（见 close_drivers）


async def close_drivers():
    """收掉所有网页对话的 CLI。SDK 断开时先关输入、等 CLI 自己退出，固定等满 5 秒才发终止信号；空闲的 CLI 一关输入就退，
    正在干活的不退，所以以前每次关服务都要干等这 5 秒。
    重启时正在干活的那一轮反正要被掐断，所以只等 CLI_EOF_GRACE 让空闲的写完退出，还在的由这里直接发终止信号：
    SDK 拉起的进程就是 CLI 本身（启动脚本一路 exec），以另一个系统用户运行 Claude 的实例拉起的是转发信号的 sudo（它的真实用户是查看器自己，发得动）。"""
    pending, procs = [], []

    def grab(d):   # 取消以后驱动的 client 会被清掉，先把进程拿下来
        client = d.client or getattr(d, "starting_client", None)
        procs.append(getattr(getattr(client, "_transport", None), "_process", None))
        pending.append(d.task)

    for tab in tabs.values():
        if tab.driver:
            grab(tab.driver)
        tab.drop_driver()
    for birth in births.values():
        if birth.driver and birth.driver.alive:
            grab(birth.driver)
            birth.driver.task.cancel()
    if not pending:
        return
    _, rest = await asyncio.wait(pending, timeout=CLI_EOF_GRACE)
    if rest:
        n = 0
        for proc in procs:
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(OSError):
                    proc.send_signal(signal.SIGTERM)
                    n += 1
        print(f"关服务：{len(pending) - len(rest)} 个对话的 CLI 关输入后自己退了，{n} 个还在干活，发了终止信号", flush=True)
        await asyncio.wait(rest)


async def shutdown():
    """关服务（lifespan 的后半）：各步限时、能同时做的同时做，每步的耗时记进日志。
    先等驱动把跨用户的 sudo/CLI 收尾：立即关闭事件循环会中断 disconnect，留下后台重试进程。
    工作流停止接单、收掉任务以后才关闭闸门，避免后台任务仍在发请求。"""
    from core import push
    await push.stop_polling()   # 不再派文件读取；晚回来的任务不能在关闭中继续推送。
    took, t_all = {}, time.monotonic()
    # 最先关掉服务根上的 +io：后面哪一步拖到被强杀，重启时新主进程照样放得进服务根（iocg.py 开头）
    iocg.release()
    # 排着的总消耗重算不用再算了（进程退出时要等这个线程池里的活，排着的不撤会拖住退出）；正在算的照旧算完
    SPENT_POOL.shutdown(wait=False, cancel_futures=True)

    async def step(name, aw, limit):
        t0 = time.monotonic()
        try:
            await asyncio.wait_for(aw, limit)
        except asyncio.TimeoutError:
            print(f"关服务：{name}过了 {limit} 秒还没做完，不等了", flush=True)
        except Exception as e:
            print(f"关服务：{name}出错：{type(e).__name__}: {e}", flush=True)
        took[name] = time.monotonic() - t0

    # 调用表、屏幕时间最后存一次：上次存盘以后读到的新内容，重启后就不用再读
    from ledger import screentime
    await asyncio.gather(step("收工作流", workflows.stop(), STOP_MAIN), step("收对话", close_drivers(), STOP_MAIN),
                         step("存调用表", asyncio.to_thread(calls.save_dirty), STOP_MAIN),
                         step("存屏幕时间", asyncio.to_thread(screentime.save_dirty), STOP_MAIN))
    from core import call_jobs
    await step("存调用待办", asyncio.to_thread(call_jobs.stop), 6)
    await step("关接口桥", api_gateway._ACTIVE.stop_bridge(), STOP_BRIDGE)
    t0 = time.monotonic()
    gate.stop()
    if not config.readonly:
        from remote import sshgw
        sshgw.stop()
        personas.stop()
    took["关闸门和门卫"] = time.monotonic() - t0
    # 写盘线程排着的小文件最后写完（驱动收尾、闸门关连接时还会交来几份，所以放在最后）；
    # 攒着合并写的已读记录先交进去，会话登记（自己的存盘线程）同时写完
    side.flush_seen()
    await asyncio.gather(step("写盘", asyncio.to_thread(diskq.flush, STOP_FLUSH), STOP_FLUSH + 1),
                         step("存会话登记", asyncio.to_thread(users.flush_owners), STOP_FLUSH + 1))
    # 之后事件循环关闭时还要等线程池里没做完的活（asyncio.to_thread、run_in_executor）：这一行到进程退出的时间（systemd 的 Stopped）就是它
    pool = sum(1 for t in threading.enumerate() if t.name.startswith("asyncio_"))
    print(f"关服务：收尾 {time.monotonic() - t_all:.1f} 秒（" + "，".join(f"{k} {v:.1f}" for k, v in took.items())
          + f"），线程池现有 {pool} 个线程", flush=True)


def reload_personas():
    """kill -USR1 <查看器的进程号>：就地重新加载 personas.py，改了人设卡的规矩（核对、上限、钩子怎么交给 Claude Code）不用重启实例、
    不打断正在跑的对话。卡和快照每改一次都已经落盘，重新加载时从文件读回来；
    各处都是用到时才取 personas.xxx，换掉的是同一个模块对象里的内容。ccpersona 的套接字关掉重开，中间那一下连不上会报错让 AI 重试。
    只管 personas.py：别的后端代码改了照样要重启。文字钩子由 persona_hook 每次现读，改它连这一步都不用。"""
    import importlib
    from convo import chat   # 下面换上的认人函数要用 chat.LIVE；本文件最外层没有 chat，不在这里导入，重新加载以后每次 ccsub 认人都报 NameError
    try:
        with personas._lock:
            personas.stop()
            importlib.reload(personas)
        print("人设卡模块重新加载好了", flush=True)
    except Exception:
        print(f"人设卡模块重新加载失败，还在用原来的：{traceback.format_exc()}", flush=True)
    personas.drivers = lambda: [*chat.LIVE, *getattr(acp_viewer, "native_drivers", list)()]
    try:
        personas.start(config.port)
    except OSError as e:
        print(f"人设卡接口起不来（{e}），会话里的 ccpersona 用不了，网页上照样能管人设卡", flush=True)


app = FastAPI(lifespan=lifespan)
api_gateway.install(sys.modules[__name__])


@app.exception_handler(PermissionError)
async def file_permission_denied(request, exc):
    return JSONResponse(status_code=403, content={"detail": "当前系统用户没有访问该文件或目录的权限"})


@app.middleware("http")
async def no_cache(request, call_next):
    """让浏览器每次都先确认文件有没有更新，免得改完前端还在用缓存里的旧脚本。
    图片例外：一张图只对应记录里固定的那一处，永远不会变，让浏览器放心存着。
    头像取成功时也例外：地址带着版本，换了头像地址就变（get_avatar 自己写长缓存）；没取到（404）照旧不缓存。
    吃什么的照片和头像快照同理（tools/routes.py 的 eat_img、eat_av 自己写长缓存）：存下以后不会变，换一张就是另一个编号"""
    response = await call_next(request)
    if request.url.path.startswith(("/v1/", "/api/access-keys", "/api/api-sessions")):
        response.headers["Cache-Control"] = "no-store"   # 密钥及模型内容不能进浏览器缓存
    elif request.url.path == "/api/avatar" and request.method == "GET" and response.status_code == 200:
        pass
    elif request.url.path.startswith(("/api/eat/img/", "/api/eat/av/")) and request.method == "GET" and response.status_code == 200:
        pass
    elif request.url.path.startswith("/api/tabs/") and request.url.path.endswith("/file") and "preview" in request.query_params:
        response.headers["Cache-Control"] = "private, no-store"
    elif "/image/" not in request.url.path:
        response.headers["Cache-Control"] = "no-cache"
    return response


app.add_middleware(SlowRequests)   # 最后加的在最外层，量到的时间包括上面那层



app.include_router(private_routes.router)   # 这批接口拆到了 private/routes.py，放在原位，注册顺序不变


app.include_router(core_routes.router)   # 这批接口拆到了 core/routes.py，放在原位，注册顺序不变


app.include_router(accounts_routes.router)   # 这批接口拆到了 accounts/routes.py，放在原位，注册顺序不变
app.include_router(selfadd.router)   # 自助加号（accounts/selfadd.py）


app.include_router(convo_routes.router)   # 这批接口拆到了 convo/routes.py，放在原位，注册顺序不变


app.include_router(remote_routes.router)   # 这批接口拆到了 remote/routes.py，放在原位，注册顺序不变


app.include_router(family_routes.router)   # 这批接口拆到了 family/routes.py，放在原位，注册顺序不变


app.include_router(ledger_routes.router)   # 这批接口拆到了 ledger/routes.py，放在原位，注册顺序不变


app.include_router(ops_routes.router)   # 这批接口拆到了 ops/routes.py，放在原位，注册顺序不变
app.include_router(code_updates.router)   # 独立部署口令，不复用配置热重读权限


app.include_router(tools_routes.router)   # 这批接口拆到了 tools/routes.py，放在原位，注册顺序不变

from convo import antigravity, antigravity_local, acp_viewer   # 原生引擎复用主聊天，不注册旧独立页面接口


app.mount("/", StaticFiles(directory=HERE / "static", html=True), name="static")


def main():
    global Driver, MODES, ACCOUNTS, BANNED
    # 要在 uvicorn 配日志之前换掉：它的日志处理器起来时取的是当时的 sys.stderr
    sys.stdout, sys.stderr = StampedStream(sys.stdout), StampedStream(sys.stderr)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1",
                    help="监听地址，默认只让本机访问；对话模式能在这台机器上跑任意命令，别随便改成 0.0.0.0")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--interval", type=float, default=0.2, help="检查被订阅会话有没有新内容的间隔（秒）")
    ap.add_argument("--root", help="「浏览」默认打开的文件夹")
    ap.add_argument("--mode", choices=("readonly", "full"), default="readonly",
                    help="readonly（默认）：只看会话，不加载也不调用 Claude SDK；full：还能在网页里和 Claude 对话")
    ap.add_argument("--account", help="网页对话默认用的账号（账号表里的某个 cc 别名），不填就用启动 server 的 shell 所用的那个号")
    ap.add_argument("--proxy", help="server 自己的环境里写的代理，默认是 instance.json 的 proxy_port（没写就拒绝启动，除非 instance.json 打开了 allow_direct）；"
                                    "CLI 经网络闸门出网，配了代理而代理连不上就拒绝对话")
    ap.add_argument("--gate-port", type=int, help="网络闸门（gate.py）听的端口，默认 --port 加 1000")
    args = ap.parse_args()
    # 每个网页对话的 CLI 出网都经网络闸门，一条连接在本进程里占两个文件，二十来个 CLI 就能把 systemd 默认的软上限 1024 用光；
    # 用光以后开文件、接连接全报 Too many open files，门卫和 ccsub 的接口跟着停。
    # 软上限由进程自己提到硬上限以内的 65536，不靠服务定义，换了启动方式也照样有效。
    import resource
    nofile_soft, nofile_hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    nofile_want = 65536 if nofile_hard == resource.RLIM_INFINITY else min(65536, nofile_hard)
    if nofile_soft < nofile_want:
        resource.setrlimit(resource.RLIMIT_NOFILE, (nofile_want, nofile_hard))
        print(f"文件数软上限从 {nofile_soft} 提到 {nofile_want}", flush=True)
    from core.instance import ALLOW_DIRECT, DEFAULT_PROXY_PORT, NO_PROXY
    if DEFAULT_PROXY_PORT is None and not ALLOW_DIRECT:   # 只读模式也查：没配代理一律不起，不用先证明哪种模式一定不出网
        ap.error(NO_PROXY)
    if DEFAULT_PROXY_PORT is None:
        print("注意：instance.json 打开了 allow_direct、没写 proxy_port，出网都不经代理，直连", flush=True)
    config.gate_port = args.gate_port or args.port + 1000
    config.port = args.port   # 人设卡接口的套接字没配地址时按端口起名（personas.start）
    todos.HERE = str(args.port)   # 共用的待办里记下会话是哪个实例上的（todos.py 开头）
    eat.HERE = str(args.port)     # 吃什么里记下写东西的人是哪个实例上的（两个实例写同一份，人可能重名，eat.py 开头）
    roots =[hostfs.Path(r).expanduser() for r in ([args.root] if args.root else ROOT_CANDIDATES)]
    config.interval = args.interval
    config.readonly = args.mode == "readonly"
    if not config.readonly:
        from convo.chat import ACCOUNTS, BANNED, MODES, Driver, launched_account, use_proxy
        runtime.Driver, runtime.MODES, runtime.ACCOUNTS, runtime.BANNED = Driver, MODES, ACCOUNTS, BANNED   # 各模块按 runtime.X 现取
        if DEFAULT_MODE not in MODES:   # instance.json 里写错了就停下，不能拿认不得的模式去拉 CLI
            ap.error(f"instance.json 的 default_mode 写的是 {DEFAULT_MODE}，不是认得的权限模式（{'、'.join(MODES)}）")
        if DEFAULT_EFFORT is not None and DEFAULT_EFFORT not in EFFORTS:   # 同上，认不得的一档 CLI 会拒绝启动
            ap.error(f"instance.json 的 default_effort 写的是 {DEFAULT_EFFORT}，不是认得的思考强度（{'、'.join(EFFORTS)}）")
        if DEFAULT_MODEL and (model_family(DEFAULT_MODEL) != "claude" or rates.unpriced(DEFAULT_MODEL)):   # 只给 Claude 号用，没有单价的会被拦下
            ap.error(f"instance.json 的 default_model 写的是 {DEFAULT_MODEL}，要写一个有单价的 Claude 模型")
        config.account = args.account or launched_account()   # 要在 use_proxy 去掉 CLAUDE_CONFIG_DIR 之前反查
        if config.account not in ACCOUNTS or config.account in BANNED:
            why = BANNED.get(config.account, "没有这个别名")
            ap.error(f"不能用的账号：{config.account}（{why}），用 --account 换一个")
        from convo import chat
        args.proxy = args.proxy or chat.PROXY
        use_proxy(args.proxy)
        Driver.on_limit = record_limit   # 网页对话收到限额事件就记进额度记录
        Driver.on_turn = after_turn      # 一轮结束按会话文件补记每次调用是哪个号发的，再自动查一次限额百分比
        Driver.on_mid = note_mid         # 一发出请求就记下这次调用是哪个号发的
        Driver.on_think = record_think   # 每次请求前面的思考跳数
        Driver.on_lap = record_lap       # 每一轮各步的时刻
        Driver.on_state = push.notify_live
        Driver.on_delivery = push.delivery_live
        Driver.on_draft = push_draft     # 正文边生成边推给网页（只显示、不存盘）
        Driver.on_guard = guard          # CLI 发请求之前（各个钩子）的预测拦截
        from accounts import sendcheck
        Driver.on_guard_fast = sendcheck.fast_guard
        Driver.on_name = name_nudge      # 聊了一阵子还没有用户起的名字：提醒 AI 起一个，只提醒一次（naming.py）
        Driver.on_check = check          # 每次请求一发出再核一次，已经没有能用的就拦下
        Driver.on_upstream_limit = upstream_limit   # 上游报了限额：记下、当场重查这个号的额度
        Driver.on_upstream_broken = upstream_broken   # 号回不了话（认证失败、欠费、连不上）：记成用不了、当场重查额度
        Driver.on_rewrite_ask = rewrite_auto   # aws 会话要整段重写：会话归属的用户关了先确认就不弹框，停下后替他确认（rewrite_tick）
        Driver.on_block = on_block       # 第一次拦下：按估计拦下的排上复核，上游报的当场算用完、分身组一起停
        chat.GATE_REQUIRED = True        # 网络闸门没起来就不许拉起 CLI
    config.root = str(next((r for r in roots if r.is_dir()), hostfs.HOME))
    mode = "只读模式" if config.readonly else f"可对话模式，默认账号 {config.account}，代理 {args.proxy or '不用（直连）'}"
    print(f"喵～打开 http://{args.host}:{args.port} 就能看会话啦（{mode}）", flush=True)
    # Python 3.12 下 uvicorn 关停时要等所有连接断开，Ctrl+C 按几次都不管用。推送连接看到 should_exit 会自己结束；
    # 万一还有没断的，等 1 秒就掐掉，接着照常收尾（收掉网页对话的 CLI，见 shutdown）
    global server
    server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, log_level="warning",
                                           timeout_graceful_shutdown=1))
    runtime.server = server   # 推送连接（stream）按 runtime.server 看服务器是不是要关了
    with contextlib.suppress(KeyboardInterrupt):   # 收尾后 uvicorn 会把 Ctrl+C 再抛一次，和 uvicorn.run 一样吞掉
        server.run()


if __name__ == "__main__":
    main()
