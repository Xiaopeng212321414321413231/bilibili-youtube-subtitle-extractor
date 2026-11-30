# -*- coding: utf-8 -*-
"""零依赖 HTTP 层：只用标准库（urllib / http.cookiejar / json）。

为什么要自己写
    本项目的核心链路（登录 → 抓 AI 字幕 → 下音频）原来依赖 `requests`。
    目标是 `git clone` 之后**不装任何第三方包**就能跑，所以这里做一个
    requests 的最小子集，接口刻意对齐，方便原地替换：

        s = Session()
        s.headers.update({...})
        s.cookies.set("SESSDATA", v, domain=".bilibili.com")
        for c in s.cookies: ...          # c.name / c.value / c.domain
        r = s.get(url, params={...}, timeout=15)
        r.status_code / r.headers.get("content-type") / r.json() / r.text
        r = s.get(url, stream=True, timeout=120)   # 大文件
        for chunk in r.iter_content(1 << 16): ...

    与 requests 的关键行为差异（都是刻意的）：
    1. **4xx/5xx 不抛异常** —— B站 的 412/429 是业务信号，调用方自己判断状态码。
       只有连不上（DNS/拒绝/超时）才抛 `ConnectionError`。
    2. **不自动 gzip** —— 请求里带 `Accept-Encoding: identity`，省掉解压依赖，
       也避免半截压缩流被 json() 解析时的诡异报错。
    3. **cookie 按域匹配自己算** —— `.bilibili.com` 要能发给 api/www/passport
       各个子域，http.cookiejar 的严格模式反而更麻烦。

代理
    `trust_env=True`（默认）跟 requests 一样读 `HTTP(S)_PROXY` 环境变量；
    设 `trust_env=False` 则强制直连 —— 本机代理客户端换端口后，env 里那个
    死地址会让所有请求卡住，`bili_auth.proxy_reachable()` 探到不通就会切直连。
"""

from __future__ import annotations

import json as _json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from http.cookies import SimpleCookie
from typing import Any, Iterable, Iterator, Optional

DEFAULT_TIMEOUT = 20.0
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


# --------------------------------------------------------------------------- #
# Cookie
# --------------------------------------------------------------------------- #
class Cookie:
    __slots__ = ("name", "value", "domain", "path", "secure")

    def __init__(self, name: str, value: str, domain: str = "", path: str = "/",
                 secure: bool = False) -> None:
        self.name = name
        self.value = value
        self.domain = domain
        self.path = path
        self.secure = secure

    def __repr__(self) -> str:  # 不打印值，避免凭证进日志
        return f"<Cookie {self.name}@{self.domain or '*'}>"

    def matches(self, host: str, path: str = "/", secure: bool = True) -> bool:
        d = (self.domain or "").lstrip(".").lower()
        if d and not (host == d or host.endswith("." + d)):
            return False
        if self.secure and not secure:
            return False
        return path.startswith(self.path or "/")


