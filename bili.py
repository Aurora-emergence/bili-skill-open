#!/usr/bin/env python3
"""bili.py v2 - 哔哩哔哩 数据读取 + 全功能写入 CLI（只依赖标准库，login 除外）

只读：
  search "vibe coding"            搜索视频（wbi 签名，免登录）
  video BV1xx411c7mD              视频详情（免登录）
  user 546195                  UP 主页（免登录）
  popular --limit 10              热门榜（免登录）
  navnum 546195                投稿计数（免登录）
  whoami                          检查登录态 / 余额
  subtitle BV1xx411c7mD --p 1     读 AI/CC 字幕并转成纯文本（需登录）
  summary  BV1xx411c7mD           B站自带 AI 视频总结（最省 token，需登录+wbi）
  comments BV1xx411c7mD --pn 1    读评论区（mode 3=热度 / 2=时间）
  replies  BV1xx411c7mD 3022684   读某条评论的楼中楼
  danmaku  BV1xx411c7mD           弹幕采样（高频 top + 最早 head）
  dmlist                          私信会话列表
  dmhist   546195              某人的私信历史
  archives                        我自己的稿件列表 + 一级分区 tid 表

互动（写；--undo 撤销；都支持 --dry-run）：
  like BV1xx411c7mD [--undo]
  coin BV1xx411c7mD [--num 1]     *** 不可撤销，先看 nav.money ***
  fav  BV1xx411c7mD [--folder ID] [--undo]
  follow 546195 [--undo]
  triple BV1xx411c7mD             一键三连（投币不可撤销）
  share BV1xx411c7mD

内容（写）：
  comment BV1xx411c7mD "内容" [--sync-dynamic]
  reply   BV1xx411c7mD <rpid> "内容"     主动回复楼中楼（root/parent 自动算）
  delcomment BV1xx411c7mD <rpid>          删评论（删根连带楼中楼）
  dm 546195 "内容" [--recall <msg_key>]

发布（写；上传视频三步闭环，见 SKILL.md）：
  dynamic "内容" [--image a.png] [--scene 0]
  cover   a.png                    封面（aicover 通道，返回 bfs://）
  upload  a.mp4 --title T --tid 36 --tag a,b [--cover x.png]
                                   三步闭环：preupload → 整文件 PUT → add/v3（无浏览器、无极验）

全局约定：
  * 写命令默认真的发送；加 --dry-run 只打印将要发送的 method/url/params，一个字节都不发。
  * --dry-run 可以写在子命令前后任意位置（全局开关，安全阀）。
  * 每个写命令执行前打印一行「即将执行：<动作> 目标=<bvid/mid>」，结果落盘 .bili/。
  * 所有命令输出 JSON（UTF-8），默认写到 .bili/out.json，同时打印到 stdout。
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from collections import Counter

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
HOME = "https://www.bilibili.com/"
SPACE = "https://space.bilibili.com/"
MSG_HOME = "https://message.bilibili.com/"
DYN_HOME = "https://t.bilibili.com/"
API = "https://api.bilibili.com"
VC = "https://api.vc.bilibili.com"
MEMBER = "https://member.bilibili.com"

# 全局禁用系统代理。
# 2026-12-01 实测：本机注册表里配了 HTTP(S)_PROXY=http://192.168.3.72:3366，
# 而那个代理端口是关的。urllib 默认读 getproxies() 就会去连它，于是每个请求
# 都报 `WinError 10061 由于目标计算机积极拒绝`，表现成「未登录 / 监听器起不来」。
# 装一个 ProxyHandler({}) 的空 opener 覆盖默认，从此不论谁拉起进程都直连。
# 要恢复走代理，删掉下面这行并把环境变量配好即可。
urllib.request.install_opener(
    urllib.request.build_opener(urllib.request.ProxyHandler({})))

# wbi 混淆表：64 位，按此顺序从 img_key+sub_key 里取前 32 位作为 mixin_key
MIXIN_TAB = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
             27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
             37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
             22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52]

# 已达目标状态、可白名单的错误码（点赞重复 65006 / 取消未赞 65004 / 重复关注 22014）
IDEMPOTENT = {65004, 65006, 22014}

BASE = os.path.dirname(os.path.abspath(__file__))
# 数据目录放在调用者的工作目录，避免写进插件包（安装后在 profile 的 node_modules 里）
STORE = os.environ.get("BILI_HOME") or os.path.join(os.getcwd(), ".bili")
STATE = os.path.join(STORE, "storage_state.json")
COOKIE_JAR = os.path.join(STORE, "cookies.json")
PROFILE_DIR = os.path.join(STORE, "pw-profile")


# ---------------------------------------------------------------- HTTP

class Client:
    """带 cookie、csrf 与 wbi 签名的极简客户端。"""

    def __init__(self, referer: str = HOME):
        self.referer = referer
        self.cookies: dict[str, str] = {}
        self._nav: dict | None = None
        os.makedirs(STORE, exist_ok=True)
        if os.path.exists(COOKIE_JAR):
            try:
                with open(COOKIE_JAR, encoding="utf-8") as f:
                    self.cookies.update(json.load(f))
            except Exception:
                pass

    # -- 基础 ---------------------------------------------------------

    def _headers(self, referer: str | None = None, origin: str | None = None) -> dict[str, str]:
        h = {"User-Agent": UA, "Referer": referer or self.referer,
             "Accept": "application/json, text/plain, */*",
             "Origin": origin or "https://space.bilibili.com"}
        if self.cookies:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        return h

    def raw(self, url: str, referer: str | None = None) -> tuple[int, str]:
        req = urllib.request.Request(url, headers=self._headers(referer))
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")
        except Exception as e:
            return 0, f'{{"error":"{type(e).__name__}: {e}"}}'

    def json(self, url: str, referer: str | None = None) -> dict:
        status, body = self.raw(url, referer)
        try:
            data = json.loads(body)
        except Exception:
            return {"code": -1, "http": status, "message": body[:200]}
        data.setdefault("http", status)
        return data

    def _do(self, req: urllib.request.Request) -> dict:
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                status, body = r.status, r.read()
        except urllib.error.HTTPError as e:
            status, body = e.code, e.read()
        except Exception as e:
            return {"code": 0, "http": 0, "error": f"{type(e).__name__}: {e}"}
        text = body.decode("utf-8", "replace")
        try:
            data = json.loads(text)
        except Exception:
            # 表单 POST 被 WAF 拦时会返回 HTML（403/412），保留原文
            return {"code": -1, "http": status, "message": text[:300]}
        data.setdefault("http", status)
        return data

    def post(self, path: str, form: dict, referer: str | None = None,
             host: str = API, query: dict | None = None,
             origin: str | None = None) -> dict:
        """application/x-www-form-urlencoded POST（B站写接口的通用形状）。"""
        url = host + path
        if query:
            url += "?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
        body = urllib.parse.urlencode(form, quote_via=urllib.parse.quote).encode()
        h = self._headers(referer, origin)
        h["Content-Type"] = "application/x-www-form-urlencoded"
        return self._do(urllib.request.Request(url, data=body, method="POST", headers=h))

    def post_json(self, path: str, obj, referer: str | None = None,
                  host: str = API, query: dict | None = None,
                  origin: str | None = None) -> dict:
        """application/json POST。动态接口（create/dyn、submit_check）必须走这个：
        dyn_req 是对象，塞进表单会得到 code -400。"""
        url = host + path
        if query:
            url += "?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
        body = json.dumps(obj, ensure_ascii=False).encode()
        h = self._headers(referer, origin)
        h["Content-Type"] = "application/json"
        return self._do(urllib.request.Request(url, data=body, method="POST", headers=h))

    def post_multipart(self, path: str, fields: dict, file_field: str, file_path: str,
                       referer: str | None = None, host: str = API,
                       query: dict | None = None, origin: str | None = None) -> dict:
        """multipart/form-data POST：file_field 是文件字段名（各接口不一样，见 SKILL.md）。"""
        url = host + path
        if query:
            url += "?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
        boundary = "----bili" + hashlib.md5(str(random.random()).encode()).hexdigest()[:20]
        with open(file_path, "rb") as f:
            blob = f.read()
        name = os.path.basename(file_path)
        ext = os.path.splitext(name)[1].lower()
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".gif": "image/gif", ".webp": "image/webp",
                ".mp4": "video/mp4"}.get(ext, "application/octet-stream")
        parts: list[bytes] = []
        for k, v in fields.items():
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                         f'name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{file_field}"; filename="{name}"\r\n'
                     f"Content-Type: {mime}\r\n\r\n".encode() + blob + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        body = b"".join(parts)
        h = self._headers(referer, origin)
        h["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        return self._do(urllib.request.Request(url, data=body, method="POST", headers=h))

    def save(self) -> None:
        os.makedirs(STORE, exist_ok=True)
        with open(COOKIE_JAR, "w", encoding="utf-8") as f:
            json.dump(self.cookies, f, ensure_ascii=False, indent=1)

    # -- 登录态 / csrf / wbi ------------------------------------------

    def nav(self, fresh: bool = False) -> dict:
        if fresh or self._nav is None:
            self._nav = self.json(f"{API}/x/web-interface/nav")
        return self._nav

    def me(self) -> dict:
        return self.nav().get("data") or {}

    def is_login(self) -> bool:
        return bool(self.me().get("isLogin"))

    def mid(self) -> str:
        return str(self.me().get("mid") or "")

    def csrf(self) -> str:
        return self.cookies.get("bili_jct") or ""

    def money(self) -> int | None:
        return self.me().get("money")

    def ensure_buvid(self) -> None:
        if "buvid3" in self.cookies:
            return
        j = self.json(f"{API}/x/frontend/finger/spi")
        if j.get("code") == 0:
            self.cookies["buvid3"] = j["data"]["b_3"]
            self.cookies["buvid4"] = j["data"]["b_4"]
            self.save()

    def wbi_key(self) -> str:
        j = self.nav()
        img = j.get("data", {}).get("wbi_img") or {}
        if not img:
            raise RuntimeError("取不到 wbi_img，可能被风控")
        raw = (img["img_url"].rsplit("/", 1)[-1].split(".")[0]
               + img["sub_url"].rsplit("/", 1)[-1].split(".")[0])
        return "".join(raw[i] for i in MIXIN_TAB)[:32]

    def signed(self, path: str, params: dict, referer: str | None = None) -> dict:
        key = self.wbi_key()
        p = dict(params)
        p["wts"] = int(time.time())
        pairs = sorted((k, "".join(c for c in str(v) if c not in "!'()*")) for k, v in p.items())
        # 关键字里的空格必须编码成 %20；urlencode 默认的 + 会被搜索接口当成空结果
        query = urllib.parse.urlencode(pairs, quote_via=urllib.parse.quote)
        p["w_rid"] = hashlib.md5((query + key).encode()).hexdigest()
        url = f"{API}{path}?" + urllib.parse.urlencode(sorted(p.items()), quote_via=urllib.parse.quote)
        return self.json(url, referer)

    def signed_query(self, params: dict) -> dict:
        """只产出签名后的参数字典（给非 api 域/需要自己拼 query 的接口用）。"""
        key = self.wbi_key()
        p = dict(params)
        p["wts"] = int(time.time())
        pairs = sorted((k, "".join(c for c in str(v) if c not in "!'()*")) for k, v in p.items())
        query = urllib.parse.urlencode(pairs, quote_via=urllib.parse.quote)
        p["w_rid"] = hashlib.md5((query + key).encode()).hexdigest()
        return p


# ---------------------------------------------------------------- 输出 / 写操作框架

def _emit(obj: dict, out: str | None) -> None:
    text = json.dumps(obj, ensure_ascii=False, indent=1)
    if out:
        os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            f.write(text)
    print(text)


def _save_write(cmd: str, payload: dict) -> str:
    """写操作结果落盘：.bili/writes/<cmd>-<UTC>.json + .bili/last-write.json。"""
    os.makedirs(os.path.join(STORE, "writes"), exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(STORE, "writes", f"{cmd}-{stamp}.json")
    text = json.dumps(payload, ensure_ascii=False, indent=1)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    with open(os.path.join(STORE, "last-write.json"), "w", encoding="utf-8") as f:
        f.write(text)
    return path


def _announce(act: str, target: str) -> None:
    """写操作前必打的一行。"""
    print(f"即将执行：{act} 目标={target}", flush=True)


def _preview(method: str, url: str, params: dict | None) -> None:
    print(f"  {method} {url}", flush=True)
    if params:
        print("  params: " + json.dumps(params, ensure_ascii=False), flush=True)


def _write(c: Client, cmd: str, act: str, target: str, path: str, form: dict,
           referer: str, dry: bool, host: str = API, query: dict | None = None,
           origin: str | None = None) -> dict:
    """所有写接口的唯一出口：打印 → (dry-run 就停) → 发送 → 落盘。"""
    url = host + path
    if query:
        url += "?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
    _announce(act, target)
    _preview("POST", url, form)
    if dry:
        res = {"code": 0, "dry_run": True, "act": act, "target": target,
               "would": {"method": "POST", "url": url, "params": form}}
        res["saved"] = _save_write(cmd, res)
        return res
    j = c.post(path, form, referer, host=host, query=query, origin=origin)
    j["act"] = act
    j["target"] = target
    j["sent"] = {"method": "POST", "url": url, "params": form}
    j["saved"] = _save_write(cmd, j)
    return j


def _write_json(c: Client, cmd: str, act: str, target: str, path: str, obj,
                referer: str, dry: bool, host: str = API, query: dict | None = None,
                origin: str | None = None) -> dict:
    """JSON body 版 _write：动态接口专用（表单会 -400）。"""
    url = host + path
    if query:
        url += "?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
    _announce(act, target)
    _preview("POST(json)", url, obj)
    if dry:
        res = {"code": 0, "dry_run": True, "act": act, "target": target,
               "would": {"method": "POST", "url": url, "json": obj}}
        res["saved"] = _save_write(cmd, res)
        return res
    j = c.post_json(path, obj, referer, host=host, query=query, origin=origin)
    j["act"] = act
    j["target"] = target
    j["sent"] = {"method": "POST", "url": url, "json": obj}
    j["saved"] = _save_write(cmd, j)
    return j


def _write_multipart(c: Client, cmd: str, act: str, target: str, path: str,
                     fields: dict, file_field: str, file_path: str, referer: str,
                     dry: bool, host: str = API, query: dict | None = None,
                     origin: str | None = None) -> dict:
    url = host + path
    if query:
        url += "?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
    meta = {"file": file_path, "size": os.path.getsize(file_path) if os.path.exists(file_path) else None,
            "field": file_field, "fields": fields}
    _announce(act, target)
    _preview("POST(multipart)", url, meta)
    if dry:
        res = {"code": 0, "dry_run": True, "act": act, "target": target,
               "would": {"method": "POST", "url": url, "multipart": meta}}
        res["saved"] = _save_write(cmd, res)
        return res
    j = c.post_multipart(path, fields, file_field, file_path, referer,
                         host=host, query=query, origin=origin)
    j["act"] = act
    j["target"] = target
    j["saved"] = _save_write(cmd, j)
    return j


def _need_login(c: Client, what: str) -> dict | None:
    if c.is_login():
        return None
    return {"code": -101, "message": f"需要登录才能{what}（nav 返回未登录）。先跑 `python bili.py login`"}


def _need_csrf(c: Client) -> str:
    csrf = c.csrf()
    if not csrf:
        raise SystemExit(json.dumps({"code": -111, "message": "cookies.json 里没有 bili_jct，重新登录"},
                                    ensure_ascii=False))
    return csrf


# ---------------------------------------------------------------- 通用只读 helper

_VIEW_CACHE: dict[str, dict] = {}


def _view(c: Client, bvid: str) -> dict:
    if bvid not in _VIEW_CACHE:
        _VIEW_CACHE[bvid] = c.json(f"{API}/x/web-interface/view?bvid={bvid}",
                                   f"https://www.bilibili.com/video/{bvid}")
    return _VIEW_CACHE[bvid]


def _aid(c: Client, bvid: str) -> int | None:
    return ((_view(c, bvid).get("data") or {})).get("aid")


def _pages(c: Client, bvid: str) -> list[dict]:
    j = c.json(f"{API}/x/player/pagelist?bvid={bvid}", f"https://www.bilibili.com/video/{bvid}")
    if j.get("code") == 0 and j.get("data"):
        return j["data"]
    d = _view(c, bvid).get("data") or {}
    return d.get("pages") or []


def _page_info(c: Client, bvid: str, page: int) -> dict:
    pgs = _pages(c, bvid)
    for p in pgs:
        if int(p.get("page") or 0) == int(page):
            return {"cid": p.get("cid"), "page": p.get("page"), "part": p.get("part"),
                    "duration": p.get("duration"), "total_pages": len(pgs)}
    return {"error": f"没有第 {page} P（共 {len(pgs)} P）", "total_pages": len(pgs)}


def _login_probe(c: Client) -> tuple[bool, int]:
    j = c.nav(fresh=True)
    return bool((j.get("data") or {}).get("isLogin")), j.get("code")


# ---------------------------------------------------------------- 只读命令

def cmd_search(c: Client, kw: str, limit: int, order: str) -> dict:
    j = c.signed("/x/web-interface/wbi/search/type",
                 {"search_type": "video", "keyword": kw, "page": 1, "order": order},
                 "https://search.bilibili.com/")
    d = j.get("data") or {}
    items = (d.get("result") or [])[:limit]
    return {
        "code": j.get("code"),
        "keyword": kw,
        "numResults": d.get("numResults"),
        "pages": d.get("numPages"),
        "items": [{
            "bvid": i.get("bvid"),
            "title": _strip(i.get("title")),
            "author": i.get("author"),
            "mid": i.get("mid"),
            "play": i.get("play"),
            "danmaku": i.get("video_review"),
            "duration": i.get("duration"),
            "pubdate": _date(i.get("pubdate")),
            "description": _strip(i.get("description"))[:80],
        } for i in items],
    }


def cmd_video(c: Client, bvid: str) -> dict:
    j = _view(c, bvid)
    d = j.get("data") or {}
    if j.get("code") != 0:
        return {"code": j.get("code"), "message": j.get("message")}
    stat = d.get("stat") or {}
    return {
        "code": 0, "bvid": d.get("bvid"), "aid": d.get("aid"),
        "title": d.get("title"), "desc": (d.get("desc") or "")[:200],
        "owner": (d.get("owner") or {}).get("name"),
        "owner_mid": (d.get("owner") or {}).get("mid"),
        "tname": d.get("tname"), "duration": d.get("duration"),
        "videos": d.get("videos"),
        "pubdate": _date(d.get("pubdate")),
        "stat": {k: stat.get(k) for k in ("view", "danmaku", "reply", "favorite", "coin", "share", "like")},
        "pic": d.get("pic"),
    }


def cmd_user(c: Client, mid: int) -> dict:
    """UP 主页信息。

    acc/info 需要浏览器上下文（dm_img_* 等参数），纯 HTTP 常被 -352 风控；
    失败时回退到免签名的 card 接口，仍能拿到昵称/等级/签名/粉丝数。
    """
    info = c.signed("/x/space/wbi/acc/info", {"mid": mid, "platform": "web", "token": ""},
                    f"{SPACE}{mid}")
    stat = c.json(f"{API}/x/relation/stat?vmid={mid}", f"{SPACE}{mid}")
    nav = c.json(f"{API}/x/space/navnum?mid={mid}", f"{SPACE}{mid}")

    d = info.get("data") or {}
    source = "acc_info"
    if info.get("code") != 0:
        source = "card_fallback"
        card = c.json(f"{API}/x/web-interface/card?mid={mid}", f"{SPACE}{mid}")
        if card.get("code") == 0:
            cd = card.get("data") or {}
            cardinfo = cd.get("card") or {}
            d = {
                "name": cardinfo.get("name"),
                "level": (cardinfo.get("level_info") or {}).get("current_level"),
                "sign": cardinfo.get("sign"),
                "face": cardinfo.get("face"),
                "coins": cardinfo.get("coins"),
                "is_senior_member": cardinfo.get("is_senior_member"),
                "nameplate": (cardinfo.get("nameplate") or {}).get("name"),
                "nameplate_condition": (cardinfo.get("nameplate") or {}).get("condition"),
            }

    return {
        "code": 0 if d else info.get("code", -1),
        "source": source,
        "acc_info_code": info.get("code"),
        "acc_info_message": info.get("message"),
        "mid": mid,
        "name": d.get("name"),
        "level": d.get("level"),
        "sign": d.get("sign"),
        "face": d.get("face"),
        "coins": d.get("coins"),
        "is_senior_member": d.get("is_senior_member"),
        "nameplate": d.get("nameplate"),
        "nameplate_condition": d.get("nameplate_condition"),
        "follower": (stat.get("data") or {}).get("follower"),
        "following": (stat.get("data") or {}).get("following"),
        "counts": nav.get("data"),
    }


def cmd_popular(c: Client, limit: int) -> dict:
    j = c.json(f"{API}/x/web-interface/popular?ps={min(limit,50)}&pn=1")
    items = ((j.get("data") or {}).get("list") or [])[:limit]
    return {"code": j.get("code"), "items": [{
        "bvid": v.get("bvid"), "title": v.get("title"),
        "owner": (v.get("owner") or {}).get("name"),
        "view": (v.get("stat") or {}).get("view"),
        "tname": v.get("tname"), "duration": v.get("duration"),
    } for v in items]}


def cmd_navnum(c: Client, mid: int) -> dict:
    j = c.json(f"{API}/x/space/navnum?mid={mid}", f"{SPACE}{mid}")
    return {"code": j.get("code"), "mid": mid, "data": j.get("data")}


def cmd_whoami(c: Client) -> dict:
    if os.path.exists(STATE):
        with open(STATE, encoding="utf-8") as f:
            cookie_list = json.load(f).get("cookies") or []
        for ck in cookie_list:
            if "bilibili.com" in (ck.get("domain") or ""):
                c.cookies[ck["name"]] = ck["value"]
    j = c.nav(fresh=True)
    d = j.get("data") or {}
    return {
        "code": j.get("code"),
        "isLogin": d.get("isLogin"),
        "uname": d.get("uname"),
        "mid": d.get("mid"),
        "level": d.get("level_info", {}).get("current_level"),
        "coins": d.get("money"),
        "vip": (d.get("vipStatus") == 1),
        "has_state_file": os.path.exists(STATE),
    }


# ---------------------------------------------------------------- 字幕

def _subs_tracks(c: Client, bvid: str, cid: int, aid: int | None) -> dict:
    """字幕轨列表。必须用 /x/player/wbi/v2：不带签名的 /x/player/v2 会串台（返回别的视频的字幕，code 仍为 0）。"""
    j = c.signed("/x/player/wbi/v2", {"bvid": bvid, "cid": cid},
                 f"https://www.bilibili.com/video/{bvid}")
    if j.get("code") != 0:
        return {"code": j.get("code"), "message": j.get("message"), "tracks": []}
    sub = ((j.get("data") or {}).get("subtitle") or {})
    tracks = []
    for s in sub.get("subtitles") or []:
        u = s.get("subtitle_url") or ""
        if u.startswith("//"):
            u = "https:" + u
        path = u.split("?")[0]
        own = None
        # 只有 ai-zh 的资源名里内嵌 <aid><cid>，其它语种是不透明哈希 → 只能靠时长校验
        if s.get("lan") == "ai-zh" and aid and cid:
            own = (str(aid) + str(cid)) in path
        tracks.append({"lan": s.get("lan"), "lan_doc": s.get("lan_doc"),
                       "ai": s.get("ai_status") == 2, "url": u, "own_by_path": own})
    return {"code": 0, "lan": sub.get("lan"), "tracks": tracks}


def _fetch_sub(url: str, referer: str) -> dict:
    """字幕 json 只需要 URL 里的 auth_key；但不带 UA 会 412，且 URL 几分钟就失效。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Referer": referer})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            blob = r.read()
    except urllib.error.HTTPError as e:
        return {"http": e.code, "error": e.read()[:120].decode("utf-8", "replace")}
    except Exception as e:
        return {"http": 0, "error": f"{type(e).__name__}: {e}"}
    try:
        d = json.loads(blob.decode("utf-8", "replace"))
    except Exception:
        return {"http": 200, "error": "非 JSON"}
    body = d.get("body") or []
    return {"http": 200, "type": d.get("type"), "lang": d.get("lang"), "body": body,
            "span": [body[0].get("from"), body[-1].get("to")] if body else None}


