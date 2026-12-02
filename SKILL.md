---
description: 哔哩哔哩全功能 CLI：搜视频 / 详情 / UP 主页 / 热门榜 / 字幕转文本 / AI 总结 / 评论区 / 楼中楼 / 弹幕 / 私信，以及登录后的点赞、投币、收藏、关注、三连、分享、发评论、回复楼中楼、删评论、发私信、发动态、上传封面、投稿。28 个子命令，只依赖标准库。
whenToUse: 需要查 B 站数据、从视频里提取内容（字幕 / AI 总结 / 弹幕 / 评论），或登录后做互动与发布（点赞、投币、收藏、关注、三连、评论、楼中楼、私信、动态、投稿）时。
---

# 哔哩哔哩 全功能 CLI

> 这份是开源版：ili.py + 本文档。命令总表、完整踩坑记录、投稿链路都在这里。
> 只看怎么用请读 README.md；想知道每个坑怎么踩出来的，往下看。

脚本是本文件同目录的 `bili.py`，**只依赖 Python 3 标准库**（只有 `login` 需要 playwright + qrcode）。
所有命令输出 JSON，默认写 `./.bili/out.json` 并同时打印到 stdout；`--out <路径>` 可改。

## 立刻能跑

> **前置：必须在放着 `.bili/` 的目录里执行**（登录态、cookie 都在那儿）。
> 换目录时用 `BILI_HOME=/path/to/.bili python bili.py ...`，否则 `whoami` 会报 `-101 isLogin:false`，看着像掉登录，其实只是读不到 cookie。

```bash
python bili.py whoami                                 # 登录态 + 硬币余额（动手前先跑）
python bili.py video BV1RPET6tEp2                     # 视频详情（免登录）
python bili.py subtitle BV1RPET6tEp2                  # 字幕 → 纯文本（最省 token 的内容提取）
python bili.py comment BV1RPET6tEp2 "test" --dry-run  # 写操作先 dry-run，只看要发的请求
```

## 🚨 安全阀：`--dry-run`

**写命令默认是真的发出去的。** 任何写命令加 `--dry-run` 就只打印「即将执行的 method/url/params」，一个字节都不发送，结果落盘 `.bili/writes/`。

```bash
python bili.py --dry-run like BV1RPET6tEp2   # 全局位置
python bili.py like BV1RPET6tEp2 --dry-run   # 子命令后也行，两种等价
```

上线新命令 / 不确定参数 / 第一次对某个 BV 操作时，**先 dry-run 看一眼 URL 和 params 再真发**。
投币、三连、投稿没有 dry-run 之外的后悔药。

## 命令总表

只读（14 个，除标注外都免登录）：

| 命令 | 作用 | 需登录 | 写 | 已验证 |
|---|---|---|---|---|
| `search "关键词" [--limit N] [--order totalrank\|click\|pubdate\|dm\|stow]` | 视频搜索（wbi 签名） | 否 | 否 | ✅ |
| `video <bvid>` | 视频详情 + stat | 否 | 否 | ✅ |
| `user <mid>` | UP 主页（昵称/等级/粉丝/投稿数） | 否 | 否 | ✅ |
| `popular [--limit N]` | 热门榜（ps 上限 50） | 否 | 否 | ✅ |
| `navnum <mid>` | 只取投稿/专栏/动态计数 | 否 | 否 | ✅ |
| `whoami` | 登录态 + 硬币余额 `money` | **是**（未登录 exit 1） | 否 | ✅ |
| `subtitle <bvid> [--p N] [--lang ai-zh] [--window 30] [--max-chars N] [--keep-music] [--raw]` | 字幕轨 → 带 `[mm:ss]` 的纯文本 | 否（未登录 `exit 0` 但 `tracks=[]`） | 否 | ✅ |
| `summary <bvid> [--p N] [--outline 6]` | B 站自带 AI 视频总结（最省 token 的「这视频讲什么」） | **是** | 否 | ✅ 接口通；不是每个视频都有（`result_type=0` = 没有） |
| `comments <bvid> [--sort hot\|time] [--pn N] [--limit N]` | 评论区（mode 3=热度 / 2=时间） | 否 | 否 | ✅ |
| `replies <bvid> <rpid> [--pn 1] [--limit N]` | 某条评论的楼中楼 | 否 | 否 | ✅ |
| `danmaku <bvid> [--p N] [--top 15] [--head 15]` | 弹幕采样（已滤掉「干杯」问候噪声） | 否 | 否 | ✅ |
| `dmlist [--size 20] [--type 1]` | 私信会话列表 | **是** | 否 | ✅ |
| `dmhist <mid> [--size N]` | 与某人的私信历史 | **是** | 否 | ✅ |
| `archives [--pn 1] [--ps 5]` | 我的稿件列表 + **一级分区 tid 表**（投稿选分区用它） | **是** | 否 | ✅ |

