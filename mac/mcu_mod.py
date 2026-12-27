#!/usr/bin/env python3
"""远程哨兵录像回放（mcu-mods）后端。

根因：QtCarServer 里 hasMobileDashcamViewer() / mobileDashcamViewerEnabled()
硬编码「国家码 CN → 返回 false」，车机于是不上报 mobile_dashcam_viewer_*，
中国区 App 就不显示「行车记录仪查看器」入口。

做法：patch 三处字节 → bind-mount 覆盖 → 重启 qtcar-carserver → 建标志文件。
全部在反向 SSH 隧道上执行，车机重启后失效需重跑（配置开关 sdv 持久）。

子命令：
  --status              车机侧现状（补丁/mount/xpin/标志文件/开关）
  --apply               一键启用
  --revert              回滚
  --locate --bin PATH   本地二进制定位偏移（跨固件版本）
"""
import os
import sys
import json
import subprocess
import tempfile
import argparse
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
SSH_KEY = os.path.join(ROOT, "ssh", "id_tesla")
SSH_PORT = "2200"
TARGET = "root@127.0.0.1"

# Windows 的 OpenSSH 没有 /dev/null，用 NUL
KNOWN_HOSTS = "NUL" if os.name == "nt" else "/dev/null"


def _ssh_exe():
    """Windows 自带 OpenSSH 在 System32\\OpenSSH；macOS/Linux 直接用 PATH 里的 ssh。"""
    if os.name == "nt":
        p = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                         "System32", "OpenSSH", "ssh.exe")
        if os.path.exists(p):
            return p
    return "ssh"


def _scp_exe():
    if os.name == "nt":
        p = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                         "System32", "OpenSSH", "scp.exe")
        if os.path.exists(p):
            return p
    return "scp"

BINPATH = "/usr/tesla/UI/bin/QtCarServer"
PATCHED = "/tmp/QtCarServer.patched"
XPIN = "/sys/kernel/security/xpin/enforce"
FLAG = "/tmp/dashcam/remote_dashcam_enabled"
SVC = "qtcar-carserver"

# 2026.26.200.11 实测偏移；换固件先用 --locate 重新定位再改这里
DEFAULT_PATCHES = [
    {"id": 1, "what": "hasMobileDashcamViewer 的 CN 判断",
     "offset": 0xC183F7, "old": "75", "new": "eb"},
    {"id": 2, "what": "mobileDashcamViewerEnabled 的 CN 判断",
     "offset": 0xC1852C, "old": "75", "new": "eb"},
    {"id": 3, "what": "mobileDashcamViewerEnabled 入口",
     "offset": 0xC184F0, "old": "5553488d35c7", "new": "b801000000c3"},
]


def emit(o):
    print(json.dumps(o, ensure_ascii=False))


def ssh(cmd, timeout=90):
    args = [_ssh_exe(), "-i", SSH_KEY, "-p", SSH_PORT,
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=" + KNOWN_HOSTS,
            "-o", "ConnectTimeout=8", "-o", "BatchMode=yes",
            TARGET, cmd]
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout %ss" % timeout
    except Exception as e:
        return 1, "", str(e)


def ssh_ok(cmd, timeout=90):
    """执行并要求返回码 0，返回 (ok, out, err)。"""
    rc, o, e = ssh(cmd, timeout)
    return rc == 0, o, (e.strip() or "rc=%d" % rc)


def tunnel_up():
    ok, o, _ = ssh_ok("echo __TRS_OK__", timeout=10)
    return ok and "__TRS_OK__" in o


def hexdd(offset, hexbytes):
    """在车机侧用 dd 写字节，偏移为十进制文件偏移。"""
    esc = "".join("\\x" + hexbytes[i:i + 2] for i in range(0, len(hexbytes), 2))
    return "printf '%s' | dd of=%s bs=1 seek=%d conv=notrunc 2>/dev/null" % (esc, PATCHED, offset)


# ---------------------------------------------------------------- 状态

