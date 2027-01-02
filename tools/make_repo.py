#!/usr/bin/env python3
"""扫描 debs/ 目录，生成 apt 越狱源索引。

产出（仓库根目录）：
    Packages, Packages.gz, Packages.bz2   包索引
    Release                               源元信息 + 校验和
    depictions/<package>.json             Sileo native depiction（详情 + 更新日志）

用法：
    python tools/make_repo.py
"""

import bz2
import gzip
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import time
from email.utils import formatdate

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Packages 中推荐的字段顺序，其余字段原样追加在后
FIELD_ORDER = [
    "Package", "Version", "Architecture", "Multi-Arch", "Priority", "Section",
    "Essential", "Depends", "Pre-Depends", "Recommends", "Suggests",
    "Conflicts", "Breaks", "Replaces", "Provides", "Installed-Size",
    "Maintainer", "Author", "Sponsor", "Name", "Filename", "Size",
    "MD5sum", "SHA1", "SHA256", "Description", "Homepage", "Icon",
    "Depiction", "Sileodepiction", "Tag", "Compatible-With",
]


def read_ar(data):
    """解析 ar 归档，返回 [(name, bytes)]。"""
    if data[:8] != b"!<arch>\n":
        raise ValueError("不是 ar 归档（deb 头错误）")
    members, off = [], 8
    while off + 60 <= len(data):
        hdr = data[off:off + 60]
        name = hdr[0:16].decode("utf-8", "replace").strip().rstrip("/")
        try:
            size = int(hdr[48:58].decode("ascii").strip())
        except ValueError:
            break
        members.append((name, data[off + 60:off + 60 + size]))
        off += 60 + size + (size % 2)
    return members


def extract_control(deb_path):
    """从 deb 中取出 control 文本。"""
    with open(deb_path, "rb") as f:
        data = f.read()

    payload = None
    for name, body in read_ar(data):
        if name.startswith("control.tar"):
            payload = (name, body)
            break
    if payload is None:
        raise ValueError("deb 内没有 control.tar")

    name, body = payload
    if name.endswith(".gz"):
        raw = gzip.decompress(body)
    elif name.endswith(".xz"):
        import lzma
        raw = lzma.decompress(body)
    elif name.endswith(".zst"):
        raise ValueError("不支持 zstd 压缩的 control.tar，请用 dpkg-deb 重新打包")
    else:
        raw = body

    with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
        for m in tf.getmembers():
            if m.name.lstrip("./") == "control":
                return tf.extractfile(m).read().decode("utf-8", "replace")
    raise ValueError("control.tar 内没有 control 文件")


def extract_icon(deb_path):
    """从 deb 的 data.tar 中取 PreferenceBundle 的 icon@3x.png（无则 icon.png）。"""
    with open(deb_path, "rb") as f:
        data = f.read()
    payload = None
    for name, body in read_ar(data):
        if name.startswith("data.tar"):
            payload = (name, body)
            break
    if payload is None:
        return None
    name, body = payload
    if name.endswith(".gz"):
        raw = gzip.decompress(body)
    elif name.endswith(".xz"):
        import lzma
        raw = lzma.decompress(body)
    else:
        raw = body
    with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
        members = [m for m in tf.getmembers()
                   if m.isfile() and "PreferenceBundle" in m.name
                   and m.name.rsplit("/", 1)[-1] in ("icon@3x.png", "icon@2x.png", "icon.png")]
        for want in ("icon@3x.png", "icon@2x.png", "icon.png"):
            for m in members:
                if m.name.endswith(want):
                    return tf.extractfile(m).read()
    return None


def parse_control(text):
    """解析 deb822 文本为有序 dict 列表（支持多值段落，一般只有一个）。"""
    stanzas, cur, last = [], {}, None
    for line in text.replace("\r\n", "\n").split("\n"):
        if not line.strip():
            if cur:
                stanzas.append(cur)
                cur, last = {}, None
            continue
        if line[0] in " \t" and last:
            cur[last] += "\n" + line.rstrip()
            continue
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        last = key.strip()
        cur[last] = val.strip()
    if cur:
        stanzas.append(cur)
    return stanzas


