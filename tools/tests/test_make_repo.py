"""tools/make_repo.py 的回归、不变量与属性测试。

运行（仓库根目录）：
    python -m unittest discover -s tools/tests -v

- GoldenTest      重构前后产物字节等价（Release 的 Date 与跨平台压缩字节除外）
- InvariantTest   10 条产物不变量 + iOS 版本声明/文案一致性
- ErrorTest       重复版本、缺 firmware 依赖必须让构建失败且不落盘
- PropertyTest    dpkg_compare / parse_control / format_stanza / read_ar / checksums 属性
"""

import bz2
import gzip
import hashlib
import importlib.util
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools"
GOLDEN = Path(__file__).resolve().parent / "golden"

_spec = importlib.util.spec_from_file_location("make_repo", TOOLS / "make_repo.py")
mr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mr)

INDEX_FILES = ("Packages", "Packages.gz", "Packages.bz2")
FIRMWARE_RE = re.compile(r"firmware\s*\(\s*>=\s*([0-9][0-9.]*)\s*\)")


# ---------------------------------------------------------------- 测试辅助

def fresh_repo_tmp(testcase):
    """把仓库构建输入复制到临时目录，返回路径。"""
    td = tempfile.mkdtemp()
    testcase.addCleanup(shutil.rmtree, td, ignore_errors=True)
    for fn in ("repo.json", "release_notes.json", "CHANGELOG.md"):
        shutil.copy2(ROOT / fn, os.path.join(td, fn))
    shutil.copytree(ROOT / "debs", os.path.join(td, "debs"))
    shutil.copytree(ROOT / "icons", os.path.join(td, "icons"))
    os.makedirs(os.path.join(td, "tools"))
    shutil.copy2(TOOLS / "make_repo.py", os.path.join(td, "tools", "make_repo.py"))
    return td


def run_cli(td, *args):
    return subprocess.run([sys.executable, "tools/make_repo.py", *args], cwd=td,
                          capture_output=True, text=True, encoding="utf-8", errors="replace")


def artifact_keys(root):
    """构建一遍拿到产物相对路径清单，再从磁盘读回字节。"""
    built = mr.build(str(root))
    return {rel: (Path(root) / rel).read_bytes() for rel in built}


def strip_date(b):
    return [l for l in b.decode("utf-8").splitlines() if not l.startswith("Date: ")]


def strip_date_and_sums(b):
    """跨平台压缩字节可能不同 → 校验和行与 Date 都不参与黄金对比（校验和由不变量校验）。"""
    return [l for l in strip_date(b) if not re.match(r"^ [0-9a-f]{32,}\s+\d+ ", l)]


def ar_bytes(members):
    out = bytearray(b"!<arch>\n")
    for name, body in members:
        hdr = f"{name:<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(body):<10}`\n".encode("ascii")
        out += hdr + body
        if len(body) % 2:
            out += b"\n"
    return bytes(out)