def _owns(track: dict, duration) -> bool:
    """时长所有权校验：35 秒的视频不可能有结束于 190 秒的字幕。"""
    sp = track.get("span")
    if not sp or not duration:
        return True
    return (sp[1] or 0) <= duration * 1.2 + 5


def _transcript(body: list, drop_music=True, window=30, max_chars=None, dedupe=True) -> str:
    lines, seen = [], set()
    for it in body:
        t = float(it.get("from") or 0)
        txt = (it.get("content") or "").strip()
        if not txt:
            continue
        if drop_music and (float(it.get("music") or 0) >= 0.5 or txt.startswith("♪")):
            continue
        if dedupe and txt in seen:
            continue
        seen.add(txt)
        lines.append((t, txt))
    if not lines:
        return ""
    blocks, cur, t0 = [], [], lines[0][0]
    for t, txt in lines:
        if t - t0 >= window and cur:
            blocks.append((t0, " ".join(cur)))
            cur, t0 = [], t
        cur.append(txt)
    if cur:
        blocks.append((t0, " ".join(cur)))
    out, used = [], 0
    for t, s in blocks:
        line = "[%02d:%02d] %s" % (int(t // 60), int(t % 60), s)
        if max_chars and used + len(line) > max_chars:
            out.append("…(截断, 共 %d 段)" % len(blocks))
            break
        out.append(line)
        used += len(line)
    return "\n".join(out)


def cmd_subtitle(c: Client, bvid: str, page: int = 1, lang: str | None = None,
                 window: int = 30, max_chars: int | None = None,
                 drop_music: bool = True, raw: bool = False) -> dict:
    alive, navcode = _login_probe(c)
    pi = _page_info(c, bvid, page)
    if pi.get("cid") is None:
        return {"code": -1, "bvid": bvid, "page": page, "error": pi.get("error"),
                "login": {"alive": alive, "nav_code": navcode}}
    cid, dur = pi["cid"], pi["duration"]
    aid = _aid(c, bvid)
    subs = _subs_tracks(c, bvid, cid, aid)
    tracks = subs.get("tracks") or []
    out = {"code": 0, "bvid": bvid, "page": page, "cid": cid, "aid": aid,
           "part": pi.get("part"), "duration": dur,
           "total_pages": pi.get("total_pages"),
           "login": {"alive": alive, "nav_code": navcode},
           "tracks": [{"lan": t["lan"], "lan_doc": t["lan_doc"], "ai": t["ai"],
                       "own_by_path": t["own_by_path"]} for t in tracks]}
    if not tracks:
        out["hint"] = ("没有字幕轨。字幕列表【必须登录】：未登录时接口返回 code 0 但 subtitles=[]，"
                       "不报错。若已登录仍为空，就是该视频确实没有 CC/AI 字幕 —— "
                       "改用 `summary` 或 `danmaku` / `comments` 拼内容。")
        out["code"] = 0
        return out
    if lang:
        tracks = [t for t in tracks if t["lan"] == lang or lang in (t["lan_doc"] or "")]
        if not tracks:
            out["code"] = -1
            out["error"] = f"没有语种 {lang} 的字幕轨"
            return out
    # 人工 CC 优先，其次 ai-zh，再次其它 AI 语种
    order = sorted(tracks, key=lambda t: (t["ai"], t["lan"] != "ai-zh"))
    discarded = []
    for t in order:
        tr = _fetch_sub(t["url"], f"https://www.bilibili.com/video/{bvid}")
        if tr.get("http") != 200:
            discarded.append({"lan": t["lan"], "why": "fetch http %s" % tr.get("http")})
            continue
        if not _owns(tr, dur):
            discarded.append({"lan": t["lan"],
                              "why": "span %s > 分P时长 %s（CDN 串台污染）" % (tr.get("span"), dur)})
            continue
        text = _transcript(tr["body"], drop_music=drop_music,
                           window=window, max_chars=max_chars)
        out.update({"source": "subtitle",
                    "track": {"lan": t["lan"], "lan_doc": t["lan_doc"], "ai": t["ai"]},
                    "entries": len(tr["body"]), "span": tr["span"],
                    "chars": len("".join((x.get("content") or "") for x in tr["body"])),
                    "text": text})
        if not text:
            # 纯音乐 / 全部被 filter 掉：键都在但 text 空，别让调用方以为是空视频
            no_cnt = sum(1 for x in tr["body"]
                         if drop_music and (float(x.get("music") or 0) >= 0.5
                                            or (x.get("content") or "").strip().startswith("♪")))
            out["hint"] = ("该轨 %d 条字幕被过滤后为空（其中 %d 条判为音乐行）。"
                           "纯音乐/演奏类视频常见；要保留音乐行加 --keep-music。"
                           % (len(tr["body"]), no_cnt))
        if raw:
            out["body"] = tr["body"]
        if discarded:
            out["discarded"] = discarded
        return out
    out["code"] = -1
    out["error"] = "所有字幕轨都没通过所有权校验"
    out["discarded"] = discarded
    return out


def cmd_summary(c: Client, bvid: str, page: int = 1, outline_max: int = 6,
                retries: int = 3) -> dict:
    """B站自带 AI 视频总结：cookie + wbi 签名两者都必需（缺一个分别 -101 / -403）。"""
    bad = _need_login(c, "取 AI 总结")
    if bad:
        return bad
    pi = _page_info(c, bvid, page)
    if pi.get("cid") is None:
        return {"code": -1, "error": pi.get("error")}
    d = _view(c, bvid).get("data") or {}
    up_mid = (d.get("owner") or {}).get("mid")
    q = c.signed_query({"bvid": bvid, "cid": pi["cid"], "up_mid": up_mid,
                        "web_location": 1315873})
    url = f"{API}/x/web-interface/view/conclusion/get?" + urllib.parse.urlencode(
        q, quote_via=urllib.parse.quote)
    ref = f"https://www.bilibili.com/video/{bvid}"
    last = {}
    for attempt in range(retries):
        j = c.json(url, ref)
        mr = ((j.get("data") or {}).get("model_result")) or {}
        last = {"code": j.get("code"), "result_type": mr.get("result_type"),
                "attempts": attempt + 1}
        if j.get("code") != 0:
            return {"code": j.get("code"), "message": j.get("message"), **last}
        if mr.get("result_type") == 2:
            out = {"code": 0, "bvid": bvid, "cid": pi["cid"], **last,
                   "summary": mr.get("summary") or "", "outline": []}
            for it in (mr.get("outline") or [])[:outline_max]:
                out["outline"].append({
                    "title": it.get("title"), "ts": it.get("timestamp"),
                    "points": [{"ts": q2.get("timestamp"), "c": q2.get("content")}
                               for q2 in (it.get("part_outline") or [])]})
            return out
        time.sleep(2)   # result_type=0 会瞬时出现（服务端配额/降级），重试 3 次
    return {"code": 0, "bvid": bvid, **last,
            "hint": "该视频没有 AI 总结（太短/太新/服务端降级）。改走 subtitle / danmaku / comments。"}


# ---------------------------------------------------------------- 评论区

def _best_cookie(c: Client) -> Client:
    """失效 cookie 会让评论接口静默降级（20 条 → 3 条），先探活，死了就把 cookie 整个丢掉。"""
    alive, _ = _login_probe(c)
    if not alive and c.cookies:
        c.cookies = {}
    return c


def _rep_compact(x: dict, with_sub: bool = True) -> dict:
    mem = x.get("member") or {}
    cont = x.get("content") or {}
    item = {"rpid": x.get("rpid"), "mid": mem.get("mid") or x.get("mid"),
            "uname": mem.get("uname"), "like": x.get("like"),
            "rcount": x.get("rcount"), "ctime": _dt(x.get("ctime")),
            "message": (cont.get("message") or "")[:400],
            "state": x.get("state"),
            "root": x.get("root"), "parent": x.get("parent")}
    if with_sub:
        subs = x.get("replies") or []
        if subs:
            item["subs_preview"] = [_rep_compact(s, False) for s in subs[:3]]
    return item


def cmd_comments(c: Client, bvid: str, pn: int = 0, sort: str = "hot", limit: int = 20) -> dict:
    aid = _aid(c, bvid)
    if not aid:
        return {"code": -1, "message": "取不到 aid"}
    ref = f"https://www.bilibili.com/video/{bvid}"
    c = _best_cookie(c)
    mode = 3 if sort == "hot" else 2
    if pn and pn > 0:
        # 按页翻只能用 legacy 接口；ps 上限 20，超过直接 -400；sort=0 匿名会静默空
        j = c.json(f"{API}/x/v2/reply?oid={aid}&type=1&pn={pn}&ps={min(limit,20)}"
                   f"&sort={'2' if sort == 'hot' else '0'}", ref)
        d = j.get("data") or {}
        return {"code": j.get("code"), "message": j.get("message"), "api": "legacy",
                "aid": aid, "pn": pn, "page": d.get("page"),
                "replies": [_rep_compact(x) for x in (d.get("replies") or [])]}
    j = c.json(f"{API}/x/v2/reply/main?oid={aid}&type=1&mode={mode}&next=0&plat=1", ref)
    d = j.get("data") or {}
    cur = d.get("cursor") or {}
    reps = (d.get("replies") or [])[:limit]
    return {"code": j.get("code"), "message": j.get("message"), "api": "main",
            "aid": aid, "sort": sort, "mode": mode,
            "all_count": cur.get("all_count"), "is_end": cur.get("is_end"),
            "next": cur.get("next"),
            "next_offset": (cur.get("pagination_reply") or {}).get("next_offset"),
            "replies": [_rep_compact(x) for x in reps]}


def cmd_replies(c: Client, bvid: str, rpid: str, pn: int = 1, limit: int = 20) -> dict:
    aid = _aid(c, bvid)
    if not aid:
        return {"code": -1, "message": "取不到 aid"}
    ref = f"https://www.bilibili.com/video/{bvid}"
    d = c.json(f"{API}/x/v2/reply/detail?oid={aid}&type=1&root={rpid}", ref)
    root = (d.get("data") or {}).get("root") or {}
    j = c.json(f"{API}/x/v2/reply/reply?oid={aid}&type=1&root={rpid}"
               f"&pn={pn}&ps={min(limit,20)}", ref)
    dd = j.get("data") or {}
    return {"code": j.get("code"), "message": j.get("message"), "aid": aid, "root_rpid": rpid,
            "root_comment": {"uname": ((root.get("member") or {}).get("uname")),
                             "message": (((root.get("content") or {}).get("message")) or "")[:200],
                             "rcount": root.get("rcount")} if root else None,
            "detail_code": d.get("code"),
            "page": dd.get("page"),
            "replies": [_rep_compact(x, False) for x in (dd.get("replies") or [])]}


def _dm_noise(t: str) -> bool:
    # B站自带问候弹幕会霸榜（单稿 296 条）且零信息量
    return bool(re.search(r"哔哩哔哩.*(干杯|乾杯)", t))


def cmd_danmaku(c: Client, bvid: str, page: int = 1, top: int = 15, head: int = 15) -> dict:
    pi = _page_info(c, bvid, page)
    if pi.get("cid") is None:
        return {"code": -1, "error": pi.get("error")}
    cid = pi["cid"]
    url = f"{API}/x/v1/dm/list.so?oid={cid}"
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                              "Referer": f"https://www.bilibili.com/video/{bvid}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            blob = r.read()
    except urllib.error.HTTPError as e:
        return {"code": -1, "http": e.code, "error": "dm list http %s" % e.code}
    try:
        xml = zlib.decompress(blob, -15).decode("utf-8", "replace")   # raw deflate，不是 zlib 头
    except Exception:
        xml = blob.decode("utf-8", "replace")
    hdr = dict(re.findall(r"<(\w+)>([^<]*)</\1>", xml.split("<d ")[0]))
    items = re.findall(r'<d p="([^"]*)">([^<]*)</d>', xml)
    pairs = [(float(p.split(",")[0]), t) for p, t in items if t]
    noise = sum(1 for _, t in pairs if _dm_noise(t))
    pairs = [(t0, t) for t0, t in pairs if not _dm_noise(t)]
    cnt = Counter(t for _, t in pairs)
    lim = int(hdr.get("maxlimit") or 0)
    return {"code": 0, "bvid": bvid, "page": page, "cid": cid,
            "n": len(pairs), "noise_filtered": noise, "maxlimit": lim,
            "capped": len(items) > lim if lim else None,
            "top": [{"c": t, "n": c} for t, c in cnt.most_common(top)],
            "head": [t for _, t in sorted(pairs)[:head]]}


# ---------------------------------------------------------------- 私信（只读）

DEFAULT_HOURS = 6.0


def _cutoff(hours) -> float:
    """默认只回最近 N 小时；hours<=0 表示不限（--all）。"""
    h = DEFAULT_HOURS if hours is None else float(hours)
    return 0.0 if h <= 0 else time.time() - h * 3600


def _recent(ts, cut: float) -> bool:
    try:
        return not cut or float(ts or 0) >= cut
    except (TypeError, ValueError):
        return not cut


def cmd_dmlist(c: Client, size: int = 20, stype: int = 1, hours=None) -> dict:
    bad = _need_login(c, "读私信会话")
    if bad:
        return bad
    q = urllib.parse.urlencode({"session_type": stype, "group_fold": 1, "unfollow_fold": 0,
                                "sort_rule": 2, "size": size, "build": 0, "mobi_app": "web"})
    j = c.json(f"{VC}/session_svr/v1/session_svr/get_sessions?{q}", MSG_HOME)
    d = j.get("data") or {}
    cut = _cutoff(hours)
    raw = d.get("session_list") or []
    out, stale = [], 0
    for s in raw:
        lm = s.get("last_msg") or {}
        if not _recent(lm.get("timestamp"), cut):
            stale += 1
            continue
        out.append({"talker_id": s.get("talker_id"), "unread": s.get("unread_count"),
                    "is_follow": s.get("is_follow"), "msg_type": lm.get("msg_type"),
                    "content": (lm.get("content") or "")[:200],
                    "ts": _dt(lm.get("timestamp"))})
    res = {"code": j.get("code"), "message": j.get("message") or j.get("msg"),
           "n": len(out), "total_fetched": len(raw), "sessions": out}
    if stale:
        res["skipped_older"] = stale
        res["window"] = f"{DEFAULT_HOURS if hours is None else float(hours):g}h"
    return res


def cmd_dmhist(c: Client, mid: int, size: int = 20, hours=None) -> dict:
    bad = _need_login(c, "读私信历史")
    if bad:
        return bad
    q = urllib.parse.urlencode({"talker_id": mid, "session_type": 1, "size": size,
                                "sender_device_id": 1, "build": 0, "mobi_app": "web"})
    j = c.json(f"{VC}/svr_sync/v1/svr_sync/fetch_session_msgs?{q}", MSG_HOME)
    d = j.get("data") or {}
    cut = _cutoff(hours)
    raw = d.get("messages") or []
    msgs, stale = [], 0
    for m in raw:
        if not _recent(m.get("timestamp"), cut):
            stale += 1
            continue
        msgs.append({"msg_key": m.get("msg_key"), "msg_type": m.get("msg_type"),
                     "sender_uid": m.get("sender_uid"),
                     "timestamp": _dt(m.get("timestamp")),
                     "content": (m.get("content") or "")[:300]})
    res = {"code": j.get("code"), "message": j.get("message") or j.get("msg"),
           "mid": mid, "n": len(msgs), "total_fetched": len(raw),
           "has_more": d.get("has_more"),
           "max_seqno": d.get("max_seqno"), "messages": msgs}
    if stale:
        res["skipped_older"] = stale
        res["window"] = f"{DEFAULT_HOURS if hours is None else float(hours):g}h"
    return res


# ---------------------------------------------------------------- 互动（写）

def _relation(c: Client, bvid: str) -> dict:
    j = c.json(f"{API}/x/web-interface/archive/relation?bvid={bvid}",
               f"https://www.bilibili.com/video/{bvid}")
    return j.get("data") or {}


def cmd_like(c: Client, bvid: str, undo: bool, dry: bool) -> dict:
    bad = _need_login(c, "点赞")
    if bad:
        return bad
    csrf = _need_csrf(c)
    ref = f"https://www.bilibili.com/video/{bvid}"
    act = "取消点赞" if undo else "点赞"
    before = _relation(c, bvid)
    j = _write(c, "like", act, bvid, "/x/web-interface/archive/like",
               {"bvid": bvid, "like": 2 if undo else 1, "csrf": csrf},
               ref, dry, origin="https://www.bilibili.com")
    if dry:
        j["current"] = {"like": before.get("like")}
        return j
    after = _relation(c, bvid)   # 唯一可靠判据：回读 archive/relation.like
    j["verified"] = {"like_before": before.get("like"), "like_after": after.get("like"),
                     "ok": after.get("like") == (not undo)}
    j["ok"] = bool(j.get("code") == 0 or j.get("code") in IDEMPOTENT)
    return j


def cmd_coin(c: Client, bvid: str, num: int, force: bool, dry: bool) -> dict:
    bad = _need_login(c, "投币")
    if bad:
        return bad
    if num not in (1, 2):
        return {"code": -400, "message": "multiply 只接受 1 或 2（0 会返回 -400）"}
    csrf = _need_csrf(c)
    ref = f"https://www.bilibili.com/video/{bvid}"
    money = c.money()   # 每次现取，别复用旧读值
    if not dry and money is not None and money < num and not force:
        return {"code": -104, "message": f"硬币不足：nav.money={money}，要投 {num} 枚。"
                                         f"（投币不可撤销；确认要试可加 --force）",
                "money": money, "requested": num}
    j = _write(c, "coin", f"投币 x{num}（不可撤销）", bvid, "/x/web-interface/coin/add",
               {"bvid": bvid, "multiply": num, "select_like": 0, "csrf": csrf},
               ref, dry, origin="https://www.bilibili.com")
    if not dry:
        coins = c.json(f"{API}/x/web-interface/archive/coins?bvid={bvid}", ref)
        j["verified"] = {"money_before": money,
                         "multiply_after": (coins.get("data") or {}).get("multiply"),
                         "note": "nav.money 投币后紧跟一次读可能还是旧值，不能当判据；"
                                 "看 archive/coins.multiply 和 code"}
    j["money_before"] = money
    return j


def _default_folder(c: Client) -> dict:
    mid = c.mid()
    j = c.json(f"{API}/x/v3/fav/folder/created/list-all?up_mid={mid}", f"{SPACE}{mid}")
    lst = ((j.get("data") or {}).get("list") or [])
    return lst[0] if lst else {}


def cmd_fav(c: Client, bvid: str, folder: int | None, undo: bool, dry: bool) -> dict:
    bad = _need_login(c, "收藏")
    if bad:
        return bad
    csrf = _need_csrf(c)
    aid = _aid(c, bvid)
    if not aid:
        return {"code": -1, "message": "取不到 aid（收藏的 rid 必须是 aid，不是 bvid）"}
    ref = f"https://www.bilibili.com/video/{bvid}"
    folder_id = folder
    if not folder_id:
        f0 = _default_folder(c)
        folder_id = f0.get("id")
    if not folder_id:
        return {"code": -1, "message": "取不到收藏夹 id，用 --folder 指定"}
    form = {"rid": aid, "type": 2, "platform": "web", "csrf": csrf}
    if undo:
        form["del_media_ids"] = folder_id
    else:
        form["add_media_ids"] = folder_id
    j = _write(c, "fav", ("取消收藏" if undo else "收藏") + f"（夹 {folder_id}）", bvid,
               "/x/v3/fav/resource/deal", form, ref, dry, origin="https://www.bilibili.com")
    if not dry:
        rel = _relation(c, bvid)
        f2 = _default_folder(c)
        j["verified"] = {"favorite": rel.get("favorite"),
                         "folder": folder_id,
                         "media_count": f2.get("media_count"),
                         "note": "deal 的 data.success_num 恒为 0，不能当判据"}
        j["ok"] = bool(j.get("code") == 0)
    return j


def cmd_follow(c: Client, mid: int, undo: bool, dry: bool) -> dict:
    bad = _need_login(c, "关注")
    if bad:
        return bad
    csrf = _need_csrf(c)
    ref = f"{SPACE}{mid}"
    attr0 = (c.json(f"{API}/x/relation?fid={mid}", ref).get("data") or {}).get("attribute")
    j = _write(c, "follow", "取关" if undo else "关注", str(mid), "/x/relation/modify",
               {"fid": mid, "act": 2 if undo else 1, "re_src": 11, "csrf": csrf},
               ref, dry, origin="https://space.bilibili.com")
    if not dry:
        attr1 = (c.json(f"{API}/x/relation?fid={mid}", ref).get("data") or {}).get("attribute")
        j["verified"] = {"attribute_before": attr0, "attribute_after": attr1,
                         "ok": (attr1 == 0) if undo else (attr1 == 2),
                         "note": "attribute 0=未关注 2=已关注"}
    return j


def cmd_triple(c: Client, bvid: str, dry: bool) -> dict:
    bad = _need_login(c, "三连")
    if bad:
        return bad
    csrf = _need_csrf(c)
    ref = f"https://www.bilibili.com/video/{bvid}"
    money = c.money()
    j = _write(c, "triple", "一键三连（投币不可撤销）", bvid,
               "/x/web-interface/archive/like/triple", {"bvid": bvid, "csrf": csrf},
               ref, dry, origin="https://www.bilibili.com")
    j["money_before"] = money
    if not dry:
        d = j.get("data") or {}
        j["result"] = {"like": d.get("like"), "coin": d.get("coin"),
                       "fav": d.get("fav"), "multiply": d.get("multiply"),
                       "is_risk": d.get("is_risk")}
        j["hint"] = ("三连是独立合并接口，三项互不阻断；投币不可撤销，撤销要分别打 "
                     "like --undo 和 fav --undo。没有 undo 参数。")
    return j


def cmd_share(c: Client, bvid: str, dry: bool) -> dict:
    bad = _need_login(c, "分享")
    if bad:
        return bad
    csrf = _need_csrf(c)
    ref = f"https://www.bilibili.com/video/{bvid}"
    return _write(c, "share", "分享", bvid, "/x/web-interface/share/add",
                  {"bvid": bvid, "csrf": csrf}, ref, dry, origin="https://www.bilibili.com")


# ---------------------------------------------------------------- 评论 / 楼中楼（写）

def _at_report(j: dict, text: str, self_mid: int = 0) -> dict:
    """把服务端解析出来的 at 列出来，正文里出现 `@` 就提示风险。

    实测：正文里 `@` 后面的词会被拿去匹配已存在的用户名（「被@过来」→ at 了一个叫「过来」的人）。
    在 `@` 后面加一个空格就不会生效。
    """
    d = j.get("data") or {}
    reply = (d.get("reply") or {})
    content = (reply.get("content") or {})
    ats = content.get("at_name_to_mid") or {}
    if isinstance(ats, dict) and ats:
        j["at_parsed"] = ats
        names = list(ats.keys())
        j["at_warning"] = ("服务端把这 %d 个 @ 解析成了真实用户：%s。"
                           "如果不是你有意 @ 的人，立即 delcomment 重发；"
                           "正文里要写 `@` 而不生效，就在 `@` 后面加一个空格。" % (len(names), names))
    elif "@" in (text or ""):
        j["at_note"] = "正文含 `@` 但没有解析出任何用户（多半是 @ 后面跟了空格或不存在的人名）。"
    return j


def cmd_comment(c: Client, bvid: str, text: str, sync_dynamic: bool, dry: bool) -> dict:
    bad = _need_login(c, "发评论")
    if bad:
        return bad
    csrf = _need_csrf(c)
    aid = _aid(c, bvid)
    if not aid:
        return {"code": -1, "message": "取不到 aid（oid 必须是数字 aid，传 BV 会静默失败）"}
    form = {"oid": aid, "type": 1, "message": text, "plat": 1, "csrf": csrf}
    if sync_dynamic:
        form["sync_to_dynamic"] = 1
    j = _write(c, "comment", "发表一级评论", bvid, "/x/v2/reply/add", form,
               f"https://www.bilibili.com/video/{bvid}", dry,
               origin="https://www.bilibili.com")
    if not dry:
        d = j.get("data") or {}
        j["rpid"] = d.get("rpid")
        j["rpid_str"] = d.get("rpid_str")
        j["toast"] = d.get("success_toast")
        j["hint"] = ("code 0 + rpid 只代表服务端收下了，不等于公开可见（可能被折叠成 state:17）。"
                     "要确认请用 `comments <bvid>` 回读，不要用 reply/detail（不可见时也返回 -400）。")
        _at_report(j, text)
    return j


def cmd_reply(c: Client, bvid: str, rpid: str, text: str, dry: bool) -> dict:
    """主动回复楼中楼。root/parent 规则（线上 JS + 真实数据双证）：
       回复一级评论 R → root=R, parent=R
       回复楼中楼 C（其 root=R） → root=R, parent=C
    """
    bad = _need_login(c, "回复评论")
    if bad:
        return bad
    csrf = _need_csrf(c)
    aid = _aid(c, bvid)
    if not aid:
        return {"code": -1, "message": "取不到 aid"}
    ref = f"https://www.bilibili.com/video/{bvid}"
    det = c.json(f"{API}/x/v2/reply/detail?oid={aid}&type=1&root={rpid}", ref)
    tgt = (det.get("data") or {}).get("root") or {}
    if det.get("code") != 0 or not tgt.get("rpid"):
        return {"code": det.get("code") or -1,
                "message": f"查不到 rpid={rpid}：{det.get('message')}（12006 = 没有该评论/已删）",
                "detail_code": det.get("code")}
    tgt_root = str(tgt.get("root") or 0)
    if tgt_root in ("0", ""):
        root = parent = str(tgt.get("rpid"))     # 目标是一级评论
    else:
        root, parent = tgt_root, str(tgt.get("rpid"))   # 目标是楼中楼
    uname = (tgt.get("member") or {}).get("uname") or ""
    form = {"oid": aid, "type": 1, "message": text, "root": root, "parent": parent,
            "plat": 1, "csrf": csrf}
    j = _write(c, "reply", f"回复评论 {rpid}（root={root} parent={parent}）", bvid,
               "/x/v2/reply/add", form, ref, dry, origin="https://www.bilibili.com")
    j["target"] = {"rpid": rpid, "uname": uname, "root": root, "parent": parent,
                   "is_sub_reply_target": tgt_root not in ("0", "")}
    if not dry:
        d = j.get("data") or {}
        j["rpid"] = d.get("rpid")
        j["hint"] = ("回复已发出。实测：服务端会自动给楼中楼回复加 `回复 @昵称 :` 前缀，不要自己再加一遍。"
                     "要额外 @ 到别人得传 at_name_to_mid（本 CLI 未实现）。")
        _at_report(j, text)
    return j


def _find_in_main(c: Client, bvid: str, rpid: str, pages: int = 3,
                  tries: int = 4, wait: float = 2.5) -> dict:
    """回读 reply/main 看 rpid 还在不在（reply/detail 不可靠，不能当删除判据）。

    实测：删成功后紧接着的一次 reply/main 仍可能返回旧快照（会误报 still_present），
    所以必须重试几次；同时对同一 rpid 一遍遍扫同一批页面比「立刻下结论」可靠。
    """
    aid = _aid(c, bvid)
    ref = f"https://www.bilibili.com/video/{bvid}"
    last = {}
    for attempt in range(tries):
        if attempt:
            time.sleep(wait)
        nxt = "0"
        for _ in range(pages):
            j = c.json(f"{API}/x/v2/reply/main?oid={aid}&type=1&mode=2&next={nxt}&plat=1", ref)
            d = j.get("data") or {}
            for r in d.get("replies") or []:
                if str(r.get("rpid")) == str(rpid):
                    last = {"still_present": True, "state": r.get("state")}
                    break
                for s in r.get("replies") or []:
                    if str(s.get("rpid")) == str(rpid):
                        last = {"still_present": True, "state": s.get("state"),
                                "is_sub": True}
                        break
            if last:
                break
            cur = d.get("cursor") or {}
            if cur.get("is_end"):
                break
            nxt = str(cur.get("next") or "")
            if not nxt:
                break
        if not last:
            return {"still_present": False, "checked_attempts": attempt + 1}
    last["checked_attempts"] = tries
    last["note"] = "重试 %d 次后仍在列表里；若刚发过，state=17 表示审核折叠（不可见但存在）" % tries
    return last


def cmd_delcomment(c: Client, bvid: str, rpid: str, dry: bool) -> dict:
    bad = _need_login(c, "删评论")
    if bad:
        return bad
    csrf = _need_csrf(c)
    aid = _aid(c, bvid)
    if not aid:
        return {"code": -1, "message": "取不到 aid"}
    j = _write(c, "delcomment", f"删除评论 {rpid}", bvid, "/x/v2/reply/del",
               {"oid": aid, "type": 1, "rpid": rpid, "jsonp": "jsonp", "csrf": csrf},
               f"https://www.bilibili.com/video/{bvid}", dry,
               origin="https://www.bilibili.com")
    if not dry:
        j["verified"] = _find_in_main(c, bvid, rpid)
        j["hint"] = "删根评论会连带删掉其下所有楼中楼；判据是回读 reply/main，不是 reply/detail。"
    return j


# ---------------------------------------------------------------- 私信（写）

def _dev_id(me: str) -> str:
    """dev_id 必须 32 位大写 uuid4，且同一账号要持久复用。"""
    p = os.path.join(STORE, "dm-dev-id.json")
    data = {}
    if os.path.exists(p):
        try:
            data = json.load(open(p, encoding="utf-8"))
        except Exception:
            data = {}
    if not data.get(str(me)):
        data[str(me)] = str(uuid.uuid4()).upper()
        os.makedirs(STORE, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    return data[str(me)]


def cmd_dm(c: Client, mid: int, text: str, recall: str | None, dry: bool) -> dict:
    bad = _need_login(c, "发私信")
    if bad:
        return bad
    csrf = _need_csrf(c)
    me = c.mid()
    dev = _dev_id(me)
    msg_key = recall or "%06x" % random.randint(0, 0xFFFFFF)
    path = "/web_im/v1/web_im/send_msg"
    query = {"w_sender_uid": me, "w_receiver_id": str(mid), "w_dev_id": dev}
    if recall:
        form = {"msg[sender_uid]": me, "msg[receiver_id]": str(mid),
                "msg[receiver_type]": "1", "msg[msg_type]": "5",
                "msg[content]": recall, "msg[dev_id]": dev,
                "msg[timestamp]": str(int(time.time())),
                "msg[msg_key]": msg_key, "msg[msg_status]": "0", "msg[msg_source]": "0",
                "from_firework": "0", "build": "0", "mobi_app": "web", "csrf": csrf}
        act = f"撤回私信（{recall}，仅发出后 120 秒内可撤）"
    else:
        form = {"msg[sender_uid]": me, "msg[receiver_id]": str(mid),
                "msg[receiver_type]": "1", "msg[msg_type]": "1",
                "msg[content]": json.dumps({"content": text, "emojiInfos": []},
                                           ensure_ascii=False),
                "msg[dev_id]": dev, "msg[timestamp]": str(int(time.time())),
                "msg[msg_key]": msg_key, "msg[msg_status]": "0", "msg[msg_source]": "0",
                "msg[new_face_version]": "0", "msg[notify_code]": "",
                "from_firework": "0", "build": "0", "mobi_app": "web", "csrf": csrf}
        act = "发送私信"
    j = _write(c, "dm", act, str(mid), path, form, MSG_HOME, dry, host=VC,
               query=query, origin="https://message.bilibili.com")
    j["msg_key"] = msg_key
    j["dev_id"] = dev
    if not dry and j.get("code") in (-403, -352):
        # 回退：send_msg 的 wbi 链在线上 bundle 里存在，带上签名 query 再试一次
        q2 = c.signed_query(query)
        j2 = _write(c, "dm", act + "（wbi 重试）", str(mid), path, form, MSG_HOME, False,
                    host=VC, query=q2, origin="https://message.bilibili.com")
        j2["retried_with_wbi"] = True
        j2["first_code"] = j.get("code")
        return j2
    if not recall and not dry:
        j["hint"] = (f"120 秒内可撤回：python bili.py dm {mid} \"\" --recall {msg_key}")
    return j


# ---------------------------------------------------------------- 动态 / 封面 / 投稿

def _img_size(path: str) -> tuple[int | None, int | None]:
    """不引第三方库读 PNG/JPEG/GIF 宽高。"""
    with open(path, "rb") as f:
        head = f.read(64 * 1024)
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
    if head[:3] == b"GIF":
        return int.from_bytes(head[6:8], "little"), int.from_bytes(head[8:10], "little")
    if head[:2] == b"\xff\xd8":
        i = 2
        while i < len(head) - 9:
            if head[i] != 0xFF:
                i += 1
                continue
            marker = head[i + 1]
            seglen = int.from_bytes(head[i + 2:i + 4], "big")
            if marker in (0xC0, 0xC1, 0xC2, 0xC3):
                return (int.from_bytes(head[i + 7:i + 9], "big"),
                        int.from_bytes(head[i + 5:i + 7], "big"))
            i += 2 + seglen
    return None, None


def cmd_dynamic(c: Client, text: str, image: str | None, scene: int, dry: bool) -> dict:
    bad = _need_login(c, "发动态")
    if bad:
        return bad
    csrf = _need_csrf(c)
    init = c.json(f"{API}/x/dynamic/feed/create/init_check?scene={scene}", DYN_HOME)
    settings = ((init.get("data") or {}).get("settings") or {})
    maxlen = settings.get("max_content_length") or 233
    out = {"code": 0, "max_content_length": maxlen,
           "permissions": (init.get("data") or {}).get("permissions")}
    if len(text) > maxlen:
        return {"code": -1, "error": f"动态正文 {len(text)} 字，超过接口上限 {maxlen} 字",
                "max_content_length": maxlen}
    pics = []
    if image:
        if not os.path.exists(image):
            return {"code": -1, "error": f"图片不存在：{image}"}
        w, h = _img_size(image)
        if dry:
            print(f"  [dry-run] 跳过图片上传（{image}），pics 用占位", flush=True)
            pics = [{"img_src": f"<would-upload:{os.path.basename(image)}>",
                     "img_width": w or 0, "img_height": h or 0}]
        else:
            up = _write_multipart(c, "dynamic", "上传动态图片", os.path.basename(image),
                                  "/x/dynamic/feed/draw/upload_bfs",
                                  {"biz": "dyn", "category": "daily"}, "file_up", image,
                                  DYN_HOME, False,
                                  query={"csrf": csrf}, origin="https://t.bilibili.com")
            out["image_upload"] = {"code": up.get("code"), "message": up.get("message")}
            if up.get("code") != 0:
                out["code"] = up.get("code")
                out["error"] = "图片上传失败（字段名必须是 file_up，形式表单要有 biz=dyn & category=daily）"
                return out
            d = up.get("data") or {}
            out["image_upload"]["image_url"] = d.get("image_url")
            pics = [{"img_src": d.get("image_url"),
                     "img_width": d.get("image_width") or w,
                     "img_height": d.get("image_height") or h}]
    dyn_req = {
        "content": {"contents": [{"raw_text": text, "type": 1, "biz_id": ""}]},
        "pics": pics, "scene": 1, "sketch_type": 0, "upload_id": "",
    }
    chk = _write_json(c, "dynamic", "动态前置校验 submit_check", "dynamic",
                      "/x/dynamic/feed/create/submit_check", {"dyn_req": dyn_req},
                      DYN_HOME, dry,
                      query={"platform": "web", "csrf": csrf}, origin="https://t.bilibili.com")
    out["submit_check"] = {"code": chk.get("code"), "message": chk.get("message")}
    if not dry and chk.get("code") != 0:
        out["code"] = chk.get("code")
        out["error"] = "submit_check 未通过，已中止（没有发布）"
        return out
    j = _write_json(c, "dynamic", "发布动态", "dynamic", "/x/dynamic/feed/create/dyn",
                    {"dyn_req": dyn_req}, DYN_HOME, dry,
                    query={"platform": "web", "csrf": csrf}, origin="https://t.bilibili.com")
    out["create"] = {"code": j.get("code"), "message": j.get("message"),
                     "dry_run": bool(dry)}
    if not dry:
        out["dyn_id"] = (j.get("data") or {}).get("dyn_id_str") or (j.get("data") or {}).get("dyn_id")
    out["code"] = j.get("code")
    if dry:
        out["dry_run"] = True
        out["dyn_req"] = dyn_req
    return out


def cmd_cover(c: Client, image: str, dry: bool) -> dict:
    """封面：/x/vu/web/cover/up 27 次 0 成功（要风控 SDK 签名头）；
    /x/vupre/web/archive/aicover/upload 已跑通，csrf 必须放 multipart 表单字段。"""
    bad = _need_login(c, "上传封面")
    if bad:
        return bad
    csrf = _need_csrf(c)
    if not os.path.exists(image):
        return {"code": -1, "error": f"文件不存在：{image}"}
    ref = "https://member.bilibili.com/york/videoup/"
    j = _write_multipart(c, "cover", "上传封面（aicover 通道）", os.path.basename(image),
                         "/x/vupre/web/archive/aicover/upload", {"csrf": csrf},
                         "file", image, ref, dry, host=MEMBER, origin=MEMBER)
    if not dry:
        j["cover_bfs"] = (j.get("data") or {}).get("url")
        j["hint"] = "返回的 bfs://<hash>.<ext> 直接作为 add/v3 的 cover 字段（实测被接受）"
    return j


def cmd_archives(c: Client, pn: int, ps: int) -> dict:
    bad = _need_login(c, "读稿件列表")
    if bad:
        return bad
    ref = "https://member.bilibili.com/york/videoup/"
    j = c.json(f"{MEMBER}/x/web/archives?status=is_pubing,pubed,not_pubed&pn={pn}&ps={ps}"
               f"&coop=1&interactive=1", ref)
    d = j.get("data") or {}
    arcs = d.get("archives") or []
    return {"code": j.get("code"), "message": j.get("message"),
            "class": d.get("class"), "page": d.get("page"),
            "types": [{"tid": t.get("tid"), "name": t.get("name")} for t in (d.get("type") or [])],
            "archives": [{"aid": a.get("aid"), "bvid": a.get("bvid"), "title": a.get("title"),
                          "state": a.get("state"), "state_desc": a.get("state_desc"),
                          "ptime": _date(a.get("ptime"))} for a in arcs]}


UPOS_REF = "https://member.bilibili.com/york/videoup/"


def _preupload(c: Client, name: str, size: int, csrf: str, dry: bool) -> dict:
    """第一步：申请上传地址。601 是时效性风控（会自愈），不是永久封锁。"""
    q = {"name": name, "size": size, "r": "upos", "profile": "ugcfx/bup",
         "ssl": 0, "version": "2.14.0", "build": 2140000, "jsonp": "jsonp",
         "csrf": csrf}
    url = f"{MEMBER}/preupload?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)
    _preview("GET", url, q)
    if dry:
        return {"code": 0, "dry_run": True,
                "would": {"method": "GET", "url": url,
                          "next": ["PUT 整文件到 upos endpoint",
                                   "可选：封面上传 aicover 通道",
                                   "POST /x/vu/web/add/v3 提交稿件"]}}
    return c.json(url, UPOS_REF)


def _put_upos(hook: dict, file_path: str, dry: bool) -> dict:
    """第二步：旧线路整文件单次 PUT。实测 50MB 以内一把过、ETag 等于文件 MD5。
    要点：X-Upos-Auth 原样用（绝不能 urldecode）；必须显式 Content-Length；不带 ?uploads。"""
    ep = hook.get("endpoint") or (hook.get("endpoints") or [""])[0]
    host = ep.lstrip("/")
    rel = "/" + hook["upos_uri"].replace("upos://", "")
    size = os.path.getsize(file_path)
    _preview("PUT", f"https://{host}{rel}", {"Content-Length": size,
                                            "X-Upos-Auth": (hook.get("auth") or "")[:40] + "…"})
    if dry:
        return {"code": 0, "dry_run": True, "size": size, "host": host, "rel": rel}
    with open(file_path, "rb") as f:
        blob = f.read()
    md5 = hashlib.md5(blob).hexdigest()
    h = {"User-Agent": UA, "Origin": "https://member.bilibili.com", "Referer": UPOS_REF,
         "X-Upos-Auth": hook.get("auth") or "", "Content-Length": str(len(blob))}
    t0 = time.time()
    conn = http.client.HTTPSConnection(host, timeout=300)
    try:
        conn.request("PUT", rel, body=blob, headers=h)
        r = conn.getresponse()
        status, body = r.status, r.read(600).decode("utf-8", "replace")
        etag = (dict(r.getheaders()).get("Etag") or "").strip('"')
    except Exception as e:
        return {"code": -1, "error": f"{type(e).__name__}: {e}"}
    finally:
        conn.close()
    return {"code": 0 if status == 200 else -1, "http": status, "body": body[:300],
            "etag": etag, "md5": md5, "md5_match": etag == md5,
            "seconds": round(time.time() - t0, 1), "size": size}


def _submit_archive(c: Client, csrf: str, *, title: str, tid: int, tag: str, desc: str,
                    filename: str, cid, size: int, cover: str | None,
                    dry: bool, neutral_mark: int = 0) -> dict:
    """第三步：add/v3 提交稿件。成功读 data.aid / data.bvid；code 412 = 风控。

    ⚠ 实测三条硬约束（2026-11-30 破）：
      videos[] 必须是 {filename, fileTitle, size, cid}，cid 必须是 **int**
      —— 字段名写 title 或 cid 传字符串都会得到 21001「参数错误」。
    """
    q = {"web_location": "333.1024", "t": str(int(time.time() * 1000)), "csrf": csrf}
    url = f"{MEMBER}/x/vu/web/add/v3?" + urllib.parse.urlencode(q)
    form = {
        "copyright": 1, "title": title, "tid": tid, "tag": tag, "desc": desc,
        "source": "", "cover": cover or "", "no_reprint": 1, "is_only_self": 0,
        "space_hidden": 2, "watermark": {"state": 0},
        "subtitle": {"open": 0, "lan": ""}, "dynamic": "", "dtime": 0,
        "mission_id": 0, "topic_id": 0, "topic_from": "", "custom_tags": [],
        "human_type2": 0, "web_os": 1,
        "videos": [{"filename": filename, "fileTitle": "p1", "desc": "",
                    "cid": int(cid), "size": int(size),
                    "is_4k": 0, "is_8k": 0, "is_hdr": 0}],
    }
    if neutral_mark:
        form["neutral_mark"] = int(neutral_mark)   # 1 = 含 AI 生成内容
    _preview("POST", url, {k: form[k] for k in ("title", "tid", "tag", "cover", "videos")})
    if dry:
        return {"code": 0, "dry_run": True, "would": {"method": "POST", "url": url, "json": form}}
    body = json.dumps(form, ensure_ascii=False).encode()
    h = c._headers(UPOS_REF, MEMBER)
    h["Content-Type"] = "application/json"
    j = c._do(urllib.request.Request(url, data=body, method="POST", headers=h))
    d = j.get("data") or {}
    if j.get("code") == 412:
        j["hint"] = "风控：检测到提交内容存在安全风险，请改标题/简介/标签后重试"
    if d.get("bvid"):
        j["aid"], j["bvid"] = d.get("aid"), d.get("bvid")
        j["url"] = f"https://www.bilibili.com/video/{d['bvid']}"
    return j


def cmd_upload(c: Client, path: str, title: str | None, tid: int, tag: str,
               desc: str, dry: bool, cover: str | None = None,
               no_submit: bool = False, ai_mark: int = 0) -> dict:
    """视频投稿三步闭环：preupload → 整文件 PUT → add/v3。全程无浏览器、无极验。
    --no-submit：走到 PUT 成功就停，不建稿件（可安全实测前两步）。"""
    bad = _need_login(c, "投稿")
    if bad:
        return bad
    csrf = _need_csrf(c)
    if not os.path.exists(path):
        return {"code": -1, "error": f"文件不存在：{path}"}
    name = os.path.basename(path)
    size = os.path.getsize(path)
    title = title or os.path.splitext(name)[0]
    out = {"file": name, "size": size, "title": title, "tid": tid, "tag": tag,
           "cover": cover}

    _announce("投稿·① 申请上传地址 preupload", name)
    hook = _preupload(c, name, size, csrf, dry)
    if dry:
        out.update(hook)
        out["stages"] = ["preupload", "PUT 整文件", "add/v3"]
        out["saved"] = _save_write("upload", out)
        return out
    if hook.get("code") not in (0, None) or "upos_uri" not in hook:
        out.update({"code": hook.get("code"), "http": hook.get("http"),
                    "message": hook.get("message"), "stage": "preupload"})
        detail = (hook.get("detail") or {})
        if isinstance(detail, dict) and detail.get("v_voucher"):
            out["v_voucher"] = detail["v_voucher"]
        if hook.get("code") == 601:
            out["hint"] = ("preupload 报 601「上传视频过快」= 时效性风控，过一会儿会自愈；"
                           "不是实名也不是权限问题，隔几分钟重跑即可。")
        out["saved"] = _save_write("upload", out)
        return out
    out["upos_uri"] = hook["upos_uri"]

    _announce("投稿·② 整文件 PUT 直传", f"{name} {size}B")
    put = _put_upos(hook, path, dry)
    out["put"] = put
    if put.get("code") != 0:
        out.update({"code": put.get("code"), "stage": "put", "message": put.get("body")})
        out["hint"] = "PUT 未返回 200，看 out.put.body 里的 upos 错误码；ETag 应等于文件 MD5"
        out["saved"] = _save_write("upload", out)
        return out

    filename = hook["upos_uri"].rsplit("/", 1)[-1].rsplit(".", 1)[0]
    out["filename"] = filename
    out["cid"] = hook["biz_id"]
    if no_submit:
        out.update({"code": 0, "stage": "put_done",
                    "hint": "只传不发布（--no-submit）。要真投稿，去掉这个开关重跑；"
                            "或直接拿 filename+cid 调 add/v3。",
                    "next": {"filename": filename, "cid": str(hook["biz_id"]),
                             "size": size, "title": title, "tid": tid}})
        out["saved"] = _save_write("upload", out)
        return out

    _announce("投稿·③ 提交稿件 add/v3", f"title={title} tid={tid}")
    sub = _submit_archive(c, csrf, title=title, tid=tid, tag=tag, desc=desc,
                          filename=filename, cid=int(hook["biz_id"]), size=size,
                          cover=cover, dry=False, neutral_mark=ai_mark)
    out.update({"code": sub.get("code"), "message": sub.get("message"),
                "http": sub.get("http"), "stage": "add_v3"})
    for k in ("aid", "bvid", "url", "hint"):
        if sub.get(k) is not None:
            out[k] = sub[k]
    out["saved"] = _save_write("upload", out)
    return out


# ---------------------------------------------------------------- 扫码登录

def cmd_login(timeout: int = 600) -> dict:
    """生成二维码 → 打印 PNG 路径 → 轮询直到登录或超时。"""
    import asyncio
    from playwright.async_api import async_playwright

    try:
        import qrcode
    except ImportError:
        return {"error": "缺少 qrcode：pip install qrcode pillow"}

    os.makedirs(STORE, exist_ok=True)
    qr_png = os.path.join(STORE, "qr.png")
    status_f = os.path.join(STORE, "qr-status.json")

    def st(**kw):
        kw["ts"] = time.strftime("%H:%M:%S")
        with open(status_f, "w", encoding="utf-8") as f:
            json.dump(kw, f, ensure_ascii=False, indent=1)

    async def run() -> dict:
        async with async_playwright() as p:
            ctx = await p.chromium.launch_persistent_context(
                PROFILE_DIR, headless=True,
                viewport={"width": 1440, "height": 1000}, locale="zh-CN", user_agent=UA)

            async def gen():
                r = await ctx.request.get(
                    "https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
                    headers={"Referer": HOME})
                j = await r.json()
                qrcode.make(j["data"]["url"]).resize((420, 420)).save(qr_png)
                return j["data"]["qrcode_key"]

            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(HOME, wait_until="domcontentloaded", timeout=60000)

            key, gens = await gen(), 1
            st(stage="qr_ready", gen=gens, png=qr_png)
            print(f"[二维码已生成] {qr_png}", flush=True)

            deadline, scanned = time.time() + timeout, False
            while time.time() < deadline:
                pr = await ctx.request.get(
                    f"https://passport.bilibili.com/x/passport-login/web/qrcode/poll?qrcode_key={key}",
                    headers={"Referer": HOME})
                d = (await pr.json()).get("data") or {}
                code = d.get("code")
                if code == 0:
                    jump = d.get("url") or ""
                    if jump:
                        try:
                            await page.goto(jump, wait_until="domcontentloaded", timeout=30000)
                        except Exception:
                            pass
                        await asyncio.sleep(2)
                    break
                if code == 86038:
                    key, gens = await gen(), gens + 1
                    st(stage="qr_ready", gen=gens, png=qr_png, note="refreshed")
                    print(f"[二维码过期，已刷新 #{gens}] {qr_png}", flush=True)
                    await asyncio.sleep(1)
                    continue
                if code == 86090:
                    scanned = True
                    st(stage="scanned_wait_confirm", gen=gens)
                await asyncio.sleep(2)

            ck = await ctx.cookies(HOME)
            jar = {c["name"]: c["value"] for c in ck}
            ok = "DedeUserID" in jar
            if ok:
                await ctx.storage_state(path=STATE)
                with open(COOKIE_JAR, "w", encoding="utf-8") as f:
                    json.dump(jar, f, ensure_ascii=False, indent=1)
            await ctx.close()
            st(stage="done", logged_in=ok, scanned=scanned, gens=gens, state=STATE if ok else None)
            return {"logged_in": ok, "scanned": scanned, "generations": gens,
                    "state": STATE if ok else None, "cookies": sorted(jar)}

    return asyncio.run(run())


# ---------------------------------------------------------------- helpers

def _strip(t: str | None) -> str:
    return re.sub(r"<[^>]+>", "", t or "")


def _date(ts) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else ""


def _dt(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else ""


# ---------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--out", default=os.path.join(STORE, "out.json"), help="JSON 输出路径")
    # --dry-run 是安全阀：写命令默认真发，加 --dry-run 只打印不发送
    # 用 SUPPRESS 让子命令的同名参数只在显式给出时才覆盖，避免把全局 --dry-run 冲掉
    common.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS,
                        help="只打印将要发送的 method/url/params，不真发（所有写命令必带）")

    ap = argparse.ArgumentParser(
        prog="bili.py",
        description="哔哩哔哩 数据读取 + 全功能写入（只依赖标准库，login 除外）",
        epilog="写命令：默认真的发出去；加 --dry-run 只打印请求。投币不可撤销。",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", default=None,
                    help="全局 dry-run（也可写在子命令后）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, help_, *args, **kw):
        p = sub.add_parser(name, parents=[common], help=help_, description=help_)
        for a, k in args:
            p.add_argument(*a, **k)
        return p

    # 只读
    s = sub.add_parser("search", parents=[common], help="搜索视频（wbi 签名，免登录）")
    s.add_argument("keyword")
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--order", default="totalrank",
                   choices=["totalrank", "click", "pubdate", "dm", "stow"])

    add("video", "视频详情（免登录）", (("bvid",), {}))
    add("user", "UP 主页（免登录）", (("mid",), {"type": int}))
    p = sub.add_parser("popular", parents=[common], help="热门榜（免登录）")
    p.add_argument("--limit", type=int, default=10)
    add("navnum", "投稿计数（免登录）", (("mid",), {"type": int}))
    sub.add_parser("whoami", parents=[common], help="检查登录态 / 硬币余额")

    p = add("subtitle", "读视频字幕 → 纯文本（需登录）", (("bvid",), {}),
            (("--p",), {"type": int, "default": 1, "dest": "page", "help": "第几 P，默认 1"}),
            (("--lang",), {"default": None, "help": "ai-zh / zh-Hans / 中文 …"}),
            (("--window",), {"type": int, "default": 30, "help": "多少秒合并成一段"}),
            (("--max-chars",), {"type": int, "default": None, "dest": "max_chars",
                                "help": "字数上限（唯一真正省 token 的杠杆）"}),
            (("--keep-music",), {"action": "store_true", "help": "保留 music>=0.5 的歌词行"}),
            (("--raw",), {"action": "store_true", "help": "附带原始 body[]"}))

    p = add("summary", "B站自带 AI 视频总结（需登录 + wbi）", (("bvid",), {}),
            (("--p",), {"type": int, "default": 1, "dest": "page"}),
            (("--outline",), {"type": int, "default": 6, "dest": "outline_max"}))

    p = add("comments", "读评论区", (("bvid",), {}),
            (("--pn",), {"type": int, "default": 0, "help": ">0 用 legacy 分页接口（ps 上限 20）"}),
            (("--sort",), {"default": "hot", "choices": ["hot", "time"]}),
            (("--limit",), {"type": int, "default": 20}))

    add("replies", "读某条评论的楼中楼", (("bvid",), {}), (("rpid",), {}),
        (("--pn",), {"type": int, "default": 1}),
        (("--limit",), {"type": int, "default": 20}))

    p = add("danmaku", "弹幕采样（免登录）", (("bvid",), {}),
            (("--p",), {"type": int, "default": 1, "dest": "page"}),
            (("--top",), {"type": int, "default": 15}),
            (("--head",), {"type": int, "default": 15}))

    p = add("dmlist", "私信会话列表（需登录；默认只回近 6 小时）",
            (("--size",), {"type": int, "default": 20}),
            (("--type",), {"type": int, "default": 1, "dest": "stype", "help": "1=用户 2=粉丝团"}),
            (("--hours",), {"type": float, "default": None, "help": "时间窗小时数，默认 6"}),
            (("--all",), {"action": "store_true", "dest": "show_all", "help": "不限时间，全给"}))

    add("dmhist", "私信历史（需登录；默认只回近 6 小时）", (("mid",), {"type": int}),
        (("--size",), {"type": int, "default": 20}),
        (("--hours",), {"type": float, "default": None, "help": "时间窗小时数，默认 6"}),
        (("--all",), {"action": "store_true", "dest": "show_all", "help": "不限时间，全给"}))

    p = add("archives", "我的稿件列表 + 一级分区 tid 表（需登录）",
            (("--pn",), {"type": int, "default": 1}),
            (("--ps",), {"type": int, "default": 5}))

    # 互动（写）
    p = add("like", "点赞 / 取消（写）", (("bvid",), {}),
            (("--undo",), {"action": "store_true", "help": "取消点赞（like=2；like=0 无效）"}))
    p = add("coin", "投币（写，不可撤销）", (("bvid",), {}),
            (("--num",), {"type": int, "default": 1, "help": "1 或 2"}),
            (("--force",), {"action": "store_true", "help": "余额不足也照发"}))
    p = add("fav", "收藏 / 取消（写）", (("bvid",), {}),
            (("--folder",), {"type": int, "default": None, "help": "收藏夹 id，默认第一个"}),
            (("--undo",), {"action": "store_true"}))
    p = add("follow", "关注 / 取关（写）", (("mid",), {"type": int}),
            (("--undo",), {"action": "store_true"}))
    p = add("triple", "一键三连（写，投币不可撤销）", (("bvid",), {}))
    p = add("share", "分享（写）", (("bvid",), {}))

    # 内容（写）
    p = add("comment", "发一级评论（写）", (("bvid",), {}), (("text",), {}),
            (("--sync-dynamic",), {"action": "store_true", "dest": "sync_dynamic"}))
    p = add("reply", "回复评论 / 楼中楼（写）", (("bvid",), {}), (("rpid",), {}), (("text",), {}))
    p = add("delcomment", "删除评论（写，删根连带楼中楼）", (("bvid",), {}), (("rpid",), {}))
    p = add("dm", "发私信 / 撤回（写）", (("mid",), {"type": int}), (("text",), {}),
            (("--recall",), {"default": None, "help": "填目标消息的 msg_key 即可撤回（120 秒内）"}))

    # 发布（写）
    p = add("dynamic", "发动态（写）", (("text",), {}),
            (("--image",), {"default": None, "help": "配图，最多 9 张（本实现 1 张）"}),
            (("--scene",), {"type": int, "default": 0, "help": "0=公开 1=仅粉丝"}))
    add("cover", "上传封面 → bfs://（写）", (("image",), {}))
    p = add("upload", "视频投稿：preupload → 整文件 PUT → add/v3（写，无浏览器）", (("file",), {}),
            (("--title",), {"default": None}),
            (("--tid",), {"type": int, "default": 36, "help": "一级分区，36=知识"}),
            (("--tag",), {"default": ""}),
            (("--desc",), {"default": ""}),
            (("--cover",), {"default": None, "help": "封面图路径（先跑 cover 拿 bfs://）"}),
            (("--no-submit",), {"action": "store_true", "dest": "no_submit",
                                "help": "只传不发布：PUT 成功就停，不建稿件"}),
            (("--ai-mark",), {"type": int, "dest": "ai_mark", "default": 0,
                              "help": "创作者声明：0 不标 / 1 含AI生成内容 / 2 含虚构演绎"}))

    lg = sub.add_parser("login", parents=[common], help="扫码登录")
    lg.add_argument("--timeout", type=int, default=600)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    a = ap.parse_args(argv)
    dry = bool(getattr(a, "dry_run", False))
    c = Client()
    c.ensure_buvid()
    cmd = a.cmd

    if cmd == "search":
        res = cmd_search(c, a.keyword, a.limit, a.order)
    elif cmd == "video":
        res = cmd_video(c, a.bvid)
    elif cmd == "user":
        res = cmd_user(c, a.mid)
    elif cmd == "popular":
        res = cmd_popular(c, a.limit)
    elif cmd == "navnum":
        res = cmd_navnum(c, a.mid)
    elif cmd == "whoami":
        res = cmd_whoami(c)
    elif cmd == "login":
        res = cmd_login(a.timeout)
    elif cmd == "subtitle":
        res = cmd_subtitle(c, a.bvid, a.page, a.lang, a.window, a.max_chars,
                           drop_music=not a.keep_music, raw=a.raw)
    elif cmd == "summary":
        res = cmd_summary(c, a.bvid, a.page, a.outline_max)
    elif cmd == "comments":
        res = cmd_comments(c, a.bvid, a.pn, a.sort, a.limit)
    elif cmd == "replies":
        res = cmd_replies(c, a.bvid, a.rpid, a.pn, a.limit)
    elif cmd == "danmaku":
        res = cmd_danmaku(c, a.bvid, a.page, a.top, a.head)
    elif cmd == "dmlist":
        res = cmd_dmlist(c, a.size, a.stype, 0 if a.show_all else a.hours)
    elif cmd == "dmhist":
        res = cmd_dmhist(c, a.mid, a.size, 0 if a.show_all else a.hours)
    elif cmd == "archives":
        res = cmd_archives(c, a.pn, a.ps)
    elif cmd == "like":
        res = cmd_like(c, a.bvid, a.undo, dry)
    elif cmd == "coin":
        res = cmd_coin(c, a.bvid, a.num, a.force, dry)
    elif cmd == "fav":
        res = cmd_fav(c, a.bvid, a.folder, a.undo, dry)
    elif cmd == "follow":
        res = cmd_follow(c, a.mid, a.undo, dry)
    elif cmd == "triple":
        res = cmd_triple(c, a.bvid, dry)
    elif cmd == "share":
        res = cmd_share(c, a.bvid, dry)
    elif cmd == "comment":
        res = cmd_comment(c, a.bvid, a.text, a.sync_dynamic, dry)
    elif cmd == "reply":
        res = cmd_reply(c, a.bvid, a.rpid, a.text, dry)
    elif cmd == "delcomment":
        res = cmd_delcomment(c, a.bvid, a.rpid, dry)
    elif cmd == "dm":
        res = cmd_dm(c, a.mid, a.text, a.recall, dry)
    elif cmd == "dynamic":
        res = cmd_dynamic(c, a.text, a.image, a.scene, dry)
    elif cmd == "cover":
        res = cmd_cover(c, a.image, dry)
    elif cmd == "upload":
        res = cmd_upload(c, a.file, a.title, a.tid, a.tag, a.desc, dry,
                         getattr(a, "cover", None), bool(getattr(a, "no_submit", False)),
                         int(getattr(a, "ai_mark", 0) or 0))
    else:
        ap.error("unknown command")
        return 2

    _emit(res, a.out)
    return 0 if res.get("code", 0) == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