def dpkg_compare(a, b):
    """简化版 dpkg 版本比较，返回 -1/0/1。"""
    def split(v):
        epoch = 0
        if ":" in v:
            e, v = v.split(":", 1)
            epoch = int(e) if e.isdigit() else 0
        if "-" in v:
            up, rev = v.rsplit("-", 1)
        else:
            up, rev = v, ""
        return epoch, up, rev

    def order(c):
        if c == "~":
            return -1
        if c.isdigit():
            return 0
        if c.isalpha():
            return ord(c)
        return ord(c) + 256

    def cmp_part(x, y):
        i = j = 0
        while i < len(x) or j < len(y):
            while (i < len(x) and not x[i].isdigit()) or (j < len(y) and not y[j].isdigit()):
                cx = order(x[i]) if i < len(x) and not x[i].isdigit() else 0
                cy = order(y[j]) if j < len(y) and not y[j].isdigit() else 0
                if cx != cy:
                    return -1 if cx < cy else 1
                i += 1 if i < len(x) and not x[i].isdigit() else 0
                j += 1 if j < len(y) and not y[j].isdigit() else 0
            si = i
            while i < len(x) and x[i].isdigit():
                i += 1
            sj = j
            while j < len(y) and y[j].isdigit():
                j += 1
            nx = int(x[si:i] or 0)
            ny = int(y[sj:j] or 0)
            if nx != ny:
                return -1 if nx < ny else 1
        return 0

    ea, ua, ra = split(a)
    eb, ub, rb = split(b)
    if ea != eb:
        return -1 if ea < eb else 1
    r = cmp_part(ua, ub)
    if r:
        return r
    return cmp_part(ra, rb)


def checksums(path):
    md5, sha1, sha256 = hashlib.md5(), hashlib.sha1(), hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            size += len(chunk)
            md5.update(chunk)
            sha1.update(chunk)
            sha256.update(chunk)
    return size, md5.hexdigest(), sha1.hexdigest(), sha256.hexdigest()


def format_stanza(fields):
    """按推荐顺序输出 deb822 段落。"""
    keys = [k for k in FIELD_ORDER if k in fields]
    keys += [k for k in fields if k not in keys]
    lines = []
    for k in keys:
        v = fields[k]
        if "\n" in v:
            head, *rest = v.split("\n")
            lines.append(f"{k}: {head}")
            lines.extend(rest)
        else:
            lines.append(f"{k}: {v}")
    return "\n".join(lines)