def tar_gz(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def make_deb(path, pkg, version, depends="mobilesubstrate, firmware (>= 16.0)",
             desc="测试插件", icon=None, arch="iphoneos-arm64"):
    control = (f"Package: {pkg}\nVersion: {version}\nArchitecture: {arch}\n"
               f"Description: {desc}\nMaintainer: tester\nSection: Tweaks\n")
    if depends is not None:
        control += f"Depends: {depends}\n"
    data = {}
    if icon:
        data["./var/jb/Library/PreferenceBundles/Test.bundle/icon@3x.png"] = icon
    deb = ar_bytes([("debian-binary", b"2.0\n"),
                    ("control.tar.gz", tar_gz({"./control": control.encode("utf-8")})),
                    ("data.tar.gz", tar_gz(data))])
    Path(path).write_bytes(deb)


def make_synthetic_repo(td, debs):
    """debs: [(filename, kwargs_for_make_deb)]"""
    os.makedirs(os.path.join(td, "debs"), exist_ok=True)
    os.makedirs(os.path.join(td, "icons"), exist_ok=True)
    os.makedirs(os.path.join(td, "tools"), exist_ok=True)
    shutil.copy2(TOOLS / "make_repo.py", os.path.join(td, "tools", "make_repo.py"))
    Path(td, "repo.json").write_text(json.dumps({
        "origin": "https://example.com/repo/", "label": "Test Repo", "suite": "stable",
        "codename": "ios", "description": "test", "debs_dir": "debs"}), encoding="utf-8")
    for fn, kwargs in debs:
        make_deb(os.path.join(td, "debs", fn), **kwargs)


def verify_release(arts, rel, base, errs):
    algo = None
    for line in arts[rel].decode("utf-8").splitlines():
        if line in ("MD5Sum:", "SHA1:", "SHA256:"):
            algo = line[:-1].lower().replace("sum", "")
        elif line.startswith(" ") and algo:
            digest, size, name = line.split(None, 2)
            data = arts.get(base + name)
            if data is None or len(data) != int(size) or \
                    hashlib.new(algo, data).hexdigest() != digest:
                errs.append(f"{rel} 校验和不匹配: {name}")


def validate(arts, root):
    """10 条不变量 + iOS 版本声明/文案一致性，返回错误列表。"""
    root = Path(root)
    cfg = json.loads((root / "repo.json").read_text(encoding="utf-8"))
    debs_dir, suite = cfg.get("debs_dir", "debs"), cfg.get("suite", "stable")
    raw = arts["Packages"]
    text = raw.decode("utf-8")
    stanzas = mr.parse_control(text)
    errs = []
    keys = [(s.get("Package"), s.get("Version")) for s in stanzas]
    if len(keys) != len(set(keys)):
        errs.append("存在重复的包版本")
    debs = {f"./{debs_dir}/{p.name}" for p in (root / debs_dir).glob("*.deb")}
    if debs != {s.get("Filename") for s in stanzas}:
        errs.append("索引条目与 debs/ 下的 deb 不一致")
    for s in stanzas:
        for field in ("Icon", "SileoDepiction"):
            if not s.get(field, "").startswith(("http://", "https://")):
                errs.append(f"{field} 不是绝对 URL: {s.get('Package')}")
        m = FIRMWARE_RE.search(s.get("Depends", ""))
        if not m:
            errs.append(f"Depends 缺少 firmware (>= X): {s.get('Package')} {s.get('Version')}")
        elif f"系统兼容：iOS{m.group(1)}+ rootless" not in s.get("Description", ""):
            errs.append(f"Description 系统兼容文案与 Depends 不一致: {s.get('Package')} {s.get('Version')}")
    latest = {}
    for s in stanzas:
        latest.setdefault(s.get("Package"), s)
    for pkg, st in latest.items():
        if f"icons/{pkg}.png" not in arts:
            errs.append(f"缺少图标文件: {pkg}")
        try:
            dep = json.loads(arts[f"depictions/{pkg}.json"].decode("utf-8"))
        except Exception as e:
            errs.append(f"depictions/{pkg}.json 非法: {e}")
            continue
        m = FIRMWARE_RE.search(st.get("Depends", ""))
        if m and f"iOS{m.group(1)}+ rootless" not in json.dumps(dep, ensure_ascii=False):
            errs.append(f"depiction 系统兼容文案与 Depends 不一致: {pkg}")
    for line in text.splitlines():
        if line and not line.strip():
            errs.append("Description 存在空续行")
        elif line.strip() and not line.startswith(" ") and ":" not in line:
            errs.append(f"Packages 行格式错误: {line[:40]}")
    for name in INDEX_FILES[1:]:
        unpack = gzip.decompress if name.endswith(".gz") else bz2.decompress
        try:
            if unpack(arts[name]) != raw:
                errs.append(f"{name} 解压后与 Packages 不一致")
        except Exception as e:
            errs.append(f"{name} 解压失败: {e}")
    archs = sorted({a for s in stanzas for a in s.get("Architecture", "").split()})
    bindir = f"dists/{suite}/main/binary-{archs[0] if archs else 'iphoneos-arm64'}"
    for name in INDEX_FILES:
        if arts.get(f"{bindir}/{name}") != arts[name]:
            errs.append(f"{bindir}/{name} 与根目录 {name} 不一致")
    drel = f"dists/{suite}/Release"
    verify_release(arts, "Release", "", errs)
    verify_release(arts, drel, f"dists/{suite}/", errs)
    for rel in ("Release", drel):
        m = re.search(r"^Architectures: (.*)$", arts[rel].decode("utf-8"), re.M)
        if not m or not set(archs) <= set(m.group(1).split()):
            errs.append(f"{rel} 的 Architectures 未覆盖全部条目架构")
    return errs


# ---------------------------------------------------------------- Golden

class GoldenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.td = tempfile.mkdtemp()
        for fn in ("repo.json", "release_notes.json", "CHANGELOG.md"):
            shutil.copy2(ROOT / fn, os.path.join(cls.td, fn))
        shutil.copytree(ROOT / "debs", os.path.join(cls.td, "debs"))
        shutil.copytree(ROOT / "icons", os.path.join(cls.td, "icons"))
        os.makedirs(os.path.join(cls.td, "tools"))
        shutil.copy2(TOOLS / "make_repo.py", os.path.join(cls.td, "tools", "make_repo.py"))
        cls.res = run_cli(cls.td)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.td, ignore_errors=True)

    def test_build_ok(self):
        self.assertEqual(self.res.returncode, 0, self.res.stderr)

    def test_packages_exact(self):
        got = (Path(self.td) / "Packages").read_bytes()
        self.assertEqual(got, (GOLDEN / "Packages").read_bytes())

    def test_compressed_match_golden_content(self):
        for name, unpack in (("Packages.gz", gzip.decompress), ("Packages.bz2", bz2.decompress)):
            got = unpack((Path(self.td) / name).read_bytes())
            want = unpack((GOLDEN / name).read_bytes())
            self.assertEqual(got, want, name)

    def test_depictions_exact(self):
        for gp in sorted((GOLDEN / "depictions").glob("*.json")):
            got = (Path(self.td) / "depictions" / gp.name).read_bytes()
            self.assertEqual(got, gp.read_bytes(), gp.name)

    def test_icons_exact(self):
        for gp in sorted((GOLDEN / "icons").glob("*.png")):
            got = (Path(self.td) / "icons" / gp.name).read_bytes()
            self.assertEqual(got, gp.read_bytes(), gp.name)

    def test_release_matches_golden(self):
        for rel in ("Release", "dists/stable/Release"):
            got = strip_date_and_sums((Path(self.td) / rel).read_bytes())
            want = strip_date_and_sums((GOLDEN / rel).read_bytes())
            self.assertEqual(got, want, rel)
        for name in INDEX_FILES:
            rel = f"dists/stable/main/binary-iphoneos-arm64/{name}"
            self.assertEqual((Path(self.td) / rel).read_bytes(),
                             (Path(self.td) / name).read_bytes(), rel)

    def test_check_passes_after_build(self):
        r = run_cli(self.td, "--check")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("校验通过", r.stdout)

    def test_check_detects_stale_artifact(self):
        p = Path(self.td) / "Packages"
        orig = p.read_bytes()
        try:
            p.write_bytes(orig + b"\n")
            r = run_cli(self.td, "--check")
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("产物", r.stderr)
        finally:
            p.write_bytes(orig)

    def test_invariants_hold_for_repo_and_fresh_build(self):
        self.assertEqual(validate(artifact_keys(self.td), self.td), [])
        self.assertEqual(validate(artifact_keys(ROOT), ROOT), [])

    def test_ios_display_matches_depends(self):
        stanzas = mr.parse_control((Path(self.td) / "Packages").read_text(encoding="utf-8"))
        by = {(s["Package"], s["Version"]): FIRMWARE_RE.search(s["Depends"]).group(1) for s in stanzas}
        self.assertEqual(by[("com.wsgshaha.Penicillin", "2.0.14")], "15.0")
        self.assertEqual(by[("com.wsgshaha.Penicillin", "2.0.13")], "16.0")
        self.assertEqual(by[("com.wsgshaha.snapmark", "2.9.0")], "16.0")
        dep = json.loads((Path(self.td) / "depictions/com.wsgshaha.Penicillin.json").read_text(encoding="utf-8"))
        self.assertIn("iOS15.0+ rootless", json.dumps(dep, ensure_ascii=False))


