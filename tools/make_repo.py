#!/usr/bin/env python3
"""扫描 debs/ 目录，生成 apt 越狱源索引。

产出（仓库根目录）：Packages / Packages.gz / Packages.bz2、Release、
depictions/<package>.json（Sileo native depiction）、dists/<suite>/...（标准 apt 布局）。

用法：
    python tools/make_repo.py           构建并写入产物（构建前自检，失败不落盘）
    python tools/make_repo.py --check   只校验磁盘产物（与重新构建结果一致，忽略 Date）
"""

import bz2, gzip, hashlib, io, json, lzma, os, re, sys, tarfile
from email.utils import formatdate
from functools import cmp_to_key

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RELEASE_VERSION, COMPONENT, DEFAULT_NOTE = "1.0", "main", "解决了一些已知问题"
INDEX_FILES = ("Packages", "Packages.gz", "Packages.bz2")

# Packages 中推荐的字段顺序，其余字段原样追加在后
FIELD_ORDER = [
    "Package", "Version", "Architecture", "Multi-Arch", "Priority", "Section",
    "Essential", "Depends", "Pre-Depends", "Recommends", "Suggests",
    "Conflicts", "Breaks", "Replaces", "Provides", "Installed-Size",
    "Maintainer", "Author", "Sponsor", "Name", "Filename", "Size",
    "MD5sum", "SHA1", "SHA256", "Description", "Homepage", "Icon",
    "Depiction", "Sileodepiction", "Tag", "Compatible-With",
]


class RepoError(Exception):
    """构建/校验失败（消息按行拼接，每行一条原因）。"""


def read_ar(data):
    """解析 ar 归档，返回 [(name, bytes)]。"""
    if data[:8] != b"!<arch>\n": raise ValueError("不是 ar 归档（deb 头错误）")
    members, off = [], 8
    while off + 60 <= len(data):
        hdr, off = data[off:off + 60], off + 60
        try:
            size = int(hdr[48:58].decode("ascii").strip())
        except ValueError:
            break
        members.append((hdr[0:16].decode("utf-8", "replace").strip().rstrip("/"), data[off:off + size]))
        off += size + size % 2
    return members


def _member(deb_path, prefix):
    """取出 deb 中名字以 prefix 开头的第一个 ar 成员并解压，没有返回 None。"""
    with open(deb_path, "rb") as f:
        for name, body in read_ar(f.read()):
            if name.startswith(prefix):
                if name.endswith(".zst"): raise ValueError("不支持 zstd 压缩的 deb 成员，请用 dpkg-deb 重新打包")
                return {"gz": gzip.decompress, "xz": lzma.decompress}.get(
                    name.rsplit(".", 1)[-1], lambda b: b)(body)
    return None


def extract_control(deb_path):
    """从 deb 中取出 control 文本。"""
    raw = _member(deb_path, "control.tar")
    if raw is None: raise ValueError("deb 内没有 control.tar")
    with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
        m = next((m for m in tf.getmembers() if m.name.lstrip("./") == "control"), None)
        if m is None: raise ValueError("control.tar 内没有 control 文件")
        return tf.extractfile(m).read().decode("utf-8", "replace")


def extract_icon(deb_path):
    """从 deb 的 data.tar 中取 PreferenceBundle 的 icon@3x.png（无则 icon.png）。"""
    raw = _member(deb_path, "data.tar")
    if raw is None:
        return None
    with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
        # reversed 让同名图标里排在前面的成员覆盖后面的，保持「先出现优先」
        files = {m.name.rsplit("/", 1)[-1]: m for m in reversed(tf.getmembers())
                 if m.isfile() and "PreferenceBundle" in m.name}
        for want in ("icon@3x.png", "icon@2x.png", "icon.png"):
            if want in files:
                return tf.extractfile(files[want]).read()
    return None


