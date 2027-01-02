#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Intel MCU2 无 EAP 模块 → 车机侧 DataValue 开关法启用 EAP（参考用户提供的
《EAP-无模块实现说明》, 2026-12-27, 固件 2026.26.200.11）。

不做任何证书 / .so / Secured Config 修改：
  1) sdv VAPI_autopilot 2（Enhanced，无模块时的关键值）
  2) 一组 EAP FEATURE_* 开关置位
  3) 常驻 keepalive 每 5 秒核对并写回（网关上报会回落到 Basic）
  4) 开机自启：挂在 /home/tesla/fixip.sh 末尾（车机重启后 /home 仍在）

故意不碰 FEATURE_fullSelfDriving 等 FSD 专属开关（实测会 DAS_autopilotState=Unavailable）。

子命令：
  --status / --apply / --revert / --install-autostart / --remove-autostart
"""
import os
import sys
import json
import argparse
import base64
import hashlib
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mcu_mod  # noqa: E402

EAP_DIR = "/home/thirdparty/eap-patch"
EAP_SH = EAP_DIR + "/eap-keepalive.sh"
EAP_CONF = EAP_DIR + "/eap.conf"
EAP_ORIG = EAP_DIR + "/original.properties"
EAP_LOG = EAP_DIR + "/eap.log"
EAP_PID = "/tmp/eap-keepalive.pid"
EAP_DISABLED = EAP_DIR + "/disabled"
FIXIP = "/home/tesla/fixip.sh"
HOOK_BEGIN = "# === eap-keepalive autostart (tesla-rootssh) ==="
HOOK_END = "# === end eap-keepalive autostart ==="
SDV = "/usr/local/bin/sdv"
LDVS = "/usr/local/bin/ldvs"

# AMD 2026.26.300.12: writing VAPI_autopilot triggers CarConfigChangeProcessRestarter.
# Patch only the exact known build; the library is stripped and exports restartProcess.
AMD30012_LIB = "/usr/tesla/UI/lib/libQtCarUtils.so.1.0.0"
# 独立副本：不与 B 区 summon 组的共享 /home/tesla/car-menu/libUtils.patch 混用
# （summon 组整份 cp 重置/回滚删副本时会动那份文件；EAP 补丁只是 restartProcess 首字节 c3）
AMD30012_COPY = "/home/tesla/car-menu/libUtils.eap.patch"
AMD30012_ORIG_SHA = "0f23fb29509982e93ddf5154e62deef08fbb36fe612ca1d5972e29c869e6d849"
AMD30012_PATCHED_SHA = "677d92e1b98523e7076478f5a71621f867171877a432b98a476e2fa6ad6d1fa1"
AMD30012_RESTART_OFF = 4704928  # 0x47caa0; symbol CarConfigChangeProcessRestarter::restartProcess at VMA 0x47daa0

# Atom 2026.26.300.12 (Intel MCU2 / ice) 是另一份构建，不能套用 AMD 的哈希/偏移。
# libQtCarUtils.so.1.0.0 导出同一个
# CarConfigChangeProcessRestarter::restartProcess()
# 符号；VMA 0x4766e0 经 PT_LOAD 换算后的文件偏移为 0x4756e0，首字节 0x41。
# 离线把该字节改为 0xc3（ret）后得到 PATCHED_SHA；这是实验性适配，需实车验证。
ATOM30012_LIB = "/usr/tesla/UI/lib/libQtCarUtils.so.1.0.0"
ATOM30012_COPY = "/home/tesla/car-menu/libUtils.eap.atom.patch"
ATOM30012_ORIG_SHA = "fe6a68a54d32f34df0f45f0af29397608e2807186944641c5ad16bcc3e9b92c4"
ATOM30012_PATCHED_SHA = "9fbb9a41f7d4e5648f777269869ee59ac8d2a5ef143677d34e22e192673e1319"
ATOM30012_RESTART_OFF = 4675296  # 0x4756e0; symbol VMA 0x4766e0

# 精确匹配 300.12 的「配置变化 → 重启 QtCar」守护补丁。
# 每个 guard 使用独立副本和独立 xpin 状态文件，不与 B 区共享副本互删。
DIRECT_GUARDS = {
    "amd30012": {
        "marker": "AMD30012",
        "lib": AMD30012_LIB,
        "copy": AMD30012_COPY,
        "orig": AMD30012_ORIG_SHA,
        "patched": AMD30012_PATCHED_SHA,
        "off": AMD30012_RESTART_OFF,
        "xpin": EAP_DIR + "/.amd30012.xpin",
    },
    "atom30012": {
        "marker": "ATOM30012",
        "lib": ATOM30012_LIB,
        "copy": ATOM30012_COPY,
        "orig": ATOM30012_ORIG_SHA,
        "patched": ATOM30012_PATCHED_SHA,
        "off": ATOM30012_RESTART_OFF,
        "xpin": EAP_DIR + "/.atom30012.xpin",
    },
}

# 必须保持的 EAP 开关（true/false 由 value 决定）
EAP_FEATURES = [
    ("FEATURE_dasLaneSupportSystemEnabled", "true"),
    ("FEATURE_dasDriveOnNavEnabled", "true"),
    ("FEATURE_dasDriveOnNavMapsOkay", "true"),
    ("FEATURE_enableTeslaLanePositionAlgo", "true"),
    ("FEATURE_useWayLaneProb", "true"),
    ("FEATURE_actuallySmartSummonEnabled", "true"),
    ("FEATURE_teslaAutoparkDisabled", "false"),
]
# 300.12（AMD 与 Atom）的授权是 Basic（ldvs 读到 VAPI_autopilotBase,Basic），
# 写 Enhanced 会被网关抹回并触发 CarConfigChangeProcessRestarter —— 就是 PR40 修掉的
# 重启循环；200.11 上 apply 的回读校验也会恒失败、把整个 EAP 回滚掉。只在 300.12 路径带。
EAP_FEATURES_AMD30012 = [
    ("VAPI_autopilotBase", "Enhanced"),
]
# 可选开关（eap.conf 打开才保持；默认关）
EAP_OPTIONAL = [
    ("no_confirm_ulc", "FEATURE_dasNoConfirmULCEnabled", "true"),
    ("speed_limit_from_signs", "FEATURE_enableSpeedLimitFromSigns", "true"),
]

# keepalive 脚本（纯 /bin/sh，无 bash-ism；车机 /bin/sh 是 busybox）
KEEPALIVE = """#!/bin/sh
# eap-keepalive.sh — 每 5 秒核对并保持 EAP 开关 / VAPI_autopilot（无模块时用）
# 由 tesla-rootssh 部署；不碰 FSD 专属开关，不改任何 /usr 文件。
D="%EAP_DIR%"
LOG="$D/eap.log"
CONF="$D/eap.conf"
ORIG="$D/original.properties"
PIDF="%EAP_PID%"
SDV="/usr/local/bin/sdv"
LDVS="/usr/local/bin/ldvs"
[ -f "$D/disabled" ] && exit 0

