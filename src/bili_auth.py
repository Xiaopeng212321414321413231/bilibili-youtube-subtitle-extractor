# -*- coding: utf-8 -*-
"""B站登录：优先借 Chrome 登录态，退化到扫码一次性会话。

两条路，默认自动选
    ① **借 Chrome 登录态**（`source="browser"`，首选，免扫码）
       Chrome 里已经登录过 B站 的话，直接读浏览器的 Cookie 来用（含 HttpOnly
       的 SESSDATA），原理与 opencli 相同，实现见 `bili_browser_cookie.py`。
       这份凭证属于"借用"：不注销、不焚毁、只删本地缓存，绝不碰服务端会话，
       否则会把用户从自己的浏览器里踢下线。

    ② **手机扫码一次性会话**（`source="qr"`，兜底）
       浏览器没登录 / 没装扩展 / 不想让脚本读浏览器时走这条：
        1. 生成登录二维码（URL 由 B站下发，不经过任何第三方）
        2. 手机 B站 App 扫码确认
        3. 从响应里直接收取本次会话的 Cookie（SESSDATA / bili_jct / DedeUserID）
        4. 任务结束调用 login/exit/v2 注销该会话 + 覆写删除本地文件
       得到的是一次性设备会话：默认 30 分钟 TTL，用完即注销，
       不影响手机和其它设备的登录。

CLI
    python bili_auth.py login --browser           # 从 Chrome 读登录态（免扫码）
    python bili_auth.py login --qr-out qr.png     # 扫码登录（含等待）
    python bili_auth.py login --no-wait           # 只出二维码，稍后 wait
    python bili_auth.py wait                      # 等上一次扫码结果
    python bili_auth.py status [--json]           # 查看当前会话（不打印凭证）
    python bili_auth.py logout                    # 注销 + 焚毁本地会话
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
import sys
import tempfile
import time
from typing import Any, Optional

try:  # 包内导入（python -m src.xxx）
    from .bili_http import Session
except ImportError:  # 脚本直跑
    from bili_http import Session

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

API_QR_GEN = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
API_QR_POLL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
API_QR_GEN_ALT = "https://api.bilibili.com/x/passport-login/web/qrcode/generate"
API_QR_POLL_ALT = "https://api.bilibili.com/x/passport-login/web/qrcode/poll"
API_LOGOUT = "https://passport.bilibili.com/login/exit/v2"
API_NAV = "https://api.bilibili.com/x/web-interface/nav"
API_SPI = "https://api.bilibili.com/x/frontend/finger/spi"

# 轮询返回码
QR_OK = 0
QR_EXPIRED = 86038
QR_SCANNED = 86090
QR_WAITING = 86101

BLOCK_HINT = (
    "B站风控（HTTP 412）：当前出口 IP 被临时限制，通常等 30~60 分钟或切换网络"
    "（手机热点 / 换代理节点）后恢复。这不是 Cookie 问题。"
)


class NetworkBlocked(RuntimeError):
    """IP 级风控：重试无意义。"""


def proxy_reachable(timeout: float = 1.5) -> bool:
    """环境代理端口是否真的能连上。

    本机代理客户端（Clash 等）重启时端口会换号，env 里的
    HTTPS_PROXY 就成了一个指向死端口的地址 —— HTTP 栈会一直
    ProxyError / 502，白等十几秒才轮到直连。这里先用 TCP 探一下。
    """
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        raw = os.environ.get(var, "").strip()
        if not raw:
            continue
        u = raw if "://" in raw else "http://" + raw
        try:
            body = u.split("://", 1)[1]
            body = body.rsplit("@", 1)[-1]  # 去掉 user:pass@
            host, _, port_s = body.partition(":")
            host = host.strip("/")
            if host.startswith("["):  # IPv6
                host = host.split("]")[0].lstrip("[")
            port = int(port_s.split("/")[0]) if port_s else 8080
        except (ValueError, IndexError):
            continue
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False
    return True  # 没配代理，按「可用」处理


# 内部小写键 → 真实 cookie 名
_COOKIE_NAMES = {
    "sessdata": "SESSDATA",
    "bili_jct": "bili_jct",
    "dedeuserid": "DedeUserID",
    "buvid3": "buvid3",
    "buvid4": "buvid4",
}

DEFAULT_TTL = 1800  # 30 分钟（扫码会话）
BROWSER_TTL = 7200  # 2 小时（借来的凭证在本地缓存多久）
TOKEN_TTL = 30 * 86400  # 30 天（用户显式存下的长期 token）

# 「借用型」凭证：属于用户自己的浏览器登录态，**永远不许注销**
#   browser = 从 Chrome 借的（TTL 短，随取随用）
#   token   = 用户显式粘贴/导出的长期凭证
BORROWED_SOURCES = ("browser", "token")

SESSION_DIR = os.path.join(tempfile.gettempdir(), "bili_ephemeral")
SESSION_FILE = os.path.join(SESSION_DIR, "session.json")
PENDING_FILE = os.path.join(SESSION_DIR, "pending.json")
PENDING_REVOKE_FILE = os.path.join(SESSION_DIR, "pending_revoke.json")
TOKEN_FILE = os.path.join(SESSION_DIR, "token.json")


# --------------------------------------------------------------------------- #
# 会话存储（临时目录 + 用完焚毁）
# --------------------------------------------------------------------------- #
def _ensure_dir() -> None:
    os.makedirs(SESSION_DIR, exist_ok=True)


def _harden(path: str) -> None:
    """尽量收紧文件权限（Windows 上 chmod 只影响只读位，其余靠临时目录隔离）。"""
    try:
        os.chmod(path, 0o600)
    except Exception:  # noqa: BLE001
        pass


def _shred(path: str) -> None:
    """覆写后删除，避免从磁盘残留恢复。"""
    try:
        if os.path.exists(path):
            size = os.path.getsize(path)
            with open(path, "r+b") as f:
                f.write(b"\x00" * max(size, 1))
                f.flush()
                os.fsync(f.fileno())
            os.remove(path)
    except Exception:  # noqa: BLE001
        try:
            os.remove(path)
        except Exception:  # noqa: BLE001
            pass


def load_session(check_expiry: bool = True) -> Optional[dict]:
    """读取本地会话；过期/损坏则当场焚毁并返回 None。"""
    if not os.path.exists(SESSION_FILE):
        return None
    try:
        with open(SESSION_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:  # noqa: BLE001
        _shred(SESSION_FILE)
        return None
    if not data.get("sessdata"):
        _shred(SESSION_FILE)
        return None
    if check_expiry and data.get("expires", 0) < time.time():
        _shred(SESSION_FILE)
        return None
    return data


def save_session(creds: dict, ttl: int = DEFAULT_TTL, source: str = "qr") -> dict:
    _ensure_dir()
    data = dict(creds)
    data.setdefault("created", int(time.time()))
    data["expires"] = int(time.time()) + int(ttl)
    data["source"] = source
    tmp = SESSION_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    _harden(tmp)
    os.replace(tmp, SESSION_FILE)
    _harden(SESSION_FILE)
    return data


def wipe_session() -> bool:
    """删除本地会话与二维码（返回是否确实删掉了东西）。

    注意：两样东西**不动** ——
      - `pending_revoke.json`：注销失败的待办，必须留着续做；
      - `token.json`：用户显式存下的长期凭证，只能由 `token --forget` 删除。
    """
    existed = os.path.exists(SESSION_FILE)
    _shred(SESSION_FILE)
    _shred(PENDING_FILE)
    _shred(os.path.join(SESSION_DIR, "qr.png"))
    keep = {os.path.basename(PENDING_REVOKE_FILE), os.path.basename(TOKEN_FILE)}
    try:
        leftovers = [n for n in os.listdir(SESSION_DIR) if n not in keep]
        if os.path.isdir(SESSION_DIR) and not leftovers:
            os.rmdir(SESSION_DIR)
    except Exception:  # noqa: BLE001
        pass
    return existed


# --------------------------------------------------------------------------- #
# 长期 token（用户显式存，可随时 --forget）
# --------------------------------------------------------------------------- #
def _clean_creds(creds: dict) -> dict:
    """只留下 5 个凭证键，别把整份会话结构（含元数据）塞进 token 文件。"""
    return {k: str((creds or {}).get(k) or "") for k in _COOKIE_NAMES}


def save_token(creds: dict, ttl: int = TOKEN_TTL, note: str = "") -> dict:
    """把一份凭证存成长期 token（默认 30 天）。

    ⚠️ 这是**长期凭证**：与扫码会话（30 分钟即焚）性质不同。只应在用户明确
    要求「再也不想登录」时保存，并且要告诉用户随时可以 `token --forget`。
    """
    _ensure_dir()
    data = _clean_creds(creds)
    data["saved_at"] = int(time.time())
    data["expires"] = int(time.time()) + int(ttl)
    data["note"] = note
    if not data.get("sessdata"):
        raise ValueError("没有 SESSDATA，无法保存 token")
    tmp = TOKEN_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    _harden(tmp)
    os.replace(tmp, TOKEN_FILE)
    _harden(TOKEN_FILE)
    return data


def load_token() -> Optional[dict]:
    """读取长期 token；过期/损坏当场焚毁并返回 None。"""
    if not os.path.exists(TOKEN_FILE):
        return None
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:  # noqa: BLE001
        _shred(TOKEN_FILE)
        return None
    if not data.get("sessdata") or int(data.get("expires", 0)) < time.time():
        _shred(TOKEN_FILE)
        return None
    return data


def forget_token() -> bool:
    """删掉长期 token（返回是否确实存在过）。"""
    existed = os.path.exists(TOKEN_FILE)
    _shred(TOKEN_FILE)
    return existed


def token_status() -> dict:
    """token 状态摘要（不含凭证值）。"""
    if not os.path.exists(TOKEN_FILE):
        return {"has_token": False, "file": TOKEN_FILE}
    tok = load_token()
    if not tok:
        return {"has_token": False, "file": TOKEN_FILE, "reason": "已过期或被焚毁"}
    return {
        "has_token": True,
        "file": TOKEN_FILE,
        "remaining_days": max(0, int((tok["expires"] - time.time()) // 86400)),
        "saved_at": tok.get("saved_at", 0),
        "note": tok.get("note", ""),
        "keys": dump_cookies(tok),
    }


def remaining_ttl() -> int:
    s = load_session()
    return max(0, int(s["expires"] - time.time())) if s else 0


# --------------------------------------------------------------------------- #
# 网络
# --------------------------------------------------------------------------- #
def _session(cookie: Optional[dict] = None, passport: bool = False) -> Session:
    """passport=True 用于账密/二维码接口：Referer 必须是 passport 域名。

    实测：给 passport 接口带 www 的 Origin/Referer 会被返回 404 HTML。
    """
    s = Session()
    ref = "https://passport.bilibili.com/login" if passport else "https://www.bilibili.com/"
    headers = {
        "User-Agent": UA,
        "Referer": ref,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    if not passport:
        headers["Origin"] = "https://www.bilibili.com"
    s.headers.update(headers)
    # 环境代理端口已死（代理客户端换号了）时直接走直连，别在死代理上白等
    if not proxy_reachable():
        s.trust_env = False
    # 只认这 5 个凭证键；会话文件里还混有 expires/created 等整数字段，不能当 cookie
    for k in ("sessdata", "bili_jct", "dedeuserid", "buvid3", "buvid4"):
        v = (cookie or {}).get(k)
        if isinstance(v, str) and v:
            s.cookies.set(_COOKIE_NAMES[k], v, domain=".bilibili.com")
    return s


def _json(s: Session, url: str, params: Optional[dict] = None,
          alt: str = "", timeout: int = 15) -> dict:
    """GET 并解析 JSON；主域名 404/非 JSON 时自动换备用域名。"""
    last: Any = None
    urls = [url] + ([alt] if alt else [])
    for u in urls:
        for attempt in range(2):  # 代理抖动时同一个 URL 再试一次
            try:
                r = s.get(u, params=params, timeout=timeout)
                if r.status_code == 412:
                    raise NetworkBlocked(BLOCK_HINT)
                ctype = r.headers.get("content-type", "")
                if r.status_code != 200 or "json" not in ctype:
                    last = f"{r.status_code} {ctype.split(';')[0]}"
                    break
                payload = r.json()
                if isinstance(payload, dict) and payload.get("code") == -412:
                    raise NetworkBlocked(BLOCK_HINT)
                return payload
            except NetworkBlocked:
                raise
            except Exception as e:  # noqa: BLE001
                last = str(e)[:120]
                if attempt == 0:
                    time.sleep(1.5)
    raise RuntimeError(f"接口不可用（{last}）：{url}")


def fetch_buvid(s: Session) -> dict:
    """领一对设备指纹 cookie，显著降低 -352/-412 风控概率。"""
    try:
        d = s.get(API_SPI, timeout=10).json()
        data = d.get("data") or {}
        return {"buvid3": data.get("b_3", ""), "buvid4": data.get("b_4", "")}
    except Exception:  # noqa: BLE001
        return {}


def whoami_state(creds: dict, timeout: int = 10) -> tuple[str, str]:
    """三态校验：ok / invalid / unknown。

    必须区分「真的失效」和「网络抽风」——早期版本把 Read timed out
    当成失效处理，直接把一份好好的会话焚毁了，代价过高。
    """
    last = ""
    for attempt in range(2):
        try:
            s = _session(creds)
            d = s.get(API_NAV, timeout=timeout).json()
        except Exception as e:  # noqa: BLE001
            last = f"nav 请求失败: {e}"
            if attempt == 0:
                continue
            return "unknown", last
        code = d.get("code")
        if code == 0:
            return "ok", ((d.get("data") or {}).get("uname") or "已登录")
        if code == -101:
            return "invalid", "未登录 / SESSDATA 已失效"
        return "invalid", f"nav code={code} {d.get('message')}"
    return "unknown", last


def whoami(creds: dict) -> tuple[bool, str]:
    """校验会话是否仍然有效（unknown 视为不可用）。"""
    state, msg = whoami_state(creds)
    return state == "ok", msg


def revoke(creds: dict, retries: int = 3, timeout: int = 20) -> tuple[bool, str]:
    """注销本次会话（只影响这一份 SESSDATA，不动手机和其它设备）。

    ⚠️ 借用型来源（`source` 为 `browser` / `token`）**拒绝**注销：那是用户自己
    的登录态，调 login/exit/v2 会把人从浏览器里踢下线。

    带重试：B站/代理抖动时注销会超时，而「本地删了但服务端没注销」
    等于凭证还活着，必须尽力重试。
    """
    if (creds or {}).get("source") in BORROWED_SOURCES:
        return False, ("借用型凭证（browser/token）不注销——注销会让你自己的浏览器掉线，"
                       "只清本地缓存")
    if not creds.get("sessdata") or not creds.get("bili_jct"):
        return False, "缺少 SESSDATA 或 bili_jct，无法注销"
    last = ""
    for attempt in range(retries):
        try:
            s = _session(creds, passport=True)
            r = s.post(API_LOGOUT, data={"biliCSRF": creds["bili_jct"]}, timeout=timeout)
            d = r.json()
            if d.get("code") == 0:
                return True, "已注销该会话"
            last = f"code={d.get('code')} {d.get('message')}"
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {str(e)[:80]}"
        if attempt < retries - 1:
            time.sleep(2 * (attempt + 1))
    return False, f"注销失败（已重试 {retries} 次）：{last}"


def _save_pending_revoke(creds: dict) -> None:
    """注销失败时留个尾巴，下次 logout 继续尝试，避免凭证长期有效。"""
    try:
        os.makedirs(os.path.dirname(os.path.abspath(PENDING_REVOKE_FILE)), exist_ok=True)
        with open(PENDING_REVOKE_FILE, "w", encoding="utf-8") as f:
            json.dump({"creds": creds, "at": int(time.time())}, f, ensure_ascii=False)
        _harden(PENDING_REVOKE_FILE)
    except Exception as e:  # noqa: BLE001
        print(f"[auth] ⚠️ 待注销记录写入失败：{e}", flush=True)


def retry_pending_revoke() -> Optional[tuple[bool, str]]:
    """续做上次失败的注销；成功则删掉待办记录。"""
    if not os.path.exists(PENDING_REVOKE_FILE):
        return None
    try:
        with open(PENDING_REVOKE_FILE, encoding="utf-8") as f:
            creds = (json.load(f) or {}).get("creds") or {}
    except Exception:  # noqa: BLE001
        _shred(PENDING_REVOKE_FILE)
        return None
    ok, msg = revoke(creds)
    if ok:
        _shred(PENDING_REVOKE_FILE)
    return ok, msg


# --------------------------------------------------------------------------- #
# 扫码登录
# --------------------------------------------------------------------------- #
def render_qr(url: str, out_path: str) -> str:
    """把登录 URL 渲染成 PNG，返回路径。失败则抛异常由调用方降级。

    用自研的 `qr_min`（纯标准库，规范实现，矩阵与 qrcode 库逐格比对过），
    不再依赖 qrcode + Pillow。
    """
    try:
        from . import qr_min
    except ImportError:
        import qr_min  # type: ignore

    return qr_min.render(url, out_path)


def _safe_nav(s: Session):
    """尽力探一次 nav（用于落 cookie），失败也不影响已拿到的 Set-Cookie。"""
    try:
        return s.get(API_NAV, timeout=10)
    except Exception:  # noqa: BLE001
        return None


def dump_cookies(creds: dict) -> str:
    """诊断用：只输出 cookie 名与长度，绝不输出值。"""
    parts = []
    for k in ("sessdata", "bili_jct", "dedeuserid", "buvid3", "buvid4"):
        v = (creds or {}).get(k) or ""
        parts.append(f"{k}={'有' if v else '空'}({len(v)})")
    return " ".join(parts)


def parse_cookie_text(text: str) -> dict:
    """从用户粘贴的内容里抠出 5 个凭证键。

    容错三种常见形态：
        `SESSDATA=abc%2C123%2Cxyz*21; bili_jct=...`（整条 Cookie 头，最省事）
        `SESSDATA=abc...`（只有一项）
        `abc%2C123%2Cxyz*21`（裸值，按住当 SESSDATA）
    """
    out: dict[str, str] = {k: "" for k in _COOKIE_NAMES}
    for piece in (text or "").replace("\n", ";").split(";"):
        piece = piece.strip().strip('"').strip()
        if not piece:
            continue
        name, sep, val = piece.partition("=")
        if not sep:
            if not out["sessdata"]:
                out["sessdata"] = piece
            continue
        low = name.strip().lower()
        for low_key, real in _COOKIE_NAMES.items():
            if low == real.lower():
                out[low_key] = val.strip()
    return out


def _extract_cookies(s: Session, resp=None) -> dict:
    """从会话 cookie 罐里取本次登录的三个关键值。"""
    jar = {c.name: c.value for c in s.cookies}
    # 有些环境 Set-Cookie 只在响应头里，再兜一层
    raw_headers = resp.headers.get("Set-Cookie", "") if resp is not None else ""
    for raw in raw_headers.split(","):
        if "=" in raw:
            k, _, v = raw.strip().partition("=")
            jar.setdefault(k.strip(), v.split(";")[0])
    return {
        "sessdata": jar.get("SESSDATA", ""),
        "bili_jct": jar.get("bili_jct", ""),
        "dedeuserid": jar.get("DedeUserID", ""),
        "buvid3": jar.get("buvid3", ""),
        "buvid4": jar.get("buvid4", ""),
    }


def _qr_login_once(
    qr_out: str = "",
    timeout: int = 180,
    ttl: int = DEFAULT_TTL,
    interval: float = 1.5,
    on_qr=None,
    save: bool = True,
) -> dict:
    """单轮扫码登录：生成一枚二维码并等待确认。

    Args:
        qr_out: 二维码 PNG 输出路径，空则不落图。
        timeout: 等待确认的最长秒数。
        ttl: 会话有效期（秒），过期自动焚毁。
        on_qr: 二维码就绪回调，参数 (url, png_path, qrcode_key)。
        save: 成功后是否写入本地一次性会话文件。

    Returns:
        {"ok": True, "creds": {...}, "expires": ...} 或 {"ok": False, "error": ...}
    """
    s = _session(passport=True)
    buvid = fetch_buvid(s)
    for k, v in buvid.items():
        if v:
            s.cookies.set(k, v, domain=".bilibili.com")

    try:
        gen = _json(s, API_QR_GEN, alt=API_QR_GEN_ALT)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"二维码生成请求失败: {e}"}
    if gen.get("code") != 0:
        return {"ok": False, "error": f"二维码生成失败: {gen.get('code')} {gen.get('message')}"}

    url = (gen.get("data") or {}).get("url", "")
    key = (gen.get("data") or {}).get("qrcode_key", "")
    if not url or not key:
        return {"ok": False, "error": "二维码生成返回缺少 url/qrcode_key"}

    png = ""
    if qr_out:
        try:
            png = render_qr(url, qr_out)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"二维码图片渲染失败: {e}", "url": url}

    _ensure_dir()
    with open(PENDING_FILE, "w", encoding="utf-8") as f:
        json.dump({"qrcode_key": key, "url": url, "created": int(time.time())}, f)
    _harden(PENDING_FILE)

    if on_qr:
        on_qr(url, png, key)

    deadline = time.time() + timeout
    last_state = ""
    while time.time() < deadline:
        try:
            d = _json(s, API_QR_POLL, {"qrcode_key": key}, alt=API_QR_POLL_ALT)
        except Exception:  # noqa: BLE001
            time.sleep(interval)
            continue
        data = d.get("data") or {}
        code = data.get("code")
        if code == QR_OK:
            creds = _extract_cookies(s, _safe_nav(s))
            if not creds.get("sessdata"):
                return {"ok": False, "error": "扫码成功但未取到 SESSDATA"}
            creds.update({k: v for k, v in buvid.items() if v and not creds.get(k)})
            result: dict[str, Any] = {"ok": True, "creds": creds, "source": "qr"}
            if save:
                saved = save_session(creds, ttl=ttl, source="qr")
                result["expires"] = saved["expires"]
            _shred(PENDING_FILE)
            return result
        if code == QR_EXPIRED:
            return {"ok": False, "error": "二维码已失效，请重新生成"}
        state = {QR_WAITING: "waiting", QR_SCANNED: "scanned"}.get(code, str(code))
        if state != last_state:
            last_state = state
            print(f"  [{state}] {data.get('message') or ''}", flush=True)
        time.sleep(interval)

    return {"ok": False, "error": f"等待扫码超时（{timeout}s）"}


def qr_login(
    qr_out: str = "",
    timeout: int = 180,
    ttl: int = DEFAULT_TTL,
    interval: float = 1.5,
    on_qr=None,
    save: bool = True,
    rounds: int = 2,
) -> dict:
    """完整扫码登录流程：默认自动给两轮。

    第一轮二维码超时或失效后，**自动重新生成一枚新二维码再等一轮**——
    扫码超时太常见了（手机不在手边、网慢加载不出确认页），不该让整个
    任务直接失败。两轮都没扫上才算失败。

    Args:
        rounds: 二维码总轮数（默认 2）。
        其余参数同 `_qr_login_once`。

    Returns:
        {"ok": True, "creds": {...}, "expires": ...} 或 {"ok": False, "error": ...}
    """
    last: dict = {"ok": False, "error": "未开始"}
    for rnd in range(1, max(1, rounds) + 1):
        if rnd > 1:
            print(f"  [auth] 第 {rnd}/{rounds} 轮：重新生成二维码，请再扫一次", flush=True)
        res = _qr_login_once(qr_out=qr_out, timeout=timeout, ttl=ttl,
                             interval=interval, on_qr=on_qr, save=save)
        if res.get("ok"):
            return res
        last = res
    return last


def wait_pending(timeout: int = 120, ttl: int = DEFAULT_TTL, interval: float = 1.5) -> dict:
    """继续等待上一次 `login --no-wait` 生成的二维码。

    关键：必须沿用生成二维码时那套 buvid 设备指纹，否则 B站 会把
    登录态绑定到旧指纹上，拿回来的 SESSDATA 校验为「未登录」。
    """
    if not os.path.exists(PENDING_FILE):
        return {"ok": False, "error": "没有待确认的二维码，请先 login --no-wait"}
    try:
        with open(PENDING_FILE, encoding="utf-8") as f:
            pending = json.load(f)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"读取待确认二维码失败: {e}"}
    key = pending.get("qrcode_key", "")
    if not key:
        return {"ok": False, "error": "待确认二维码已损坏"}

    buvid = pending.get("buvid") or {}
    s = _session(passport=True)
    if not buvid:
        buvid = fetch_buvid(s)  # 老版本 pending 没存指纹，只能现领
    for k, v in buvid.items():
        if v:
            s.cookies.set(k, v, domain=".bilibili.com")

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            d = _json(s, API_QR_POLL, {"qrcode_key": key}, alt=API_QR_POLL_ALT)
        except NetworkBlocked as e:
            return {"ok": False, "error": str(e)}
        except Exception:  # noqa: BLE001
            time.sleep(interval)
            continue
        data = d.get("data") or {}
        if data.get("code") == QR_OK:
            creds = _extract_cookies(s, _safe_nav(s))
            if not creds.get("sessdata"):
                return {"ok": False, "error": "扫码成功但未取到 SESSDATA"}
            for k, v in buvid.items():
                if v and not creds.get(k):
                    creds[k] = v
            saved = save_session(creds, ttl=ttl, source="qr")
            _shred(PENDING_FILE)
            return {"ok": True, "creds": creds, "expires": saved["expires"]}
        if data.get("code") == QR_EXPIRED:
            return {"ok": False, "error": "二维码已失效"}
        time.sleep(interval)
    return {"ok": False, "error": f"等待超时（{timeout}s）"}


# --------------------------------------------------------------------------- #
# 借 Chrome 登录态（免扫码）
# --------------------------------------------------------------------------- #
def browser_login(
    ttl: int = BROWSER_TTL,
    timeout: float = 25.0,
    verbose: bool = True,
) -> dict:
    """从已登录的 Chrome 里读一份 B站 凭证并落盘（不注销、不焚毁）。

    与扫码的区别
        - 来源标记 `source="browser"`，`ephemeral=False`：任务结束**不会**自动
          注销，因为那是用户浏览器自己的登录态，注销等于把人踢下线。
        - 本地缓存默认 2 小时（`BROWSER_TTL`），过期只删文件、随手可再取，
          不留长期明文凭证。

    Returns:
        {"ok": True, "creds": {...}, "expires": ..., "uname": ...}
        或 {"ok": False, "error": str, "hint": str}
    """
    def say(msg: str) -> None:
        if verbose:
            print(msg, flush=True)

    try:
        try:
            from .bili_browser_cookie import fetch_creds
        except ImportError:
            from bili_browser_cookie import fetch_creds  # type: ignore
    except ImportError as e:  # 模块缺失时不要连累扫码路径
        return {"ok": False, "error": f"缺少 bili_browser_cookie 模块：{e}"}

    say("[auth] 正在从 Chrome 读取 B站 登录态（免扫码）…")
    res = fetch_creds(timeout=timeout, verbose=verbose)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error", "读取浏览器 Cookie 失败"),
                "hint": res.get("hint", "")}

    creds = res["creds"]
    state, who = whoami_state(creds)
    if state == "invalid":
        return {
            "ok": False,
            "error": f"Chrome 里的 B站 登录已失效：{who}",
            "hint": "在 Chrome 里重新登录 bilibili.com 后重跑；或改用扫码：--login qr",
        }
    if state == "unknown":
        # 网络抖动不代表凭证失效 —— 浏览器的 SESSDATA 一般长期有效，乐观使用
        say(f"[auth] 登录校验未完成（网络问题，仍按可用处理）：{who}")
        who = "未校验"

    # 别把本地缓存设得比 SESSDATA 本身还长
    ttl = max(60, min(int(ttl), int(res.get("ttl") or ttl)))
    saved = save_session(creds, ttl=ttl, source="browser")
    say(f"[auth] 已借用 Chrome 登录态：{who}（本地缓存 {ttl // 60} 分钟，不会再弹二维码）")
    return {"ok": True, "creds": creds, "expires": saved["expires"],
            "uname": who, "state": state, "ttl": ttl}


# --------------------------------------------------------------------------- #
# 给提取器用的统一入口
# --------------------------------------------------------------------------- #
def resolve_credentials(
    env_file: str = "",
    login: str = "auto",
    qr_out: str = "",
    ttl: int = DEFAULT_TTL,
    qr_timeout: int = 180,
    verbose: bool = True,
    browser: bool = True,
    browser_ttl: int = BROWSER_TTL,
    browser_timeout: float = 25.0,
) -> dict:
    """按策略拿到一份可用凭证。

    login:
        auto     本地缓存 → 长期 token → 借 Chrome → 扫码（默认）
        token    只用本地存下的长期 token
        browser  强制从 Chrome 读一次（需要 opencli 扩展）
        session  只用本地缓存会话
        qr       强制重新扫码
        none     匿名（由调用方处理，这里不涉及）
        env      已移除；不接受 .env 长期 Cookie

    三档外部来源的取舍：token 是一次性配置（不再需要任何外部工具），
    browser 需要 Chrome 开着且装了 opencli 扩展，qr 需要掏手机 —— 
    所以顺序是 token 在前、qr 兜底。

    Returns:
        {"creds": {...}, "source": "session|token|browser|qr",
         "ephemeral": bool, "ttl": int, "uname": str}
    """
    def say(msg: str) -> None:
        if verbose:
            print(msg, flush=True)

    if login == "env":
        return {"creds": {}, "source": "none", "ephemeral": False, "ttl": 0,
                "error": "env 长期 Cookie 入口已移除；请用 `token --set`（可撤销）或手机扫码"}

    # ① 本地缓存会话（30 分钟 ~ 2 小时，最快）
    if login in ("auto", "session"):
        sess = load_session()
        if sess:
            state, who = whoami_state(sess)
            if state == "ok":
                src = sess.get("source", "qr")
                say(f"[auth] 复用本地会话（{src}，剩余 {remaining_ttl() // 60} 分钟）：{who}")
                return {"creds": sess, "source": src, "ephemeral": src == "qr",
                        "ttl": remaining_ttl(), "uname": who}
            if state == "unknown":
                say(f"[auth] 会话校验未完成（网络问题，保留不焚毁）：{who}")
                src = sess.get("source", "qr")
                return {"creds": sess, "source": src, "ephemeral": src == "qr",
                        "ttl": remaining_ttl(), "uname": "未校验"}
            say(f"[auth] 本地会话已失效（{who}），已焚毁")
            wipe_session()

    if login == "session":
        return {"creds": {}, "source": "none", "ephemeral": False, "ttl": 0,
                "error": "没有可用的本地会话，请先用 `token --set` 存一份，或 --login qr 扫码"}

    # ② 长期 token（用户显式存的那份，零外部依赖）
    if login in ("auto", "token"):
        tok = load_token()
        if tok:
            state, who = whoami_state(tok)
            if state in ("ok", "unknown"):
                if state == "unknown":
                    say(f"[auth] token 校验未完成（网络问题，仍按可用处理）：{who}")
                    who = "未校验"
                saved = save_session(tok, ttl=browser_ttl, source="token")
                say(f"[auth] 使用已保存的 token：{who}（缓存 {browser_ttl // 60} 分钟）")
                return {"creds": saved, "source": "token", "ephemeral": False,
                        "ttl": browser_ttl, "uname": who}
            say(f"[auth] 保存的 token 已失效（{who}）：请 `token --set` 更新，"
                "或 `token --forget` 清掉")
            if login == "token":
                return {"creds": {}, "source": "none", "ephemeral": False, "ttl": 0,
                        "error": f"token 已失效：{who}"}
        elif login == "token":
            return {"creds": {}, "source": "none", "ephemeral": False, "ttl": 0,
                    "error": "本地还没有 token，先跑 `python src/bili_auth.py token --set`"}

    # ③ 借 Chrome 登录态（需要 opencli 扩展）
    if login == "browser" or (login == "auto" and browser):
        res = browser_login(ttl=browser_ttl, timeout=browser_timeout, verbose=verbose)
        if res.get("ok"):
            return {"creds": res["creds"], "source": "browser", "ephemeral": False,
                    "ttl": res.get("ttl", browser_ttl), "uname": res.get("uname", "")}
        say(f"[auth] 未能借用 Chrome 登录态：{res.get('error')}")
        if res.get("hint"):
            say(f"[auth]   {res['hint']}")
        if login == "browser":
            return {"creds": {}, "source": "none", "ephemeral": False, "ttl": 0,
                    "error": res.get("error", "读取 Chrome 登录态失败")}

    # ④ 扫码兜底
    say("[auth] 请用手机 B站 App 扫码登录（二维码 3 分钟内有效）")
    res = qr_login(qr_out=qr_out, timeout=qr_timeout, ttl=ttl,
                   on_qr=lambda u, p, k: say(f"[auth] 二维码已生成：{p or u}"))
    if not res.get("ok"):
        return {"creds": {}, "source": "none", "ephemeral": False, "ttl": 0,
                "error": res.get("error", "扫码登录失败")}
    ok, who = whoami(res["creds"])
    say(f"[auth] 登录成功：{who}（会话 {ttl // 60} 分钟后自动失效）")
    return {"creds": res["creds"], "source": "qr", "ephemeral": True, "ttl": ttl, "uname": who}


def destroy(creds: Optional[dict] = None, do_revoke: bool = True) -> None:
    """用完即焚：注销服务端会话 + 覆写删除本地文件。

    浏览器来源的凭证只删本地缓存，**不注销**——那是用户自己的登录态。

    若注销因网络失败，会留下待办记录并明确告警，避免「文件删了但凭证还活着」。
    """
    creds = creds or load_session()
    if creds and creds.get("source") in BORROWED_SOURCES:
        wipe_session()
        print("[auth] 借用型凭证（browser/token）：只清本地缓存，未调注销接口"
              "（否则会把你自己的浏览器登录态踢下线）", flush=True)
        return
    if do_revoke and creds:
        ok, msg = revoke(creds)
        print(f"[auth] {msg}", flush=True)
        if not ok:
            _save_pending_revoke(creds)
            print("[auth] ⚠️ 服务端会话可能仍然有效！已记录待办，联网后运行 "
                  "`python src/bili_auth.py logout` 补注销；", flush=True)
            print("[auth]    或直接在手机 B站 App「设置 → 退出登录」立即作废全部会话。", flush=True)
    wipe_session()
    print("[auth] 本地会话已焚毁", flush=True)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="B站登录（长期 token / 借 Chrome / 扫码，三选一）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_login = sub.add_parser("login", help="登录并写入本地缓存（token/browser/qr 任选）")
    p_login.add_argument("--browser", action="store_true",
                         help="从 Chrome 读登录态（需 opencli 扩展）；不加则走扫码")
    p_login.add_argument("--token", action="store_true",
                         help="用已保存的长期 token（先 `token --set`）")
    p_login.add_argument("--qr-out", default=os.path.join(SESSION_DIR, "qr.png"), help="二维码 PNG 路径")
    p_login.add_argument("--ttl", type=int, default=DEFAULT_TTL, help=f"会话有效期秒数（默认 {DEFAULT_TTL}）")
    p_login.add_argument("--timeout", type=int, default=180, help="等待扫码秒数")
    p_login.add_argument("--no-wait", action="store_true", help="只生成二维码，稍后用 wait")

    p_wait = sub.add_parser("wait", help="等待上一次扫码结果")
    p_wait.add_argument("--ttl", type=int, default=DEFAULT_TTL)
    p_wait.add_argument("--timeout", type=int, default=120)

    p_status = sub.add_parser("status", help="查看会话状态")
    p_status.add_argument("--json", action="store_true")

    p_tok = sub.add_parser("token", help="管理长期 token（粘贴一次，之后不用再登录）")
    p_tok.add_argument("--set", action="store_true", help="粘贴 SESSDATA 并存成 token")
    p_tok.add_argument("--sessdata", default="", help="直接给 SESSDATA（不推荐，会留在 shell 历史里）")
    p_tok.add_argument("--from-browser", action="store_true",
                       help="从 Chrome 借一次，然后存成 token（需 opencli 扩展）")
    p_tok.add_argument("--from-session", action="store_true",
                       help="把当前扫码会话另存成 token（扫码后想长期复用）")
    p_tok.add_argument("--show", action="store_true", help="查看 token 状态")
    p_tok.add_argument("--forget", action="store_true", help="删除 token")
    p_tok.add_argument("--ttl", type=int, default=TOKEN_TTL,
                       help=f"token 有效期秒数（默认 {TOKEN_TTL // 86400} 天）")
    p_tok.add_argument("--yes", action="store_true", help="跳过「这是长期凭证」确认")

    p_out = sub.add_parser("logout", help="注销并焚毁本地会话")
    p_out.add_argument("--keep-local", action="store_true", help="只删本地，不调用注销接口")

    args = ap.parse_args(argv)

    if args.cmd == "token":
        if args.forget:
            if forget_token():
                print(f"[auth] 已删除 token（{TOKEN_FILE}）")
            else:
                print("[auth] 本地本来就没有 token")
            return 0

        if args.show or not (args.set or args.sessdata or args.from_browser or args.from_session):
            st = token_status()
            if not st.get("has_token"):
                print(f"[auth] 没有可用 token：{st.get('reason') or '未保存过'}")
                print("  存一份：python src/bili_auth.py token --set")
                return 0
            print(f"  文件      : {st['file']}")
            print(f"  剩余      : {st['remaining_days']} 天")
            print(f"  凭证      : {st['keys']}")
            if st.get("note"):
                print(f"  备注      : {st['note']}")
            return 0

        if args.from_browser:
            res = browser_login(verbose=True)
            if not res.get("ok"):
                print(f"[auth] 从浏览器取凭证失败：{res.get('error')}")
                return 1
            data = save_token(res["creds"], ttl=args.ttl, note="from-browser")
            print(f"[auth] 已存为 token（{args.ttl // 86400} 天）：{dump_cookies(data)}")
            return 0

        if args.from_session:
            sess = load_session()
            if not sess:
                print("[auth] 当前没有可用会话，先扫码或 --login browser")
                return 1
            data = save_token(sess, ttl=args.ttl, note="from-session")
            print(f"[auth] 已转存为 token（{args.ttl // 86400} 天）：{dump_cookies(data)}")
            return 0

        raw = args.sessdata
        if not raw:
            print("[auth] 粘贴你的 B站 Cookie（含 SESSDATA），粘贴后回车；输入不回显：")
            try:
                import getpass

                raw = getpass.getpass("  SESSDATA: ")
            except Exception:  # noqa: BLE001 - 非交互环境
                raw = sys.stdin.readline()
        creds = parse_cookie_text(raw)
        if not creds.get("sessdata"):
            print("[auth] 没解析出 SESSDATA，检查一下粘贴内容")
            return 1

        state, who = whoami_state(creds)
        if state == "invalid":
            print(f"[auth] 这份凭证无效：{who}")
            return 1
        if state == "unknown":
            print(f"[auth] 校验没完成（网络问题），仍按可用处理：{who}")
        if not args.yes:
            print("[auth] 注意：token 是**长期凭证**，会明文存在临时目录（0600），"
                  "默认 30 天有效。")
            print("        随时可 `token --forget` 删除；也可以在 B站 App「退出登录」全局作废。")
            ans = input("  确认保存？[y/N] ").strip().lower()
            if ans not in ("y", "yes"):
                print("[auth] 已取消")
                return 1
        data = save_token(creds, ttl=args.ttl, note="pasted")
        print(f"[auth] 已保存 token（{args.ttl // 86400} 天）：{dump_cookies(data)}")
        print("[auth] 之后跑 extract 就不会再问你登录了")
        return 0

    if args.cmd == "login":
        if args.token:
            res = resolve_credentials(login="token", verbose=True)
            if not res.get("creds"):
                print(f"[auth] 失败: {res.get('error')}")
                return 1
            print(f"[auth] 本地缓存: {SESSION_FILE}（{res['ttl'] // 60} 分钟后过期）")
            return 0
        if args.browser:
            res = browser_login(verbose=True)
            if not res.get("ok"):
                print(f"[auth] 失败: {res.get('error')}")
                if res.get("hint"):
                    print(f"[auth] 建议: {res['hint']}")
                return 1
            print(f"[auth] 本地缓存: {SESSION_FILE}（{res['ttl'] // 60} 分钟后过期）")
            print("[auth] 这份凭证来自浏览器，logout 时不会注销服务端会话")
            return 0

        if args.no_wait:
            s = _session(passport=True)
            buvid = fetch_buvid(s)
            try:
                gen = _json(s, API_QR_GEN, alt=API_QR_GEN_ALT)
            except NetworkBlocked as e:
                print(f"[auth] 失败: {e}")
                return 2
            except Exception as e:  # noqa: BLE001
                print(f"[auth] 失败: {e}")
                return 1
            if gen.get("code") != 0:
                print(f"[auth] 生成失败: {gen.get('message')}")
                return 1
            url = gen["data"]["url"]
            png = ""
            if args.qr_out:
                try:
                    png = render_qr(url, args.qr_out)
                except Exception as e:  # noqa: BLE001
                    print(f"[auth] 二维码渲染失败: {e}")
            _ensure_dir()
            with open(PENDING_FILE, "w", encoding="utf-8") as f:
                json.dump({"qrcode_key": gen["data"]["qrcode_key"], "url": url,
                           "created": int(time.time()), "buvid": buvid}, f)
            _harden(PENDING_FILE)
            print(f"[auth] 二维码已生成: {png or url}")
            print("[auth] 手机扫码确认后运行: python bili_auth.py wait")
            return 0

        res = qr_login(qr_out=args.qr_out, timeout=args.timeout, ttl=args.ttl)
        if not res.get("ok"):
            print(f"[auth] 失败: {res.get('error')}")
            return 1
        ok, who = whoami(res["creds"])
        print(f"[auth] 登录{'成功' if ok else '校验异常'}: {who}")
        print(f"[auth] 本地会话: {SESSION_FILE}（{args.ttl // 60} 分钟后过期）")
        print("[auth] 提醒：任务结束后务必运行 python bili_auth.py logout")
        return 0

    if args.cmd == "wait":
        res = wait_pending(timeout=args.timeout, ttl=args.ttl)
        if not res.get("ok"):
            print(f"[auth] 失败: {res.get('error')}")
            return 1
        ok, who = whoami(res["creds"])
        print(f"[auth] 登录{'成功' if ok else '校验异常'}: {who}")
        if not ok:
            print(f"[auth] 凭证诊断: {dump_cookies(res['creds'])}")
            print("[auth] 若 sessdata 有值但仍未登录：可能是扫码时未点「确认登录」，或设备指纹不匹配。重新 login 再试。")
        return 0 if ok else 3

    if args.cmd == "status":
        sess = load_session()
        if not sess:
            info = {"logged_in": False, "reason": "本地无有效会话"}
        else:
            ok, who = whoami(sess)
            info = {
                "logged_in": ok,
                "uname": who,
                "source": sess.get("source", "qr"),
                "ttl_seconds": remaining_ttl(),
                "has_sessdata": bool(sess.get("sessdata")),
                "has_bili_jct": bool(sess.get("bili_jct")),
                "file": SESSION_FILE,
            }
        tok = token_status()
        info["token"] = (f"{tok.get('remaining_days', 0)} 天" if tok.get("has_token")
                         else "无")
        if args.json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            for k, v in info.items():
                print(f"  {k:<14}: {v}")
        return 0 if info.get("logged_in") else 2

    if args.cmd == "logout":
        pend = retry_pending_revoke()
        if pend is not None:
            print(f"[auth] 补注销上次遗留会话: {pend[1]}")
        sess = load_session(check_expiry=False)
        if not sess:
            print("[auth] 本地没有会话，无需注销")
            wipe_session()
            return 0
        if args.keep_local:
            wipe_session()
            print("[auth] 已删除本地会话（未调用注销接口，服务端会话仍有效）")
            return 0
        destroy(sess)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
