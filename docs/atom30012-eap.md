# Atom 300.12 EAP 实验适配（guard-only 与旧式 VAPI 策略实车验证）

> **状态：guard-only 实车通过；第一次完整 EAP（写 Base）失败并回滚；改用旧式
> VAPI 策略（Base 保持 Basic + 启动后补写）后实车成功：VAPI_autopilot=Enhanced、
> GUI=true，稳定保持；用户已目视确认车机界面出现 EAP 选项。当前 EAP 处于启用状态。
> 分支基于 v1.1.14。**
> 这不是上游已验证功能，也不是“保证不出问题”的方案。真车测试前请先看本文最后的
> “未验证项 / 风险”。

## 背景

项目原来的 EAP「无模块（sdv 开关法）」只有两条重启保护路径：

- `200.11` 默认 / `fsd-cn`：要求 B 区 `summon` 的「配置变化不自动重启」补丁已挂载；
- AMD `300.12`：只对 `libQtCarUtils.so.1.0.0` 的精确 AMD 哈希打
  `CarConfigChangeProcessRestarter::restartProcess()` 补丁。

Atom `300.12` 是第三份构建，既不匹配 AMD 哈希，也没有 `summon` 组可用的字节/符号表。
在旧版 EAP 中写 `VAPI_autopilot=Enhanced` 会触发 QtCar 的配置变更重启；车本身
`VAPI_autopilotBase=Basic`，配置被抹回后 keepalive 再写，形成循环（issue #16、#45）。

## 本适配的精确目标

从你的车机只读拉取的 `libQtCarUtils.so.1.0.0`：

```text
file size           5391480
sha256              fe6a68a54d32f34df0f45f0af29397608e2807186944641c5ad16bcc3e9b92c4
symbol              _ZN31CarConfigChangeProcessRestarter14restartProcessEv
symbol VMA          0x4766e0
file offset         0x4756e0  (4675296)，由 PT_LOAD 0x2aa3e8 -> off 0x2a93e8 换算
首字节              0x41
补丁                 首字节改成 0xc3 (ret)
补丁后 sha256       9fbb9a41f7d4e5648f777269869ee59ac8d2a5ef143677d34e22e192673e1319
独立副本            /home/tesla/car-menu/libUtils.eap.atom.patch
xpin 状态文件        /home/thirdparty/eap-patch/.atom30012.xpin
```

只在当前 lib 的 SHA-256 与 `fe6a68a5…` **精确相等** 时才写入补丁；其它构建一律退回
原来的 `summon` 预检逻辑（或 fail-closed）。

## 代码改动

- `mac/eap_mod.py`（`win/scripts/eap_mod.py` 同步）
  - 增加 `ATOM30012_*` 常量、`DIRECT_GUARDS` 描述表，把 AMD 原有的 prepare /
    abort / restore 逻辑泛化；AMD 的哈希/偏移/功能集保持原样。
  - `apply()` 识别顺序：AMD 精确哈希 → Atom 精确哈希 → 其它构建要求 `summon` 已挂载。
    Atom 走 AMD 同款的“暂停 QtCar → 挂 guard → 写 VAPI → 启动并做 PID 稳定性验证”流程。
  - Atom 采用旧式策略：**不写** `VAPI_autopilotBase`（保持 Basic）；AMD 路径仍写。
  - keepalive 重试上限可配置：Atom 允许 QtCar 启动后补写一次 VAPI（`vapi_max=2`），
    apply 在服务稳定后等 36 秒再最终回读。
  - `revert()` 同时清理 AMD / Atom 两种 guard。
  - 新增 `--libcheck PATH`：离线本地核对原厂哈希、偏移字节和补丁后哈希，不连接车机。
- `mac/atom30012_eap_rollback.sh`：Mac 侧独立回滚入口（默认回滚，`--status` 只读）。
- `tests/test_atom30012_eap.py`：19 个离线测试。
- `mac/build.sh`：把回滚脚本打进 app 的 scripts 目录。
- guard 在无 `/sys/kernel/security/xpin` 的 Atom 300.12 上跳过 xpin 步骤（实测无该模块）；
  失败清理会删除 guard 副本并卸载已挂载目标。

