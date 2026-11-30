# -*- coding: utf-8 -*-
"""bili_subtitle 自检（不依赖登录态，离线可跑）。

用法：
    python selftest_subtitle.py            # 离线逻辑测试
    python selftest_subtitle.py --live BV1xxxx   # 额外做一次真实网络探测

全部使用临时目录，不写 extracted/，不动既有数据。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(BASE, "src"))

import bili_subtitle as B  # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"  {'✓' if cond else '✗'} {name}" + (f"  [{detail}]" if detail and not cond else ""))


# --------------------------------------------------------------------------- #
def t_mixin_key() -> None:
    print("\n[1] WBI mixin key（对照官方文档示例）")
    img = "7cd084941338484aae1ad9425b84077c"
    sub = "4932caff0ff746eab6f01bf08b70ac45"
    mixin = B.mixin_key_from(img, sub)
    check("mixin key = ea1db124af3c7062474693fa704f4ff8", mixin == "ea1db124af3c7062474693fa704f4ff8", mixin)

    # 注入已知 mixin，避免签名过程联网取 nav
    c = B.BiliSubtitleClient()
    c._mixin_key = mixin
    c._mixin_at = time.time()
    p = c._signed_params({"aid": 123, "cid": 456})
    check("签名含 wts/w_rid", "wts" in p and len(p["w_rid"]) == 32)
    check("非法字符被清理", "!" not in c._signed_params({"q": "a!b'c(d)"})["q"])
    check("签名可复现（同参数同 w_rid）",
          c._signed_params({"aid": 1})["w_rid"] == c._signed_params({"aid": 1})["w_rid"])


def t_pick_track() -> None:
    print("\n[2] 轨道优先级：中文人工 > 中文AI > 其他人工 > 其他AI")
    tracks = [
        {"lan": "en-US", "lan_doc": "英文（美国）"},
        {"lan": "ai-en", "lan_doc": "英文（自动生成）"},
        {"lan": "ai-zh", "lan_doc": "中文（自动生成）"},
        {"lan": "zh-CN", "lan_doc": "中文（中国）"},
    ]
    best = B.BiliSubtitleClient.pick_track(tracks)
    check("选中 zh-CN", best and best["lan"] == "zh-CN", str(best))
    only_ai = [t for t in tracks if t["lan"].startswith("ai")]
    check("无人工时选 ai-zh", B.BiliSubtitleClient.pick_track(only_ai)["lan"] == "ai-zh")
    check("空列表返回 None", B.BiliSubtitleClient.pick_track([]) is None)
    check("仅英文时退化选 en", B.BiliSubtitleClient.pick_track([tracks[0]])["lan"] == "en-US")


def t_text() -> None:
    print("\n[3] 文本处理：去重、合段、SRT")
    lines = ["我们来看这个表", "我们来看这个表", "这里要注意，", "因为样本量不足。"]
    dedup = B._dedupe_lines(lines)
    check("连续重复行被去掉", len(dedup) == 3, str(dedup))
    para = B._paragraphize(dedup, max_len=80)
    check("中文行间不加空格", "我们来看这个表这里要注意，" in para.replace("\n\n", ""), para)
    check("未到句末不合段", para.count("\n\n") == 0, repr(para))
    para2 = B._paragraphize(["第一句。", "第二句。"])
    check("句末标点断段", para2.count("\n\n") == 1, repr(para2))
    para3 = B._paragraphize(["一" * 50, "二" * 50, "三" * 50], max_len=60)
    check("超长强制断段", para3.count("\n\n") == 1, repr(para3)[:60])

    segs = [{"from": 0.0, "to": 2.5, "text": "第一句"}, {"from": 2.5, "to": 65.25, "text": "第二句"}]
    srt = B.segments_to_srt(segs)
    check("SRT 时间格式", "00:00:00,000 --> 00:00:02,500" in srt, srt.splitlines()[1])
    check("SRT 序号递增", srt.startswith("1\n") and "\n2\n" in srt)


def t_url() -> None:
    print("\n[4] 字幕 URL 规范化")
    n = B._norm_url
    check("// 开头补 https", n("//aisubtitle.hdslb.com/a.json") == "https://aisubtitle.hdslb.com/a.json")
    check("裸域名补 https", n("aisubtitle.hdslb.com/a.json").startswith("https://"))
    check("http 原样保留", n("http://x/a.json") == "http://x/a.json")
    check("空值返回空", n("") == "")


class _Fake(B.BiliSubtitleClient):
    """把网络层替换成假实现，验证 fetch 的编排逻辑。"""

    def __init__(self, tracks, body, ai_url="", duration=5, track_exc=None, summary="", **kw):  # noqa: D107
        super().__init__(**kw)
        self._tracks = tracks
        self._body = body
        self._ai_url = ai_url
        self._duration = duration
        self._track_exc = track_exc
        self._summary = summary
        self.calls = []

    def get_summary(self, bvid, cid, up_mid=0):  # 自测绝不联网
        return self._summary

    def list_tracks(self, aid, cid, bvid="", raise_on_error=False):
        self.calls.append(("tracks", cid))
        if self._track_exc is not None and raise_on_error:
            raise self._track_exc
        return self._tracks

    def get_view(self, bvid="", aid=0):  # 自测绝不联网
        self.calls.append(("view", bvid))
        return {
            "aid": aid or 1,
            "bvid": bvid,
            "pages": [{"page": 1, "cid": 111, "duration": self._duration, "part": "P1", "title": "P1"}],
        }

    def _resolve_url(self, track, aid, cid):
        self.calls.append(("resolve", track.get("lan")))
        if track.get("subtitle_url"):
            return B._norm_url(track["subtitle_url"])
        return self._ai_url

    def _download_body(self, url):
        self.calls.append(("download", url))
        return self._body


def t_fetch(tmp: str) -> None:
    print("\n[5] fetch 编排：AI 字幕二次取 URL + 缓存")
    body = [{"from": i, "to": i + 1, "text": f"第{i}句字幕"} for i in range(5)]
    tracks = [{"lan": "ai-zh", "lan_doc": "中文（自动生成）", "subtitle_url": ""}]
    c = _Fake(tracks, body, ai_url="https://aisubtitle.hdslb.com/x.json", cache_dir=tmp)
    r = c.fetch("BVtest", cid=111, aid=1)
    check("AI 轨道 url 为空时走二次解析", r.get("available") is True and ("resolve", "ai-zh") in c.calls)
    check("kind 标记为 ai", r.get("kind") == "ai")
    check("分段数正确", len(r["segments"]) == 5)
    check("正文字符统计", r["chars"] == sum(len(s["text"]) for s in body))
    check("缓存已落盘", os.path.exists(os.path.join(tmp, "BVtest_111.json")))

    c2 = _Fake(tracks, body, ai_url="https://aisubtitle.hdslb.com/x.json", cache_dir=tmp)
    r2 = c2.fetch("BVtest", cid=111, aid=1, duration=5)
    check("二次命中缓存且不发请求", r2.get("cached") is True and not c2.calls, str(c2.calls))

    c3 = _Fake([], body, cache_dir=tmp)
    r3 = c3.fetch("BVnone", cid=9, aid=1)
    check("无轨道时 available=False", r3["available"] is False and r3["reason"] == "no_track", str(r3))

    c4 = _Fake(tracks, [], ai_url="", cache_dir=tmp)
    r4 = c4.fetch("BVempty", cid=9, aid=1)
    check("body 为空时不报错、判失败", r4["available"] is False and r4["reason"] == "fetch_failed", str(r4))
    check("失败前恰好尝试三次", len([c for c in c4.calls if c[0] == "tracks"]) == 3, str(c4.calls))
    check("失败结果记录尝试次数", r4.get("attempts") == 3, str(r4.get("attempts")))

    # ---- 覆盖度校验：字幕只覆盖视频开头一小段时必须弃用 ----
    # 真实案例：BV1hbM9zrEwD P02 是 3680 秒，B站返回的字幕只到 298 秒，
    # 内容完全是另一个视频的。宁可回落到转写，也不能输出错文本。
    short_body = [{"from": i, "to": i + 1, "text": f"第{i}句"} for i in range(60)]
    c5 = _Fake(tracks, short_body, ai_url="https://a/x.json", duration=600, cache_dir=tmp)
    r5 = c5.fetch("BVshort", cid=111, aid=1)
    check("覆盖不足判定不可用", r5["available"] is False, str(r5)[:120])
    check("失败原因标为 coverage_bad", r5.get("reason") == "coverage_bad", str(r5.get("reason")))
    check("可疑字幕不写缓存", not os.path.exists(os.path.join(tmp, "BVshort_111.json")))

    # 反方向：字幕比视频还长（真实案例 BV1yNxM6wEiP，713s 的视频给回 1203s 的字幕 = 168%）
    over_body = [{"from": i, "to": i + 1, "text": f"第{i}句"} for i in range(1000)]
    c5b = _Fake(tracks, over_body, ai_url="https://a/x.json", duration=600, cache_dir=tmp)
    r5b = c5b.fetch("BVover", cid=111, aid=1)
    check("覆盖超出判定不可用", r5b["available"] is False and r5b.get("reason") == "coverage_bad", str(r5b)[:120])
    check("覆盖超出不写缓存", not os.path.exists(os.path.join(tmp, "BVover_111.json")))

    # 覆盖充分（末段 99%）应正常通过
    full_body = [{"from": i, "to": i + 1, "text": f"第{i}句"} for i in range(600)]
    c6 = _Fake(tracks, full_body, ai_url="https://a/x.json", duration=600, cache_dir=tmp)
    r6 = c6.fetch("BVfull", cid=111, aid=1)
    check("覆盖充分正常可用", r6["available"] is True and len(r6["segments"]) == 600)

    # 坏缓存（历史上写进去的短字幕）应被识别并清掉后重取
    bad_path = os.path.join(tmp, "BVstale_111.json")
    with open(bad_path, "w", encoding="utf-8") as f:
        json.dump({"available": True, "segments": short_body, "text": "x"}, f)
    c7 = _Fake(tracks, full_body, ai_url="https://a/x.json", duration=600, cache_dir=tmp)
    r7 = c7.fetch("BVstale", cid=111, aid=1)
    check("坏缓存被丢弃并重取", r7["available"] is True and len(r7["segments"]) == 600, str(r7)[:100])

    # 轨道查询报错时不能伪装成「该分P无字幕」（会误导去重新扫码）
    c8 = _Fake([], body, cache_dir=tmp, track_exc=RuntimeError("请求失败 x/player/v2: HTTP 404"))
    r8 = c8.fetch("BVerr", cid=9, aid=1)
    check("轨道查询失败报 track_error", r8.get("reason") == "track_error", str(r8)[:120])

    # cid 漏传（=0）必须兜底成第一个分P，不能拿 cid=0 去查轨道
    c9 = _Fake(tracks, body, ai_url="https://a/x.json", duration=5, cache_dir=tmp)
    r9 = c9.fetch("BVnocid", aid=1)
    check("cid=0 兜底为首页 cid", ("tracks", 111) in c9.calls, str(c9.calls[:3]))
    check("cid 兜底后能正常取字幕", r9.get("available") is True, str(r9)[:100])

    # ---- 内容交叉校验：抓「长度相仿但讲的是别的视频」的串台 ----
    # 真实案例：BV1UWgA6SEwu 是《从 LLM 到 Agent》，却拿回香港电影解说字幕，
    # 覆盖度 97.8% 完全过关，只有和「该视频 AI 总结」比对词汇才能发现。
    print("\n[5c] 内容交叉校验（字幕 vs 视频AI总结）")
    summ = "从LLM到Agent的AI发展脉络，涵盖Token化处理、RAG、Function Calling与Sub-agent等核心技术"
    same = "从 LLM 到 Agent，先讲 Token 化处理，再讲 RAG 检索增强和 Function Calling 工具调用"
    other = "这是一部根据真实事件改编的电影，票房只停留在一千多万，却拿到金像奖十六项提名"
    check("同主题文本亲和度高", B.text_affinity(same, summ) > 0.30, f"{B.text_affinity(same, summ):.3f}")
    check("无关文本亲和度低", B.text_affinity(other, summ) < 0.10, f"{B.text_affinity(other, summ):.3f}")
    check("空文本不误伤", B.text_affinity("", summ) == 1.0)

    film_segs = [{"from": i, "to": i + 1, "text": other[i * 4 : i * 4 + 20] or "电影"} for i in range(600)]
    c10 = _Fake(tracks, film_segs, ai_url="https://a/x.json", duration=600, summary=summ, cache_dir=tmp)
    r10 = c10.fetch("BVfilm", cid=111, aid=1)
    check("串台字幕判为 content_suspect", r10.get("reason") == "content_suspect", str(r10)[:140])
    check("串台字幕不写缓存", not os.path.exists(os.path.join(tmp, "BVfilm_111.json")))

    good_segs = [{"from": i, "to": i + 1, "text": same} for i in range(600)]
    c11 = _Fake(tracks, good_segs, ai_url="https://a/x.json", duration=600, summary=summ, cache_dir=tmp)
    r11 = c11.fetch("BVgood", cid=111, aid=1)
    check("内容匹配时正常通过", r11.get("available") is True, str(r11)[:120])
    check("结果带 affinity 字段", isinstance(r11.get("affinity"), float), str(r11.get("affinity")))


def t_parse_pages() -> None:
    print("\n[6] 分P解析")
    import extract_bilibili as E  # noqa: PLC0415

    check("1-3,5 → [1,2,3,5]", E.parse_pages("1-3,5") == [1, 2, 3, 5])
    check("中文逗号兼容", E.parse_pages("1，2") == [1, 2])
    check("空串 → []", E.parse_pages("") == [])
    check("非法输入被忽略", E.parse_pages("a,b-2") == [] or E.parse_pages("a,b-2") == [2])
    check("笔记目录名带分P号", E.note_dir_name("BV1", 1) == "BV1_P01")
    check("笔记目录名补零到两位", E.note_dir_name("BV1abc", 12) == "BV1abc_P12")


def t_whisper_consent() -> None:
    """没有用户授权时，字幕失败不能自行启动 Whisper。"""
    print("\n[6b] Whisper 需要显式授权")
    import extract_bilibili as E  # noqa: PLC0415
    from src import bili_notes as N  # noqa: PLC0415

    class NoSubtitle:
        has_login = False

        @staticmethod
        def fetch(*_args, **_kwargs):
            return {"available": False, "reason": "fetch_failed", "message": "三次尝试均失败"}

    called = {"count": 0}
    original = N.transcribe_local

    def fake_transcribe(*_args, **_kwargs):
        called["count"] += 1
        return {"source": "whisper", "segments": [{"from": 0, "to": 1, "text": "不应调用"}],
                "chars": 4, "cost": 0}

    N.transcribe_local = fake_transcribe
    try:
        blocked = False
        try:
            N.get_transcript(NoSubtitle(), "BVtest", 111, 600)
        except PermissionError as e:
            blocked = "授权" in str(e)
    finally:
        N.transcribe_local = original

    check("默认不启动 Whisper", called["count"] == 0, str(called))
    check("返回明确的授权提示", blocked)

    extract_parser = getattr(E, "build_parser", lambda: None)()
    notes_parser = getattr(N, "build_parser", lambda: None)()
    extract_default = extract_parser.parse_args(["BVtest"]) if extract_parser else None
    extract_allowed = (
        extract_parser.parse_args(["BVtest", "--allow-whisper"]) if extract_parser else None
    )
    notes_default = notes_parser.parse_args(["BVtest"]) if notes_parser else None
    notes_allowed = (
        notes_parser.parse_args(["BVtest", "--allow-whisper"]) if notes_parser else None
    )
    check("extract 默认拒绝 Whisper",
          extract_default is not None and extract_default.allow_whisper is False)
    check("extract 显式授权后允许 Whisper",
          extract_allowed is not None and extract_allowed.allow_whisper is True)
    check("bili_notes 默认拒绝 Whisper",
          notes_default is not None and notes_default.allow_whisper is False)
    check("bili_notes 显式授权后允许 Whisper",
          notes_allowed is not None and notes_allowed.allow_whisper is True)
    for name, parser in (("extract", extract_parser), ("bili_notes", notes_parser)):
        rejected = False
        try:
            parser.parse_args(["BVtest", "--allow-whisper", "--no-whisper"])
        except SystemExit:
            rejected = True
        check(f"{name} 拒绝互相冲突的转写开关", rejected)


def t_background_consent() -> None:
    """混合批次先完成成功分P，再把失败分P留到用户授权之后。"""
    print("\n[6c] 后台先完成可做项，Whisper 前停下来")
    import argparse  # noqa: PLC0415

    import extract_bilibili as E  # noqa: PLC0415
    from src import bili_notes as N  # noqa: PLC0415

    class FakeClient:
        has_login = True

        @staticmethod
        def get_view(_bvid):
            return {
                "bvid": "BVtest",
                "aid": 1,
                "title": "测试视频",
                "owner": "测试UP",
                "pubdate": 0,
                "duration": 1200,
                "desc": "",
                "stat": {"view": 10, "like": 10, "coin": 0, "favorite": 0},
                "charge_exclusive": False,
                "pages": [
                    {"page": 1, "part": "P1", "cid": 101, "duration": 600},
                    {"page": 2, "part": "P2", "cid": 102, "duration": 600},
                ],
            }

        @staticmethod
        def list_tracks(_aid, _cid, _bvid="", raise_on_error=False):
            return [{"lan": "ai-zh", "lan_doc": "中文（自动生成）", "subtitle_url": ""}]

        @staticmethod
        def fetch(_bvid, cid=0, **_kwargs):
            if cid == 101:
                return {
                    "available": True,
                    "kind": "ai",
                    "lang_doc": "中文（自动生成）",
                    "text": "成功的字幕",
                    "srt": "",
                    "chars": 5,
                    "cached": False,
                    "attempts": 1,
                }
            return {
                "available": False,
                "reason": "fetch_failed",
                "attempts": 3,
                "message": "连续三次失败",
            }

    args = argparse.Namespace(
        probe=False, prefer_subtitle=True, pages="", probe_workers=1,
        lang="zh", force=False, verify_summary=True, allow_whisper=False,
        no_whisper=False, require_subtitle=False, workers=1, model="small",
        skip_existing=False, quality=64, frames=1, cols=5,
        ignore_like_filter=False,
    )

    original_build = N.build_note
    original_out = E.OUT_DIR
    build_calls = []
    audio_calls = {"count": 0}
    N.build_note = lambda _ns, page: (
        build_calls.append(page) or {"frames": 1, "chapters": 1}
    )
    try:
        import bilibili_client as BC  # noqa: PLC0415

        original_download = BC.download_audio
        BC.download_audio = lambda *_a, **_k: (
            audio_calls.__setitem__("count", audio_calls["count"] + 1)
            or (_ for _ in ()).throw(RuntimeError("不应下载音频"))
        )
        with tempfile.TemporaryDirectory() as tmp:
            E.OUT_DIR = tmp
            summary = E.process("BVtest", FakeClient(), args, login_ok=True)
    finally:
        N.build_note = original_build
        E.OUT_DIR = original_out
        if "original_download" in locals():
            BC.download_audio = original_download

    pending = summary.get("pending_whisper") or []
    check("成功分P先完成素材生成", build_calls == [1], str(build_calls))
    check("授权前不下载音频", audio_calls["count"] == 0, str(audio_calls))
    check("整体状态为等待用户授权",
          summary.get("status") == "needs_whisper_consent", str(summary.get("status")))
    check("待授权分P和三次尝试被记录",
          len(pending) == 1 and pending[0].get("page") == 2
          and pending[0].get("attempts") == 3, str(pending))


def t_live(bvid: str) -> None:
    print(f"\n[7] 真实网络探测 {bvid}")
    from src.bilibili_client import _sub_client  # noqa: PLC0415

    c = _sub_client()
    ok, who = c.login_check()
    print(f"  登录态: {'✓' if ok else '✗'} {who}")
    v = c.get_view(bvid)
    print(f"  视频: {v['title'][:36]} | 分P:{len(v['pages'])} | 赞:{v['stat']['like']}")
    with tempfile.TemporaryDirectory() as tmp:
        c.cache_dir = tmp
        r = c.fetch(bvid, cid=v["pages"][0]["cid"], aid=v["aid"])
    if r.get("available"):
        print(f"  字幕: ✓ {r['kind']} {r.get('lang_doc')} {r['chars']} 字")
        print("  " + (r["text"][:120].replace("\n", " / ")))
    else:
        print(f"  字幕: ✗ {r.get('message')}")
        if not ok:
            print("  → 符合预期：无登录态时 AI 字幕不可见，需刷新 SESSDATA")
    check("view 能拿到 aid/cid", v["aid"] > 0 and v["pages"][0]["cid"] > 0)


def t_download_body() -> None:
    """起一个本地 HTTP 服务，用真实 B站字幕 JSON 结构验证下载 + 解析。"""
    print("\n[5b] 字幕 JSON 下载与解析（本地 HTTP）")
    import http.server
    import threading

    payload = json.dumps(
        {
            "font_size": 0.4,
            "font_color": "#FFFFFF",
            "background_alpha": 0.5,
            "body": [
                {"from": 0.0, "to": 3.12, "sid": 1, "content": "大家好，今天讲回归分析。"},
                {"from": 3.12, "to": 6.4, "sid": 2, "content": "大家好，今天讲回归分析。"},
                {"from": 6.4, "to": 9.0, "sid": 3, "content": "先看这个散点图"},
                {"from": 9.0, "to": 11.5, "sid": 4, "content": ""},
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):  # 静默
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/sub.json"
    try:
        c = B.BiliSubtitleClient()
        segs = c._download_body(url)
        check("解析出 3 段（空 content 被丢）", len(segs) == 3, str(len(segs)))
        check("from/to 正确", segs[0]["from"] == 0.0 and abs(segs[1]["to"] - 6.4) < 1e-6)
        check("重复内容保留在原始分段", segs[0]["text"] == segs[1]["text"])
    finally:
        srv.shutdown()


def t_auth(tmp: str) -> None:
    """一次性会话：保存/读取/过期自动焚毁/覆写删除/凭证注入。"""
    print("\n[7] 扫码会话（一次性凭证）")
    import bili_auth as A

    # 指向临时目录，绝不碰真实会话文件
    A.SESSION_DIR = tmp
    A.SESSION_FILE = os.path.join(tmp, "session.json")
    A.PENDING_FILE = os.path.join(tmp, "pending.json")
    A.PENDING_REVOKE_FILE = os.path.join(tmp, "pending_revoke.json")
    A.TOKEN_FILE = os.path.join(tmp, "token.json")  # 绝不碰真实 token

    A.wipe_session()
    check("初始无会话", A.load_session() is None)

    creds = {"sessdata": "fake-sess", "bili_jct": "fake-jct", "dedeuserid": "123", "buvid3": "b3"}
    A.save_session(creds, ttl=60)
    got = A.load_session()
    check("保存后可读回", got and got["sessdata"] == "fake-sess")
    check("TTL 约 60 秒", 55 <= A.remaining_ttl() <= 60, str(A.remaining_ttl()))

    A.save_session(creds, ttl=60)
    saved = A.load_session() or {}
    check("会话含 expires 整数字段", isinstance(saved.get("expires"), int))
    # 回归：曾把 expires/created 当 cookie 塞给 requests，触发
    # 'int' object has no attribute 'startswith'
    try:
        A._session(saved)
        check("整数字段不会被误当 cookie", True)
    except Exception as e:  # noqa: BLE001
        check("整数字段不会被误当 cookie", False, str(e)[:60])

    A.save_session(creds, ttl=-1)  # 已过期
    check("过期会话读不到", A.load_session() is None)
    check("过期文件被当场焚毁", not os.path.exists(A.SESSION_FILE))

    A.save_session(creds, ttl=60)
    check("wipe 返回已删除", A.wipe_session() is True)
    check("wipe 后文件消失", not os.path.exists(A.SESSION_FILE))

    # 注销失败的待办必须能在 wipe 之后存活，否则凭证永远注销不掉
    A._save_pending_revoke(creds)
    pend_ok = os.path.exists(A.PENDING_REVOKE_FILE)
    A.wipe_session()
    check("待注销记录写入", pend_ok)
    check("wipe 不清除待注销记录", os.path.exists(A.PENDING_REVOKE_FILE))
    A._shred(A.PENDING_REVOKE_FILE)

    env_result = A.resolve_credentials(
        env_file=os.path.join(tmp, ".env"), login="env", verbose=False
    )
    check("长期 Cookie 登录入口已移除",
          "已移除" in str(env_result.get("error", "")), str(env_result.get("error")))

    sys.path.insert(0, os.path.join(BASE, "tools"))
    import safe_delete as SD  # noqa: PLC0415

    import inspect  # noqa: PLC0415

    check("安全删除路径不含硬编码用户名",
          "32352" not in inspect.getsource(SD), "safe_delete.py 源码含个人用户名")
    check("家目录仍被安全删除拦截",
          "命中保护清单" in SD.check(os.path.expanduser("~")), SD.check(os.path.expanduser("~")))

    # 凭证注入到 requests 会话
    c = B.BiliSubtitleClient()
    c.apply_credentials(creds)
    jar = {k.name: k.value for k in c.s.cookies}
    check("SESSDATA 注入正确", jar.get("SESSDATA") == "fake-sess", str(jar.keys()))
    check("DedeUserID 键名正确", jar.get("DedeUserID") == "123")
    check("has_login 置位", c.has_login is True)
    c.apply_credentials({})
    check("清空凭证后 has_login=False", c.has_login is False)

    # 二维码 URL 渲染（不联网，用假 url）
    try:
        p = A.render_qr("https://example.com/test", os.path.join(tmp, "qr.png"))
        check("二维码 PNG 生成", os.path.exists(p) and os.path.getsize(p) > 500)
    except ImportError:
        check("二维码库缺失（跳过）", True)


def t_browser_cookie(tmp: str) -> None:
    """借 Chrome 登录态：解析/去重/TTL/失败分支，以及「绝不注销」的两道闸门。

    全部离线：网络函数一律打桩，不碰真实 Cookie，也不碰真实会话文件。
    """
    print("\n[8] 借 Chrome 登录态（免扫码）")
    import bili_auth as A
    import bili_browser_cookie as BC

    A.SESSION_DIR = tmp
    A.SESSION_FILE = os.path.join(tmp, "session.json")
    A.PENDING_FILE = os.path.join(tmp, "pending.json")
    A.PENDING_REVOKE_FILE = os.path.join(tmp, "pending_revoke.json")
    A.TOKEN_FILE = os.path.join(tmp, "token.json")  # 绝不碰真实 token
    A.wipe_session()

    def ck(name, value, domain=".bilibili.com", exp=None):
        return {"name": name, "value": value, "domain": domain, "path": "/",
                "secure": True, "httpOnly": True, "expirationDate": exp}

    now = time.time()
    # —— 解析：只认 5 个键，其余忽略
    creds = BC.to_creds([
        ck("SESSDATA", "sd"), ck("bili_jct", "jct"), ck("DedeUserID", "42"),
        ck("buvid3", "b3"), ck("buvid4", "b4"),
        ck("bili_ticket", "ticket"), ck("_uuid", "uuid"),
    ])
    check("只取 5 个凭证键", set(creds) == {"sessdata", "bili_jct", "dedeuserid", "buvid3", "buvid4"},
          str(sorted(creds)))
    check("DedeUserID → dedeuserid", creds.get("dedeuserid") == "42")

    # —— 去重：根域优先，其次过期更晚
    picked = BC.to_creds([
        ck("SESSDATA", "www-version", "www.bilibili.com", now + 9999),
        ck("SESSDATA", "root-version", ".bilibili.com", now + 10),
    ])
    check("同名 Cookie 优先 .bilibili.com 根域", picked.get("sessdata") == "root-version",
          str(picked.get("sessdata")))
    picked2 = BC.to_creds([
        ck("bili_jct", "older", ".bilibili.com", now + 10),
        ck("bili_jct", "newer", ".bilibili.com", now + 9999),
    ])
    check("同域同名取过期更晚的", picked2.get("bili_jct") == "newer", str(picked2.get("bili_jct")))

    # —— 本地缓存时长：夹在 30 分钟 ~ 30 天
    ttl_30d = BC.sessdata_ttl([ck("SESSDATA", "sd", exp=now + 90 * 86400)])
    check("超长有效期压到 30 天", ttl_30d == 30 * 86400, str(ttl_30d))
    ttl_min = BC.sessdata_ttl([ck("SESSDATA", "sd", exp=now + 60)])
    check("将过期时至少留 30 分钟", ttl_min == 1800, str(ttl_min))
    ttl_none = BC.sessdata_ttl([ck("SESSDATA", "sd")])
    check("无过期时间用兜底值", ttl_none == BC.FALLBACK_TTL, str(ttl_none))

    # —— fetch_creds 的三条失败分支（打桩 read_cookies，不联网）
    real_read = BC.read_cookies
    try:
        BC.read_cookies = lambda **kw: [ck("buvid3", "b3")]  # 只有匿名 cookie
        r = BC.fetch_creds()
        check("未登录 → 明确报「未登录」", r.get("ok") is False and "未登录" in r.get("error", ""),
              str(r.get("error"))[:60])

        BC.read_cookies = lambda **kw: [ck("SESSDATA", "abc")]
        r = BC.fetch_creds()
        check("SESSDATA 格式异常被拦", r.get("ok") is False and "格式异常" in r.get("error", ""),
              str(r.get("error"))[:60])

        BC.read_cookies = lambda **kw: [ck("SESSDATA", "abc%2C1790000000%2Cxyz*21"),
                                       ck("bili_jct", "jct")]
        r = BC.fetch_creds()
        check("正常 cookie → ok", r.get("ok") is True and r["creds"]["sessdata"].endswith("*21"),
              str(r)[:80])

        def boom(**kw):
            raise BC.BridgeError("扩展没连上")
        BC.read_cookies = boom
        r = BC.fetch_creds()
        check("桥接失败给出扫码兜底提示", r.get("ok") is False and "--login qr" in r.get("hint", ""),
              str(r.get("hint")))
    finally:
        BC.read_cookies = real_read

    # —— 闸门一：revoke() 拒绝浏览器凭证（否则会把人从 Chrome 踢下线）
    ok, msg = A.revoke({"sessdata": "s", "bili_jct": "j", "source": "browser"})
    check("revoke 拒绝注销浏览器凭证", ok is False and "不注销" in msg, msg[:40])

    # —— 闸门二：destroy() 只清本地、不写待注销todo
    A.save_session({"sessdata": "s", "bili_jct": "j", "source": "browser"},
                   ttl=60, source="browser")
    A.destroy()
    check("destroy 后本地会话已清", not os.path.exists(A.SESSION_FILE))
    check("destroy 不留待注销todo", not os.path.exists(A.PENDING_REVOKE_FILE))

    # —— 策略顺序：本地有效会话优先，绝不重复读浏览器
    A.save_session({"sessdata": "s", "source": "browser"}, ttl=60, source="browser")
    real_who, real_browser = A.whoami_state, A.browser_login
    try:
        A.whoami_state = lambda creds, timeout=10: ("ok", "tester")

        def must_not_call(**kw):
            raise AssertionError("本地会话有效时不该去读浏览器")
        A.browser_login = must_not_call
        r = A.resolve_credentials(login="auto", verbose=False)
        check("复用本地会话，不重复读浏览器",
              r.get("source") == "browser" and r.get("ephemeral") is False, str(r.get("source")))
        check("浏览器来源不算一次性", r.get("ephemeral") is False)

        # browser=False：跳过浏览器，直接走扫码（qr_login 打桩）
        A.wipe_session()
        real_qr = A.qr_login
        A.qr_login = lambda **kw: {"ok": False, "error": "qr-stub"}
        try:
            r = A.resolve_credentials(login="auto", browser=False, verbose=False)
            check("--no-browser 时直接走扫码", r.get("error") == "qr-stub", str(r.get("error")))
        finally:
            A.qr_login = real_qr

        # browser 失败 → 报错而不是崩溃
        A.browser_login = lambda **kw: {"ok": False, "error": "Chrome 未登录", "hint": "登录后再试"}
        r = A.resolve_credentials(login="browser", verbose=False)
        check("强制 browser 失败时返回错误", r.get("creds") == {} and "Chrome" in r.get("error", ""),
              str(r.get("error")))
    finally:
        A.whoami_state, A.browser_login = real_who, real_browser

    A.wipe_session()


def t_http(tmp: str) -> None:
    """零依赖 HTTP 层：状态码语义 / cookie 域匹配 / 流式 / 表单 POST。"""
    print("\n[9] 零依赖 HTTP 层（urllib 版 Session）")
    import http.server
    import socketserver
    import threading

    import bili_http as H

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):  # 静音
            pass

        def do_GET(self):
            if self.path.startswith("/json"):
                body = b'{"code":0,"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/412"):
                body = b'{"code":-412}'
                self.send_response(412)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/setck"):
                self.send_response(200)
                self.send_header("Set-Cookie",
                                 "SESSDATA=abc%2C123%2Cxyz*21; Domain=.bilibili.com; Path=/; HttpOnly")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")
            elif self.path.startswith("/big"):
                body = b"x" * 65536
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n).decode()
            body = json.dumps({"got": raw}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        s = H.Session(trust_env=False)
        r = s.get(base + "/json", params={"a": 1})
        check("GET + 参数 + json()", r.status_code == 200 and r.json()["code"] == 0)
        check("content-type 小写访问", "json" in (r.headers.get("content-type") or ""))

        r = s.get(base + "/412")
        check("412 不抛异常（业务信号）", r.status_code == 412 and r.json()["code"] == -412)
        check("raise_for_status 才抛", _raises(r.raise_for_status))

        r = s.get(base + "/nope")
        check("404 也是普通响应", r.status_code == 404)

        s.get(base + "/setck")
        check("Set-Cookie 进罐", s.cookies.get("SESSDATA", "").startswith("abc%2C"))
        check("跨子域会带上 cookie",
              "SESSDATA=" in s.cookies.header_for("https://api.bilibili.com/x/web-interface/nav"))
        check("别的域不带上", s.cookies.header_for("https://example.com/") == "")

        r = s.post(base + "/post", data={"biliCSRF": "tok"})
        check("表单 POST 编码", r.json()["got"] == "biliCSRF=tok")

        r = s.get(base + "/big", stream=True)
        n = sum(len(c) for c in r.iter_content(4096))
        check("流式下载完整", n == 65536, str(n))

        check("连不上抛 ConnectionError",
              _raises(lambda: H.Session(trust_env=False).get("http://127.0.0.1:1/x", timeout=2),
                      ConnectionError))
    finally:
        srv.shutdown()
        srv.server_close()


def _raises(fn, exc=Exception) -> bool:
    try:
        fn()
    except exc:
        return True
    except Exception:  # noqa: BLE001
        return False
    return False


def t_qr(tmp: str) -> None:
    """零依赖二维码：矩阵与参考实现逐格比对 + PNG 结构 + 超长报错。"""
    print("\n[10] 零依赖二维码（qr_min）")
    import qr_min as Q

    text = "https://passport.bilibili.com/h5-app/passport/login/scan?qrcode_key=abc123&from=main"
    m = Q.encode(text)
    ver = (len(m) - 17) // 4
    check("矩阵尺寸符合 17+4v", len(m) == 17 + 4 * ver, f"size={len(m)} v={ver}")
    check("三个定位图案是黑的",
          m[0][0] and m[0][-1] and m[-1][0])
    check("定位图案中心是黑的", m[3][3] and m[3][-4] and m[-4][3])
    check("静区外无越界", all(len(row) == len(m) for row in m))

    png = os.path.join(tmp, "qr_selftest.png")
    Q.render(text, png, box=4, border=2)
    head = open(png, "rb").read(8)
    check("PNG 魔术字节", head == b"\x89PNG\r\n\x1a\n", head.hex())
    check("PNG 非空", os.path.getsize(png) > 300)

    ok_long = _raises(lambda: Q.encode("x" * 400), ValueError)
    check("超长内容明确报错（不画错图）", ok_long)
    check("纠错等级非法时报错", _raises(lambda: Q.encode("a", ecl="Z"), ValueError))

    # 交叉验证：装了 qrcode 库就逐格比对（离线，不需要网络）
    try:
        import qrcode
    except ImportError:
        print("  · 没装 qrcode 库，跳过逐格比对（本机核心路径不需要它）")
        return

    ecls = {"L": qrcode.constants.ERROR_CORRECT_L, "M": qrcode.constants.ERROR_CORRECT_M,
            "Q": qrcode.constants.ERROR_CORRECT_Q}
    bad = 0
    for t in (text, "https://www.bilibili.com/", "短", "A" * 40):
        for ecl in ecls:
            v = Q._pick_version(len(t.encode()), ecl)
            for mask in range(8):
                mine = [list(r) for r in Q.encode(t, ecl=ecl, version=v, mask=mask)]
                q = qrcode.QRCode(version=v, error_correction=ecls[ecl],
                                  box_size=1, border=0, mask_pattern=mask)
                q.add_data(qrcode.util.QRData(t.encode("utf-8"),
                                              mode=qrcode.util.MODE_8BIT_BYTE))
                q.make(fit=False)
                if mine != [list(r) for r in q.get_matrix()]:
                    bad += 1
                    break
    check("与 qrcode 库逐格一致（4 内容 × 3 等级 × 8 掩码）", bad == 0, f"{bad} 组不一致")


def t_token(tmp: str) -> None:
    """长期 token：粘贴解析 / 存读过期 / 不受 wipe 影响 / 绝不注销。"""
    print("\n[11] 长期 token（零外部依赖的登录方式）")
    import bili_auth as A

    A.SESSION_DIR = tmp
    A.SESSION_FILE = os.path.join(tmp, "session.json")
    A.PENDING_FILE = os.path.join(tmp, "pending.json")
    A.PENDING_REVOKE_FILE = os.path.join(tmp, "pending_revoke.json")
    A.TOKEN_FILE = os.path.join(tmp, "token.json")  # 绝不碰真实 token
    A.TOKEN_FILE = os.path.join(tmp, "token.json")
    A.wipe_session()
    A.forget_token()

    full = "SESSDATA=abc%2C1790000000%2Cxyz*21; bili_jct=jct123; DedeUserID=42"
    parsed = A.parse_cookie_text(full)
    check("解析整条 Cookie 头", parsed["sessdata"].startswith("abc%2C") and parsed["bili_jct"] == "jct123")
    check("解析 DedeUserID", parsed["dedeuserid"] == "42")
    check("裸值当 SESSDATA", A.parse_cookie_text("abc%2C1%2Cx*21")["sessdata"] == "abc%2C1%2Cx*21")
    check("空串不炸", A.parse_cookie_text("")["sessdata"] == "")

    check("初始没有 token", A.load_token() is None)
    A.save_token(parsed, ttl=60)
    tok = A.load_token()
    check("保存后可读回", tok and tok["sessdata"].startswith("abc%2C"))
    check("token 只留 5 个凭证键",
          set(tok) == {"sessdata", "bili_jct", "dedeuserid", "buvid3", "buvid4",
                       "saved_at", "expires", "note"}, str(sorted(tok)))
    st = A.token_status()
    check("token_status 不含凭证值", st.get("has_token") and "abc%2C" not in json.dumps(st, ensure_ascii=False))

    # 会话清空不能顺手把 token 删了（用户是特意存的）
    A.save_session({"sessdata": "s", "bili_jct": "j"}, ttl=60, source="qr")
    A.wipe_session()
    check("wipe_session 不动 token", A.load_token() is not None)

    A.save_token(parsed, ttl=-1)  # 已过期
    check("过期 token 读不到", A.load_token() is None)
    check("过期 token 文件被焚毁", not os.path.exists(A.TOKEN_FILE))

    A.save_token(parsed, ttl=60)
    check("forget 返回是否删过", A.forget_token() is True)
    check("forget 后文件消失", not os.path.exists(A.TOKEN_FILE))
    check("再 forget 返回 False", A.forget_token() is False)

    # 借用型凭证（含 token）一律拒绝注销
    ok, msg = A.revoke({"sessdata": "s", "bili_jct": "j", "source": "token"})
    check("revoke 拒绝注销 token", ok is False and "不注销" in msg, msg[:40])
    A.save_session({"sessdata": "s", "bili_jct": "j", "source": "token"}, ttl=60, source="token")
    A.destroy()
    check("destroy 只清会话不写待注销todo", not os.path.exists(A.PENDING_REVOKE_FILE))

    # 解析顺序：token 有效时必须优先于「借浏览器」
    A.save_session({"sessdata": "s"}, ttl=-1, source="qr")
    A.wipe_session()
    A.save_token(parsed, ttl=60)
    real_who, real_browser = A.whoami_state, A.browser_login
    try:
        A.whoami_state = lambda creds, timeout=10: ("ok", "tester")

        def must_not_call(**kw):
            raise AssertionError("token 有效时不该去读浏览器")
        A.browser_login = must_not_call
        r = A.resolve_credentials(login="auto", verbose=False)
        check("token 优先于借浏览器", r.get("source") == "token", str(r.get("source")))
        check("token 不算一次性（不注销）", r.get("ephemeral") is False)
    finally:
        A.whoami_state, A.browser_login = real_who, real_browser
    A.wipe_session()
    A.forget_token()


def t_no_deps() -> None:
    """核心链路必须零第三方依赖：在禁用第三方库的子进程里导入一遍。"""
    print("\n[12] 核心链路零第三方依赖")
    import subprocess

    code = (
        "import builtins,sys\n"
        "BAN={'requests','urllib3','certifi','charset_normalizer','idna','qrcode','PIL',"
        "'cv2','numpy','av','faster_whisper','opencc','send2trash','curl_cffi','websockets'}\n"
        "_real=builtins.__import__\n"
        "def guard(n,*a,**k):\n"
        "    if n.split('.')[0] in BAN: raise ImportError('banned: '+n)\n"
        "    return _real(n,*a,**k)\n"
        "builtins.__import__=guard\n"
        "sys.path.insert(0, %r)\n"
        "import bili_http, bili_auth, bili_subtitle, bilibili_client, qr_min\n"
        "import bili_notes, bili_frames, md_to_html, zh_convert, youtube_client\n"
        "qr_min.encode('https://www.bilibili.com/')\n"
        "print('ZERO-DEP-OK')\n"
    ) % os.path.join(BASE, "src")
    try:
        out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                             text=True, timeout=90)
        ok = "ZERO-DEP-OK" in (out.stdout or "")
        check("禁用第三方库后核心模块仍可导入运行", ok,
              (out.stderr or "")[-160:].replace("\n", " "))
    except Exception as e:  # noqa: BLE001
        check("禁用第三方库后核心模块仍可导入运行", False, str(e)[:120])


def t_zh() -> None:
    """繁简转换：whisper 默认吐繁体，必须压成简体。"""
    print("\n[6] 繁简转换")
    sys.path.insert(0, os.path.join(BASE, "src"))
    from zh_convert import backend, to_simplified

    trad = "同學你好。通過前一週的學習，市場研究中獲取二手數據。"
    out = to_simplified(trad)
    check("繁体转简体", out == "同学你好。通过前一周的学习，市场研究中获取二手数据。", out)
    check("简体保持不变", to_simplified("同学你好，这是简体中文") == "同学你好，这是简体中文")
    check("英文不受影响", to_simplified("hello world, fine") == "hello world, fine")
    check("空串安全", to_simplified("") == "")
    check("转换后端可用", backend() in ("opencc", "builtin"), backend())
    check("无繁体时不改动标点", to_simplified("好，那我们开始。") == "好，那我们开始。")


def t_audio(path: str) -> None:
    """可选：用一段本地音频验证 whisper 降级链路（不联网）。"""
    print(f"\n[8] 转写链路实测：{path}")
    import extract_bilibili as E

    if not os.path.exists(path):
        check("音频文件存在", False, path)
        return
    res = E.transcribe_batch([("A", path, "zh")], "base", 1)
    text = res.get("A", "")
    from zh_convert import T2S

    leftover = [ch for ch in text if ch in T2S]
    check("转写出非空文本", len(text) > 10, f"{len(text)} 字")
    check("输出为简体（无残留繁体）", not leftover, "".join(leftover[:10]))
    print("  样例:", text[:80])


# --------------------------------------------------------------------------- #
def main() -> int:
    print("=" * 64)
    print("bili_subtitle 自检")
    print("=" * 64)
    t_mixin_key()
    t_pick_track()
    t_text()
    t_url()
    t_download_body()
    with tempfile.TemporaryDirectory() as tmp:
        t_fetch(tmp)
    with tempfile.TemporaryDirectory() as tmp:
        t_auth(tmp)
    with tempfile.TemporaryDirectory() as tmp:
        t_browser_cookie(tmp)
    with tempfile.TemporaryDirectory() as tmp:
        t_http(tmp)
    with tempfile.TemporaryDirectory() as tmp:
        t_qr(tmp)
    with tempfile.TemporaryDirectory() as tmp:
        t_token(tmp)
    t_no_deps()
    t_whisper_consent()
    t_background_consent()
    t_parse_pages()
    t_zh()
    if "--audio" in sys.argv:
        i = sys.argv.index("--audio")
        t_audio(sys.argv[i + 1] if len(sys.argv) > i + 1 else "")
    if "--live" in sys.argv:
        i = sys.argv.index("--live")
        t_live(sys.argv[i + 1] if len(sys.argv) > i + 1 else "BV1GJ411x7h7")

    print("\n" + "=" * 64)
    print(f"通过 {len(PASS)} / {len(PASS) + len(FAIL)}")
    if FAIL:
        print("失败项:")
        for f in FAIL:
            print("  -", f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