class CookieJar:
    """极简 cookie 罐：按 (name, domain, path) 去重，按域匹配取用。"""

    def __init__(self) -> None:
        self._items: list[Cookie] = []

    # —— 写
    def set(self, name: str, value: str, domain: str = "", path: str = "/",
            secure: bool = False) -> None:
        for c in self._items:
            if c.name == name and (c.domain or "") == (domain or "") and c.path == path:
                c.value = value
                return
        self._items.append(Cookie(name, value, domain, path, secure))

    def update(self, other: "CookieJar | Iterable[Cookie]") -> None:
        items = other._items if isinstance(other, CookieJar) else list(other)
        for c in items:
            self.set(c.name, c.value, c.domain, c.path, c.secure)

    def clear(self) -> None:
        self._items.clear()

    def absorb(self, set_cookie_header: str, default_host: str = "") -> None:
        """吃一条 Set-Cookie。"""
        jar = SimpleCookie()
        try:
            jar.load(set_cookie_header)
        except Exception:  # noqa: BLE001 - 畸形头忽略即可
            return
        for name, morsel in jar.items():
            domain = morsel["domain"] or default_host
            path = morsel["path"] or "/"
            self.set(name, morsel.value, domain, path, bool(morsel["secure"]))

    # —— 读
    def __iter__(self) -> Iterator[Cookie]:
        return iter(list(self._items))

    def __len__(self) -> int:
        return len(self._items)

    def __bool__(self) -> bool:
        return bool(self._items)

    def get(self, name: str, default: Optional[str] = None) -> Optional[str]:
        for c in self._items:
            if c.name == name:
                return c.value
        return default

    def header_for(self, url: str) -> str:
        """拼出该 URL 该带的 Cookie 头。"""
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
        secure = parts.scheme == "https"
        picked = [c for c in self._items if c.matches(host, parts.path or "/", secure)]
        # 具体域优先于泛域（同名时后写的覆盖先写的）
        picked.sort(key=lambda c: (c.domain or "").startswith("."), reverse=False)
        return "; ".join(f"{c.name}={c.value}" for c in picked)


# --------------------------------------------------------------------------- #
# 响应
# --------------------------------------------------------------------------- #
class Headers:
    """把 http.client.HTTPMessage / dict 统一成 requests 那种大小写不敏感访问。"""

    def __init__(self, raw: Any = None) -> None:
        self._raw = raw if raw is not None else {}

    def get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        if hasattr(self._raw, "get"):
            v = self._raw.get(key)
            if v is None and hasattr(self._raw, "get_all"):
                # HTTPMessage.get 已大小写不敏感；这里只兜底 None
                return default
            return v if v is not None else default
        return default

    def get_all(self, key: str) -> list[str]:
        if hasattr(self._raw, "get_all"):
            return list(self._raw.get_all(key) or [])
        v = self.get(key)
        return [v] if v else []

    def __contains__(self, key: str) -> bool:
        return self.get(key) is not None

    def items(self):  # noqa: ANN201
        if hasattr(self._raw, "items"):
            return self._raw.items()
        return []


class HTTPStatusError(OSError):
    """4xx/5xx（只由 raise_for_status() 显式抛出，构造响应时不会抛）。"""

    def __init__(self, status_code: int, url: str, message: str = "") -> None:
        super().__init__(message or f"HTTP {status_code}")
        self.status_code = status_code
        self.url = url