### 同步修复 issue #64 暴露的两个 bug

2027-01-01 上游新增的 issue #64（AMD 300.12）指出本项目原有 EAP 的两个缺陷，
Atom 直接复用旧逻辑也会中招，因此本分支一并修了：

1. **挂载验证误判**：`/proc/mounts` 的源列是底层块设备（如
   `/dev/mapper/...`），不是 bind 源路径 `/home/tesla/car-menu/...`，旧代码用
   `awk '$2==t{print $1}'` 与副本路径比较必然 `MOUNT_VERIFY_FAILED`；失败清理分支
   也用同一判断，可能跳过卸载并留下挂载。
   - 现在只验证「目标是 mountpoint」+「目标 SHA-256 == 补丁后哈希」；
   - abort 时只要目标是 mountpoint 就卸载（`/proc/mounts` 的第 2 列目标路径是对的）。
2. **最终回读假成功**：旧 `apply()` 的最后一步只判断 `ldvs` 输出非空，即使
   `VAPI_autopilot` 已回落 Basic / GUI 为 false 也返回 `ok: true`。
   - 现在服务启动后会重试回读并严格校验：
     `VAPI_autopilot=Enhanced`；
     guard 构建还要求 `GUI_actuallySmartSummonAvailable=true`、
     `GUI_useAutopark2=true`；AMD 路径仍要求 `VAPI_autopilotBase=Enhanced`；
   - 任一不符就执行 `revert()` 并返回失败。

### 重启后的安全保护

之前的 EAP keepalive 由 `fixip.sh` 开机拉起，但重启后 bind-mount/xpin guard 会丢失。
如果此时 keepalive 继续写 `VAPI_autopilot`，就会再次触发配置重启。

Atom keepalive 现在在 `once()` 最前面检查目标库的实际 SHA-256：

```sh
GH=$(sha256sum /usr/tesla/UI/lib/libQtCarUtils.so.1.0.0 2>/dev/null | awk '{print $1}')
if [ "$GH" != "<ATOM30012_PATCHED_SHA>" ]; then
  # 只记一次 .guard.missing，跳过 VAPI/features 写入
  return 0
fi
```

因此：

- **guard 在**：正常保持 Enhanced / EAP 开关；
- **重启后 guard 丢失**：keepalive 仍会被 fixip.sh 拉起，但不会写 VAPI，避免循环；
- 需用 App 的「E. 车机重启后一键恢复」或再次 `--apply` 重新挂 guard 后才恢复写入。

## 已在离线完成的验证

```text
$ .venv/bin/python mac/eap_mod.py --libcheck atom_libQtCarUtils.so.1.0.0
{
  "ok": true,
  "guard": "atom30012",
  "state": "original",
  "sha256": "fe6a68a5...",
  "offset": 4675296,
  "byte_at_offset": "41",
  "patched_sha256": "9fbb9a41...",
  "expected_patched_sha256": "9fbb9a41..."
}
```

说明：原厂哈希、符号文件偏移、首字节和补丁后哈希四者一致。`libcheck` 通过
**只代表字节层面正确**，不代表实车行为已验证。

单元测试覆盖：

- 精确哈希/独立副本/xpin 命令构造；
- Atom apply 不再要求 `summon`，并包含 service 启停与 PID 稳定性步骤；
- guard 准备失败时在任何 DataValue 写入前中止；
- 未知构建仍必须通过 `summon` 预检；
- keepalive 的 guard 自检在 `record_orig` / VAPI 写入之前；
- `revert` 同时处理 AMD/Atom guard 并清 `trs_state` 的 eap 标记；
- `status` 能区分 `guard=none` 与 `guard=atom30012`；
- mountpoint + 目标哈希校验（不再比较 `/proc/mounts` 源列）；
- 最终回读为 Basic 时必须回滚，不能假成功。
- guard-only 只挂 guard、重启 QtCar 加载，不写任何 VAPI/EAP，也不创建 keepalive；
  服务失败会自动撤销 guard。
- `original.properties` 只记录 EAP 会写的键（含 guard 的 Base）；还原循环单键失败
  继续执行并报告失败键。