def main():
    cfg_path = os.path.join(ROOT, "repo.json")
    with open(cfg_path, encoding="utf-8") as f:
        cfg = json.load(f)

    debs_dir = os.path.join(ROOT, cfg.get("debs_dir", "debs"))
    if not os.path.isdir(debs_dir):
        print(f"[!] 目录不存在: {debs_dir}", file=sys.stderr)
        return 1

    icons_dir = os.path.join(ROOT, "icons")
    os.makedirs(icons_dir, exist_ok=True)

    entries, errors = [], []
    for fn in sorted(os.listdir(debs_dir)):
        if not fn.endswith(".deb"):
            continue
        path = os.path.join(debs_dir, fn)
        try:
            stanzas = parse_control(extract_control(path))
        except Exception as e:
            errors.append(f"{fn}: {e}")
            continue
        if not stanzas:
            errors.append(f"{fn}: control 为空")
            continue
        fields = stanzas[0]
        size, md5, sha1, sha256 = checksums(path)
        fields["Filename"] = f"./{cfg.get('debs_dir', 'debs')}/{fn}"
        fields["Size"] = str(size)
        fields["MD5sum"] = md5
        fields["SHA1"] = sha1
        fields["SHA256"] = sha256
        fields.setdefault("Priority", "optional")
        # 图标：icons/<包名>.png 已存在则保留（允许手动替换），缺失时才从 deb 的
        # data.tar 提取。Sileo 列表与详情页顶部会显示。
        # 必须写绝对 URL：Sileo 的 package.icon = URL(string: dictionary["icon"])，
        # 相对路径 URL(string:) 返回 nil → 显示默认扳手图标。
        icon_path = os.path.join(icons_dir, f"{fields['Package']}.png")
        if not os.path.exists(icon_path):
            icon = extract_icon(path)
            if icon:
                with open(icon_path, "wb") as fp:
                    fp.write(icon)
        if os.path.exists(icon_path):
            # ?v=3 用于打破 Sileo 的图标缓存：手动替换图标后换一个 URL 字符串
            # 才能强制它重新下载（早期 ?v=2 用于破「无图标→默认扳手」的缓存）。
            fields["Icon"] = f"{cfg.get('origin', '').rstrip('/')}/icons/{fields['Package']}.png?v=3"
        entries.append(fields)

    if errors:
        for e in errors:
            print(f"[!] {e}", file=sys.stderr)
        print("[!] 存在解析失败的包，已中止（避免生成残缺索引）", file=sys.stderr)
        return 1

    if not entries:
        print("[!] debs/ 下没有 .deb 文件", file=sys.stderr)
        return 1

    entries.sort(key=lambda f: (f.get("Package", "").lower(),
                                _Reverser(f.get("Version", ""))))

    # ---- Sileo native depiction ----
    # Sileo 的 PackageViewController.reloadData()：
    # 有 SileoDepiction 字段 → 下载 JSON，用 parseNativeDepiction 替换默认两个 tab；
    # 没有 → 硬编码「详情=Description」+「更新日志=不可用」（截图里的症状）。
    # 所以每个包都要有一个 JSON，里面的 tabs 同时给出详情与更新日志。
    origin = cfg.get("origin", "").rstrip("/") + "/"
    dep_dir = os.path.join(ROOT, "depictions")
    os.makedirs(dep_dir, exist_ok=True)
    # entries 已按包名 + 版本降序排好，第一个就是该包最新版本。
    # 详情与更新日志都只取最新版本：Sileo 本身也只解析到最新版。
    latest = {}
    for f in entries:
        latest.setdefault(f["Package"], f)

    # 简短更新说明：release_notes.json 可按包名覆盖，缺省写「解决了一些已知问题」
    notes_path = os.path.join(ROOT, "release_notes.json")
    notes = {}
    if os.path.isfile(notes_path):
        with open(notes_path, encoding="utf-8") as fp:
            notes = json.load(fp)
    default_note = "解决了一些已知问题"

    # 更新时间：CHANGELOG.md 里该包最新一条所在日期（## YYYY-MM-DD）
    updated = {}
    ch_path = os.path.join(ROOT, "CHANGELOG.md")
    if os.path.isfile(ch_path):
        date = ""
        with open(ch_path, encoding="utf-8") as fp:
            for line in fp:
                if line.startswith("## "):
                    date = line[3:].strip()
                elif line.startswith("- ") and date:
                    for pkg in latest:
                        if f"`{pkg}`" in line:
                            updated.setdefault(pkg, date)

    # 双轨详情：Sileo 先渲染 Description（markdown），再异步拉 SileoDepiction。
    # 拉取失败（不开代理、github.io 不通）时 Sileo 直接 return，保留默认视图。
    # 因此把富文本也写进 Description，让离线/无代理时仍能看到完整信息。
    # 注意：Debian control 续行必须以空格开头，parse_control 才会拼回同一字段。
    def rich_description(fields):
        pkg = fields["Package"]
        raw_desc = fields.get("Description", "").replace("\n ", "\n").strip()
        note = notes.get(pkg) or default_note
        size_kb = f"{int(fields['Size']) / 1024:.1f} KB"
        update = updated.get(pkg, "-")
        # 不放空行：debian control 的「空格续行」会被解析器 strip 成空行，
        # 从而提前结束段落。ATX 标题(###)本身不依赖前置空行。
        lines = [
            "### 插件功能说明",
            raw_desc,
            "### 版本详细说明",
            # 用列表项保证每项独立成行：Down 会合并连续文本行，
            # 而 control 解析器的 rstrip() 会吃掉 markdown 行尾硬换行空格。
            f"- 当前版本：{fields['Version']}",
            f"- 更新时间：{update}",
            f"- 开发人员：{fields.get('Maintainer', '-')}",
            "- 系统兼容：iOS16+ rootless",
            f"- 插件大小：{size_kb}",
            "- 支持语言：简体中文",
            "### 更新日志",
            f"**{fields['Version']}**",
            f"- {note}",
        ]
        # 首行直接跟在 "Description: " 后，后续行加一个空格作续行
        return "\n ".join(lines)

    # depiction 仍用原始短描述：下面写进 Packages 的富文本会污染它，
    # 导致开代理时详情页出现重复的 ### 标题。提前按 (包名,版本) 存一份。
    raw_descriptions = {
        (f["Package"], f["Version"]): f.get("Description", "") for f in entries
    }

    for f in entries:
        f["SileoDepiction"] = f"{origin}depictions/{f['Package']}.json"
        f["Description"] = rich_description(f)

    def table_row(left, right):
        """一行两列，每格「标题 / 值」上下排列，节奏固定。"""
        # 审美重做：字段标题用 SubheaderView 不加粗（灰色 14pt 常规），
        # 去掉之前 "> **标题**" 的加粗——整页只有分区标题一处加粗，字重降下来。
        # useBottomMargin:False → 标题高 40pt；值 markdown 常规 16pt、左对齐，
        # 每格固定 40+约20=60pt，三行间距一致，不再忽大忽小。
        cell = lambda title, val: {
            "class": "DepictionStackView",
            "views": [
                {"class": "DepictionSubheaderView", "title": title,
                 "useBottomMargin": False},
                {"class": "DepictionMarkdownView", "markdown": val,
                 "useSpacing": False, "useMargins": True},
            ],
        }
        return {"class": "DepictionStackView", "orientation": "landscape",
                "views": [cell(*left), cell(*right)]}

    for pkg, top in latest.items():
        desc = raw_descriptions.get((pkg, top["Version"]),
                                    top.get("Description", "")).replace("\n  ", "\n").strip()
        kb_size = f"{int(top['Size']) / 1024:.1f} KB"
        date = updated.get(pkg, "-")
        author = top.get("Maintainer", "-")

        # 分区标题 = 全页唯一加粗层（### 18pt bold）。
        # 标题与正文都 useSpacing=True → 两侧各 13pt 固定留白，
        # 解决之前 useSpacing=False 导致标题贴正文、间距不匀的问题。
        section = lambda title: {"class": "DepictionMarkdownView",
                                 "markdown": f"### {title}", "useSpacing": True}
        details = [
            section("插件功能说明 (Description)"),
            {"class": "DepictionMarkdownView", "markdown": desc, "useSpacing": True},
            {"class": "DepictionSeparatorView"},
            section("版本详细说明 (Details)"),
            table_row(("当前版本 (Version)", top["Version"]),
                      ("更新时间 (Updated)", date)),
            table_row(("开发人员 (Developer)", author),
                      ("系统兼容 (iOS Version)", "iOS16+ rootless")),
            table_row(("插件大小 (Tweak size)", kb_size),
                      ("支持语言 (Language)", "简体中文")),
        ]
        # 更新日志：无标题，版本号加粗 + 说明；useSpacing=True 给均匀留白
        note = notes.get(pkg) or default_note
        changelog = [
            {"class": "DepictionMarkdownView",
             "markdown": f"**{top['Version']}**\n- {note}", "useSpacing": True},
        ]
        depiction = {
            "class": "DepictionTabView",
            # 不放 headerImage：插件 icon 是 87x87 小方图，拉成 200pt 顶部横幅会糊。
            # 用户要求顶部恢复 Sileo 默认（不加载自定义大图），源名称行由 footer 的
            # sourceRepo 单独渲染，与本字段无关。
            # 注意：Packages 的 Icon 字段保留，用于列表/详情的小扳手位置。
            "tabs": [
                {"class": "DepictionStackView", "tabname": "Details", "views": details},
                {"class": "DepictionStackView", "tabname": "Changelog", "views": changelog},
            ],
        }
        with open(os.path.join(dep_dir, f"{pkg}.json"), "w",
                  encoding="utf-8", newline="\n") as fp:
            json.dump(depiction, fp, ensure_ascii=False, indent=4)
            fp.write("\n")

    body = "\n\n".join(format_stanza(f) for f in entries) + "\n"
    raw = body.encode("utf-8")

    out = {}
    out["Packages"] = raw
    out["Packages.gz"] = gzip.compress(raw, 9, mtime=0)
    out["Packages.bz2"] = bz2.compress(raw, 9)

    for name, content in out.items():
        with open(os.path.join(ROOT, name), "wb") as f:
            f.write(content)

    # Release
    archs = sorted({a for f in entries
                    for a in f.get("Architecture", "").split() if a})
    arch_str = " ".join(archs) or "iphoneos-arm64"
    # Sileo/apt 解析 Release 时对非 ASCII 和时区写法很脆：
    # 必须用 "+0000"（Chariz / Havoc / Packix 都是这个写法），
    # 写成 UTC 或 GMT 会直接报 "Could not parse release file"。
    date = formatdate(usegmt=True).replace(" GMT", " +0000")
    version = "1.0"
    suite = cfg.get("suite", "stable")
    comp = "main"

    def checksum_block(names, prefix=""):
        block = []
        for algo in ("MD5Sum", "SHA1", "SHA256"):
            block.append(f"{algo}:")
            for name in names:
                h = hashlib.new(algo.lower().replace("sum", ""))
                h.update(out[name])
                block.append(f" {h.hexdigest()} {len(out[name]):>16} {prefix}{name}")
        return block

    # 根 Release：声明 Suite + Components，让 Sileo 走标准 dists 布局
    # （<origin>/dists/stable/main/binary-<arch>/Packages）。
    # 同时根目录仍保留 flat 的 Packages，兼容 Cydia。
    lines = [
        f"Origin: {cfg.get('label', 'My Repo')}",
        f"Label: {cfg.get('label', 'My Repo')}",
        f"Suite: {suite}",
        f"Version: {version}",
        f"Codename: {cfg.get('codename', 'ios')}",
        f"Architectures: {arch_str}",
        f"Components: {comp}",
        f"Description: {cfg.get('description', '')}",
        f"Date: {date}",
    ]
    lines += checksum_block(("Packages", "Packages.gz", "Packages.bz2"))
    with open(os.path.join(ROOT, "Release"), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")

    # 标准 dists 布局
    bindir = os.path.join(ROOT, "dists", suite, comp, f"binary-{archs[0] if archs else 'iphoneos-arm64'}")
    os.makedirs(bindir, exist_ok=True)
    for name, content in out.items():
        with open(os.path.join(bindir, name), "wb") as f:
            f.write(content)

    dlines = [
        f"Origin: {cfg.get('label', 'My Repo')}",
        f"Label: {cfg.get('label', 'My Repo')}",
        f"Suite: {suite}",
        f"Version: {version}",
        f"Codename: {cfg.get('codename', 'ios')}",
        f"Architectures: {arch_str}",
        f"Components: {comp}",
        f"Description: {cfg.get('description', '')}",
        f"Date: {date}",
    ]
    dlines += checksum_block(("Packages", "Packages.gz", "Packages.bz2"),
                             prefix=f"{comp}/binary-{archs[0] if archs else 'iphoneos-arm64'}/")
    with open(os.path.join(ROOT, "dists", suite, "Release"), "w",
              encoding="utf-8", newline="\n") as f:
        f.write("\n".join(dlines) + "\n")

    print(f"[+] {len(entries)} 个包 -> Packages / Packages.gz / Packages.bz2 / Release")
    print(f"[+] dists/{suite}/ 标准布局已生成")
    for f in entries:
        print(f"    {f['Package']:<32} {f['Version']:<10} {f['Architecture']}")
    print(f"[+] origin: {cfg.get('origin')}")
    return 0


class _Reverser:
    """让 sort 时版本号降序。"""

    def __init__(self, v):
        self.v = v

    def __lt__(self, other):
        return dpkg_compare(self.v, other.v) > 0


if __name__ == "__main__":
    sys.exit(main())