def parse_control(text):
    """解析 deb822 文本为有序 dict 列表（支持多值段落，一般只有一个）。"""
    stanzas, cur, last = [], {}, None
    for line in text.replace("\r\n", "\n").split("\n"):
        if not line.strip():
            stanzas, cur, last = stanzas + ([cur] if cur else []), {}, None
        elif line[0] in " \t" and last:
            cur[last] += "\n" + line.rstrip()
        elif ":" in line:
            last, val = line.split(":", 1)
            last = last.strip(); cur[last] = val.strip()
    return stanzas + ([cur] if cur else [])


def dpkg_compare(a, b):
    """简化版 dpkg 版本比较（verrevcmp），返回 -1/0/1。"""
    def split(v):
        e, sep, rest = v.partition(":")
        if not sep:
            e, rest = "0", e
        up, sep, rev = rest.rpartition("-")
        return (int(e) if e.isdigit() else 0), (up if sep else rest), (rev if sep else "")

    def order(c):
        return -1 if c == "~" else ord(c) if c.isalpha() else ord(c) + 256

    def cmp_part(x, y):
        def chunks(s):
            t = re.findall(r"\d+|\D+", s)
            return ([""] if not t or t[0].isdigit() else []) + t
        cx, cy = chunks(x), chunks(y)
        for i in range(max(len(cx), len(cy))):
            p, q = (cx[i] if i < len(cx) else ""), (cy[i] if i < len(cy) else "")
            if i % 2:
                p, q = int(p or 0), int(q or 0)
                if p != q:
                    return (p > q) - (p < q)
                continue
            for k in range(max(len(p), len(q))):
                u, v = (order(p[k]) if k < len(p) else 0), (order(q[k]) if k < len(q) else 0)
                if u != v:
                    return (u > v) - (u < v)
        return 0

    ea, ua, ra = split(a)
    eb, ub, rb = split(b)
    return (ea > eb) - (ea < eb) or cmp_part(ua, ub) or cmp_part(ra, rb)


def checksums(path):
    data = _read_bytes(path)
    return len(data), *(hashlib.new(a, data).hexdigest() for a in ("md5", "sha1", "sha256"))


def format_stanza(fields):
    """按推荐顺序输出 deb822 段落。"""
    keys = [k for k in FIELD_ORDER if k in fields] + [k for k in fields if k not in FIELD_ORDER]
    lines = []
    for k in keys:
        head, sep, rest = fields[k].partition("\n")
        lines += [f"{k}: {head}"] + (rest.split("\n") if sep else [])
    return "\n".join(lines)


def _load_cfg(root):
    return json.loads(_read_text(os.path.join(root, "repo.json")))


def _read_text(path):
    if not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8") as f:
        return f.read()