- 无 xpin 模块时跳过 xpin 保存/关闭步骤；失败时清理 guard 副本。

## 实车 guard-only 结果（2027-01-01）

已在一台 2021 Model 3 / Atom A3950 / 2026.26.300.12 上执行，只挂 guard，不写 EAP：

- 初次 `--guard-only` 在该车无 `/sys/kernel/security/xpin/enforce` 时失败：
  未挂载、未重启服务、未写 VAPI；随后已改为有 xpin 模块才保存/关闭，
  并补齐失败时删除独立副本的清理。
- 重试成功：
  - `guard=atom30012`；目标库 SHA-256 = `9fbb9a41…`；
  - QtCar / QtCarVehicle 重启并稳定（PID 21378 / 22364，复核运行 43s / 33s）；
  - `VAPI_autopilot=Basic`、`VAPI_autopilotBase=Basic`；未安装 keepalive、未写 EAP 配置。
- `--guard-only-revert` 成功：
  - 卸载 guard、删除副本、恢复原厂哈希 `fe6a68a5…`；
  - 重启 QtCar / QtCarVehicle（PID 24025 / 24947）后稳定；
  - `guard=none`；EAP keepalive / hook 仍不存在；
  - `/home/thirdparty/eap-patch/` 为空目录，`/home/tesla/car-menu/` 无 guard 副本。

**该轮 guard-only 测试没有执行完整 `--apply`。**

## 第一次完整 EAP 测试（写 Base=Enhanced，失败并自动回滚）

guard-only 通过后执行了一次完整 `--apply`（当时 Atom 也写 Base）：

- 成功阶段：guard 挂载，EAP 开关、`VAPI_autopilot=Enhanced`、`VAPI_autopilotBase=Enhanced`
  当场写入成功；QtCar / QtCarVehicle 重启后服务稳定。
- 最终回读失败并自动回滚：
  - `VAPI_autopilot = Basic`（回落）
  - `VAPI_autopilotBase = Enhanced`
  - `GUI_actuallySmartSummonAvailable = false`
  - `GUI_useAutopark2 = false`
- keepalive 日志：
  - `set VAPI_autopilot 2 (was Basic)；第 1 次，30s 后再试`
  - `VAPI_autopilot 首次写入后仍被抹回 Basic：停手，不再自动重写以避免 QtCar 重启循环`
- 结论：**guard 能加载且服务稳定，但写 Base=Enhanced 的策略下 VAPI 会被抹回 Basic。**

回滚中顺带修复并验证：

- 原始值记录从 310 行全部 `FEATURE_*` 改为只记录 EAP 会写的 10 个键（含 guard 的
  `VAPI_autopilotBase`），跳过 `@invalid`；
- `sdv` 还原循环遇单个键失败继续执行，输出 `FAIL:<key>`、`RESTORE_TOTAL/FAILED`；
- 第一次失败遗留的 `FEATURE_enableTeslaLanePositionAlgo=true` 已恢复为基线 false，
  EAP 相关键与基线逐项一致；测试目录已清理。

## 第二次完整 EAP 测试（旧式 VAPI 策略，成功）

依据 PR #27 的实车验证（明确写着 `VAPI_autopilotBase` 保持 Basic、EAP UI 可见）以及
issue #64 线索，改为：

- 不写 `VAPI_autopilotBase`，让它保持 Basic；
- keepalive 允许 QtCar 启动后补写一次 `VAPI_autopilot`（总写入上限 2 次，30s 退避）；
- `apply` 在服务稳定后等待 36 秒让补写窗口生效，再严格回读；
- 保留 Atom guard、guard 哈希自检、最终回读和自动回滚。

2027-01-01 实测结果：

- `apply` 返回 `ok=true`，未触发回滚。
- 最终回读：`VAPI_autopilot=Enhanced`、`VAPI_autopilotBase=Basic`、
  `GUI_actuallySmartSummonAvailable=true`、`GUI_useAutopark2=true`。
- eap.log：
  - 记录 EAP 相关原始值 10 行；
  - 07:13:42 第 1 次写 VAPI（30s 后重试）；
  - 07:14:13 第 2 次写 VAPI（60s 后重试）；
  - 07:15:15 `VAPI_autopilot 已保持 Enhanced，清零重试计数`。