trim() {
  [ -f "$LOG" ] || return 0
  [ "$(wc -c < "$LOG" 2>/dev/null || echo 0)" -gt 200000 ] || return 0
  tail -200 "$LOG" > /tmp/eap.log.trim 2>/dev/null && cat /tmp/eap.log.trim > "$LOG" 2>/dev/null
}

record_orig() {
  [ -f "$ORIG" ] && return 0
  # 先写临时文件；只有真的读到内容才落盘（ldvs 读空时不能留下 0 字节的 original.properties，
  # 否则 revert 无法还原原值；每 5 秒的 keepalive 也会一直白写）
  _tmp="$ORIG.tmp"
  # 只记录 EAP 真正会写/保持的键（features + VAPI_autopilot + guard 的 Base）；
  # 不落盘全部 FEATURE_*，避免还原时写入无关配置或卡在只读/不可写键上。
  "$LDVS" 2>/dev/null | grep -E '^(%ORIG_KEYS%),' \
      | while IFS=, read -r k v; do
          [ -n "$k" ] || continue
          [ "$v" = "@invalid" ] && continue
          echo "$k=$v"
        done > "$_tmp" 2>/dev/null
  if [ -s "$_tmp" ]; then mv "$_tmp" "$ORIG"; log "recorded original -> $ORIG ($(wc -l < "$ORIG") lines)"
  else rm -f "$_tmp" "$ORIG"; fi
}

log() { echo "$(date '+%m-%d %H:%M:%S') $*" >> "$LOG"; }

setdv() {  # key value
  cur=$("$LDVS" 2>/dev/null | grep -E "^$1," | head -1 | cut -d, -f2)
  [ "$cur" = "$2" ] && return 0
  "$SDV" "$1" "$2" >/dev/null 2>&1
}

# VAPI_autopilot 写 Enhanced 会触发 libQtCarUtils 的「配置变化 → 重启进程」
# (CarConfigChangeProcessRestarter)。车本身授权是 Basic（VAPI_autopilotBase=Basic）时
# 写进去又会被抹回，5 秒后 keepalive 再写 → 无限重启循环（issue #16：~19 秒一轮、
# 4 分 52 秒 16 次）。所以这里按退避重试，连续被抹回 5 次就停手并留日志。
VAPI_N="$D/.vapi.retry"     # 已写次数（连续被抹回）
VAPI_NEXT="$D/.vapi.next"   # 下次允许重写的时间（epoch 秒）
VAPI_GAVEUP="$D/.vapi.gaveup"

vapi_guard() {  # $1 = 当前读到的 VAPI_autopilot 值
  v=$1; n=$(cat "$VAPI_N" 2>/dev/null || echo 0); now=$(date +%s)
  next=$(cat "$VAPI_NEXT" 2>/dev/null || echo 0)
  case "$v" in
    Enhanced|SelfDriving|2|3)
      # 保持住了 Enhanced 且已过退避窗 → 清零重试计数（只认真正的稳定，不认刚写完那一下）
      if [ "$n" -gt 0 ] && [ "$now" -ge "$next" ]; then
        echo 0 > "$VAPI_N"; rm -f "$VAPI_NEXT" "$VAPI_GAVEUP"
        log "VAPI_autopilot 已保持 Enhanced，清零重试计数"
      fi
      return 0 ;;
  esac
  [ -f "$VAPI_GAVEUP" ] && return 0
  [ "$now" -lt "$next" ] && return 0    # 退避窗口内：先不写，避免又触发重启
  # 达到重试上限仍被回落：不再自动重写，避免 QtCar 重启循环；
  # 需要人工检查固件适配后再重新 apply。
  if [ "$n" -ge %VAPI_MAX% ]; then
    : > "$VAPI_GAVEUP"
    log "VAPI_autopilot 首次写入后仍被抹回 $v：停手，不再自动重写以避免 QtCar 重启循环"
    return 0
  fi
  "$SDV" VAPI_autopilot 2 >/dev/null 2>&1
  n=$((n + 1)); echo "$n" > "$VAPI_N"
  case "$n" in
    1) dly=30;; 2) dly=60;; 3) dly=120;; *) dly=300;;
  esac
  echo $((now + dly)) > "$VAPI_NEXT"
  log "set VAPI_autopilot 2 (was $v)；第 $n 次，${dly}s 后再试"
}

once() {
%GUARD_CHECK%
  record_orig
  # 1) VAPI_autopilot：Enhanced / SelfDriving 不动，其它写 Enhanced(2)（带退避）
  v=$("$LDVS" 2>/dev/null | grep -E '^VAPI_autopilot,' | head -1 | cut -d, -f2)
  vapi_guard "$v"
  # 2) 必选 EAP 开关
  for kv in %EAP_FEATURES%; do
    k=${kv%%=*}; val=${kv#*=}
    setdv "$k" "$val"
  done
  # 3) 可选开关（eap.conf 里 =true 才应用）
  if [ -f "$CONF" ]; then
    while IFS='=' read -r ck cv; do
      [ "$cv" = "true" ] || continue
      case "$ck" in
        no_confirm_ulc) setdv FEATURE_dasNoConfirmULCEnabled true;;
        speed_limit_from_signs) setdv FEATURE_enableSpeedLimitFromSigns true;;
      esac
    done < "$CONF"
  fi
  trim
}

case "$1" in
  --once) once ;;
  *)
    if [ -f "$PIDF" ]; then
      P=$(cat "$PIDF" 2>/dev/null)
      if [ -n "$P" ] && kill -0 "$P" 2>/dev/null; then exit 0; fi
    fi
    echo $$ > "$PIDF"
    while true; do
      [ -f "$D/disabled" ] && exit 0
      once
      sleep 5
    done ;;