class Response:
    """requests.Response 的最小子集。"""

    def __init__(self, status_code: int, headers: Any, fp: Any, url: str,
                 stream: bool = False) -> None:
        self.status_code = status_code
        self.headers = Headers(headers)
        self.url = url
        self._fp = fp
        self._content: Optional[bytes] = None
        if not stream:
            self._content = self._read_all()

    def _read_all(self) -> bytes:
        try:
            return self._fp.read() or b""
        except Exception:  # noqa: BLE001
            return b""
        finally:
            self.close()

    @property
    def content(self) -> bytes:
        if self._content is None:
            self._content = self._read_all()
        return self._content

    @property
    def text(self) -> str:
        enc = "utf-8"
        ctype = self.headers.get("content-type") or ""
        for piece in ctype.split(";"):
            piece = piece.strip()
            if piece.lower().startswith("charset="):
                enc = piece.split("=", 1)[1].strip().strip('"') or "utf-8"
        try:
            return self.content.decode(enc, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return _json.loads(self.text)

    def iter_content(self, chunk_size: int = 1 << 16) -> Iterator[bytes]:
        if self._content is not None:
            for i in range(0, len(self._content), chunk_size):
                yield self._content[i:i + chunk_size]
            return
        try:
            while True:
                chunk = self._fp.read(chunk_size)
                if not chunk:
                    break
                yield chunk
        finally:
            self._content = b""
            self.close()

    @property
    def ok(self) -> bool:
        return self.status_code < 400

    def raise_for_status(self) -> None:
        """跟 requests 一样：4xx/5xx 抛异常（默认构造时不抛，由调用方决定）。"""
        if self.status_code >= 400:
            raise HTTPStatusError(self.status_code, self.url,
                                  f"HTTP {self.status_code}: {self.url[:80]}")

    def close(self) -> None:
        fp = getattr(self, "_fp", None)
        if fp is not None:
            try:
                fp.close()
            except Exception:  # noqa: BLE001
                pass
            self._fp = None

    def __enter__(self) -> "Response":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"<Response [{self.status_code}] {self.url[:60]}>"


# --------------------------------------------------------------------------- #
# 会话
# --------------------------------------------------------------------------- #
class Session:
    """urllib 版 requests.Session（只实现项目用到的部分）。"""

    def __init__(self, headers: Optional[dict] = None, trust_env: bool = True) -> None:
        self.headers: dict[str, str] = {"User-Agent": DEFAULT_UA}
        if headers:
            self.headers.update(headers)
        self.cookies = CookieJar()
        self._trust_env = bool(trust_env)
        self._opener: Optional[urllib.request.OpenerDirector] = None

    # trust_env 改了必须重建 opener，否则代理设置不生效（requests 是惰性读取的，
    # 这里把「重建」绑在赋值上，调用方写 `s.trust_env = False` 就跟以前一样）
    @property
    def trust_env(self) -> bool:
        return self._trust_env

    @trust_env.setter
    def trust_env(self, value: bool) -> None:
        self._trust_env = bool(value)
        self._opener = None

    # —— 内部
    def _get_opener(self) -> urllib.request.OpenerDirector:
        if self._opener is None:
            handlers: list[Any] = []
            if not self.trust_env:
                handlers.append(urllib.request.ProxyHandler({}))  # 空 dict = 直连
            ctx = ssl.create_default_context()
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
            self._opener = urllib.request.build_opener(*handlers)
        return self._opener

    def _reset_opener(self) -> None:
        self._opener = None

    def close(self) -> None:
        self._reset_opener()

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # —— 请求
    def request(
        self,
        method: str,
        url: str,
        params: Optional[dict] = None,
        data: Any = None,
        json: Any = None,
        headers: Optional[dict] = None,
        timeout: float = DEFAULT_TIMEOUT,
        stream: bool = False,
    ) -> Response:
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                sep = "&" if "?" in url else "?"
                url = url + sep + urllib.parse.urlencode(clean)

        body: Optional[bytes] = None
        hdrs = dict(self.headers)
        if json is not None:
            body = _json.dumps(json).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        elif data is not None:
            if isinstance(data, dict):
                body = urllib.parse.urlencode(data).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
            elif isinstance(data, str):
                body = data.encode("utf-8")
            else:
                body = data
        if headers:
            hdrs.update(headers)
        # 不请求压缩：省掉解压依赖，也避免半截 gzip 流
        hdrs.setdefault("Accept-Encoding", "identity")
        ck = self.cookies.header_for(url)
        if ck:
            hdrs["Cookie"] = ck

        req = urllib.request.Request(url, data=body, headers=hdrs, method=method.upper())
        try:
            fp = self._get_opener().open(req, timeout=timeout)
            status = getattr(fp, "status", 200) or 200
            rh = fp.headers
        except urllib.error.HTTPError as e:  # 4xx/5xx 也当正常响应返回
            fp, status, rh = e, e.code, e.headers
        except (urllib.error.URLError, socket.timeout, ssl.SSLError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise ConnectionError(f"{method} {url} 失败：{reason}") from e

        for raw in (rh.get_all("Set-Cookie") or []):
            self.cookies.absorb(raw, urllib.parse.urlsplit(url).hostname or "")
        return Response(status, rh, fp, url, stream=stream)

    def get(self, url: str, **kw: Any) -> Response:
        return self.request("GET", url, **kw)

    def post(self, url: str, **kw: Any) -> Response:
        return self.request("POST", url, **kw)