def _read_bytes(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def _min_ios(fields):
    """从 Depends 的 firmware (>= X) 解析最低 iOS 版本；缺失返回 None。"""
    m = re.search(r"firmware\s*\(\s*>=\s*([0-9][0-9.]*)\s*\)", fields.get("Depends", ""))
    return m.group(1) if m else None


def _release(cfg, arch_str, date, out, prefix=""):
    """Release 文本：头部字段 + 三段校验和；dists 版只多一个路径前缀。"""
    # Sileo/apt 解析 Release 时对非 ASCII 和时区写法很脆：必须用 "+0000"（Chariz /
    # Havoc / Packix 都这么写），写成 UTC 或 GMT 会报 "Could not parse release file"。
    label = cfg.get("label", "My Repo")
    lines = [f"{k}: {v}" for k, v in (
        ("Origin", label), ("Label", label), ("Suite", cfg.get("suite", "stable")),
        ("Version", RELEASE_VERSION), ("Codename", cfg.get("codename", "ios")),
        ("Architectures", arch_str), ("Components", COMPONENT),
        ("Description", cfg.get("description", "")), ("Date", date))]
    for algo in ("MD5Sum", "SHA1", "SHA256"):
        lines.append(f"{algo}:")
        lines += [f" {hashlib.new(algo.lower().replace('sum', ''), out[n]).hexdigest()}"
                  f" {len(out[n]):>16} {prefix}{n}" for n in INDEX_FILES]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _meta(f, notes, updated):
    return {"version": f["Version"], "date": updated.get(f["Package"], "-"), "author": f.get("Maintainer", "-"),
            "size_kb": f"{int(f['Size']) / 1024:.1f} KB", "note": notes.get(f["Package"]) or DEFAULT_NOTE,
            "ios": f"iOS{_min_ios(f)}+ rootless"}


def rich_description(fields, meta):
    """Description 富文本（双轨详情，无代理时的兜底）。"""
    # Sileo 先渲染 Description（markdown），再异步拉 SileoDepiction；拉取失败（不开代理）
    # 时直接 return 保留默认视图，所以富文本也写进 Description。
    # Debian control 续行必须以空格开头，parse_control 才会拼回同一字段；
    # 原始多行描述的换行同样要变成续行（\n → \n ），否则 apt 会丢弃第二行。
    # 不放空行：空续行会被解析器 strip 成空行从而提前结束段落；用列表项保证每项
    # 独立成行（Down 会合并连续文本行，rstrip 会吃掉行尾硬换行）。
    desc = fields.get("Description", "").replace("\n ", "\n").strip().replace("\n", "\n ")
    return "\n ".join(["### 插件功能说明", desc, "### 版本详细说明",
                       f"- 当前版本：{meta['version']}", f"- 更新时间：{meta['date']}",
                       f"- 开发人员：{meta['author']}", f"- 系统兼容：{meta['ios']}",
                       f"- 插件大小：{meta['size_kb']}", "- 支持语言：简体中文",
                       "### 更新日志", f"**{meta['version']}**", f"- {meta['note']}"])


def build_depiction(desc, meta):
    """Sileo native depiction JSON（Details + Changelog 两个 tab）。"""
    # 分区标题（### 18pt bold）是全页唯一加粗层；标题与正文 useSpacing=True 各留 13pt。
    # 字段标题用 SubheaderView 不加粗（灰色 14pt 常规，useBottomMargin:False 高 40pt）；
    # 值 markdown 16pt 左对齐、useMargins=True，每格 40+约20=60pt，三行节奏一致。
    # 不放 headerImage：87x87 小方图拉成 200pt 横幅会糊；源名称行由 footer 单独渲染。
    md = lambda s, sp=True: {"class": "DepictionMarkdownView", "markdown": s, "useSpacing": sp}
    sub = lambda t: {"class": "DepictionSubheaderView", "title": t, "useBottomMargin": False}
    cell = lambda title, val: {"class": "DepictionStackView", "views": [sub(title), dict(md(val, False), useMargins=True)]}
    row = lambda l, r: {"class": "DepictionStackView", "orientation": "landscape", "views": [cell(*l), cell(*r)]}
    return {"class": "DepictionTabView", "tabs": [
        {"class": "DepictionStackView", "tabname": "Details", "views": [
            md("### 插件功能说明 (Description)"), md(desc), {"class": "DepictionSeparatorView"},
            md("### 版本详细说明 (Details)"),
            row(("当前版本 (Version)", meta["version"]), ("更新时间 (Updated)", meta["date"])),
            row(("开发人员 (Developer)", meta["author"]), ("系统兼容 (iOS Version)", meta["ios"])),
            row(("插件大小 (Tweak size)", meta["size_kb"]), ("支持语言 (Language)", "简体中文"))]},
        {"class": "DepictionStackView", "tabname": "Changelog", "views": [
            md(f"**{meta['version']}**\n- {meta['note']}")]}]}


def build(root):
    """在内存中构建全部产物，返回 {相对路径: bytes}；失败抛 RepoError。"""
    cfg = _load_cfg(root)
    debs_dir = os.path.join(root, cfg.get("debs_dir", "debs"))
    if not os.path.isdir(debs_dir):
        raise RepoError(f"目录不存在: {debs_dir}")
    origin, out, entries, errors, seen = cfg.get("origin", "").rstrip("/"), {}, [], [], {}
    for fn in sorted(os.listdir(debs_dir)):
        if not fn.endswith(".deb"):
            continue
        path = os.path.join(debs_dir, fn)
        try:
            stanzas = parse_control(extract_control(path))
            if not stanzas:
                raise ValueError("control 为空")
        except Exception as e:
            errors.append(f"{fn}: {e}")
            continue
        f = stanzas[0]
        # iOS 版本验证：每个包必须在 Depends 声明 firmware (>= X)，apt/Sileo 才会在
        # 低于 X 的设备上拒绝安装；缺失则构建失败（详情页的系统兼容文案也从它解析）。
        if _min_ios(f) is None:
            errors.append(f"{fn}: Depends 缺少 firmware (>= X) 依赖")
            continue
        seen.setdefault((f.get("Package"), f.get("Version")), []).append(fn)
        size, md5, sha1, sha256 = checksums(path)
        f.update(Filename=f"./{cfg.get('debs_dir', 'debs')}/{fn}", Size=str(size),
                 MD5sum=md5, SHA1=sha1, SHA256=sha256)
        f.setdefault("Priority", "optional")
        # 图标：icons/<包名>.png 已存在则保留（允许手动替换），缺失才从 deb 的 data.tar
        # 提取。必须写绝对 URL：Sileo 的 package.icon = URL(string: ...)，相对路径
        # 返回 nil → 显示默认扳手图标。
        icon_rel = f"icons/{f['Package']}.png"
        if icon_rel not in out:
            try:
                icon = _read_bytes(os.path.join(root, icon_rel)) or extract_icon(path)
            except Exception:
                icon = None
            if icon:
                out[icon_rel] = icon
        if icon_rel in out:
            # ?v=3 破 Sileo 图标缓存：手动换图后换 URL 字符串才会重新下载。
            f["Icon"] = f"{origin}/icons/{f['Package']}.png?v=3"
        entries.append(f)

    errors += [f"重复的包版本 {p} {v}: {', '.join(fs)}" for (p, v), fs in seen.items() if len(fs) > 1]
    if errors:
        raise RepoError("\n".join(errors) + "\n存在解析失败的包，已中止（避免生成残缺索引）")
    if not entries:
        raise RepoError("debs/ 下没有 .deb 文件")
    entries.sort(key=cmp_to_key(_pkg_cmp))

    # ---- Sileo native depiction ----
    # Sileo 的 PackageViewController.reloadData()：有 SileoDepiction → 下载 JSON，用
    # parseNativeDepiction 替换默认两个 tab；没有 → 硬编码「详情=Description」+
    # 「更新日志=不可用」。所以每个包都要有一个 JSON，同时给出详情与更新日志。
    # entries 已按包名 + 版本降序排好，第一个即最新版本（Sileo 也只解析最新版）。
    latest = {}
    for f in entries:
        latest.setdefault(f["Package"], f)
    # 简短更新说明：release_notes.json 可按包名覆盖，缺省写「解决了一些已知问题」
    notes = json.loads(_read_text(os.path.join(root, "release_notes.json")) or "{}")
    # 更新时间：CHANGELOG.md 里该包最新一条所在日期（## YYYY-MM-DD）
    updated, date = {}, ""
    for line in _read_text(os.path.join(root, "CHANGELOG.md")).splitlines():
        if line.startswith("## "):
            date = line[3:].strip()
        elif line.startswith("- ") and date:
            updated.update({p: date for p in latest if f"`{p}`" in line and p not in updated})
    # depiction 仍用原始短描述：写进 Packages 的富文本会污染它，导致开代理时详情页
    # 出现重复的 ### 标题。提前按 (包名,版本) 存一份。
    raw_desc = {(f["Package"], f["Version"]): f.get("Description", "") for f in entries}
    for f in entries:
        f["SileoDepiction"] = f"{origin}/depictions/{f['Package']}.json"
        f["Description"] = rich_description(f, _meta(f, notes, updated))
    for pkg, top in latest.items():
        desc = raw_desc.get((pkg, top["Version"]), top.get("Description", "")).replace("\n  ", "\n").strip()
        out[f"depictions/{pkg}.json"] = (
            json.dumps(build_depiction(desc, _meta(top, notes, updated)),
                       ensure_ascii=False, indent=4) + "\n").encode("utf-8")

    raw = ("\n\n".join(format_stanza(f) for f in entries) + "\n").encode("utf-8")
    out["Packages"], out["Packages.gz"], out["Packages.bz2"] = (
        raw, gzip.compress(raw, 9, mtime=0), bz2.compress(raw, 9))
    # 根 Release 声明 Suite + Components，让 Sileo 走标准 dists 布局；根目录仍保留
    # flat 的 Packages 兼容 Cydia。dists 布局写入同一份索引副本。
    archs = sorted({a for f in entries for a in f.get("Architecture", "").split() if a})
    arch_str, suite = " ".join(archs) or "iphoneos-arm64", cfg.get("suite", "stable")
    date = formatdate(usegmt=True).replace(" GMT", " +0000")
    binarch = archs[0] if archs else "iphoneos-arm64"
    out["Release"] = _release(cfg, arch_str, date, out)
    for name in INDEX_FILES:
        out[f"dists/{suite}/{COMPONENT}/binary-{binarch}/{name}"] = out[name]
    out[f"dists/{suite}/Release"] = _release(cfg, arch_str, date, out, f"{COMPONENT}/binary-{binarch}/")
    return out


def _pkg_cmp(a, b):
    """排序：包名升序（忽略大小写），同包按版本降序。"""
    pa, pb = a.get("Package", "").lower(), b.get("Package", "").lower()
    return (pa > pb) - (pa < pb) or dpkg_compare(b.get("Version", ""), a.get("Version", ""))


def _report(errs):
    for e in errs:
        print(f"[!] {e}", file=sys.stderr)
    return 1 if errs else 0


def check(root):
    """独立校验：磁盘产物与当前脚本对当前 debs 的重新构建结果一致（忽略 Release 的 Date）。"""
    try:
        built = build(root)
    except RepoError as e:
        return _report(str(e).splitlines())
    errs = []
    strip = lambda b: [l for l in b.decode("utf-8").splitlines() if not l.startswith("Date: ")]
    for rel, data in built.items():
        cur = _read_bytes(os.path.join(root, rel))
        if cur is None or (cur != data and not (rel.endswith("Release") and strip(cur) == strip(data))):
            errs.append(f"缺少或过期/损坏的产物: {rel}")
    if _report(errs):
        print("[!] 校验失败", file=sys.stderr)
        return 1
    print(f"[+] 校验通过：{len(built)} 个产物与重新构建结果一致")
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv not in ([], ["--check"]):
        print("用法: make_repo.py [--check]", file=sys.stderr)
        return 2
    if argv:
        return check(ROOT)
    try:
        out = build(ROOT)
    except RepoError as e:
        return _report(str(e).splitlines())
    for rel, data in out.items():
        path = os.path.join(ROOT, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
    stanzas = parse_control(out["Packages"].decode("utf-8"))
    print(f"[+] {len(stanzas)} 个包 -> Packages / Packages.gz / Packages.bz2 / Release")
    print(f"[+] dists/{_load_cfg(ROOT).get('suite', 'stable')}/ 标准布局已生成")
    for st in stanzas:
        print(f"    {st['Package']:<32} {st['Version']:<10} {st['Architecture']}")
    print(f"[+] origin: {_load_cfg(ROOT).get('origin')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