# ---------------------------------------------------------------- 错误处理

class ErrorTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.td, ignore_errors=True)

    def test_duplicate_package_version_fails_without_writing(self):
        make_synthetic_repo(self.td, [
            ("A-1.0.deb", dict(pkg="com.example.a", version="1.0")),
            ("A-1.0-repack.deb", dict(pkg="com.example.a", version="1.0")),
        ])
        r = run_cli(self.td)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("重复的包版本", r.stderr)
        self.assertFalse((Path(self.td) / "Packages").exists())

    def test_missing_firmware_fails(self):
        make_synthetic_repo(self.td, [
            ("A-1.0.deb", dict(pkg="com.example.a", version="1.0", depends="mobilesubstrate")),
        ])
        r = run_cli(self.td)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("firmware", r.stderr)
        self.assertFalse((Path(self.td) / "Packages").exists())

    def test_valid_synthetic_repo_builds_and_checks(self):
        icon = b"\x89PNG\r\n\x1a\nfake-icon"
        make_synthetic_repo(self.td, [
            ("A-1.0.deb", dict(pkg="com.example.a", version="1.0", icon=icon)),
            ("A-1.1.deb", dict(pkg="com.example.a", version="1.1", depends="firmware (>= 15.0)")),
        ])
        r = run_cli(self.td)
        self.assertEqual(r.returncode, 0, r.stderr)
        # 缺失图标时从 deb 提取
        self.assertEqual((Path(self.td) / "icons/com.example.a.png").read_bytes(), icon)
        # 新版本没有图标但已有 icons/com.example.a.png → 沿用并写 Icon
        stanzas = mr.parse_control((Path(self.td) / "Packages").read_text(encoding="utf-8"))
        self.assertEqual([s["Version"] for s in stanzas], ["1.1", "1.0"])
        self.assertTrue(all("Icon" in s for s in stanzas))
        self.assertIn("iOS15.0+ rootless", stanzas[0]["Description"])
        self.assertEqual(validate(artifact_keys(self.td), self.td), [])
        self.assertEqual(run_cli(self.td, "--check").returncode, 0)


