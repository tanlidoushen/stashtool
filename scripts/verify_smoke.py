"""Emby 面冒烟验收：断言 body 形状，不看状态码。

    python3 scripts/verify_smoke.py [--base http://127.0.0.1:8096] [--token ACCESS_TOKEN]

「全部 200」不代表通过：sjp 的 catch-all 对未知路径也返回 200 + 空 Items。
所以每条都解析 JSON / 检查字节数。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys

import httpx

FAILS: list[str] = []
CHECKS = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    print(("  ok   " if ok else "  FAIL ") + name + (f"  [{detail}]" if detail and not ok else ""))
    if not ok:
        FAILS.append(name)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8096")
    ap.add_argument("--admin-base", default="",
                    help="管理界面端口（双端口部署时用）；留空=与 --base 相同")
    ap.add_argument("--token", default="")
    ap.add_argument("--user", default="")
    ap.add_argument("--password", default="")
    args = ap.parse_args()
    base = args.base.rstrip("/")
    admin_base = (args.admin_base or args.base).rstrip("/")
    token = args.token
    c = httpx.Client(timeout=30.0, follow_redirects=False)

    print(f"== {base}")

    pub = c.get(f"{base}/emby/System/Info/Public")
    body = pub.json() if pub.headers.get("content-type", "").startswith("application/json") else {}
    check("System/Info/Public 是 Emby 形状（ServerName/Version/Id）",
          bool(body.get("ServerName")) and bool(body.get("Version")) and bool(body.get("Id")),
          str(body)[:120])
    check("System/Info/Public 带 Version/Id", bool(body.get("Version")) and bool(body.get("Id")))
    check("裸路径等价（/System/Info/Public）",
          c.get(f"{base}/System/Info/Public").json().get("Id") == body.get("Id"))

    no_token = c.get(f"{base}/emby/Users/0/Views")
    check("无 token 401", no_token.status_code == 401, str(no_token.status_code))

    if not token and args.user:
        login = c.post(f"{base}/emby/Users/AuthenticateByName", json={
            "Username": args.user, "Pw": args.password})
        data = login.json()
        token = data.get("AccessToken", "")
        check("登录返回 AccessToken", bool(token), str(data)[:120])
    if not token:
        print("  !! 没拿到 token，后续带 token 的检查跳过")
    headers = {"X-Emby-Token": token} if token else {}

    views = c.get(f"{base}/emby/Users/0/Views", headers=headers)
    vjson = views.json() if views.status_code == 200 else {}
    items = vjson.get("Items") or []
    check("Views 有媒体库磁贴", len(items) > 0, f"{len(items)} 项")
    check("Views 磁贴带 Id/Name", all(i.get("Id") and i.get("Name") for i in items))

    # THRU3D_GUID_IDS 开着时 /Views 把库磁贴 id 换成 32hex GUID 给 Android 客户端
    # （Dalvik UA），客户端再用同一串 GUID 取磁贴图。图片端点不还原 GUID 就 404
    # → 新客户端的媒体库封面全空，且只有这类客户端会踩到。
    if items:
        guid = hashlib.md5(str(items[0]["Id"]).encode()).hexdigest()
        dalvik = {"User-Agent": "Dalvik/2.1.0 (Linux; U; Android 14) smoke/1.0", **headers}
        gimg = c.get(f"{base}/emby/Items/{guid}/Images/Primary/0",
                     params={"maxWidth": 128, "maxHeight": 128}, headers=dalvik)
        check("GUID 库磁贴 id 也能取到封面图（Android/Dalvik 客户端）",
              gimg.status_code == 200 and str(gimg.headers.get("content-type", "")).startswith("image/")
              and len(gimg.content) > 500,
              f"{gimg.status_code} {gimg.headers.get('content-type')} {len(gimg.content)}B")

    scene_lib = next((i for i in items if i.get("CollectionType") == "movies"), None)
    if scene_lib:
        pid = scene_lib["Id"]
        listed = c.get(f"{base}/emby/Users/0/Items", headers=headers,
                       params={"ParentId": pid, "Limit": 3})
        lj = listed.json()
        got = lj.get("Items") or []
        check("Items 返回条目", len(got) > 0, str(lj)[:120])
        check("Items TotalRecordCount > 0", int(lj.get("TotalRecordCount") or 0) > 0)
        if got:
            first = got[0]
            check("条目 Id 是 scene-*", str(first.get("Id", "")).startswith("scene-"),
                  str(first.get("Id")))
            check("条目带 ImageTags.Primary", bool((first.get("ImageTags") or {}).get("Primary")))
            check("条目带 MediaSources", bool(first.get("MediaSources")))

            # 库条目详情（点击侧栏媒体库时网页端打的那条）：`HomeVideosView.getTabs()`
            # 直接读 `this.item.Subviews`，缺这个键整页 TypeError → 停在「重试」。
            lib_item = c.get(f"{base}/emby/Items/{pid}", headers=headers)
            lib_dto = lib_item.json() if lib_item.status_code == 200 else {}
            check("库条目详情带 Subviews（网页端 tab 依赖）",
                  isinstance(lib_dto.get("Subviews"), list) and len(lib_dto["Subviews"]) > 0,
                  str(lib_dto.get("Subviews"))[:120])
            check("库条目详情带 ChildCount",
                  int(lib_dto.get("ChildCount") or 0) > 0, str(lib_dto.get("ChildCount")))

            prefixes = c.get(f"{base}/emby/Items/Prefixes", headers=headers,
                             params={"ParentId": pid, "IncludeItemTypes": "Movie"})
            check("Items/Prefixes 回数组（字母跳转条）",
                  prefixes.status_code == 200 and isinstance(prefixes.json(), list),
                  f"{prefixes.status_code} {str(prefixes.json())[:60]}")

            # Thru3D（Android GUID 客户端）实际用的查询口径：Recursive=false 列目录、
            # 类型面板分页、管道拼接的多选、随机排序的稳定分页。任一条退化成「整库」
            # 或每页重抽，都能在这里抓到。
            dirs = c.get(f"{base}/emby/Users/0/Items", headers=headers,
                         params={"ParentId": pid, "Recursive": "false", "Limit": 10})
            djson = dirs.json() if dirs.status_code == 200 else {}
            ditems = djson.get("Items") or []
            check("Recursive=false 列库根目录（文件夹浏览）",
                  bool(ditems) and all(i.get("Type") == "Folder" for i in ditems),
                  f"{dirs.status_code} {[i.get('Type') for i in ditems][:5]}")

            genres = c.get(f"{base}/emby/Genres", headers=headers,
                           params={"UserId": "0", "Limit": 48})
            gj = genres.json() if genres.status_code == 200 else {}
            gitems = gj.get("Items") or []
            check("类型面板支持分页（Limit 生效）",
                  len(gitems) <= 48 and int(gj.get("TotalRecordCount") or 0) >= len(gitems),
                  f"{len(gitems)}/{gj.get('TotalRecordCount')}")
            if len(gitems) >= 2:
                names = [str(gitems[0].get("Name")), str(gitems[1].get("Name"))]
                full_total = int(lj.get("TotalRecordCount") or 0)

                def _genre_total(value: str) -> int:
                    rr = c.get(f"{base}/emby/Users/0/Items", headers=headers, params={
                        "ParentId": pid, "Recursive": "true", "IncludeItemTypes": "Movie,Video",
                        "Limit": 1, "Genres": value, "EnableTotalRecordCount": "true"})
                    return int(rr.json().get("TotalRecordCount") or 0)

                one_total = _genre_total(names[0])
                two_total = _genre_total("|".join(names))
                check("Genres 管道多选生效（不是整库）",
                      two_total <= one_total and two_total < full_total,
                      f"{names} 单={one_total} 双={two_total} 全库={full_total}")

            rnd: dict = {}
            for start in (0, 48):
                rr = c.get(f"{base}/emby/Users/0/Items", headers=headers, params={
                    "ParentId": pid, "Recursive": "true", "IncludeItemTypes": "Movie,Video",
                    "Limit": 48, "StartIndex": start, "SortBy": "Random", "RandomSeed": 12345})
                rnd[start] = [i.get("Id") for i in (rr.json().get("Items") or [])]
            check("随机排序按 RandomSeed 稳定分页（两页不重复）",
                  bool(rnd[0]) and not (set(rnd[0]) & set(rnd[48])),
                  f"{rnd[0][:2]} / {rnd[48][:2]}")

            # 「文件夹」tab：真 Emby（8096）是磁盘目录浏览，网页端发
            # `SortBy=IsFolder,Filename` + ParentId=<库>、不带 Recursive。
            # 旧 sjp 对这套请求回 0 条（tab 永远空）；这里必须出 Folder 型目录，
            # 点进去能取详情（ParentId/ChildCount）并继续列下一层。
            fv = c.get(f"{base}/emby/Users/0/Items", headers=headers,
                       params={"ParentId": pid, "SortBy": "IsFolder,Filename",
                               "Limit": 5})
            fj = fv.json() if fv.status_code == 200 else {}
            folders = [i for i in (fj.get("Items") or []) if i.get("Type") == "Folder"]
            check("文件夹 tab 返回 Folder 型目录", len(folders) > 0,
                  f"{fv.status_code} total={fj.get('TotalRecordCount')}")
            if folders:
                f0 = folders[0]
                check("目录卡片带 Id 与封面（PrimaryImageItemId）",
                      bool(f0.get("Id")) and bool(f0.get("PrimaryImageItemId")),
                      str(f0)[:120])
                fdet = c.get(f"{base}/emby/Items/{f0['Id']}", headers=headers)
                fdj = fdet.json() if fdet.status_code == 200 else {}
                check("目录详情带 ParentId 与 ChildCount",
                      fdet.status_code == 200 and bool(fdj.get("ParentId"))
                      and isinstance(fdj.get("ChildCount"), int),
                      str({k: fdj.get(k) for k in ("ParentId", "ChildCount")}))
                sub = c.get(f"{base}/emby/Users/0/Items", headers=headers,
                            params={"ParentId": f0["Id"], "Limit": 3})
                subj = sub.json() if sub.status_code == 200 else {}
                check("目录内可继续列条目",
                      sub.status_code == 200 and isinstance(subj.get("Items"), list)
                      and len(subj.get("Items") or []) > 0,
                      f"{sub.status_code} total={subj.get('TotalRecordCount')}")

            vf = c.get(f"{base}/emby/Library/VirtualFolders", headers=headers)
            vfj = vf.json() if vf.status_code == 200 else None
            check("Library/VirtualFolders 回裸数组（设置→媒体库页/Infuse）",
                  isinstance(vfj, list) and len(vfj) > 0
                  and bool((vfj[0] or {}).get("Locations")),
                  f"{vf.status_code} {str(vfj)[:80]}")

            low = c.get(f"{base}/emby/users/0/items", headers=headers,
                        params={"ParentId": pid, "Limit": 1})
            check("小写路径同样命中（大小写规范化）",
                  len((low.json().get("Items") or [])) > 0)

            # 子路由（include_router 进来的端点）也必须能小写命中：
            # FastAPI ≥0.165 会把 include_router 包成 _IncludedRouter，中间件
            # 拿不到模板就拿不到路径，表现为「大写正常、小写全落兜底」。
            low_panel = c.get(f"{base}/emby/years", headers=headers)
            panel_items = (low_panel.json() or {}).get("Items") or []
            check("小写命中子路由端点（/years）", len(panel_items) > 0,
                  f"{low_panel.status_code} {str(low_panel.json())[:80]}")
            low_plugin = c.get(f"{base}/emby/plugins", headers=headers)
            check("小写命中数组型端点（/plugins）", isinstance(low_plugin.json(), list),
                  f"{low_plugin.status_code} {type(low_plugin.json()).__name__}")

            # 插件页（个性化 / 个性化管理 / Stash 管理）：上游 sjp 原件，页面 HTML 与
            # 控制器 AMD 模块是两份文件，靠页面名精确查表分流。用 endswith("js")
            # 猜类型会把 HTML 请求当控制器发出去 → 视图永远 loading（点开就卡死）。
            for page_name, ctrl in (("customcssjs", "customcssjsjs"),
                                    ("customcssjs_provider", "customcssjs_providerjs"),
                                    ("sjp_admin", "sjp_adminjs")):
                page = c.get(f"{base}/web/ConfigurationPage", params={"name": page_name},
                             headers=headers)
                html = page.text
                ctrl_js = c.get(f"{base}/web/ConfigurationPage", params={"name": ctrl},
                                headers=headers).text
                check(f"插件页 {page_name} 发的是 HTML 且指向自己的控制器",
                      page.status_code == 200
                      and f'data-controller="__plugin/{ctrl}"' in html,
                      f"{page.status_code} {html[:80]!r}")
                check(f"控制器 {ctrl} 是 AMD 模块",
                      ctrl_js.lstrip().startswith(("define(", "\ufeffdefine("))
                      and "<html" not in ctrl_js[:200].lower(),
                      f"{ctrl_js[:60]!r}")

            sid = first["Id"]
            img = c.get(f"{base}/emby/Items/{sid}/Images/Primary", headers=headers)
            check("Primary 图是图片且非空",
                  img.status_code == 200 and img.headers.get("content-type", "").startswith("image/")
                  and len(img.content) > 1000,
                  f"{img.status_code} {img.headers.get('content-type')} {len(img.content)}B")

            pb = c.post(f"{base}/emby/Items/{sid}/PlaybackInfo", headers=headers)
            src = (pb.json().get("MediaSources") or [{}])[0]
            check("PlaybackInfo 带 DirectStreamUrl", bool(src.get("DirectStreamUrl")),
                  str(pb.json())[:120])

            # 拖动预览：Emby 客户端取 `Videos/{id}/index.bif?Width=320`（BIF 容器），
            # seek 时带 Range。回 catch-all JSON 时客户端会判成「无预览」。
            #
            # 采样多部再判定：刚扫进来的场景 Stash 还在后台生成雪碧图，BIF 会（正确地）
            # 回零帧；只盯某一部时这个检查就成了「看 Stash 队列脸色」的假红（实测
            # 2026-12-13：首条正好是 4 分钟前入库的场景，frames=0）。
            sample = got[:]
            if len(sample) < 6:
                more = c.get(f"{base}/emby/Users/0/Items", headers=headers,
                             params={"ParentId": pid, "Limit": 12})
                sample = (more.json() or {}).get("Items") or sample
            bif_ok = None
            bif_seen: list[str] = []
            for candidate in sample[:8]:
                probe = c.get(f"{base}/emby/Videos/{candidate['Id']}/index.bif", headers=headers,
                              params={"Width": 320})
                probe_body = probe.content or b""
                probe_frames = 0
                if probe_body[:8] == b"\x89BIF\r\n\x1a\n":
                    probe_frames = int.from_bytes(probe_body[12:16], "little")
                bif_seen.append(f"{candidate['Id']}:{probe.status_code}/{probe_frames}")
                if probe_frames > 0:
                    bif_ok = (probe, probe_body, probe_frames)
                    break
            if bif_ok is not None:
                bif, bif_body, bif_count = bif_ok
                check("BIF 拖动预览是二进制容器且带帧",
                      bif.status_code == 200
                      and bif.headers.get("content-type") == "application/octet-stream"
                      and bif_body[:8] == b"\x89BIF\r\n\x1a\n" and bif_count > 0,
                      f"{bif.status_code} {bif.headers.get('content-type')} frames={bif_count} "
                      f"{len(bif_body)}B")
            else:
                check("BIF 拖动预览是二进制容器且带帧", False,
                      "采样的场景都没有预览帧（Stash 可能还在生成雪碧图）：" + ", ".join(bif_seen[:6]))
            bif_range = c.get(f"{base}/emby/Videos/{sid}/index.bif", headers={**headers, "Range": "bytes=0-63"},
                              params={"Width": 320})
            check("BIF 支持 Range（seek 时客户端按段取）",
                  bif_range.status_code == 206 and len(bif_range.content) == 64,
                  f"{bif_range.status_code} {len(bif_range.content)}B")

            # 详情页「剧照」横条：{Images:[{ImageIndex,ImageTag}]}，有番号的片会多出 avdb-* 剧照
            ef = c.get(f"{base}/emby/Plugins/AvdbMagicTools/Items/{sid}/ExtraFanart",
                       headers=headers)
            ef_images = (ef.json() or {}).get("Images") if ef.status_code == 200 else None
            check("ExtraFanart 回 Images 数组且每项带 ImageIndex/ImageTag",
                  isinstance(ef_images, list) and all(
                      isinstance(i.get("ImageIndex"), int) and i.get("ImageTag")
                      for i in ef_images),
                  f"{ef.status_code} {str(ef_images)[:120]}")
            avdb_still = next((i for i in (ef_images or [])
                               if str(i.get("ImageTag", "")).startswith("avdb-")), None)
            if avdb_still:
                still = c.get(f"{base}/emby/Items/{sid}/Images/Backdrop/"
                              f"{avdb_still['ImageIndex']}?tag={avdb_still['ImageTag']}",
                              headers=headers)
                check("avdb 剧照图可取（Backdrop + avdb- tag）",
                      still.status_code == 200
                      and still.headers.get("content-type", "").startswith("image/"),
                      f"{still.status_code} {still.headers.get('content-type')} {len(still.content)}B")

            # 流是 GB 级：用 Range 只取前 1KB，且不读 body（否则 httpx 会下载整部片）
            with c.stream("GET", f"{base}/emby/Videos/{sid}/stream",
                          headers={**headers, "Range": "bytes=0-1023"}) as st:
                check("stream 支持 Range（200/206）或 302 直链透传",
                      st.status_code in {200, 206, 302},
                      f"{st.status_code} {st.headers.get('content-type')}")
                loc = st.headers.get("location") or ""
                check("stream 302 时 Location 是绝对直链",
                      st.status_code != 302 or loc.startswith(("http://", "https://")),
                      loc[:110])
                check("stream 是视频类型或直链",
                      st.status_code == 302
                      or (st.headers.get("content-type") or "").startswith("video/"),
                      st.headers.get("content-type"))

    unk = c.get(f"{base}/emby/Definitely/Not/A/Route", headers=headers)
    check("未知路径不崩（空 Items 或 404）",
          unk.status_code in {200, 404} and unk.headers.get("x-stashtool-unhandled") in {"1", None})

    # 网页端**没有**上游 Emby 兜底：本地缺的静态资源必须 404，绝不能偷偷代理
    miss = c.get(f"{base}/web/definitely-not-a-local-asset.js", headers=headers)
    check("网页端缺文件回 404（无上游透传兜底）",
          miss.status_code == 404, f"{miss.status_code} {miss.headers.get('content-type')}")

    # 端口分离：Emby 端口不该开管理界面，管理端口不该出 /emby（都验一遍）
    if admin_base != base:
        off = c.get(f"{base}/admin", headers=headers)
        check("Emby 端口不开管理界面", off.status_code == 404, str(off.status_code))
        off2 = c.get(f"{admin_base}/emby/System/Info/Public", headers=headers)
        check("管理端口不出 Emby 协议面", off2.status_code == 404, str(off2.status_code))
        idx = c.get(f"{admin_base}/")  # client 全局 follow_redirects=False
        check("管理端口根路径 302 → /admin",
              idx.status_code == 302 and idx.headers.get("location") == "/admin",
              f"{idx.status_code} {idx.headers.get('location')}")
        health = c.get(f"{admin_base}/health")
        hj = health.json() if health.status_code == 200 else {}
        check("管理端口 /health 自报端口分工", bool(hj.get("admin_port")), str(hj)[:100])

    status = c.get(f"{admin_base}/admin/api/status", headers=headers)
    sj = status.json() if status.status_code == 200 else {}
    check("admin 状态可读", status.status_code == 200, str(status.status_code))
    check("admin 看到 Stash 已连接", bool((sj.get("stash") or {}).get("connected")),
          str(sj.get("stash"))[:120])

    sl = c.get(f"{admin_base}/admin/api/stream-link", headers=headers)
    slj = sl.json() if sl.status_code == 200 else {}
    check("直链加速状态可读（模式 + 缓存）",
          sl.status_code == 200 and slj.get("mode") in {"redirect", "alist", "cd2", "proxy"}
          and isinstance(slj.get("cache", {}).get("entries"), int),
          str(slj)[:130])
    check("直链状态列出 CD2 基址（按协议选地址用）",
          isinstance(slj.get("bases"), list)
          and all(b.get("scheme") in {"http", "https"} for b in slj.get("bases") or []),
          str(slj.get("bases"))[:130])
    sid = locals().get("sid") or ""
    if sid:
        slt = c.get(f"{admin_base}/admin/api/stream-link/test?scene={sid.split('-', 1)[-1]}",
                    headers=headers)
        stj = slt.json() if slt.status_code == 200 else {}
        check("直链试算回场景路径（不抛 500）",
              slt.status_code == 200 and bool(stj.get("path")), str(stj)[:130])
        check("直链试算给出两种协议各自的地址（cd2 模式）",
              stj.get("mode") != "cd2"
              or set((stj.get("urls") or {}).keys()) == {"http", "https"},
              str(stj.get("urls"))[:130])
        probe = c.get(f"{admin_base}/admin/api/stream-link/probe"
                      f"?scene={sid.split('-', 1)[-1]}", headers=headers)
        pj = probe.json() if probe.status_code == 200 else {}
        check("直链基址探测端点可用（逐个地址回可播状态）",
              probe.status_code == 200 and isinstance(pj.get("results"), list)
              and all("ok" in r and "ms" in r for r in pj.get("results") or []),
              str(pj)[:130])
    else:
        check("直链试算回场景路径（不抛 500）", False, "没有场景 id（缺 token 或库为空）")

    # ---- StashDB 浏览（docs/90）：形状 + 端口隔离。
    # 离线/未配置时端点回 200 + {error: …}（错误不静默），所以判据是「二选一」，
    # 不要求一定有数据 —— 否则 CI 里没有网络会假红。
    dcfg = c.get(f"{admin_base}/admin/api/stashdb/config", headers=headers)
    dcj = dcfg.json() if dcfg.status_code == 200 else {}
    check("StashDB 配置可读（base/imageBase/perPage/tagSearch）",
          dcfg.status_code == 200 and isinstance(dcj.get("base"), str)
          and bool(dcj.get("imageBase")) and isinstance(dcj.get("perPage"), int)
          and isinstance(dcj.get("tagSearch"), dict),
          str(dcj)[:140])
    dwin = c.post(f"{admin_base}/admin/api/stashdb/window", headers=headers,
                  json={"scope": {"text": "zzz-no-such-scene"}, "view": {}, "from": 0,
                        "count": 250, "all": True, "page": 1, "perPage": 20})
    dwj = dwin.json() if dwin.status_code == 200 else {}
    data_shape = (isinstance(dwj.get("scenes"), list) and isinstance(dwj.get("total"), int)
                  and isinstance(dwj.get("window"), dict))
    err_shape = dwj.get("error") in {"not_configured", "not_authorized", "upstream_failed"}
    check("StashDB 窗口端点回数据或明确错误（零结果 200，不静默）",
          dwin.status_code == 200 and (data_shape or err_shape), str(dwj)[:140])
    dtag = c.get(f"{admin_base}/admin/api/stashdb/tag-search?q=anal&limit=3", headers=headers)
    dtj = dtag.json() if dtag.status_code == 200 else {}
    check("StashDB 标签搜索端点可用（enabled + results 数组）",
          dtag.status_code == 200 and isinstance(dtj.get("enabled"), bool)
          and isinstance(dtj.get("results"), list), str(dtj)[:140])
    # 下载管理（docs/95）：状态与列表端点必须能读（调度器未启用时也照常回）
    ddl = c.get(f"{admin_base}/admin/api/downloads/status", headers=headers)
    ddlj = ddl.json() if ddl.status_code == 200 else {}
    check("下载管理状态可读（enabled + config + stats）",
          ddl.status_code == 200 and isinstance(ddlj.get("enabled"), bool)
          and isinstance(ddlj.get("config"), dict) and isinstance(ddlj.get("stats"), dict),
          str(ddlj)[:140])
    dlist = c.get(f"{admin_base}/admin/api/downloads", headers=headers)
    dlistj = dlist.json() if dlist.status_code == 200 else {}
    check("下载任务列表可读（items 数组）",
          dlist.status_code == 200 and isinstance(dlistj.get("items"), list),
          str(dlistj)[:140])
    dfav = c.get(f"{admin_base}/admin/api/stashdb/fav-tags", headers=headers)
    dfj = dfav.json() if dfav.status_code == 200 else {}
    check("StashDB 收藏标签可读（tags 数组）",
          dfav.status_code == 200 and isinstance(dfj.get("tags"), list), str(dfj)[:140])
    # 演员详情页（docs/90 §13）：非法 UUID 必须 400（参数校验不靠上游），
    # 合法的陌生 UUID 回 404 not_found 或「未配置/未授权/上游失败」的明确错误（不静默空对象）。
    dperf = c.get(f"{admin_base}/admin/api/stashdb/performer/not-a-uuid", headers=headers)
    dpj = dperf.json() if dperf.status_code == 400 else {}
    check("StashDB 演员详情端点校验 id（非法 UUID → 400 bad_request）",
          dperf.status_code == 400 and dpj.get("error") == "bad_request", str(dpj)[:140])
    dmiss = c.get(
        f"{admin_base}/admin/api/stashdb/performer/00000000-0000-4000-8000-000000000000",
        headers=headers)
    dmj = dmiss.json() if dmiss.status_code in (200, 404) else {}
    miss_ok = (dmiss.status_code == 404 and dmj.get("error") == "not_found") or (
        dmiss.status_code == 200
        and dmj.get("error") in {"not_configured", "not_authorized", "upstream_failed"})
    check("StashDB 演员详情端点回 404 或明确错误（不静默）", miss_ok, str(dmj)[:140])
    # 工作室详情页（docs/90 §14）：同口径两条
    dsid = c.get(f"{admin_base}/admin/api/stashdb/studio/not-a-uuid", headers=headers)
    dsj = dsid.json() if dsid.status_code == 400 else {}
    check("StashDB 工作室详情端点校验 id（非法 UUID → 400 bad_request）",
          dsid.status_code == 400 and dsj.get("error") == "bad_request", str(dsj)[:140])
    dsm = c.get(
        f"{admin_base}/admin/api/stashdb/studio/00000000-0000-4000-8000-000000000000",
        headers=headers)
    dsmj = dsm.json() if dsm.status_code in (200, 404) else {}
    smiss_ok = (dsm.status_code == 404 and dsmj.get("error") == "not_found") or (
        dsm.status_code == 200
        and dsmj.get("error") in {"not_configured", "not_authorized", "upstream_failed"})
    check("StashDB 工作室详情端点回 404 或明确错误（不静默）", smiss_ok, str(dsmj)[:140])
    if admin_base != base:
        off3 = c.get(f"{base}/admin/api/stashdb/config", headers=headers)
        check("Emby 端口不出 StashDB 管理端点", off3.status_code == 404, str(off3.status_code))

    print(f"\n== {CHECKS - len(FAILS)}/{CHECKS} 通过")
    if FAILS:
        print("失败：" + "，".join(FAILS))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
