# 越狱软件源

GitHub Pages 托管的 apt 源，供 Sileo / Zebra / Cydia 使用。

## 加包

把 `.deb` 丢进 `debs/`，在 `CHANGELOG.md` 顶部追加一条变更记录，然后 push 到 `main`。
GitHub Actions 会自动重建 `Packages` / `Packages.gz` / `Packages.bz2` / `Release` 并提交回来。

本地也可以手动生成：

```bash
python tools/make_repo.py
```

## 改源信息

编辑 `repo.json`：`origin`（源地址，末尾带 `/`）、`label`（显示名）、`description`。

改完记得重跑一次 `make_repo.py`，否则 `Release` 里的 `Version` 和校验和不会更新。

## 目录

| 路径 | 作用 |
| --- | --- |
| `debs/` | 所有 deb 包 |
| `tools/make_repo.py` | 扫描 deb、生成索引 |
| `tools/make_icon.py` | 生成 `CydiaIcon.png` |
| `Packages*` `Release` | 自动生成的索引，不要手改 |
| `index.html` | 网页展示页（读 Packages / CHANGELOG.md 渲染） |
| `CHANGELOG.md` | 更新日志，按日期倒序；展示页自动读取 |

## Pages 设置

仓库 Settings → Pages → Source 选 `Deploy from a branch`，分支 `main`，目录 `/ (root)`。
根目录的 `.nojekyll` 会让 Pages 跳过 Jekyll 处理。

## 注意

- 包必须与设备架构匹配。当前均为 `iphoneos-arm64`（rootless）。
- 上传同名包的不同版本时，索引会保留全部版本，装哪个由 Sileo 决定。
- 单个文件上限 100 MB，仓库建议控制在 1 GB 以内。