- 60 秒后复查：`eap_vapi_retry=0`、`eap_vapi_gaveup=false`，VAPI 仍 Enhanced，
  Base 仍 Basic，GUI 两个标志仍为 true；超过 2 分钟未回落。
- 服务稳定：QtCar PID 24013 已运行 139s，QtCarVehicle PID 25099 已运行 130s。
- 当前状态：**EAP 处于启用状态**，`guard=atom30012`，keepalive 运行，fixip hook 已写，
  `original.properties` 为 10 行目标键。EAP 的 7 个开关均为目标值。

这说明**技术状态层面**旧式策略在这台 Atom 300.12 上可行。2027-01-01 用户已目视确认
车机界面出现 EAP 选项（上游 issue #64 的 AMD 旧策略曾出现值保持但 UI 无变化，
所以这一步是必要的实车确认）。实际驾驶功能（如自动泊车/变道）仍需在安全条件下
验证；不要仅凭 UI 出现就假定所有功能完全可用。

## 当前复现 / 后续验证

- 当前 EAP 已启用；重启后 guard 会丢，keepalive 检测到 guard 缺失会跳过写入，
  需要重新 `eap_mod.py --apply` 或 App 的「E 车机重启后一键恢复」。
- 如果确认 UI 没有实际 EAP 功能，执行 `cd mac && ./atom30012_eap_rollback.sh` 回滚。
- 回滚会停 keepalive、按 10 行 `original.properties` 还原、移除 hook、置 disabled、
  卸载 guard、恢复 xpin、重启 QtCar/QtCarVehicle 并清 `trs_state` 的 eap 标记。

## 回滚脚本

```sh
cd mac
./atom30012_eap_rollback.sh              # 回滚
./atom30012_eap_rollback.sh --status     # 只读查看
```

它只是 `eap_mod.py --revert` 的独立入口，不依赖图形界面；需要 SSH 隧道 2200 可用。
回滚会执行：

- 停 keepalive；
- 用 `sdv` 写回 `original.properties`；
- 移除 `fixip.sh` 的 EAP 钩子；
- 写 `disabled` 哨兵、清 `.vapi.*`；
- 卸掉 Atom guard 的 bind-mount、恢复 xpin、删除 `libUtils.eap.atom.patch`；
- 重启 QtCar/QtCarVehicle、清 `trs_state` 的 eap 标记。

紧急情况下即使图形界面异常，只要隧道可用，应优先跑这个脚本。

## 未验证项 / 风险

- **旧式策略已实车成功**：VAPI Enhanced + GUI true 稳定，用户已目视确认 EAP 选项出现；
  实际驾驶功能仍需安全条件下验证，不能把 DataValue/UI 成功等同于所有功能完全可用。
- 上游最新反馈（#55 / #61 / #64 / #65）显示：Atom 300.12 仍不在上游支持列表内；
  AMD 300.12 也出现过「值保持 Enhanced 但实际无 EAP 选项」的情况。
- Atom 走旧式策略：不写 `VAPI_autopilotBase=Enhanced`（保持 Basic），该思路来自
  PR #27 的 AMD 实车验证；在 Atom 上目前只确认了 DataValue 与 GUI 标志稳定。
- `restartProcess()` 的 `ret` patch 已确认能加载且服务稳定，但「配置变化时确实不
  重启 QtCar」这一拦截效果尚未用触发式测试单独验证。
- Atom 300.12 没有 `/sys/kernel/security/xpin`；无 xpin 路径已实测，重启后的
  guard/xpin 状态一致性未逐步验证。
- 当前 EAP 已启用；重启后 guard 会丢失，重启测试尚未执行。若需要回到基线，使用
  回滚脚本。
- keepalive 每 5 秒对 5.4 MB 库做一次 SHA-256，有轻微 CPU 开销；若总线负载明显可改为
  先查 `/proc/mounts` 再算哈希；
- App 的 EAP 状态 UI 还没有专门的 “guard” 指示灯（`--status` JSON 里有 `guard` 字段）；
- 不要把这个适配当作 200.11 / AMD 300.12 / 其它固件的通用方案；它们仍走原有路径。
