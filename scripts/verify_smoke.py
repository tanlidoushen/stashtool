"""Emby 面冒烟验收：断言 body 形状，不看状态码。

    python3 scripts/verify_smoke.py [--base http://127.0.0.1:8096] [--token ACCESS_TOKEN]

「全部 200」不代表通过：sjp 的 catch-all 对未知路径也返回 200 + 空 Items。
所以每条都解析 JSON / 检查字节数。
"""
from __future__ import annotations

import argparse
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

            # 插件页（个性化 / 个性化管理 / Stash 管理）：本仓库不分发 Emby 与第三方
            # 插件的页面资源。有资源时按页面名精确发原件（HTML + 自己的控制器）；
            # 没有时页面 302 到 /admin、控制器回一个空 AMD 模块（视图不会卡在 loading）。
            for page_name, ctrl in (("customcssjs", "customcssjsjs"),
                                    ("customcssjs_provider", "customcssjs_providerjs"),
                                    ("sjp_admin", "sjp_adminjs")):
                page = c.get(f"{base}/web/ConfigurationPage", params={"name": page_name},
                             headers=headers)
                html = page.text
                ctrl_js = c.get(f"{base}/web/ConfigurationPage", params={"name": ctrl},
                                headers=headers).text
                page_ok = (
                    page.status_code == 200
                    and f'data-controller="__plugin/{ctrl}"' in html
                ) or (
                    page.status_code in (301, 302, 303)
                    and "/admin" in (page.headers.get("location") or "")
                )
                check(f"插件页 {page_name} 指向自己的控制器（或跳管理界面）", page_ok,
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
    sid = locals().get("sid") or ""
    if sid:
        slt = c.get(f"{admin_base}/admin/api/stream-link/test?scene={sid.split('-', 1)[-1]}",
                    headers=headers)
        stj = slt.json() if slt.status_code == 200 else {}
        check("直链试算回场景路径（不抛 500）",
              slt.status_code == 200 and bool(stj.get("path")), str(stj)[:130])
    else:
        check("直链试算回场景路径（不抛 500）", False, "没有场景 id（缺 token 或库为空）")

    print(f"\n== {CHECKS - len(FAILS)}/{CHECKS} 通过")
    if FAILS:
        print("失败：" + "，".join(FAILS))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
