"""通过 GitHub Git Data API 推送本地 HEAD。

用途：当 `git push` 因网络（github.com CONNECT 502）不可用时，
用 api.github.com 上传 blob/tree/commit 并更新 ref。

用法：
    python tools/push_via_api.py [owner/repo]

凭据：从 Windows 凭据管理器读取 GitHub Desktop 存的 wsgshaha OAuth token。
"""

import base64
import ctypes
import ctypes.wintypes as wt
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_REPO = "wsgshaha/repo"
CRED_TARGET = "GitHub - https://api.github.com/wsgshaha"


class CREDENTIAL(ctypes.Structure):
    _fields_ = [("Flags", wt.DWORD), ("Type", wt.DWORD),
                ("TargetName", wt.LPWSTR), ("Comment", wt.LPWSTR),
                ("LastWritten", wt.FILETIME), ("CredentialBlobSize", wt.DWORD),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_char)),
                ("Persist", wt.DWORD), ("AttributeCount", wt.DWORD),
                ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wt.LPWSTR), ("UserName", wt.LPWSTR)]


def token():
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    p = ctypes.POINTER(CREDENTIAL)()
    if not adv.CredReadW(CRED_TARGET, 1, 0, ctypes.byref(p)):
        raise RuntimeError(f"读不到凭据: {CRED_TARGET}")
    c = p.contents
    blob = ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize).decode()
    adv.CredFree(p)
    return json.loads(blob[blob.find("{"):])["credential"]["accessToken"]


def main():
    repo = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_REPO
    tok = token()

    def api(path, method="GET", payload=None):
        req = urllib.request.Request(
            "https://api.github.com" + path, method=method,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Authorization": "token " + tok, "User-Agent": "push-api",
                     "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                b = r.read()
                return r.status, (json.loads(b) if b else {})
        except urllib.error.HTTPError as e:
            b = e.read()
            try:
                return e.code, json.loads(b) if b else {}
            except Exception:
                return e.code, {"raw": b.decode("utf-8", "replace")[:300]}

    def git(*a, binary=False):
        r = subprocess.run(["git", "-C", ROOT, *a], capture_output=True, check=True)
        return r.stdout if binary else r.stdout.decode("utf-8")

    st, ref = api(f"/repos/{repo}/git/ref/heads/main")
    if st != 200:
        print("取远端 ref 失败:", st, ref.get("message"))
        return 1
    parent = ref["object"]["sha"]
    print(f"远端 HEAD: {parent[:8]}")

    entries, cache = [], {}
    raw = git("ls-tree", "-r", "-z", "HEAD", binary=True).decode("utf-8")
    for item in [x for x in raw.split("\0") if x]:
        head, path = item.split("\t", 1)
        mode, _, bsha = head.split()
        if bsha not in cache:
            content = git("cat-file", "blob", bsha, binary=True)
            st, d = api(f"/repos/{repo}/git/blobs", "POST",
                        {"content": base64.b64encode(content).decode(),
                         "encoding": "base64"})
            if st != 201:
                print("blob 失败:", path, st, d.get("message"))
                return 1
            cache[bsha] = d["sha"]
        entries.append({"path": path, "mode": mode, "type": "blob",
                        "sha": cache[bsha]})
    print(f"上传 {len(entries)} 个文件（{len(cache)} 个 blob）")

    st, d = api(f"/repos/{repo}/git/trees", "POST", {"tree": entries})
    if st != 201:
        print("tree 失败:", st, d.get("message"))
        return 1

    msg = git("log", "-1", "--format=%B").rstrip("\n")
    who = {"name": git("config", "user.name").strip(),
           "email": git("config", "user.email").strip(),
           "date": git("log", "-1", "--format=%aI").strip()}
    st, d = api(f"/repos/{repo}/git/commits", "POST",
                {"message": msg, "tree": d["sha"], "parents": [parent],
                 "author": who, "committer": who})
    if st != 201:
        print("commit 失败:", st, d.get("message"))
        return 1
    new = d["sha"]

    st, _ = api(f"/repos/{repo}/git/refs/heads/main", "PATCH",
                {"sha": new, "force": True})
    print(f"新 commit: {new[:8]}  ref 更新: {st}")
    return 0 if st == 200 else 1


if __name__ == "__main__":
    sys.exit(main())