def status():
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通（先做① U 盘 Root，再启动服务）"}

    cmd = (
        "echo '__BEGIN__';"
        "echo \"xpin=$(cat %s 2>/dev/null || echo NA)\";"
        "echo \"bin=$(ls -l %s 2>/dev/null | awk '{print $5}')\";"
        "echo \"patched=$(ls -l %s 2>/dev/null | awk '{print $5}')\";"
        "echo \"mounted=$(awk '$2==\"%s\"{print \"yes\"}' /proc/mounts)\";"
        "echo \"flag=$([ -e %s ] && echo yes || echo no)\";"
        "echo \"svc=$(sv status %s 2>/dev/null | head -1)\";"
        "echo \"sv=$(sv list 2>/dev/null | grep -c . )\";"
        "sdv 2>/dev/null | grep -E 'CamViewerServiceEnabled' || true;"
        "echo '__END__'"
    ) % (XPIN, BINPATH, PATCHED, BINPATH, FLAG, SVC)

    ok, o, e = ssh_ok(cmd, timeout=40)
    if not ok or "__BEGIN__" not in o:
        return {"ok": False, "msg": "读取车机状态失败：%s" % (e or "无输出")}

    body = o.split("__BEGIN__", 1)[1].split("__END__", 1)[0]
    d = {}
    flags = {}
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        if "=" in line:
            k, _, v = line.partition("=")
            d[k.strip()] = v.strip()
    flags["xpin_off"] = d.get("xpin") == "0"
    flags["bind_mounted"] = bool(d.get("mounted"))
    flags["flag_file"] = d.get("flag") == "yes"
    flags["patched_bin"] = bool(d.get("patched"))

    missing = []
    if d.get("bin") in (None, "", "0"):
        missing.append("找不到 %s（这台车机可能不是 Ryzen MCU3）" % BINPATH)

    return {"ok": True, "raw": d, "flags": flags, "missing": missing,
            "firmware_note": "偏移与固件版本强相关；升级后需用「定位偏移」重新核对"}


# ---------------------------------------------------------------- 启用

