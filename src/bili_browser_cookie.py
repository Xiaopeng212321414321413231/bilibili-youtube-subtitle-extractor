# -*- coding: utf-8 -*-
"""借 Chrome 已登录的 B站 会话取 Cookie —— 免扫码。

为什么要这个模块
    B站 AI 字幕要登录态。扫码登录（`bili_auth.qr_login`）虽安全，但每换一批
    任务就要掏手机扫一次，体验差。

    opencli（`jackwener/OpenCLI`）的做法值得搬过来：它的浏览器扩展有 `cookies`
    权限，能读出 Chrome 里的 **HttpOnly** Cookie —— SESSDATA 正是 HttpOnly，
    `document.cookie` 读不到，只有扩展这条路。

    本模块只保留「读 Cookie」这一条能力：不装 npm 包、不启动页面自动化、不接管标签页。

拆出来的到底是什么（opencli 源码对应位置）
    `dist/src/browser/page.js: getCookies()` → `sendCommand('cookies', {...})`
    扩展侧 `background.js: handleCookies()` → `chrome.cookies.getAll({domain})`
    中间那层 daemon 有两条入口，本模块都会用：

    ① HTTP（daemon 活着时，最省事）
         POST http://127.0.0.1:19825/command
         body {"id":"<任意>","action":"cookies","domain":".bilibili.com","session":"main"}
         →  {"id":"<同一个>","ok":true,"data":[{name,value,domain,path,secure,httpOnly,expirationDate},...]}

    ② 迷你 daemon（daemon 没跑时，本模块自带，用完即关）
         opencli 扩展会轮询 `GET http://127.0.0.1:19825/ping`，通了就连
         `ws://127.0.0.1:19825/ext` 并先发 `{"type":"hello",...}`；
         连上后发同一条 cookies 命令即可。全程 2~3 秒，进程退出后端口即释放。

    注意 opencli 的 daemon 是**按需启动、空闲自退**的，所以两条路都得留着。

前置条件（缺一不可，`diagnose()` 逐项报）
    - Chrome 正在运行，且扩展 `opencli-extension` 已启用
    - 扩展 ID：lpehfdbaffbclngkhmdcfjooelhhlgmc（离线加载，ID 由目录路径固定）
    - Chrome 里**已登录 B站**（未登录只能读到 buvid 等匿名 cookie）
    - 迷你 daemon 需要 Python 包 `websockets`（>=13）；HTTP 路径不需要

安全边界（重要）
    - 只读出 5 个凭证：SESSDATA / bili_jct / DedeUserID / buvid3 / buvid4
    - 只读不写：不修改 Chrome 里任何 Cookie
    - **绝不对它调注销接口**：这份 SESSDATA 是用户浏览器自己的登录态，
      调 `login/exit/v2` 会把用户从 Chrome 里踢下线。
      `bili_auth.destroy()` 已按 `source="browser"` 拦截。
    - 本地缓存默认按 SESSDATA 真实过期时间给，但**上限 30 天**且默认压到 2 小时
      （见 `bili_auth.resolve_credentials(browser_ttl=...)`）：随时能再取，没必要留。

CLI
    python -m src.bili_browser_cookie status        # 环境自检（不读 Cookie）
    python -m src.bili_browser_cookie check         # 真读一次并校验登录态（不打印值）
    python -m src.bili_browser_cookie creds --json  # 打印凭证（调试用，输出真实值）
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Optional

DAEMON_HOST = "127.0.0.1"
DAEMON_PORT = 19825
WS_PATH = "/ext"
PING_PATH = "/ping"
CMD_PATH = "/command"

# 离线加载的扩展，ID 由「扩展目录绝对路径」推导，固定不变
EXT_ID = "lpehfdbaffbclngkhmdcfjooelhhlgmc"
EXT_DIR = os.path.join(os.path.expanduser("~"), ".workbuddy", "opencli-extension")
CHROME_PREF = os.path.join(
    os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "User Data", "Default"
)

# 真 cookie 名 → 会话文件里的小写键（与 bili_auth._COOKIE_NAMES 一致）
COOKIE_TO_KEY = {
    "SESSDATA": "sessdata",
    "bili_jct": "bili_jct",
    "DedeUserID": "dedeuserid",
    "buvid3": "buvid3",
    "buvid4": "buvid4",
}

DEFAULT_DOMAIN = ".bilibili.com"
FALLBACK_TTL = 3600


class BridgeError(RuntimeError):
    """桥接失败（扩展没连上 / daemon 不可用 / 依赖缺失）。"""


class _DaemonRetry(BridgeError):
    """daemon 活着但暂时答不了（扩展刚断、还在重连）——等一会儿重试即可。"""


# --------------------------------------------------------------------------- #
# 路径 ①：daemon 活着 → 直接 POST /command（无需 websockets）
# --------------------------------------------------------------------------- #
def _port_open(port: int = DAEMON_PORT, host: str = DAEMON_HOST) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.6)
        return s.connect_ex((host, port)) == 0


def _read_via_daemon(domain: str, session: str, timeout: float) -> list[dict]:
    """走已在运行的 opencli daemon。daemon 不在就抛 BridgeError（由上层换路径）。"""
    body = json.dumps(
        {"id": uuid.uuid4().hex[:8], "action": "cookies", "domain": domain, "session": session},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        f"http://{DAEMON_HOST}:{DAEMON_PORT}{CMD_PATH}",
        data=body,
        # daemon 对非本地 CLI 的请求要求这个头（否则 403），防网页 CSRF 打本地端口
        headers={"Content-Type": "application/json", "X-OpenCLI": "1"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        # daemon 用 409/503 表示「没有可用的 Chrome 配置 / 扩展还没连上」
        try:
            detail = json.loads(e.read() or b"{}")
        except Exception:  # noqa: BLE001
            detail = {}
        msg = (f"daemon 拒绝执行（HTTP {e.code}）："
               f"{detail.get('error') or detail.get('errorCode') or e.reason}")
        if detail.get("errorHint"):
            msg += f"；{detail['errorHint']}"
        if e.code in (409, 503, 429):
            raise _DaemonRetry(msg) from e
        raise BridgeError(msg) from e
    except (urllib.error.URLError, ConnectionError, OSError) as e:
        raise BridgeError(f"daemon 不可达：{e}") from e
    except json.JSONDecodeError as e:
        raise BridgeError("daemon 返回的不是 JSON") from e

    if not payload.get("ok"):
        raise BridgeError(
            f"daemon 转发失败：{payload.get('error') or payload.get('errorCode') or payload}"
        )
    data = payload.get("data")
    if not isinstance(data, list):
        raise BridgeError("daemon 返回的 cookies 结构异常")
    return data


# --------------------------------------------------------------------------- #
# 路径 ②：daemon 没跑 → 自己起一个迷你 daemon（HTTP + WS 同端口）
# --------------------------------------------------------------------------- #
def _load_ws():
    try:
        import websockets  # noqa: F401
    except ImportError as e:  # pragma: no cover - 环境问题
        raise BridgeError(
            "缺少依赖 websockets：pip install -i "
            "https://pypi.tuna.tsinghua.edu.cn/simple 'websockets>=13'"
        ) from e
    try:  # websockets >= 13
        from websockets.asyncio.server import serve  # type: ignore

        return serve, True
    except ImportError:  # pragma: no cover - 老版本
        from websockets.legacy.server import serve  # type: ignore

        return serve, False


async def _read_via_mini_daemon(
    domain: str, session: str, timeout: float, verbose: bool
) -> list[dict]:
    serve, new_api = _load_ws()
    # websockets 自己会把 "server listening / connection rejected" 打到 stderr，
    # 而 /ping 的 200 也会被它记成 "connection rejected (200 OK)"，纯噪音
    import logging

    logging.getLogger("websockets").setLevel(logging.ERROR)
    logging.getLogger("websockets.server").setLevel(logging.ERROR)
    loop = asyncio.get_running_loop()
    got: asyncio.Future = loop.create_future()

    async def handle(ws, _path=None):  # noqa: ANN001
        try:
            # 第一条不一定是 hello（扩展会先灌几条 log），读到 hello 为止
            deadline = time.monotonic() + min(timeout, 20)
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    return
                raw = await asyncio.wait_for(ws.recv(), timeout=left)
                try:
                    msg = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if msg.get("type") == "hello":
                    if verbose:
                        print(
                            f"[cookie] 扩展已连上（v{msg.get('version')} "
                            f"ctx={msg.get('contextId')}）",
                            flush=True,
                        )
                    break

            cid = uuid.uuid4().hex[:8]
            await ws.send(
                json.dumps(
                    {"id": cid, "action": "cookies", "domain": domain, "session": session},
                    ensure_ascii=False,
                )
            )
            while True:  # 回包可能夹着 log，按 id 匹配
                raw = await asyncio.wait_for(ws.recv(), timeout=max(5.0, timeout))
                try:
                    msg = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if msg.get("id") != cid:
                    continue
                if not msg.get("ok"):
                    if not got.done():
                        got.set_exception(
                            BridgeError(f"扩展拒绝读 Cookie：{msg.get('error') or msg}")
                        )
                    return
                if not got.done():
                    got.set_result(msg.get("data") or [])
                return
        except Exception as e:  # noqa: BLE001 - 单条连接出错不拖垮整体
            if not got.done():
                got.set_exception(BridgeError(f"桥接异常：{type(e).__name__}: {e}"))
        finally:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass

    if new_api:

        async def process_request(connection, request):  # noqa: ANN001
            path = (getattr(request, "path", "") or "").split("?")[0]
            if path == PING_PATH:
                return connection.respond(200, "ok")
            if path != WS_PATH:
                return connection.respond(404, "not found")
            return None

    else:  # pragma: no cover - 老版本 websockets

        async def process_request(path, headers):  # noqa: ANN001
            path = path.split("?")[0]
            if path == PING_PATH:
                return (200, [("Content-Type", "text/plain")], b"ok")
            if path != WS_PATH:
                return (404, [("Content-Type", "text/plain")], b"not found")
            return None

    try:
        server = await serve(
            handle, DAEMON_HOST, DAEMON_PORT,
            process_request=process_request, max_size=16 * 1024 * 1024,
        )
    except OSError as e:
        raise BridgeError(
            f"无法监听 {DAEMON_HOST}:{DAEMON_PORT}（{e}）——端口刚被别的进程抢走了，重试一次"
        ) from e

    try:
        if verbose:
            print(f"[cookie] 迷你 daemon 就绪，等 Chrome 扩展（最多 {int(timeout)}s）…", flush=True)
        return await asyncio.wait_for(got, timeout=timeout)
    except asyncio.TimeoutError as e:
        raise BridgeError(
            f"{int(timeout)}s 内没有扩展连上来。逐项排查：\n"
            "  1) Chrome 是否在运行？\n"
            f"  2) chrome://extensions 里 `{EXT_ID}` 是否「已启用」？\n"
            f"     （没有的话：开发者模式 → 加载已解压的扩展程序 → {EXT_DIR}）\n"
            "  3) 防火墙是否拦了本地回环 19825？"
        ) from e
    finally:
        server.close()
        try:
            await server.wait_closed()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# 对外：读一次
# --------------------------------------------------------------------------- #
def read_cookies(
    domain: str = DEFAULT_DOMAIN,
    session: str = "main",
    timeout: float = 25.0,
    verbose: bool = False,
) -> list[dict]:
    """读一次该域名下的 Cookie（含 HttpOnly）。失败抛 BridgeError。

    有 daemon 就走 HTTP（快），没有就临时起一个迷你 daemon（2~3s，用完即关）。
    """
    if _port_open():
        deadline = time.monotonic() + min(timeout, 18)
        delay = 0.8
        while True:
            try:
                left = max(5.0, deadline - time.monotonic())
                return _read_via_daemon(domain, session, left)
            except _DaemonRetry as e:
                # 扩展刚跟 daemon 断开还在重连（每 3~15s 一次），等一等别急着报错
                if time.monotonic() >= deadline:
                    raise BridgeError(
                        f"daemon 在跑，但扩展一直没连上：{e}"
                    ) from e
                if verbose:
                    print("[cookie] daemon 在等扩展重连，稍等…", flush=True)
                time.sleep(delay)
                delay = min(delay * 1.6, 3.0)
            except BridgeError as e:
                if "不可达" in str(e):  # 探测后 daemon 正好退出，改走迷你 daemon
                    break
                raise
    return asyncio.run(_read_via_mini_daemon(domain, session, timeout, verbose))


# --------------------------------------------------------------------------- #
# Cookie → 凭证
# --------------------------------------------------------------------------- #
def _pick(cookies: list[dict]) -> dict[str, dict]:
    """同名 Cookie 去重：优先 `.bilibili.com`（全域生效），其次过期更晚的。"""
    best: dict[str, tuple[tuple[int, float], dict]] = {}
    for c in cookies:
        name = (c.get("name") or "").strip()
        if not name:
            continue
        dom = (c.get("domain") or "").lstrip(".")
        score = (1 if dom == "bilibili.com" else 0, float(c.get("expirationDate") or 0))
        cur = best.get(name)
        if cur is None or score > cur[0]:
            best[name] = (score, c)
    return {k: v[1] for k, v in best.items()}


def to_creds(cookies: list[dict]) -> dict:
    """把 cookie 列表压成 bili_auth 认的 5 键凭证（小写键）。"""
    picked = _pick(cookies)
    creds: dict[str, str] = {}
    for real, low in COOKIE_TO_KEY.items():
        c = picked.get(real)
        if c and c.get("value"):
            creds[low] = c["value"]
    return creds


def sessdata_ttl(cookies: list[dict]) -> int:
    """按 SESSDATA 真实过期时间给本地缓存时长（夹在 30 分钟 ~ 30 天）。"""
    exp = float((_pick(cookies).get("SESSDATA") or {}).get("expirationDate") or 0)
    if exp <= 0:
        return FALLBACK_TTL
    return max(1800, min(int(exp - time.time()), 30 * 86400))


def fetch_creds(
    domain: str = DEFAULT_DOMAIN,
    timeout: float = 25.0,
    verbose: bool = False,
) -> dict:
    """一步到位：读 Chrome Cookie → 选出 B站 凭证。

    Returns:
        {"ok": True, "creds": {...}, "ttl": 秒, "cookie_count": n}
        或 {"ok": False, "error": str, "hint": str}
    """
    try:
        cookies = read_cookies(domain=domain, timeout=timeout, verbose=verbose)
    except BridgeError as e:
        return {"ok": False, "error": str(e), "hint": "可改用手机扫码：--login qr"}
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"读取浏览器 Cookie 失败：{type(e).__name__}: {e}",
            "hint": "可改用手机扫码：--login qr",
        }

    creds = to_creds(cookies)
    if not creds.get("sessdata"):
        return {
            "ok": False,
            "error": f"Chrome 里没有 B站 SESSDATA —— 拿到 {len(cookies)} 个 cookie 但都是匿名态，"
                     "说明浏览器当前**未登录 B站**",
            "hint": "在 Chrome 里登录 bilibili.com（勾「记住我」）后重跑；或改用扫码：--login qr",
            "cookie_count": len(cookies),
        }

    # SESSDATA 形如 `<hex>%2C<时间戳>%2C<hash>*<n>`；分段不够说明被截断
    sd = creds["sessdata"]
    if sd.count("%2C") + sd.count(",") < 2:
        return {
            "ok": False,
            "error": "读到的 SESSDATA 格式异常（缺分段时间戳），可能扩展返回不全",
            "hint": "重试一次；仍失败就用扫码：--login qr",
            "cookie_count": len(cookies),
        }

    return {"ok": True, "creds": creds, "ttl": sessdata_ttl(cookies),
            "cookie_count": len(cookies)}


# --------------------------------------------------------------------------- #
# 环境自检
# --------------------------------------------------------------------------- #
def diagnose() -> dict:
    """不读 Cookie，只查前置条件（给 --check / 排障用）。"""
    info: dict[str, Any] = {
        "ws_dep": False,
        "daemon_alive": _port_open(),
        "ext_dir": EXT_DIR,
        "ext_dir_found": os.path.isdir(EXT_DIR),
        "chrome_profile": CHROME_PREF,
        "chrome_profile_found": os.path.isdir(CHROME_PREF),
        "ext_loaded": False,
    }
    try:
        _load_ws()
        info["ws_dep"] = True
    except BridgeError:
        info["ws_dep"] = False

    # 已加载的扩展记在 Chrome 的 Secure Preferences（不在 Preferences 里）
    for name in ("Secure Preferences", "Preferences"):
        p = os.path.join(CHROME_PREF, name)
        if not os.path.exists(p):
            continue
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                data = json.load(f)
            if EXT_ID in ((data.get("extensions") or {}).get("settings") or {}):
                info["ext_loaded"] = True
                break
        except Exception:  # noqa: BLE001
            continue
    return info


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _mask(v: str) -> str:
    return f"{v[:4]}…{v[-4:]}({len(v)})" if v else "空"


def main(argv: Optional[list[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="借 Chrome 登录态读 B站 Cookie（免扫码）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="环境自检：扩展 / Chrome / daemon / 依赖")
    p_chk = sub.add_parser("check", help="真读一次并校验 B站 登录态（不打印值）")
    p_chk.add_argument("--timeout", type=float, default=25.0)
    p_creds = sub.add_parser("creds", help="输出凭证（调试用，打印真实值）")
    p_creds.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)

    if args.cmd == "status":
        d = diagnose()
        rows = [
            ("Chrome 配置目录存在", d["chrome_profile_found"]),
            ("扩展目录存在", d["ext_dir_found"]),
            ("扩展已在 Chrome 加载", d["ext_loaded"]),
            ("websockets 可用（迷你 daemon 用）", d["ws_dep"]),
        ]
        for k, v in rows:
            print(f"  {'✓' if v else '✗'} {k}")
        print(f"  {'✓' if d['daemon_alive'] else '·'} opencli daemon："
              f"{'在跑（走 HTTP）' if d['daemon_alive'] else '没跑（走迷你 daemon）'}")
        print(f"    扩展目录: {d['ext_dir']}")
        ok = all(v for k, v in rows)
        print(f"\n  结论: {'前置条件齐了，可以试 --login browser' if ok else '有缺项，见上面 ✗'}")
        return 0 if ok else 2

    if args.cmd == "check":
        res = fetch_creds(timeout=args.timeout, verbose=True)
        if not res.get("ok"):
            print(f"[cookie] 失败：{res.get('error')}")
            if res.get("hint"):
                print(f"[cookie] 建议：{res['hint']}")
            return 1
        try:
            from . import bili_auth as A
        except ImportError:
            import bili_auth as A  # type: ignore
        state, who = A.whoami_state(res["creds"])
        print(f"[cookie] 读到 {res['cookie_count']} 个 cookie：{A.dump_cookies(res['creds'])}")
        print(f"[cookie] 登录校验：{state} / {who}")
        return 0 if state == "ok" else 3

    if args.cmd == "creds":
        res = fetch_creds(verbose=True)
        if not res.get("ok"):
            print(f"[cookie] 失败：{res.get('error')}")
            return 1
        if args.json:
            print(json.dumps({"creds": res["creds"], "ttl": res["ttl"]},
                             ensure_ascii=False, indent=2))
        else:
            for k, v in res["creds"].items():
                print(f"  {k:<10}: {_mask(v)}")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