写（13 个）：

| 命令 | 作用 | 需登录 | 写 | 已验证 |
|---|---|---|---|---|
| `like <bvid> [--undo]` | 点赞 / 取消（`like=1` 赞，`like=2` 取消） | **是** | **是** | ✅ 真发 + 回读 `archive/relation.like` |
| `coin <bvid> [--num 1\|2] [--force]` | 投币（`multiply` 只收 1/2） | **是** | **是** | ⚠️ 协议 live 验证过；本机余额 0，真发被 `-104` 前置拦住，一枚没花 |
| `fav <bvid> [--folder ID] [--undo]` | 收藏 / 取消（`rid` 必须是 aid） | **是** | **是** | ✅ 真发 + 回读 `favorite` |
| `follow <mid> [--undo]` | 关注 / 取关 | **是** | **是** | ✅ 真发 + 回读 `attribute` 0↔2 |
| `triple <bvid>` | 一键三连（独立合并接口） | **是** | **是** | ✅ 真发 `code 0`，`{like:true,coin:false,fav:true}`（余额 0 时 coin 单项失败不阻断） |
| `share <bvid>` | 分享计数 | **是** | **是** | ✅ 真发 `code 0` |
| `comment <bvid> "内容" [--sync-dynamic]` | 发一级评论 | **是** | **是** | ✅ 真发拿到 rpid，`comments` 回读可见 |
| `reply <bvid> <rpid> "内容"` | 回复评论 / 楼中楼（root/parent 自动算） | **是** | **是** | ✅ 两个分支都实测（回复一级评论 / 回复楼中楼） |
| `delcomment <bvid> <rpid>` | 删评论（删根连带所有楼中楼） | **是** | **是** | ✅ 真发 `code 0` + 回读 `reply/main` 确认消失 |
| `dm <mid> "内容"` / `dm <mid> "" --recall <msg_key>` | 发私信 / 撤回（120 秒硬窗口） | **是** | **是** | ✅ 发送真发 `code 0`；撤回的「成功」路径未验证（自测被 `21026 不能给自己发` 挡住） |
| `dynamic "内容" [--image a.png] [--scene 0]` | 发动态（三步：传图 → submit_check → 发布） | **是** | **是** | ⚠️ 只验证到传图（`upload_bfs` `code 0`）与 `submit_check`；真发布返回 `-400`，**参数还差一截，别当能用** |
| `cover <图片>` | 上传封面 → `bfs://<hash>.png`（喂给投稿） | **是** | **是** | ✅ 真发 `code 0`，拿到 `bfs://667dee95….png` |
| `upload <文件> [--title] [--tid 36] [--tag] [--desc] [--cover x.png]` | 视频投稿三步闭环：preupload → 整文件 PUT → add/v3 | **是** | **是** | ✅ 前两步真发跑通（PUT 200、ETag=文件MD5）；`add/v3` 字段结构已过服务端，见下「投稿链路」 |

登录（1 个）：`login [--timeout 600]` —— 扫码登录，输出 `qr.png` 并轮询。

## 投稿链路（2026-11-30 打通，三步）

`upload` 一条命令走完，也可以拆开单独跑：

1. **preupload**：`GET member.bilibili.com/preupload?name=&size=&r=upos&profile=ugcfx/bup&ssl=0&version=2.14.0&build=2140000&csrf=<bili_jct>` → 200 拿 `endpoint`/`endpoints`/`upos_uri`/`biz_id`/`auth`/`chunk_size`/`threads`。拿不到 `uri`+`upload_token` 说明只给旧线路（本账号就是），别去试 `/upload/multipart/part`。
2. **整文件 PUT**：`PUT https://<endpoint 去掉前导 //>/<upos_uri 去掉 upos://>`，头 `X-Upos-Auth`（原样）+ `Content-Length`（文件字节数）+ `Origin`/`Referer` = `https://member.bilibili.com/york/videoup/`，body 全量字节。**200 + `ETag` == 文件 MD5 才算成功**。10.7MB / 50.7 秒。
3. **add/v3**：`POST member.bilibili.com/x/vu/web/add/v3?web_location=333.1024&t=<ms>&csrf=`，JSON body。`videos[0].filename` = `upos_uri` 最后一段去扩展名，`videos[0].cid` = `preupload.biz_id`。成功读 `data.aid` / `data.bvid`；`code 412` 是内容风控。