def apply(patches=None, do_restart=True):
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通"}
    patches = patches or DEFAULT_PATCHES

    steps = []

    # 1) 关 xpin：bind-mount 覆盖可执行文件会被 xpin 拒（buried_kind="verity"）
    ok, o, e = ssh_ok("echo 0 > %s && cat %s" % (XPIN, XPIN), timeout=20)
    steps.append({"step": "关闭 xpin", "ok": ok, "detail": (o or e).strip()})
    if not ok:
        return {"ok": False, "msg": "关闭 xpin 失败：%s" % e, "steps": steps}

    # 2) 停服务再复制，避免 "Text file busy"
    ok, o, e = ssh_ok("sv stop %s 2>/dev/null; echo stopped" % SVC, timeout=30)
    steps.append({"step": "停止 QtCarServer", "ok": ok, "detail": (o or e).strip()})

    # 3) 复制 + patch
    cmds = ["cp %s %s" % (BINPATH, PATCHED), "chmod 755 %s" % PATCHED]
    for p in patches:
        cmds.append(hexdd(p["offset"], p["new"]))
    ok, o, e = ssh_ok(" && ".join(cmds), timeout=60)
    steps.append({"step": "复制并打补丁（%d 处）" % len(patches), "ok": ok,
                  "detail": (o or e).strip()[-400:]})
    if not ok:
        return {"ok": False, "msg": "打补丁失败：%s" % e, "steps": steps}

    # 4) 回读校验：确认每处字节都真的变了
    checks = []
    for p in patches:
        c = "dd if=%s bs=1 skip=%d count=%d 2>/dev/null | od -An -tx1 | tr -d ' \\n'" % (
            PATCHED, p["offset"], len(p["new"]) // 2)
        ok2, o2, _ = ssh_ok(c, timeout=20)
        got = (o2 or "").strip().lower()
        checks.append({"id": p["id"], "expect": p["new"].lower(), "got": got,
                       "ok": got == p["new"].lower()})
    steps.append({"step": "回读校验补丁字节", "ok": all(x["ok"] for x in checks),
                  "detail": "; ".join("#%d %s" % (x["id"], "ok" if x["ok"] else
                                                  "期望%s得%s" % (x["expect"], x["got"]))
                                      for x in checks)})

    # 5) bind-mount
    ok, o, e = ssh_ok("mount --bind %s %s && awk '$2==\"%s\"{print \"mounted\"}' /proc/mounts"
                      % (PATCHED, BINPATH, BINPATH), timeout=40)
    steps.append({"step": "bind-mount 覆盖", "ok": ok and "mounted" in o,
                  "detail": (o or e).strip()})
    if not ok:
        return {"ok": False, "msg": "bind-mount 失败（xpin 未关闭或文件系统只读）：%s" % e,
                "steps": steps}

    # 6) 起服务
    if do_restart:
        ok, o, e = ssh_ok("sv start %s 2>/dev/null || sv restart %s 2>/dev/null; "
                          "sleep 8; sv status %s 2>/dev/null | head -1"
                          % (SVC, SVC, SVC), timeout=60)
        steps.append({"step": "重启 QtCarServer", "ok": ok, "detail": (o or e).strip()})

    # 7) 标志文件必须在服务起来之后建，否则被重启清掉
    ok, o, e = ssh_ok(
        "mkdir -p /tmp/dashcam && printf '\\n' > %s && chown tesla:tesla %s "
        "&& chmod 770 %s && echo created" % (FLAG, FLAG, FLAG), timeout=30)
    steps.append({"step": "创建远程录像标志文件", "ok": ok and "created" in o,
                  "detail": (o or e).strip()})

    # 8) 持久开关
    ok, o, e = ssh_ok("sdv FEATURE_CamViewerServiceEnabled true; "
                      "sdv GUI_CamViewerServiceEnabled true; echo sdv_ok", timeout=40)
    steps.append({"step": "持久开关（sdv）", "ok": ok, "detail": (o or e).strip()[-300:]})

    bad = [s for s in steps if not s["ok"]]
    return {"ok": not bad,
            "msg": "已启用。请在手机上完全退出 Tesla App 再重开 → 安全页 → 行车记录仪查看器"
                   if not bad else "有步骤失败：%s" % ", ".join(s["step"] for s in bad),
            "steps": steps, "checks": checks}


# ---------------------------------------------------------------- 回滚

def revert():
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通"}
    steps = []
    cmds = [
        ("卸载 bind-mount", "umount %s 2>&1; echo rc=$?" % BINPATH),
        ("删除补丁文件", "rm -f %s; echo removed" % PATCHED),
        ("删除标志文件", "rm -f %s; echo removed" % FLAG),
        ("恢复 xpin", "echo 1 > %s; cat %s" % (XPIN, XPIN)),
        ("重启用原版", "sv restart %s 2>/dev/null; sleep 6; sv status %s 2>/dev/null | head -1"
                   % (SVC, SVC)),
        ("还原配置开关", "sdv FEATURE_CamViewerServiceEnabled false; "
                    "sdv GUI_CamViewerServiceEnabled false; echo done"),
    ]
    for name, c in cmds:
        ok, o, e = ssh_ok(c, timeout=60)
        steps.append({"step": name, "ok": ok, "detail": (o or e).strip()[-300:]})
    return {"ok": True, "msg": "已回滚，车机恢复原版 QtCarServer", "steps": steps}


# ---------------------------------------------------------------- 定位

def locate(binpath):
    """调用 qtcarserver.py 做本地定位。"""
    py = sys.executable or "python"
    tool = os.path.join(ROOT, "qtcarserver.py")
    try:
        p = subprocess.run([py, tool, "--bin", binpath],
                           capture_output=True, text=True, timeout=120)
        out = (p.stdout or "").strip()
        if p.returncode != 0:
            err = (p.stderr or out).strip()[-600:]
            if "capstone" in err or "elftools" in err:
                err += "\n提示：定位需要 capstone + pyelftools，执行 pip install capstone pyelftools"
            return {"ok": False, "msg": err}
        return json.loads(out)
    except json.JSONDecodeError:
        return {"ok": False, "msg": "定位工具输出无法解析：%s" % (p.stdout or "")[:300]}
    except Exception as e:
        return {"ok": False, "msg": "定位工具执行失败：%s" % e}


def pull_bin():
    """从车机拉 QtCarServer 到本机临时目录。"""
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通"}
    dst = os.path.join(tempfile.gettempdir(), "QtCarServer")
    args = [_scp_exe(), "-i", SSH_KEY, "-P", SSH_PORT,
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=" + KNOWN_HOSTS,
            "-o", "ConnectTimeout=8", "-o", "BatchMode=yes",
            "%s:%s" % (TARGET, BINPATH), dst]
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=180)
        if p.returncode != 0:
            return {"ok": False, "msg": "拉取失败：%s" % (p.stderr or "").strip()[-300:]}
        sz = os.path.getsize(dst)
        return {"ok": True, "path": dst, "size": sz}
    except Exception as e:
        return {"ok": False, "msg": "拉取失败：%s" % e}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--revert", action="store_true")
    ap.add_argument("--no-restart", action="store_true")
    ap.add_argument("--locate", action="store_true", help="拉取车机二进制并定位偏移")
    ap.add_argument("--bin", help="已在本地的 QtCarServer 路径")
    ap.add_argument("--patches", help="JSON 数组，自定义补丁表")
    a = ap.parse_args()

    if a.status:
        emit(status())
    elif a.revert:
        emit(revert())
    elif a.locate:
        if a.bin:
            r = locate(a.bin)
            r["local_bin"] = a.bin
            emit(r)
        else:
            pr = pull_bin()
            if not pr.get("ok"):
                emit(pr); return
            r = locate(pr["path"])
            r["local_bin"] = pr["path"]
            emit(r)
    elif a.apply:
        patches = json.loads(a.patches) if a.patches else DEFAULT_PATCHES
        emit(apply(patches, do_restart=not a.no_restart))
    else:
        emit({"ok": False, "msg": "需要 --status / --apply / --revert / --locate 之一"})


if __name__ == "__main__":
    main()