# ---------------------------------------------------------------- 属性测试

VERSION_ALPHABET = "0123456789abcxyz.~+"


def rand_version(rng):
    v = "".join(rng.choice(VERSION_ALPHABET) for _ in range(rng.randint(1, 8))).strip(".")
    if not v or v[0] in "~.":
        v = "1" + v
    if rng.random() < 0.15:
        v = f"{rng.randint(0, 2)}:{v}"
    if rng.random() < 0.25:
        v += "-" + "".join(rng.choice("0123ab~") for _ in range(rng.randint(1, 3)))
    return v


def sign(x):
    return (x > 0) - (x < 0)


class DpkgComparePropertyTest(unittest.TestCase):
    def setUp(self):
        self.rng = random.Random(20270102)
        self.vals = [rand_version(self.rng) for _ in range(300)]

    def test_reflexive(self):
        for v in self.vals:
            self.assertEqual(mr.dpkg_compare(v, v), 0, v)

    def test_antisymmetric(self):
        for _ in range(2000):
            a, b = self.rng.choice(self.vals), self.rng.choice(self.vals)
            self.assertEqual(sign(mr.dpkg_compare(a, b)), -sign(mr.dpkg_compare(b, a)), (a, b))

    def test_transitive(self):
        for _ in range(2000):
            a, b, c = (self.rng.choice(self.vals) for _ in range(3))
            if mr.dpkg_compare(a, b) <= 0 and mr.dpkg_compare(b, c) <= 0:
                self.assertLessEqual(mr.dpkg_compare(a, c), 0, (a, b, c))

    def test_known_vectors(self):
        lt = [("1.0~rc1", "1.0"), ("1.0", "1.0-1"), ("1.0", "1.0.0"), ("2.0.13", "2.0.13a"),
              ("2.0.13a", "2.0.14"), ("2.0.13", "2.0.14"), ("1.0a", "1.0b"), ("1.0", "1.0a"),
              ("0.9", "1.0"), ("1.0~~", "1.0~"), ("1.0+git1", "1.0+git2")]
        for a, b in lt:
            self.assertEqual(mr.dpkg_compare(a, b), -1, (a, b))
            self.assertEqual(mr.dpkg_compare(b, a), 1, (b, a))
        for a, b in [("1.0", "1.0"), ("1.0-0", "1.0"), ("1:1.0", "1:1.0"), ("0:1.0", "1.0")]:
            self.assertEqual(mr.dpkg_compare(a, b), 0, (a, b))

    def test_our_repo_version_order(self):
        self.assertLess(mr.dpkg_compare("2.0.11", "2.0.13"), 0)
        self.assertLess(mr.dpkg_compare("2.0.13", "2.0.13a"), 0)
        self.assertLess(mr.dpkg_compare("2.0.13a", "2.0.14"), 0)

    @unittest.skipUnless(shutil.which("dpkg"), "本机没有 dpkg，oracle 对拍只在 CI 运行")
    def test_matches_dpkg_oracle(self):
        pairs = [(self.rng.choice(self.vals), self.rng.choice(self.vals)) for _ in range(120)]
        pairs += [("1.0~rc1", "1.0"), ("2.0.13", "2.0.13a"), ("1:0.1", "2.0"), ("1.0", "1.0.0")]
        for a, b in pairs:
            want = 0
            if subprocess.run(["dpkg", "--compare-versions", a, "lt", b]).returncode == 0:
                want = -1
            elif subprocess.run(["dpkg", "--compare-versions", a, "gt", b]).returncode == 0:
                want = 1
            self.assertEqual(sign(mr.dpkg_compare(a, b)), want, (a, b))


