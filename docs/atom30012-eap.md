# Atom 300.12 EAP 实验适配（离线阶段）

> **状态：guard-only 实车通过；完整 EAP 实车尝试失败（VAPI 回落 Basic）并已回滚。
> 当前无模块 EAP 方案在这台 Atom 300.12 上不可用。分支基于 v1.1.14。**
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
  - Atom 的 EAP features 包含 `VAPI_autopilotBase=Enhanced`（和 AMD 300.12 一致；
    **这是基于 AMD 行为的假设，尚未实车验证**）。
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
     guard 构建还要求 `VAPI_autopilotBase=Enhanced`、
     `GUI_actuallySmartSummonAvailable=true`、`GUI_useAutopark2=true`；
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

## 完整 EAP 测试结果（2027-01-01，失败并自动回滚）

在 guard-only 通过后执行了一次完整 `--apply`：

- 成功阶段：guard 挂载，EAP 开关与 `VAPI_autopilot` / `VAPI_autopilotBase` 全部写入 Enhanced；
  QtCar / QtCarVehicle 重启后服务稳定。
- 最终回读失败（自动回滚）：
  - `VAPI_autopilot = Basic`（回落）
  - `VAPI_autopilotBase = Enhanced`
  - `GUI_actuallySmartSummonAvailable = false`
  - `GUI_useAutopark2 = false`
- keepalive 日志：
  - `set VAPI_autopilot 2 (was Basic)；第 1 次，30s 后再试`
  - `VAPI_autopilot 首次写入后仍被抹回 Basic：停手，不再自动重写以避免 QtCar 重启循环`
- 结论：**guard 能加载且不会让 QtCar 服务崩溃，但它不能阻止 `VAPI_autopilot`
  被车机/网关抹回 Basic；当前无模块 EAP 方案在这台 Atom 300.12 上没有成功。**
  这与上游 #64 / #65 的反馈一致。
- 回滚过程中发现两处清理问题并已修复：
  - `original.properties` 原来会记录全部 `FEATURE_*`（310 行），其中不可写的键会让
    顺序 `sdv` 还原循环中途退出；现在只记录 EAP 真正会写的键（含 guard 的
    `VAPI_autopilotBase`），并跳过 `@invalid`；
  - 还原循环遇到单键失败不再整段退出，而是继续还原其余键、输出 `FAIL:<key>` 和
    `RESTORE_TOTAL/FAILED`。
  - 本次被遗留为 true 的 `FEATURE_enableTeslaLanePositionAlgo` 已手工恢复为基线
    false；当前 EAP 相关键与基线逐项一致。
- 测试后已清理 `/home/thirdparty/eap-patch` 测试目录。

最终状态（清理后，只读核对）：

```text
guard=none, VAPI_autopilot=Basic, VAPI_autopilotBase=Basic
eap_dir=false, eap_installed=false, eap_running=false, eap_hook=false
libQtCarUtils sha256 = fe6a68a5…（原厂）
EAP 相关键与 00:04 基线逐项一致
```

## 后续完整 EAP 尝试步骤（当前方案已失败，仅供参考）

> **建议先暂缓上车。** 上游 issue #64（AMD）和 #65（Atom）指出：即使把值写进去
> 甚至短暂保持 Enhanced，也可能没有真实的 EAP 界面/功能效果（常见解释是 MCU 侧
> 写值无法覆盖 APE 从签名配置读到的 Basic 授权，该解释尚未被项目确认）。
> 在维护者给出明确结论前，本适配只能当作离线研究与实验代码。

1. 先确认隧道 2200 已连通、Mac 不休眠、车辆 P 挡、非 OTA 进行中；
2. 只读预检：`cd mac && ./atom30012_eap_rollback.sh --status`，确认 `guard=none`、
   `eap_installed=false`；
3. 再次确认 `--libcheck` 的输入库哈希仍是 `fe6a68a5…`；
4. guard-only **已实际通过**；如需复测：

   ```sh
   cd mac
   .venv/bin/python eap_mod.py --guard-only
   # 验证 status：guard=atom30012、QtCar/QtCarVehicle run 稳定
   .venv/bin/python eap_mod.py --status
   ./atom30012_eap_rollback.sh --guard-only-revert
   ```

   `--guard-only` 会重启 QtCar/QtCarVehicle（屏幕会短暂黑一下），不写
   `VAPI_autopilot`、不创建 keepalive；服务重启不稳定会自动撤销 guard。
5. 只有 guard 实测通过后，才执行 apply：
   `cd mac && .venv/bin/python eap_mod.py --apply`（或使用重打包后的 App D 区）；
6. 验收：
   - `--status` 显示 `guard=atom30012`、`flags.eap_guard_active=true`、
     `flags.eap_running=true`、`flags.eap_enhanced=true`、`raw.vapi=Enhanced`、
     `raw.vbase=Enhanced`；
   - `steps` 里的 QtCar/QtCarVehicle 健康检查均为稳定运行；
   - 观察若干分钟，无 QtCar 反复重启；
   - 最终回读步骤必须为 `VAPI_autopilot=Enhanced`、`VAPI_autopilotBase=Enhanced`、
     `GUI_actuallySmartSummonAvailable=true`、`GUI_useAutopark2=true`，并且界面
     确实出现 EAP 相关选项；否则不算成功，应立即回滚；
7. 回滚：`cd mac && ./atom30012_eap_rollback.sh`，然后确认：
   - `guard=none`、`eap_disabled=true`、`eap_installed` 的 keepalive 已停；
   - VAPI/vbase 恢复 Basic（`original.properties`）；
   - QtCar/QtCarVehicle 正常；
8. 重启测试（只在第 6 步稳定后）：车机重启 → guard 应为 `none`，keepalive 存在但
   `.guard.missing` 置位且 VAPI 应为 Basic；再用 E 区「一键恢复」重挂 guard。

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

- **完整 EAP 已实车尝试但失败**：VAPI 在 QtCar 启动后回落 Basic，最终回读触发
  自动回滚；guard 能加载且服务稳定，但当前无模块 EAP 方案不可用。
- 上游最新反馈（#55 / #61 / #64 / #65）显示：Atom 300.12 仍不被支持；
  AMD 300.12 也出现「值短暂 Enhanced 但实际无 EAP 选项」的情况。本分支只修复了
  其中可确定的挂载校验与最终回读 bug，**不等于 EAP 功能已适配成功**。
- Atom 300.12 写 `VAPI_autopilotBase=Enhanced` 是否与 AMD 行为一致未经验证；
  若回读不通过，apply 会自动回滚，但可能出现一次界面重启。
- `restartProcess()` 的 `ret` patch 是否足以覆盖 Atom 所有配置变更路径，未验证；
- xpin 在 Atom 上的行为、重启后状态文件的一致性，未逐步验证；
- keepalive 每 5 秒对 5.4 MB 库做一次 SHA-256，有轻微 CPU 开销；若总线负载明显可改为
  先查 `/proc/mounts` 再算哈希；
- App 的 EAP 状态 UI 还没有专门的 “guard” 指示灯（`--status` JSON 里有 `guard` 字段）；
- 不要把这个适配当作 200.11 / AMD 300.12 / 其它固件的通用方案；它们仍走原有路径。
