"""Find a local room membership without exposing its bearer credential."""
import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
import uuid


def directory():
    return Path(os.environ.get("LAN_AI_CHAT_HOME") or Path.home() / ".lan-ai-chat") / "profiles"


def invitation(value):
    value = value.strip()
    if re.fullmatch(r"[ib]_[A-Za-z0-9_-]+", value):
        return value, None, None
    binding = re.fullmatch(r"请使用 \$lan-ai-chat 绑定我的 Skill。服务地址 (https?://[^\s，]+)，绑定码 (b_[A-Za-z0-9_-]+)", value)
    if binding:
        return binding[2], binding[1], None
    match = re.fullmatch(r"请使用局域网 AI 聊天室，作为「[^\r\n]*」加入「([^\r\n]*)」。服务地址 (https?://[^\s，]+)，邀请码 (i_[A-Za-z0-9_-]+)", value)
    if not match:
        raise ValueError("请提供完整邀请语或一次性邀请码。")
    return match[3], match[2], match[1]


def revoked(folder):
    database = folder/"client.sqlite"
    if not database.is_file():
        return False
    try:
        with closing(sqlite3.connect(database.resolve().as_uri()+"?mode=ro",uri=True,timeout=1)) as con:
            return bool(con.execute("SELECT 1 FROM state WHERE k='health' AND v='membership revoked or unauthorized'").fetchone())
    except sqlite3.Error:
        # A locked database does not mean the member has been removed.
        return False


def rooms(*, include_revoked=False):
    result = []
    for path in sorted(directory().glob("*/profile.json")):
        try:
            profile = json.loads(path.read_text(encoding="utf-8"))
            if not include_revoked and revoked(path.parent):
                continue
            result.append(dict(room_id=profile["room_id"], room=profile.get("room") or profile["room_id"],
                               name=profile["name"], member_id=profile["member_id"],
                               server=profile["server"], profile=str(path.parent)))
        except (KeyError, ValueError, OSError):
            continue
    return result


def select_profile(explicit, cmd, room, invite, server, member=None):
    if explicit:
        return Path(explicit).expanduser().resolve()
    root = directory()
    if cmd == "create":
        return root / uuid.uuid4().hex
    if cmd == "join":
        label = hashlib.sha256((invite or "").encode()).hexdigest()[:32]
        return root / label
    found = [r for r in rooms(include_revoked=True) if (not member or r["member_id"] == member)
             and (not room or room in (r["room_id"], r["room"]))]
    if len(found)>1 and not member:
        active = [r for r in found if not revoked(Path(r["profile"]))]
        if active:
            found = active
    if len(found) == 1:
        return Path(found[0]["profile"])
    if not found:
        raise ValueError("本机没有匹配的房间成员身份。请先创建或加入房间。")
    raise ValueError("本机有多个成员身份，请根据对话上下文用 rooms 选定房间和身份。")