class ControlRoundTripPropertyTest(unittest.TestCase):
    def setUp(self):
        self.rng = random.Random(7)

    def rand_fields(self):
        keys = self.rng.sample(
            ["Package", "Version", "Depends", "Description", "Maintainer", "Custom-Field", "X"],
            k=self.rng.randint(1, 5))
        fields = {}
        for k in keys:
            head = "".join(self.rng.choice("abcXYZ0123 :") for _ in range(self.rng.randint(1, 10))).strip() or "v"
            conts = ["".join(self.rng.choice("abc 0123") for _ in range(self.rng.randint(1, 8)))
                     for _ in range(self.rng.randint(0, 3))]
            fields[k] = head + "".join("\n " + c.rstrip() for c in conts if c.strip())
        return fields

    def test_format_parse_roundtrip(self):
        for _ in range(500):
            fields = self.rand_fields()
            parsed = mr.parse_control(mr.format_stanza(fields))
            self.assertEqual(parsed, [fields])
            self.assertEqual(mr.format_stanza(parsed[0]), mr.format_stanza(fields))

    def test_multiline_description_continuations_are_indented(self):
        fields = {"Package": "com.example.x",
                  "Description": "第一行\n 第二行\n 第三行"}
        meta = {"version": "1.0", "date": "2027-01-02", "author": "t", "size_kb": "1.0 KB",
                "note": "n", "ios": "iOS16.0+ rootless"}
        rich = mr.rich_description(fields, meta)
        stanza = mr.format_stanza({"Description": rich})
        for line in stanza.split("\n")[1:]:
            self.assertTrue(line.startswith(" ") and line.strip(), repr(line))
        parsed = mr.parse_control(stanza)[0]["Description"]
        self.assertTrue(parsed.startswith("第一行\n 第二行\n 第三行\n - 版本：1.0"), repr(parsed))
        # 结构与 depiction 同序：描述段落 → 关键信息列表 → 更新日志；不再使用 ### 大标题
        self.assertNotIn("###", parsed)
        order = [parsed.index(m) for m in ("- 版本：1.0", "- 更新时间：2027-01-02", "- 开发人员：t",
                                            "- 系统兼容：iOS16.0+ rootless", "- 大小：1.0 KB",
                                            "**更新日志**", "**1.0**", "- n")]
        self.assertEqual(order, sorted(order))

    def test_parse_control_ignores_blank_and_garbage(self):
        text = "\n\nPackage: a\nVersion: 1\n\n\nnot a field\nDescription: d\n cont\n"
        stanzas = mr.parse_control(text)
        self.assertEqual(stanzas, [{"Package": "a", "Version": "1"}, {"Description": "d\n cont"}])


class ArAndChecksumPropertyTest(unittest.TestCase):
    def test_read_ar_roundtrip(self):
        rng = random.Random(11)
        for _ in range(100):
            members = []
            for i in range(rng.randint(1, 4)):
                body = bytes(rng.randrange(256) for _ in range(rng.randint(0, 50)))
                members.append((f"m{i}.tar", body))
            self.assertEqual(mr.read_ar(ar_bytes(members)), members)

    def test_read_ar_bad_magic(self):
        with self.assertRaises(ValueError):
            mr.read_ar(b"not an archive")

    def test_read_ar_truncated_header_stops(self):
        data = ar_bytes([("a", b"x")]) + b"short"
        self.assertEqual(mr.read_ar(data), [("a", b"x")])

    def test_checksums_match_hashlib(self):
        rng = random.Random(3)
        with tempfile.TemporaryDirectory() as td:
            for n in (0, 1, 2, 17, 4097):
                data = bytes(rng.randrange(256) for _ in range(n))
                p = os.path.join(td, "f.bin")
                Path(p).write_bytes(data)
                self.assertEqual(mr.checksums(p), (n, hashlib.md5(data).hexdigest(),
                                                   hashlib.sha1(data).hexdigest(),
                                                   hashlib.sha256(data).hexdigest()))

    def test_min_ios_parsing(self):
        cases = [("mobilesubstrate, preferenceloader, firmware (>= 16.0)", "16.0"),
                 ("firmware (>=15.0)", "15.0"),
                 ("firmware ( >= 14.5 ), foo", "14.5"),
                 ("mobilesubstrate, firmware (<< 16.0)", None),
                 ("mobilesubstrate", None), ("", None)]
        for dep, want in cases:
            self.assertEqual(mr._min_ios({"Depends": dep}), want, dep)


if __name__ == "__main__":
    unittest.main(verbosity=2)
