# 更新日志

## 2026-12-07
- SnapMark 更新至 2.9.0（`com.wsgshaha.snapmark`）：给系统原生相机添加水印信息功能。
- 源增加 Sileo native depiction：详情页现在显示完整信息与更新日志，不再只有一行 Description。

## 2026-12-04
- 新增 SnapMark 2.7.0（`com.wsgshaha.snapmark`）：给原生相机添加水印信息，依赖 mobilesubstrate / preferenceloader / firmware >= 16.0。
- Penicillin 升级至 2.0.13（`com.wsgshaha.Penicillin`）；2.0.11 仍保留在源中，可按需降级。
- 索引重建：Packages 共 4 个条目（含同包多版本），Release 校验和自洽。

## 2026-12-03
- 源上线：`https://wsgshaha.github.io/repo/`，Sileo / Zebra / Cydia 均可添加。
- 初始包：Penicillin 2.0.11、HomeBarCustom 1.4.0，均为 iphoneos-arm64（rootless）。
- 修复 Sileo 报 `Could not parse release file`：Release 改为纯 ASCII、Date 使用 `+0000`、补回 Suite/Components/Version 1.0。