分区 `tid` 只能从 `GET /x/web/archives` 的 `data.type[]` 拿（无独立分区接口）：4游戏 160生活 5娱乐 181影视 3音乐 36知识 188科技 1动画 155时尚 129舞蹈 13番剧 177纪录片 119鬼畜 167国创 11电视剧 23电影 202资讯 211美食 217动物圈 223汽车 234运动。

封面走 `cover <图片>`（aicover 通道，csrf 放**表单字段**）拿 `bfs://<hash>.png`，再 `upload ... --cover <bfs地址>`。

## 必踩的坑（原有）

1. **搜索结果里有广告位，`bvid` 是空串**：`search` 返回约 20 条里有 2 条 `bvid:""`（推广位）。**按下标硬取会拿到空串**，用前先过滤 `if x["bvid"]`。
2. **搜索关键词里的空格**：必须编码成 `%20`。`urllib.parse.urlencode` 默认编成 `+`，B 站搜索接口收到后返回 **`code:0` 但 `result` 为空、`numResults: null`**——不报错，只是静默没数据。脚本已用 `quote_via=urllib.parse.quote` 修掉，自己写签名时别忘。
3. **wbi 签名**：取 `img_url` 与 `sub_url` 的文件名（去扩展名）拼接，按 64 位混淆表重排取前 32 位得 `mixin_key`；参数排序 → 值里过滤 `!'()*` → 追加 `wts` → `w_rid = md5(query + mixin_key)`。**签名用的 query 与最终请求的 query 必须编码方式一致**，否则校验失败。
4. **Windows 控制台 GBK**：Python print 中文会乱码。脚本已 `sys.stdout.reconfigure(encoding="utf-8")`，但仍建议**读 JSON 文件、不要读 stdout**。

## 新踩出来的坑（v2 补充）

5. **`/x/player/v2` 会串台，必须用 wbi 版**。不带签名的 `player/v2` 有时返回**别的视频的字幕**，而 `code` 仍然是 `0`——不报错，数据是错的。对照实测：裸请求 6 次错 4 次，`wbi/v2` 6 次全对。`subtitle` 已经固定走 wbi，并且额外做两道所有权校验（ai-zh 的 url 路径内嵌 `<aid><cid>`；字幕末条 `to` 不能超过**该分 P** 时长 ×1.2+5，多 P 视频用合集总时长等于没校验）。
6. **`reply/detail` 的 `-400` 不能当删除判据**。评论不存在（`12006`）、被审核折叠、`oid` 传错，都可能返回 `-400 请求错误`。**判断删除成功必须回读 `reply/main` 看 rpid 还在不在**，而且刚删完那一瞬会拿到旧快照，要重试几次（脚本已重试 4 次 × 2.5s）。
7. **投稿卡的是极验，不是实名** —— **已在 2026-11-30 打通，此条降级为历史**。`preupload` 的 `601`「您上传视频过快」是**时效性风控、会自愈**，不是永久封锁；实测同一天上午 406/601、下午直接 200。真正的链路是 **preupload(旧线路) → 整文件单次 PUT → add/v3**，全程无浏览器、无极验。要点：`PUT https://<endpoint去//>/<upos_uri去upos://>`，头带 `X-Upos-Auth: <preupload.auth 原样，绝不能 urldecode>` + **显式 `Content-Length`** + `Origin/Referer: member.bilibili.com`，body 是全量文件字节；返回 200 且 `ETag` 等于文件 MD5 才算真传上。**不要走 `?uploads` 分片**：`POST ?uploads` 稳定 400（`ec 400001004`），`PUT ?uploads` 空 body 稳定 411（`MissingContentLength`），新线路 `/upload/multipart/part` 要 `upload_token` 而本账号 preupload 不给。细节与失败矩阵见 `docs/recon/upload.md` §2.3.0。
8. **失效 cookie 会静默劣化评论接口**。同一个 `reply/main`：无 cookie 返回 20 条，带**死** SESSDATA 只返回 3 条且 `is_end=true`——不报错。`comments` 先探 `nav`，`-101` 就主动丢掉 cookie 再读。
9. **改签名的坑**：`face/update` 的 URL 是 `/x/member/web/face/update`（没有 `upload`），早前写成 `/face/upload` 得到 404，误判成"头像传不了"。multipart 字段名是 `face`，`csrf` 必须在 query。
10. **改昵称要 6 硬币**：`/x/member/web/update` 改昵称会扣 6 枚硬币，余额不足直接失败。**本 CLI 没有这个命令**，遇到「改昵称」需求别硬试。
11. **`-352 风控回退`**：`space/wbi/acc/info` 这类接口会因缺浏览器上下文（`dm_img_*` 参数）返回 `-352`。`user` 命令已自动回退到 `x/web-interface/card`，返回里 `source` 字段会写明走的是 `acc_info` 还是 `card_fallback`，`acc_info_code` 保留原始失败码。
12. **正文里的 `@` 会被贪婪解析成 at**：`comment` / `reply` 的正文只要出现 `@`，服务端就把紧跟其后的词拿去匹配**已存在的用户名**。实测写「被@过来」→ 响应 `at_name_to_mid` 变成 `{"某UP主": 123456, "过来": 6763821}`，等于凭空 @ 了一个陌生人（真有人叫「过来」）。**要在正文里写 `@` 又不触发，就在 `@` 后面加一个空格**（实测「甲@ 空格」不出现在 `at_name_to_mid` 里，「乙@某UP主」正常生效）。发完务必看响应里的 `at_name_to_mid`，多出意外名字就 `delcomment` 重发。

