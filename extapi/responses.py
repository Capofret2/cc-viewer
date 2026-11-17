"""Responses 的内部预算和用量适配；线上请求正文不经过这份投影重写。"""
import hashlib
import json
import uuid
from fastapi import HTTPException


class Budget(dict):
    """区别于用户提交的 Messages 字典，不能靠自报字段选择协议。"""


def prepare(body, principal, headers):
    value = body.get("input")
    if not isinstance(value, (str, list)) or isinstance(value, list) and any(not isinstance(x, dict) for x in value):
        raise HTTPException(400, "Responses input 必须是字符串或对象数组")
    for name in ("previous_response_id", "conversation"):
        if body.get(name) is not None:
            raise HTTPException(400, name + " 尚未支持；请由客户端携带完整历史，未删改请求")
    for name in ("store", "background"):
        if name in body and body[name] is not False:
            raise HTTPException(400, name + " 目前只支持 false，未修改请求")
    if "stream" in body and not isinstance(body["stream"], bool):
        raise HTTPException(400, "stream 必须是布尔值")
    maximum = body.get("max_output_tokens", 128000)
    if isinstance(maximum, bool) or not isinstance(maximum, int) or not 1 <= maximum <= 128000:
        raise HTTPException(400, "max_output_tokens 必须是 1 到 128000 之间的整数")
    meta = body.get("client_metadata")
    sid = headers.get("session-id") or headers.get("session_id")
    if not sid and isinstance(meta, dict):
        sid = meta.get("session_id")
    if not isinstance(sid, str) or not sid or len(sid) > 4096:
        sid = uuid.uuid4().hex
    # 客户端会话名只是提示；同名不能跨用户、密钥、账号共享归属或估算历史。
    sid = str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([
        "responses", principal["user"], principal["id"], principal["fixed"], sid])))
    return Budget(model=body["model"], messages=value if isinstance(value, list) else [{"role": "user", "content": value}],
                  system=body.get("instructions"), tools=body.get("tools", []), max_tokens=maximum,
                  stream=body.get("stream", False), metadata={"user_id": json.dumps({"device_id": "responses", "session_id": sid})})


def usage(value):
    """沿用现有 GPT 口径：输入扣掉命中；思考已包含在输出，不再加一次。"""
    if not isinstance(value, dict):
        raise ValueError("Responses 上游缺少用量")
    details = value.get("input_tokens_details") or {}
    if not isinstance(details, dict):
        raise ValueError("Responses 缓存用量格式不正确")
    total, output, cached = value.get("input_tokens"), value.get("output_tokens"), details.get("cached_tokens", 0)
    if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in (total, output, cached)) or cached > total:
        raise ValueError("Responses 上游用量不合法")
    return {"input_tokens": total - cached, "output_tokens": output,
            "cache_read_input_tokens": cached, "cache_creation_input_tokens": 0}