esac
"""


def emit(o):
    print(json.dumps(o, ensure_ascii=False))


def ssh_ok(cmd, timeout=90):
    return mcu_mod.ssh_ok(cmd, timeout)


def tunnel_up():
    return mcu_mod.tunnel_up()


def _q(s):
    return "'" + s.replace("'", "'\\''") + "'"


def _b64(s):
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


def _direct_guard_prepare(gid):
    """Patch and mount a known 300.12 library guard; verify every stage."""
    g = DIRECT_GUARDS[gid]
    cmd = (
        "H=$(sha256sum %(lib)s 2>/dev/null | awk '{print $1}'); "
        "if [ \"$H\" = '%(orig)s' ]; then "
        "mkdir -p /home/tesla/car-menu %(eap_dir)s || exit 10; "
        "if [ \"$(sha256sum %(copy)s 2>/dev/null | awk '{print $1}')\" != '%(patched)s' ]; then "
        "cp -f %(lib)s %(copy)s || exit 11; "
        "printf '\\303' | dd of=%(copy)s bs=1 seek=%(off)d conv=notrunc 2>/dev/null || exit 12; "
        "fi; "
        "elif [ \"$H\" != '%(patched)s' ]; then echo OTHER; exit 0; fi; "
        "C=$(sha256sum %(copy)s 2>/dev/null | awk '{print $1}'); "
        "[ \"$C\" = '%(patched)s' ] || { echo PATCH_COPY_BAD; exit 13; }; "
        "chmod 755 %(copy)s || exit 14; "
        # Atom 300.12 实测没有 xpin 模块（/sys/kernel/security/xpin 不存在）；
        # 与 mcu_mod.xpin_off 一致：有模块才保存状态并关掉，没有就跳过。
        "if [ -e /sys/kernel/security/xpin/enforce ]; then "
        "if [ ! -f %(xpin)s ]; then X=$(cat /sys/kernel/security/xpin/enforce 2>/dev/null); "
        "case \"$X\" in 0|1) echo \"$X\" > %(xpin)s;; esac; fi; "
        "echo 0 > /sys/kernel/security/xpin/enforce 2>/dev/null || exit 15; fi; "
        "if ! awk -v t='%(lib)s' '$2==t{found=1} END{exit !found}' /proc/mounts; then "
        "mount --bind %(copy)s %(lib)s || exit 16; "
        "mount -o remount,bind,exec,nosuid,nodev %(lib)s 2>/dev/null || exit 17; fi; "
        # /proc/mounts 的源列是底层块设备（如 /dev/mapper/...），不是 bind 源路径；
        # 只能用「目标确实是 mountpoint + 目标 SHA-256 == 补丁后哈希」来验证。
        "awk -v t='%(lib)s' '$2==t{found=1} END{exit !found}' /proc/mounts "
        "|| { echo MOUNT_VERIFY_FAILED; exit 18; }; "
        "T=$(sha256sum %(lib)s 2>/dev/null | awk '{print $1}'); "
        "[ \"$T\" = '%(patched)s' ] || { echo TARGET_HASH_BAD; exit 19; }; echo %(marker)s"
    ) % dict(g, eap_dir=EAP_DIR)
    ok, out, err = ssh_ok(cmd, timeout=60)
    return ok and (out or '').strip().endswith(g["marker"]), (out or err).strip()


def _direct_guard_abort_prepare(gid):
    """Undo a partial prepare: unmount only our copy and restore saved xpin state."""
    g = DIRECT_GUARDS[gid]
    cmd = (
        "if awk -v t='%(lib)s' '$2==t{found=1} END{exit !found}' /proc/mounts; then "
        "umount '%(lib)s' 2>/dev/null || umount -l '%(lib)s' 2>/dev/null || exit 24; fi; "
        "X=$(cat %(xpin)s 2>/dev/null); case \"$X\" in 0|1) echo \"$X\" > /sys/kernel/security/xpin/enforce 2>/dev/null || exit 25;; esac; "
        "rm -f %(copy)s %(xpin)s; R=$(sha256sum %(lib)s 2>/dev/null | awk '{print $1}'); "
        "[ \"$R\" = '%(orig)s' ] || { echo PREPARE_CLEANUP_VERIFY_FAILED; exit 26; }; echo PREPARE_CLEANUP_OK"
    ) % g
    ok, out, err = ssh_ok(cmd, timeout=60)
    return ok and "PREPARE_CLEANUP_OK" in (out or ""), (out or err).strip()


def _direct_guard_restore(gid):
    """Remove a 300.12 restartProcess bind mount and restore its xpin state."""
    g = DIRECT_GUARDS[gid]
    cmd = (
        "H=$(sha256sum %(lib)s 2>/dev/null | awk '{print $1}'); "
        "if [ \"$H\" = '%(patched)s' ]; then "
        "n=0; while awk -v t='%(lib)s' '$2==t{found=1} END{exit !found}' /proc/mounts; do "
        "umount '%(lib)s' 2>/dev/null || umount -l '%(lib)s' 2>/dev/null || break; "
        "n=$((n+1)); [ \"$n\" -gt 10 ] && break; done; "
        "rm -f %(copy)s; X=$(cat %(xpin)s 2>/dev/null); case \"$X\" in 0|1) echo \"$X\" > /sys/kernel/security/xpin/enforce 2>/dev/null;; esac; rm -f %(xpin)s; "
        "R=$(sha256sum %(lib)s 2>/dev/null | awk '{print $1}'); [ \"$R\" = '%(orig)s' ] || { echo RESTORE_VERIFY_FAILED; exit 20; }; "
        "echo %(marker)s; else echo OTHER; fi"
    ) % g
    ok, out, err = ssh_ok(cmd, timeout=60)
    return ok, (out or err).strip()


def _amd30012_prepare():
    return _direct_guard_prepare("amd30012")


def _atom30012_prepare():
    return _direct_guard_prepare("atom30012")


def _amd30012_abort_prepare():
    return _direct_guard_abort_prepare("amd30012")


def _atom30012_abort_prepare():
    return _direct_guard_abort_prepare("atom30012")


def _amd30012_restore():
    return _direct_guard_restore("amd30012")


def _atom30012_restore():
    return _direct_guard_restore("atom30012")


def _features_list(is_amd30012=False, include_base=True):
    return EAP_FEATURES + (EAP_FEATURES_AMD30012 if (is_amd30012 and include_base) else [])


def _features_str(is_amd30012=False, include_base=True):
    return " ".join("%s=%s" % (k, v) for k, v in _features_list(is_amd30012, include_base))


def _keepalive_rendered(is_amd30012=False, guard_sha="", guard_lib=ATOM30012_LIB,
                        include_base=True, vapi_max=1):
    guard_check = ""
    if guard_sha:
        # 重启后 bind-mount 会失效，但 /home 里的 keepalive 仍由 fixip.sh 拉起。
        # 写入 VAPI_autopilot 前先核对目标库的挂载后哈希；guard 不在就不写，避免
        # 再次触发 CarConfigChangeProcessRestarter。guard 需要再用 E 区一键恢复挂上。
        guard_check = (
            "  GH=$(sha256sum %s 2>/dev/null | awk '{print $1}')\n"
            "  if [ \"$GH\" != \"%s\" ]; then\n"
            "    [ -f \"$D/.guard.missing\" ] || { "
            "log \"guard not active (lib hash=${GH:-?})，跳过写入，等待一键恢复重挂\"; "
            ": > \"$D/.guard.missing\"; }\n"
            "    return 0\n"
            "  fi\n"
            "  rm -f \"$D/.guard.missing\"\n"
        ) % (guard_lib, guard_sha)
    orig_keys = ["VAPI_autopilot"] + [k for k, _ in _features_list(is_amd30012, include_base)]
    orig_keys += [f for _, f, _ in EAP_OPTIONAL]
    orig_pattern = "|".join(sorted(set(orig_keys)))
    return (KEEPALIVE.replace("%EAP_DIR%", EAP_DIR)
            .replace("%EAP_PID%", EAP_PID)
            .replace("%EAP_FEATURES%", _features_str(is_amd30012, include_base))
            .replace("%VAPI_MAX%", str(int(vapi_max)))
            .replace("%ORIG_KEYS%", orig_pattern)
            .replace("%GUARD_CHECK%", guard_check))


def libcheck(path):
    """离线核对一份 libQtCarUtils 是否属于某个已知 guard，并验证首字节补丁哈希。

    只读本地文件，不连接车机。用于在真车实验前确认「原厂哈希 / 补丁偏移 / 补丁后哈希」
    三件事一致；libcheck 通过也只代表字节层面正确，不代表实车行为已验证。
    """
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as exc:
        return {"ok": False, "path": path, "msg": "读取失败：%s" % exc}
    sha = hashlib.sha256(data).hexdigest()
    for gid, g in DIRECT_GUARDS.items():
        if sha == g["patched"]:
            return {"ok": True, "path": path, "sha256": sha, "guard": gid,
                    "state": "patched", "byte_at_offset": data[g["off"]:g["off"] + 1].hex()}
        if sha != g["orig"]:
            continue
        off = int(g["off"])
        cur = data[off:off + 1]
        patched = bytearray(data)
        patched[off] = 0xC3
        psha = hashlib.sha256(bytes(patched)).hexdigest()
        return {"ok": cur == b"\x41" and psha == g["patched"], "path": path, "sha256": sha,
                "guard": gid, "state": "original", "offset": off,
                "byte_at_offset": cur.hex(), "patched_sha256": psha,
                "expected_patched_sha256": g["patched"]}
    return {"ok": False, "path": path, "sha256": sha, "state": "unknown",
            "msg": "不属于任何已知 300.12 guard"}


def _restart_service_and_check(svc):
    ok, o, e = ssh_ok(("sv restart %s 2>/dev/null || sv start %s 2>/dev/null; " % (svc, svc)) +
                      mcu_mod._service_health_command(svc, initial_wait=3), timeout=60)
    healthy = ok and mcu_mod._service_is_running(o)
    return healthy, (o or e).strip()[-200:] or "服务未报告稳定 run 状态"


def status():
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通（先做① U 盘 Root，再启动服务）"}
    cmd = (
        "echo __B__;"
        "echo \"eapdir=$([ -d %s ] && echo yes || echo no)\";"
        "echo \"ka=$([ -f %s ] && echo yes || echo no)\";"
        "echo \"dis=$([ -f %s ] && echo yes || echo no)\";"
        "echo \"hook=$(grep -c '%s' %s 2>/dev/null || echo 0)\";"
        "echo \"pid=$(cat %s 2>/dev/null)\";"
        "P=$(cat %s 2>/dev/null); [ -n \"$P\" ] && kill -0 \"$P\" 2>/dev/null && echo running=yes || echo running=no;"
        "echo \"vapi=$(%s 2>/dev/null | grep -E '^VAPI_autopilot,' | head -1 | cut -d, -f2)\";"
        "echo \"summon=$(%s 2>/dev/null | grep -E '^GUI_actuallySmartSummonAvailable,' | head -1 | cut -d, -f2)\";"
        "echo \"autopark=$(%s 2>/dev/null | grep -E '^GUI_useAutopark2,' | head -1 | cut -d, -f2)\";"
        "echo \"vretry=$(cat %s/.vapi.retry 2>/dev/null)\";"
        "echo \"vgaveup=$([ -f %s/.vapi.gaveup ] && echo yes || echo no)\";"
        "echo \"vbase=$(%s 2>/dev/null | grep -E '^VAPI_autopilotBase,' | head -1 | cut -d, -f2)\";"
        "echo __E__"
    ) % (EAP_DIR, EAP_SH, EAP_DISABLED, "eap-keepalive", FIXIP,
         EAP_PID, EAP_PID, LDVS, LDVS, LDVS, EAP_DIR, EAP_DIR, LDVS)
    ok, o, e = ssh_ok(cmd, timeout=40)
    if not ok or "__B__" not in (o or ""):
        return {"ok": False, "msg": "读取车机状态失败：%s" % (e or "无输出")}
    body = o.split("__B__", 1)[1].split("__E__", 1)[0]
    d = {}
    for line in body.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            d[k.strip()] = v.strip()
    vapi = (d.get("vapi") or "").strip()
    nretry = (d.get("vretry") or "").strip()
    flags = {
        "eap_dir": d.get("eapdir") == "yes",
        "eap_installed": d.get("ka") == "yes",
        "eap_running": d.get("running") == "yes",
        "eap_hook": (d.get("hook") or "0").strip() not in ("", "0"),
        "eap_disabled": d.get("dis") == "yes",
        "eap_enhanced": vapi in ("Enhanced", "SelfDriving", "2", "3"),
        "eap_summon": (d.get("summon") or "") == "true",
        "eap_autopark": (d.get("autopark") or "") == "true",
        # VAPI_autopilot 被网关反复抹回 → keepalive 已按退避停手（避免 QtCar 重启循环）
        "eap_vapi_gaveup": (d.get("vgaveup") or "") == "yes",
        "eap_vapi_retry": int(nretry) if nretry.isdigit() else 0,
    }
    # 只读核对重启保护是否还挂着（重启后 bind-mount 会丢，lib 回到原始哈希）。
    hok, ho, _ = ssh_ok("sha256sum %s 2>/dev/null | awk '{print $1}'" % ATOM30012_LIB,
                        timeout=20)
    libhash = (ho or "").strip() if hok else ""
    guard_id = ""
    for gid, g in DIRECT_GUARDS.items():
        if libhash == g["patched"]:
            guard_id = gid
            break
    if not guard_id and libhash in {g["orig"] for g in DIRECT_GUARDS.values()}:
        guard_id = "none"
    flags["eap_guard_active"] = guard_id in DIRECT_GUARDS
    out = {"ok": True, "flags": flags, "guard": guard_id or "unknown", "raw": d}
    if flags["eap_vapi_gaveup"]:
        out["msg"] = ("VAPI_autopilot 被网关反复抹回 Basic，keepalive 已按退避停手（写一次就会触发 "
                      "QtCar 重启，避免循环重启）。要彻底解决：先开 B 区 summon「配置变化不自动重启」"
                      "再重开 EAP，或直接停用 EAP。")
    elif flags["eap_installed"] and out["guard"] == "none":
        out["msg"] = ("重启保护 guard 当前未挂载；keepalive 会跳过 VAPI 写入。"
                      "车机重启后用 E 区「一键恢复已装补丁」重新挂载。")
    return out


def _install_autostart_hook():
    """在 /home/tesla/fixip.sh 里确保存在 EAP keepalive 启动块（幂等）。

    注意：fixip.sh 末行是 `exit 0` —— 直接 `>>` 追加会落在 exit 0 之后永远执行不到，
    必须插在最后一个 `exit 0` 之前（用 awk 一行插入）。
    """
    block = (
        "%s\n"
        "# 不含 disabled 就拉起 eap-keepalive（无 EAP 模块 → sdv 开关法）\n"
        "if [ ! -f %s/disabled ] && [ -f %s ]; then\n"
        "  PID=$(cat %s 2>/dev/null)\n"
        "  if [ -z \"$PID\" ] || ! kill -0 \"$PID\" 2>/dev/null; then\n"
        "    setsid /bin/sh %s >>%s 2>&1 </dev/null &\n"
        "  fi\n"
        "fi\n"
        "%s"
        % (HOOK_BEGIN, EAP_DIR, EAP_SH, EAP_PID, EAP_SH, EAP_LOG, HOOK_END)
    )
    # awk：找到最后一行 exit 0，在它之前插入 block（block 通过 -v 传入，换行用 \n 转义）
    esc = block.replace("\\", "\\\\").replace("\n", "\\n").replace("'", "'\\''")
    cmd = (
        "if [ -f %s ] && grep -q '%s' %s; then echo already; "
        "else awk -v blk=%s '"
        "{ lines[NR]=$0; if ($0 ~ /^[ \\t]*exit 0[ \\t]*$/) last=NR } "
        "END { for(i=1;i<=NR;i++){ if(i==last) printf \"%%s\\n\", blk; print lines[i] } "
        "if(last==0) printf \"%%s\\n\", blk }' %s > /tmp/fixip.sh.new "
        "&& cat /tmp/fixip.sh.new > %s && rm -f /tmp/fixip.sh.new && echo inserted; fi"
        % (FIXIP, HOOK_BEGIN, FIXIP, _q(esc), FIXIP, FIXIP))
    ok, o, e = ssh_ok(cmd, timeout=30)
    return ok, (o or e).strip()


def _remove_autostart_hook():
    ok, o, e = ssh_ok(
        "if [ -f %s ]; then awk -v b='%s' -v e='%s' "
        "'$0==b{st=1;next} $0==e{st=0;next} st==0{print}' %s > /tmp/fixip.sh.tmp "
        "&& cat /tmp/fixip.sh.tmp > %s && rm -f /tmp/fixip.sh.tmp && echo removed; fi"
        % (FIXIP, HOOK_BEGIN, HOOK_END, FIXIP, FIXIP), timeout=30)
    return ok, (o or e).strip()


def apply(do_autostart=True):
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通"}
    steps = []

    # Detect an exact 300.12 library before any DataValue write. Other builds
    # require the separately validated summon no-restart patch as a prerequisite.
    guard_id = None
    is_amd30012, amd_detail = _amd30012_prepare()
    if is_amd30012:
        guard_id = "amd30012"
    elif amd_detail != "OTHER":
        clean_ok, clean_detail = _amd30012_abort_prepare()
        return {"ok": False, "msg": "AMD 300.12 适配准备/校验失败，未写入 EAP：%s" % amd_detail,
                "steps": [{"step": "AMD 300.12 补丁校验", "ok": False, "detail": amd_detail},
                          {"step": "恢复 prepare 部分状态", "ok": clean_ok, "detail": clean_detail}]}
    else:
        is_atom30012, atom_detail = _atom30012_prepare()
        if is_atom30012:
            guard_id = "atom30012"
        elif atom_detail != "OTHER":
            clean_ok, clean_detail = _atom30012_abort_prepare()
            return {"ok": False, "msg": "Atom 300.12 适配准备/校验失败，未写入 EAP：%s" % atom_detail,
                    "steps": [{"step": "Atom 300.12 补丁校验", "ok": False, "detail": atom_detail},
                              {"step": "恢复 prepare 部分状态", "ok": clean_ok, "detail": clean_detail}]}
    is_guard = guard_id is not None
    if not is_guard:
        try:
            import car_patch
            guard = car_patch.status(["summon"])
            summon = guard.get("groups", {}).get("summon", {}) if guard.get("ok") else {}
        except Exception as exc:
            summon = {}
            guard_error = str(exc)
        else:
            guard_error = "无法读取 summon 状态"
        if summon.get("state") != "on" or not summon.get("mounted"):
            return {"ok": False,
                    "msg": "EAP 未启用：非 AMD 300.12 构建必须先确认 summon‘配置变化不自动重启’补丁已匹配并挂载",
                    "steps": [{"step": "summon 重启保护预检", "ok": False,
                               "detail": guard_error if not summon else
                                        "state=%s mounted=%s" % (summon.get("state"), summon.get("mounted"))}]}
        steps.append({"step": "summon 重启保护预检", "ok": True, "detail": "已匹配并挂载"})
    else:
        label = "AMD 300.12" if guard_id == "amd30012" else "Atom 300.12"
        steps.append({"step": "%s 重启补丁预检" % label, "ok": True,
                      "detail": "精确 SHA-256 与挂载回读通过"})

    guard_sha = ATOM30012_PATCHED_SHA if guard_id == "atom30012" else ""
    # Atom 走旧的 300.12 策略：不写 VAPI_autopilotBase（保持 Basic），并允许
    # QtCar 启动后再补写一次 VAPI_autopilot。AMD 路径保持现有行为。
    include_base = guard_id == "amd30012"
    vapi_max = 2 if guard_id == "atom30012" else 1
    ka = _keepalive_rendered(is_guard, guard_sha=guard_sha,
                             include_base=include_base, vapi_max=vapi_max)
    cmd = ("mkdir -p %s && printf '%%s' %s | base64 -d > %s && chmod 755 %s && "
           "rm -f %s %s/.vapi.retry %s/.vapi.next %s/.vapi.gaveup && "
           "printf '%%s' %s | base64 -d > %s && echo ok"
           % (EAP_DIR, _q(_b64(ka)), EAP_SH, EAP_SH, EAP_DISABLED,
              EAP_DIR, EAP_DIR, EAP_DIR,
              _q(_b64("# no_confirm_ulc=false\nspeed_limit_from_signs=false\n")), EAP_CONF))
    ok, o, e = ssh_ok(cmd, timeout=60)
    steps.append({"step": "写入 eap-keepalive.sh / eap.conf", "ok": ok and "ok" in (o or ""),
                  "detail": (o or e).strip()[-200:]})
    if not ok:
        if is_guard:
            _direct_guard_restore(guard_id)
            ssh_ok("sv start qtcar 2>/dev/null; sv start qtcar-vehicle 2>/dev/null", timeout=30)
        return {"ok": False, "msg": "写入 keepalive 失败：%s" % e, "steps": steps}

    if is_guard:
        ok, o, e = ssh_ok("sv stop qtcar 2>/dev/null; sv stop qtcar-vehicle 2>/dev/null; "
                          "sv force-stop qtcar 2>/dev/null; sv force-stop qtcar-vehicle 2>/dev/null; "
                          "sleep 2; echo stopped", timeout=30)
        steps.append({"step": "暂停 QtCar/QtCarVehicle", "ok": ok,
                      "detail": (o or e).strip()[-200:]})
        if not ok:
            _direct_guard_restore(guard_id)
            ssh_ok("sv start qtcar 2>/dev/null; sv start qtcar-vehicle 2>/dev/null", timeout=30)
            return {"ok": False, "msg": "暂停 QtCar 服务失败，已撤销 300.12 适配并尝试恢复服务", "steps": steps}

    # 先手动跑一轮 once（不启动常驻循环），保证立刻生效
    ok, o, e = ssh_ok(
        "/bin/sh %s --once >/dev/null 2>&1; "
        "%s 2>/dev/null | grep -E '^(VAPI_autopilot|VAPI_autopilotBase|FEATURE_dasLaneSupportSystemEnabled|"
        "FEATURE_dasDriveOnNavEnabled|FEATURE_dasDriveOnNavMapsOkay|FEATURE_enableTeslaLanePositionAlgo|"
        "FEATURE_useWayLaneProb|FEATURE_actuallySmartSummonEnabled|FEATURE_teslaAutoparkDisabled),' "
        % (EAP_SH, LDVS), timeout=90)
    got = {}
    for line in (o or "").splitlines():
        if "," in line:
            k, _, v = line.partition(",")
            got[k.strip()] = v.strip()
    expected = dict(_features_list(is_guard, include_base=include_base))
    expected["VAPI_autopilot"] = "Enhanced"
    applied_ok = all(got.get(k) == v for k, v in expected.items())
    steps.append({"step": "立即应用一轮（VAPI_autopilot / EAP 开关）", "ok": applied_ok,
                  "detail": "; ".join("%s=%s%s" % (k, got.get(k, "<missing>"),
                      " (expected %s)" % expected[k] if got.get(k) != expected[k] else "")
                      for k in sorted(expected))[-500:]})

    if not applied_ok:
        rollback = revert()
        return {"ok": False,
                "msg": "EAP DataValue 回读未达到目标值，已停止启动 keepalive 并执行回滚",
                "steps": steps, "rollback": rollback}

    # 启动常驻（setsid，不占 ssh 会话）。
    # 上面刚写了新脚本，但旧脚本起的常驻进程内存里还是旧逻辑（比如没有 VAPI 退避），
    # 遇到「进程还活着」不能只说 already —— 必须先杀掉旧进程再拉起，否则新版永不生效。
    ok, o, e = ssh_ok(
        "if [ -f %s ]; then echo disabled; exit 0; fi; "
        "P=$(cat %s 2>/dev/null); "
        "if [ -n \"$P\" ] && kill -0 \"$P\" 2>/dev/null; then kill \"$P\" 2>/dev/null; sleep 1; fi; "
        "rm -f %s; setsid /bin/sh %s >>%s 2>&1 </dev/null & sleep 1; "
        "P=$(cat %s 2>/dev/null); [ -n \"$P\" ] && kill -0 \"$P\" 2>/dev/null && echo launched || { echo launch_failed; exit 21; }"
        % (EAP_DISABLED, EAP_PID, EAP_PID, EAP_SH, EAP_LOG, EAP_PID), timeout=60)
    steps.append({"step": "重启 eap-keepalive 常驻（加载新脚本）",
                  "ok": "launched" in (o or ""),
                  "detail": (o or e).strip()[-200:]})

    if is_guard:
        import mcu_mod
        for svc in ("qtcar", "qtcar-vehicle"):
            ok, o, e = ssh_ok(("sv start %s 2>/dev/null || sv restart %s 2>/dev/null; " % (svc, svc)) +
                              mcu_mod._service_health_command(svc, initial_wait=3), timeout=60)
            healthy = ok and mcu_mod._service_is_running(o)
            steps.append({"step": "启动并稳定性验证 %s" % svc, "ok": healthy,
                          "detail": (o or e).strip()[-200:] or "服务未报告稳定 run 状态"})

    if guard_id == "atom30012":
        # 旧策略：第一次 VAPI 写入发生在 QtCar 启动前，QtCar 启动会把它重置为
        # Basic；keepalive 在 30s 退避窗后补写一次（最多两次写入）。这里等窗口
        # 过去再最终回读，避免提前判定失败。
        steps.append({"step": "等待启动后的 VAPI 补写窗口（36s）", "ok": True,
                      "detail": "Base 保持 Basic；guard 已加载，允许启动后补写一次 VAPI_autopilot"})
        time.sleep(36)

    if do_autostart:
        hok, hdet = _install_autostart_hook()
        steps.append({"step": "写开机自启钩子（fixip.sh）", "ok": hok,
                      "detail": hdet[:200]})

    # 服务启动后再回读最终值。仅判断输出非空不够：QtCar 启动后配置可能被抹回
    # Basic，仍报成功（issue #64）。失败必须回滚，不能把「写进去过」当成功。
    final_expected = {"VAPI_autopilot": "Enhanced"}
    if is_guard:
        if include_base:
            final_expected["VAPI_autopilotBase"] = "Enhanced"
        final_expected["GUI_actuallySmartSummonAvailable"] = "true"
        final_expected["GUI_useAutopark2"] = "true"
    final_ok = False
    final_detail = ""
    for _attempt in range(3):
        ok2, o2, e2 = ssh_ok(
            "sleep 2; %s 2>/dev/null | grep -E '^(VAPI_autopilot|VAPI_autopilotBase|"
            "GUI_actuallySmartSummonAvailable|GUI_useAutopark2),'" % LDVS, timeout=40)
        vals = {}
        for line in (o2 or "").splitlines():
            if "," in line:
                k, _, v = line.partition(",")
                vals[k.strip()] = v.strip()
        final_detail = "; ".join("%s=%s" % (k, vals.get(k, "<missing>"))
                                 for k in sorted(final_expected))
        if all(vals.get(k) == v for k, v in final_expected.items()):
            final_ok = True
            break
        time.sleep(3)
    steps.append({"step": "最终回读 VAPI/GUI", "ok": final_ok,
                  "detail": (final_detail or (e2 or "")).strip()[-300:]})

    bad = [s for s in steps if not s["ok"]]
    if bad:
        rollback = revert()
        return {"ok": False, "msg": "EAP 启用/服务稳定性验证失败，已执行回滚：%s"
                % ", ".join(s["step"] for s in bad), "steps": steps, "rollback": rollback}
    try:
        import trs_state
        trs_state.set_flag("eap", True)
    except Exception:
        pass
    msg = "EAP 已启用（无模块·sdv 开关法）。keepalive 每 5 秒保持；车机重启后由 fixip.sh 自动拉起。"
    if guard_id == "atom30012":
        msg = ("EAP 已启用（Atom 300.12 旧式策略：VAPI_autopilot=Enhanced、"
               "VAPI_autopilotBase 保持 Basic，guard 已挂载）。keepalive 每 5 秒保持；"
               "车机重启后 guard 会丢失，keepalive 检测到 guard 缺失会跳过 VAPI 写入，"
               "请用『E 车机重启后一键恢复』重新挂载 guard。")
    return {"ok": True,
            "msg": msg,
            "steps": steps}


def revert():
    """停 keepalive、按 original.properties 还原、删启动钩子、留 disabled。"""
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通"}
    steps = []

    ok, o, e = ssh_ok(
        "P=$(cat %s 2>/dev/null); [ -n \"$P\" ] && kill \"$P\" 2>/dev/null; rm -f %s; echo stopped"
        % (EAP_PID, EAP_PID), timeout=30)
    steps.append({"step": "停止 eap-keepalive", "ok": ok, "detail": (o or e).strip()})

    # 还原原始值（VAPI_autopilot 的 ldvs 读出来是枚举名，sdv 写回要数值：Basic=4/Enhanced=2/SelfDriving=3）
    restore_sh = (
        "N=0; FAIL=0; while IFS='=' read -r k v; do [ -n \"$k\" ] || continue; "
        "if [ \"$k\" = VAPI_autopilot ]; then case \"$v\" in "
        "Basic) v=4;; Enhanced) v=2;; SelfDriving) v=3;; esac; fi; "
        "if %s \"$k\" \"$v\" >/dev/null 2>&1; then :; else echo \"FAIL:$k\"; FAIL=$((FAIL+1)); fi; "
        "N=$((N+1)); done < %s; echo \"RESTORE_TOTAL=$N FAILED=$FAIL\"; "
        "[ \"$FAIL\" -eq 0 ] && echo restored"
        % (SDV, EAP_ORIG))
    ok, o, e = ssh_ok(
        "if [ -s %s ]; then %s; else echo NO_ORIG; exit 22; fi" % (EAP_ORIG, restore_sh), timeout=90)
    steps.append({"step": "还原 original.properties 原值", "ok": ok and "restored" in (o or ""), "detail": (o or e).strip()[-300:]})

    hok, hdet = _remove_autostart_hook()
    steps.append({"step": "移除开机自启钩子", "ok": hok, "detail": hdet[:200]})

    ok, o, e = ssh_ok("mkdir -p %s && : > %s && rm -f %s/.vapi.retry %s/.vapi.next %s/.vapi.gaveup %s/.guard.missing "
                      "&& echo done" % (EAP_DIR, EAP_DISABLED, EAP_DIR, EAP_DIR, EAP_DIR, EAP_DIR), timeout=30)
    steps.append({"step": "置 disabled（哨兵）", "ok": ok, "detail": (o or e).strip()})

    rok, rdet = _amd30012_restore()
    steps.append({"step": "还原 AMD 300.12 QtCar 重启补丁", "ok": rok,
                  "detail": rdet[:200]})
    arok, ardet = _atom30012_restore()
    steps.append({"step": "还原 Atom 300.12 QtCar 重启补丁", "ok": arok,
                  "detail": ardet[:200]})
    if "AMD30012" in rdet or "ATOM30012" in ardet:
        ssh_ok("sv restart qtcar 2>/dev/null; sv restart qtcar-vehicle 2>/dev/null; echo restarted", timeout=30)

    bad = [s for s in steps if not s["ok"]]
    if not bad:
        try:
            import trs_state
            trs_state.set_flag("eap", False)
        except Exception:
            pass
    return {"ok": not bad,
            "msg": "EAP keepalive 已停用并还原原值" if not bad else "有步骤失败：%s" % ", ".join(s["step"] for s in bad),
            "steps": steps}


def guard_only():
    """只挂 Atom 300.12 重启保护并重启 QtCar 加载它；不写任何 VAPI/EAP 开关。

    用于先验证 guard 本身可行。要求当前是干净的 Atom 原厂状态（无 EAP 安装/启用、
    guard 未挂载）。成功后会留下 guard；测试完必须执行 guard_only_revert()。
    """
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通（先恢复 ① 页服务）"}
    st = status()
    if not st.get("ok"):
        return {"ok": False, "msg": "读取车机状态失败：%s" % st.get("msg")}
    flags = st.get("flags") or {}
    if (flags.get("eap_installed") or flags.get("eap_running") or
            flags.get("eap_hook") or flags.get("eap_enhanced")):
        return {"ok": False,
                "msg": "检测到 EAP 已安装/启用；guard-only 只接受干净状态，请先完整回滚 EAP"}
    if st.get("guard") == "atom30012":
        return {"ok": False, "msg": "Atom guard 已经挂载；请用 --guard-only-revert 撤销"}
    if st.get("guard") == "amd30012":
        return {"ok": False, "msg": "检测到 AMD guard；拒绝执行 Atom guard-only 测试"}
    if st.get("guard") != "none":
        return {"ok": False, "msg": "当前 guard=%s，不是原厂状态，拒绝测试" % st.get("guard")}

    steps = []
    ok, det = _atom30012_prepare()
    if not ok:
        clean = None
        if det != "OTHER":
            clean = _atom30012_abort_prepare()
        failure_steps = [{"step": "挂载 Atom guard", "ok": False, "detail": det}]
        if clean is not None:
            failure_steps.append({"step": "失败清理（卸载/删副本/恢复 xpin）",
                                  "ok": bool(clean[0]), "detail": (clean[1] or "")[:200]})
        return {"ok": False, "msg": "Atom guard 挂载失败，未重启 QtCar：%s" % det,
                "steps": failure_steps}
    steps.append({"step": "挂载 Atom guard 并校验 target SHA-256", "ok": True,
                  "detail": "精确哈希 + mountpoint + 补丁后哈希通过"})

    for svc in ("qtcar", "qtcar-vehicle"):
        healthy, detail = _restart_service_and_check(svc)
        steps.append({"step": "重启并验证 %s 加载 guard" % svc, "ok": healthy, "detail": detail})
        if not healthy:
            rok, rdet = _atom30012_restore()
            steps.append({"step": "服务不稳定，撤销 guard", "ok": rok, "detail": rdet[:200]})
            ssh_ok("sv restart qtcar 2>/dev/null; sv restart qtcar-vehicle 2>/dev/null; echo restarted", timeout=30)
            return {"ok": False,
                    "msg": "guard 已挂载但服务重启不稳定，已尝试撤销 guard 并重启服务；请检查车机界面",
                    "steps": steps}

    st2 = status()
    guard_ok = bool(st2.get("ok")) and st2.get("guard") == "atom30012"
    steps.append({"step": "复核 guard 仍处于挂载状态", "ok": guard_ok,
                  "detail": "guard=%s" % st2.get("guard")})
    if not guard_ok:
        _atom30012_restore()
        ssh_ok("sv restart qtcar 2>/dev/null; sv restart qtcar-vehicle 2>/dev/null; echo restarted", timeout=30)
        return {"ok": False, "msg": "guard 复核失败，已撤销并重启服务", "steps": steps}
    return {"ok": True,
            "msg": "Atom guard 已挂载，QtCar/QtCarVehicle 已重启并稳定运行；"
                   "未写任何 VAPI/EAP 设置。测试完请执行 --guard-only-revert。",
            "steps": steps, "guard": "atom30012"}


def guard_only_revert():
    """撤销 guard-only：卸载 Atom guard、恢复 xpin、重启 QtCar 加载原厂库。"""
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通（先恢复 ① 页服务）"}
    st = status()
    if not st.get("ok"):
        return {"ok": False, "msg": "读取车机状态失败：%s" % st.get("msg")}
    flags = st.get("flags") or {}
    if (flags.get("eap_installed") or flags.get("eap_running") or
            flags.get("eap_hook") or flags.get("eap_enhanced")):
        return {"ok": False,
                "msg": "EAP 仍在启用；请不要使用 guard-only-revert，改用 atom30012_eap_rollback.sh 完整回滚"}

    ok, det = _atom30012_restore()
    steps = [{"step": "卸载 Atom guard / 恢复 xpin / 校验原厂 SHA-256",
              "ok": ok, "detail": det[:200]}]
    if not ok:
        return {"ok": False, "msg": "撤销 Atom guard 失败：%s" % det, "steps": steps}
    was_active = "ATOM30012" in det
    if was_active:
        for svc in ("qtcar", "qtcar-vehicle"):
            healthy, detail = _restart_service_and_check(svc)
            steps.append({"step": "重启 %s 加载原厂库" % svc, "ok": healthy, "detail": detail})
            if not healthy:
                return {"ok": False, "msg": "guard 已撤销但 %s 重启后未稳定" % svc, "steps": steps}
    st2 = status()
    gone = bool(st2.get("ok")) and st2.get("guard") == "none"
    steps.append({"step": "复核 guard 已卸载", "ok": gone, "detail": "guard=%s" % st2.get("guard")})
    return {"ok": gone,
            "msg": "Atom guard 已撤销，原厂库哈希已恢复" if gone else "guard 撤销后复核仍不是 none",
            "steps": steps, "guard": st2.get("guard"), "was_active": was_active}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--revert", action="store_true")
    ap.add_argument("--guard-only", action="store_true",
                    help="Atom 300.12：仅挂 guard 并重启 QtCar，不写 VAPI/EAP（测试用）")
    ap.add_argument("--guard-only-revert", action="store_true",
                    help="Atom 300.12：撤销 guard-only 并重启 QtCar 加载原厂库")
    ap.add_argument("--libcheck", metavar="PATH", help="离线核对本地 libQtCarUtils 的 guard 哈希/字节")
    a = ap.parse_args()
    if a.libcheck:
        emit(libcheck(a.libcheck))
    elif a.guard_only:
        emit(guard_only())
    elif a.guard_only_revert:
        emit(guard_only_revert())
    elif a.status:
        emit(status())
    elif a.apply:
        emit(apply())
    elif a.revert:
        emit(revert())
    else:
        emit({"ok": False, "msg": "需要 --status / --apply / --revert / --guard-only / --guard-only-revert / --libcheck 之一"})


if __name__ == "__main__":
    main()