## 写操作红线

- **投币不可撤销**，且 `nav.money` 在投币成功后**紧跟一次读还是旧值**——不能用它判断成功与否，要看 `code==0` + `archive/coins.multiply`。余额不足脚本会在**发送前**拦住（要跳过加 `--force`）。
- **三连没有 undo 参数**，投币那一项无法回退；撤销只能分别打 `like --undo` 和 `fav --undo`。
- **删根评论会连带删掉它下面所有楼中楼**，且不可恢复。
- **私信撤回硬限 120 秒**，超过就是 `cannotRecallAfterTwoMinutes`；「对方主动回复或关注你前，最多发送 1 条消息」——陌生人只能发一条。
- **高频写会触发服务端注销**：cookie 全在、`SESSDATA` 也没过期，但全站返回 `-101`。写操作之间留 2–3 秒，**遇到 `-101` 立刻停手重新扫码登录**，别接着怼。
- **收藏的 `rid` 必须是 aid 不是 bvid**；`fav/resource/deal` 的 `data.success_num` 恒为 0，不能当判据，要回读 `archive/relation.favorite`。
- **发一级评论 `oid` 必须是数字 aid**，传 BV 会静默失败；`code 0` + rpid 只代表服务端收下了，**不等于公开可见**（可能被折叠成 `state:17`）。要确认就 `comments` 回读。
- 楼中楼的 root/parent 规则（脚本已自动算）：**回复一级评论 R → root=R parent=R；回复楼中楼 C（其 root=R）→ root=R parent=C**。服务端会自动加 `回复 @昵称 :` 前缀，别自己再加一遍。

## 输出约定

- 所有命令输出 JSON，成功时 `code: 0`。
- 每个写命令执行前打印一行 `即将执行：<动作> 目标=<bvid/mid>`，随后打印 method/url/params。
- 写结果落盘 `.bili/writes/<cmd>-<时间戳>.json` + `.bili/last-write.json`，含 method / url / params。**注意 `sent` 字段只在部分命令里有**（`_write` 路径），`_write_multipart`（cover/upload）与 GET 类写入没有，别无条件依赖它。
- 失败时保留服务端 `message` 原文，不要吞掉——风控码（`-352` / `-101`）本身就是结论。
- 数据目录由环境变量 `BILI_HOME` 决定，默认**当前工作目录**下的 `.bili/`（cookie、登录态、二维码、写操作日志）。

  ⚠️ **登录态跟 cwd 走**：cookie 存在 `.bili/cookies.json`，所以必须在**放着 `.bili/` 的那个目录**里执行，否则 `whoami` 会报 `code -101 / isLogin false`，看起来像"掉登录"其实是读不到 cookie。要么 `cd` 到那里再跑，要么 `BILI_HOME=/path/to/.bili` 指过去。判断方法：`whoami` 里的 `has_state_file` 为 `false` 就说明走错目录了。
