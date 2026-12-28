#!/usr/bin/env python3
"""远程哨兵录像回放（mcu-mods）后端。

根因：QtCarServer 里 hasMobileDashcamViewer() / mobileDashcamViewerEnabled()
硬编码「国家码 CN → 返回 false」，车机于是不上报 mobile_dashcam_viewer_*，
中国区 App 就不显示「行车记录仪查看器」入口。

做法：patch 三处字节 → bind-mount 覆盖 → 重启 qtcar-carserver → 建标志文件。
另有 libQtCarGUI 守卫：GUI 里还有一份 mobileDashcamViewerEnabled()，
DashCamManager::remoteFeaturesChanged() 判它 false 时会 clearSentinel 把
/tmp/dashcam/remote_dashcam_enabled 删掉（标志文件过一会儿就变灰）。
所以同一个副本（/var/car-menu/libGUI.patch）上再给 GUI 的两个函数入口打
「恒 true」，GUI 改走 writeSentinel 只写不删。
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
import base64
import struct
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

# GUI 守卫：libQtCarGUI 里有第三份 VehicleUtils::hasMobileDashcamViewer /
# mobileDashcamViewerEnabled（和 QtCarServer 里那份同源码、不同编译产物）。
# DashCamManager::remoteFeaturesChanged() 判它 false 时调 clearSentinel()
# 把 /tmp/dashcam/remote_dashcam_enabled 删掉 —— 标志文件过一会儿就变灰。
# 同一份共享副本 /var/car-menu/libGUI.patch（与 B 区库补丁组共用）上再打两处
# 恒 true，让 GUI 走 writeSentinel 只写不删。
GUI_LIB = "/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0"
GUI_COPY = "/var/car-menu/libGUI.patch"
GUI_SVC = "qtcar"
GUI_GUARD = "/var/car-menu/gui_guard.json"   # 守卫状态（偏移/原字节），跟副本放一起（重启后仍可用于还原）
SYM_GUI_HAS = "_ZN12VehicleUtils22hasMobileDashcamViewerEv"
SYM_GUI_EN = "_ZN12VehicleUtils26mobileDashcamViewerEnabledEv"
GUI_ENTRY_NEW = "b801000000c3"   # mov eax,1; ret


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


def hexdd_at(path, offset, hexbytes):
    """同 hexdd，但写到指定文件（GUI 副本用）。"""
    esc = "".join("\\x" + hexbytes[i:i + 2] for i in range(0, len(hexbytes), 2))
    return "printf '%s' | dd of=%s bs=1 seek=%d conv=notrunc 2>/dev/null" % (esc, path, offset)


# ---------------------------------------------------------------- GUI 守卫
#
# 为什么还要改 GUI：GUI 里也有第三份 VehicleUtils::mobileDashcamViewerEnabled()，
# DashCamManager::remoteFeaturesChanged() 拿到 false 时会 clearSentinel() 把
# /tmp/dashcam/remote_dashcam_enabled 删掉（true 走 writeSentinel 只写不删）。
# 只 patch QtCarServer 的话，过一会儿 GUI 收到某个信号就把它删了 —— 标志文件变灰。
#
# 车机上没有 readelf/python，只能用 dd/od/grep/awk/fold 在车机侧按符号名现算：
#   1. 读 ELF 头 / 段表 / 节表（几条 dd|base64）
#   2. grep -aboF 找 mangled 符号名在 .dynstr 里的偏移 → st_name
#   3. od|tr|fold 把 .dynsym 每 24 字节一条排成 48 hex 一行，awk 找首字段 == st_name
#   4. 该记录里的 st_value 经 PT_LOAD 换算成文件偏移 → 函数入口
#   5. hasMobileDashcamViewer：函数体里 `cmp …, 0x434e` 紧跟的 jcc 改成 jmp（同上游 r211）
#      mobileDashcamViewerEnabled：入口 6 字节 → b801000000c3（mov eax,1; ret）

def _rd(path, off, n, timeout=90):
    """读车机上 path 的 [off, off+n) 字节（tail -c +N | head -c M | base64）。"""
    cmd = "tail -c +%d %s 2>/dev/null | head -c %d | base64 | tr -d '\\n'" % (off + 1, path, n)
    ok, o, e = ssh_ok(cmd, timeout=timeout)
    if not ok:
        return None
    try:
        return base64.b64decode((o or "").strip() or b"")
    except Exception:
        return None


def _elf_layout():
    """GUI 库的 ELF 头 / 段表 / 节表 → dict；读不到返回 None。"""
    h = _rd(GUI_LIB, 0, 64)
    if not h or len(h) < 64 or h[:4] != b"\x7fELF" or h[4] != 2:
        return None
    try:
        phoff = struct.unpack_from("<Q", h, 0x20)[0]
        shoff = struct.unpack_from("<Q", h, 0x28)[0]
        phentsize = struct.unpack_from("<H", h, 0x36)[0]
        phnum = struct.unpack_from("<H", h, 0x38)[0]
        shentsize = struct.unpack_from("<H", h, 0x3A)[0]
        shnum = struct.unpack_from("<H", h, 0x3C)[0]
        shstrndx = struct.unpack_from("<H", h, 0x3E)[0]
    except Exception:
        return None
    if not (0 < phentsize <= 128 and 0 < shentsize <= 128 and shnum):
        return None
    ph = _rd(GUI_LIB, phoff, phentsize * phnum) or b""
    segs = []
    for i in range(phnum):
        b = ph[i * phentsize:(i + 1) * phentsize]
        if len(b) < 56:
            continue
        if struct.unpack_from("<I", b, 0)[0] != 1:   # PT_LOAD
            continue
        p_offset, p_vaddr, _p, p_filesz = struct.unpack_from("<QQQQ", b, 8)
        if p_filesz:
            segs.append((p_vaddr, p_offset, p_filesz))
    sh = _rd(GUI_LIB, shoff, shentsize * shnum) or b""
    secs = []
    for i in range(shnum):
        b = sh[i * shentsize:(i + 1) * shentsize]
        if len(b) < 64:
            continue
        nm = struct.unpack_from("<I", b, 0)[0]
        addr, off, size = struct.unpack_from("<QQQ", b, 16)
        secs.append({"nameoff": nm, "addr": addr, "off": off, "size": size})
    if not (0 <= shstrndx < len(secs)):
        return None
    st = secs[shstrndx]
    names = _rd(GUI_LIB, st["off"], st["size"]) or b""
    byname = {}
    for s in secs:
        i = s["nameoff"]
        j = names.find(b"\0", i) if i < len(names) else -1
        if 0 <= i < len(names) and j > i:
            s["name"] = names[i:j].decode("utf-8", "replace")
            byname[s["name"]] = s
    return {"segs": segs, "secs": byname}


def _v2f(layout, va):
    for vaddr, off, filesz in layout["segs"]:
        if vaddr <= va < vaddr + filesz:
            return off + (va - vaddr)
    return None


def _gui_locate():
    """按动态符号名定位 GUI 里两个 dashcam 判定函数的入口（文件偏移）。"""
    lay = _elf_layout()
    if lay is None:
        return {"ok": False, "msg": "读取 %s 的 ELF 头/节表失败（文件不在或格式不对）" % GUI_LIB}
    dynstr = lay["secs"].get(".dynstr")
    dynsym = lay["secs"].get(".dynsym")
    if not dynstr or not dynsym:
        return {"ok": False, "msg": "%s 缺 .dynstr / .dynsym（库被 strip 过？）" % GUI_LIB}
    out = {}
    for key, sym in (("has", SYM_GUI_HAS), ("en", SYM_GUI_EN)):
        ok, o, _ = ssh_ok("LC_ALL=C grep -a -b -o -F -m1 '%s' %s 2>/dev/null | head -1"
                          % (sym, GUI_LIB), timeout=120)
        line = (o or "").strip()
        if not line or ":" not in line:
            return {"ok": False, "msg": "在 %s 里找不到符号名 %s" % (GUI_LIB, sym)}
        try:
            hit = int(line.split(":", 1)[0])
        except ValueError:
            return {"ok": False, "msg": "符号名偏移无法解析：%s" % line[:80]}
        st_name = hit - dynstr["off"]
        if not (0 <= st_name < dynstr["size"]):
            return {"ok": False, "msg": "符号名 %s 不在 .dynstr 内" % sym}
        pat = struct.pack("<I", st_name).hex()
        cmd = ("dd if=%s bs=1 skip=%d count=%d 2>/dev/null | od -An -v -tx1 "
               "| tr -d ' \\n' | fold -w 48 "
               "| awk -v p=%s 'index($0,p)==1{print NR-1; exit}'"
               % (GUI_LIB, dynsym["off"], dynsym["size"], pat))
        ok, o, _ = ssh_ok(cmd, timeout=180)
        idx_s = (o or "").strip()
        if not idx_s.isdigit():
            return {"ok": False, "msg": "%s 在 .dynsym 里找不到对应的符号记录" % sym}
        rec = _rd(GUI_LIB, dynsym["off"] + int(idx_s) * 24, 24)
        if not rec or len(rec) < 24:
            return {"ok": False, "msg": "读 .dynsym 记录失败（%s）" % sym}
        st_shndx = struct.unpack_from("<H", rec, 6)[0]
        st_value, st_size = struct.unpack_from("<QQ", rec, 8)
        if st_shndx == 0 or not st_value:
            return {"ok": False, "msg": "%s 是未定义符号（不是本库定义的）" % sym}
        off = _v2f(lay, st_value)
        if off is None:
            return {"ok": False, "msg": "%s 的地址 0x%X 不在任何 PT_LOAD 段内" % (sym, st_value)}
        old = _rd(GUI_LIB, off, 6)
        if old is None or len(old) < 6:
            return {"ok": False, "msg": "读 %s 入口字节失败" % sym}
        out[key] = {"off": off, "old": old.hex(), "size": st_size,
                    "vaddr": st_value, "sym": sym}
    return {"ok": True, "has": out["has"], "en": out["en"]}


def _gui_meta():
    """读 /var/car-menu/gui_guard.json（两处补丁的偏移 + 原/新字节）。"""
    ok, o, _ = ssh_ok("cat %s 2>/dev/null" % GUI_GUARD, timeout=30)
    s = (o or "").strip()
    if not ok or not s:
        return None
    try:
        m = json.loads(s)
    except Exception:
        return None
    if not isinstance(m, dict) or "has_off" not in m or "en_off" not in m:
        return None
    return m


def _gui_cn_jcc(off, fsize):
    """在函数体里找 `cmp …, 0x434e`（CN）紧跟的条件跳转 → 改无条件跳。

    同上游 r211 的改法，只是不依赖 capstone：
    直接按字节模板匹配（81 /7 imm32 = cmp r/m32, imm32；3d imm32 = cmp eax, imm32）。
    """
    n = min((fsize or 0x100) + 32, 512)
    b = _rd(GUI_LIB, off, n)
    if not b:
        return None
    for i in range(len(b) - 8):
        if b[i] == 0x81 and (b[i + 1] & 0x38) == 0x38 and b[i + 2:i + 6] == b"\x4e\x43\x00\x00":
            j = i + 6
        elif b[i] == 0x3D and b[i + 1:i + 5] == b"\x4e\x43\x00\x00":
            j = i + 5
        else:
            continue
        if j + 1 < len(b) and 0x70 <= b[j] <= 0x7F:
            return {"off": off + j, "old": b[j:j + 2].hex(),
                    "new": "eb" + b[j + 1:j + 2].hex()}
        if j + 5 < len(b) and b[j] == 0x0F and 0x80 <= b[j + 1] <= 0x8F:
            return {"off": off + j, "old": b[j:j + 6].hex(),
                    "new": "e9" + b[j + 2:j + 6].hex()}
    return None


def _gui_bytes_at(off1, n1, off2, n2):
    """读副本上两处字节 → (hex1, hex2)；读不到 (None, None)。"""
    cmd = ("echo G0 $(od -An -v -tx1 -j %d -N %d %s 2>/dev/null | tr -d ' \\n'); "
           "echo G1 $(od -An -v -tx1 -j %d -N %d %s 2>/dev/null | tr -d ' \\n')"
           % (off1, n1, GUI_COPY, off2, n2, GUI_COPY))
    ok, o, _ = ssh_ok(cmd, timeout=40)
    if not ok:
        return None, None
    g0 = g1 = None
    for line in (o or "").splitlines():
        p = line.split()
        if len(p) == 2 and p[0] == "G0":
            g0 = p[1].lower()
        elif len(p) == 2 and p[0] == "G1":
            g1 = p[1].lower()
    return g0, g1


def gui_guard_active():
    """副本上是否还留着 A 区 GUI 守卫的两处补丁（car_patch 回滚时据此保留副本/挂载）。"""
    m = _gui_meta()
    if not m:
        return False
    try:
        gh, ge = _gui_bytes_at(int(m["has_off"]), len(m.get("has_new", "")) // 2 or 6,
                               int(m["en_off"]), len(m.get("en_new", "")) // 2 or 6)
    except Exception:
        return False
    return gh == (m.get("has_new") or "").lower() and ge == (m.get("en_new") or "").lower()


def _cg_patches_in_use():
    """B 区库补丁组是否还有 CG（libQtCarGUI）补丁字节在生效（决定能不能卸挂载）。"""
    try:
        import car_patch
    except Exception:
        return True
    ids = [g for g in car_patch.ALL_IDS if car_patch.KINDS[g] == "lib"]
    d, _err = car_patch._probe(ids)
    if d is None:
        return True
    for gid in ids:
        for i, p in enumerate(car_patch.BY_ID[gid]["patches"]):
            if p["var"] != "CG":
                continue
            cur = (d["bt"].get("%s_%d" % (gid, i)) or "").lower()
            if cur == p["new"].lower():
                return True
    return False


def apply_gui(do_restart=True):
    """GUI 守卫：hasMobile 的 CN 跳转改无条件 + enabled 入口恒 true，挂载并重启 qtcar。"""
    steps, checks = [], []
    meta = _gui_meta() or {}
    toffs = tnew = told = None

    # 0) 读共享副本（与 B 区库补丁组共用的 /var/car-menu/libGUI.patch）
    ok, o, e = ssh_ok(
        "mkdir -p /var/car-menu; if [ ! -f %s ]; then cp -f %s %s && chmod 644 %s; fi; echo ok"
        % (GUI_COPY, GUI_LIB, GUI_COPY, GUI_COPY), timeout=180)
    steps.append({"step": "准备 libQtCarGUI 副本", "ok": ok, "detail": (o or e).strip()[:200]})
    if not ok:
        return steps, checks, False

    # 先看上次记录（重复 apply 时 GUI_LIB 已是挂载后的副本，重定位会读成 eb 而误判）
    if meta and meta.get("has_off") and meta.get("en_off") and meta.get("has_new"):
        moff = [int(meta["has_off"]), int(meta["en_off"])]
        mnew = [(meta.get("has_new") or "").lower(), (meta.get("en_new") or "").lower()]
        mold = [(meta.get("has_old") or "").lower(), (meta.get("en_old") or "").lower()]
        cur = _gui_bytes_at(moff[0], len(mnew[0]) // 2, moff[1], len(mnew[1]) // 2)
        if cur[0] in (mold[0], mnew[0]) and cur[1] in (mold[1], mnew[1]):
            toffs, tnew, told = moff, mnew, mold
            steps.append({"step": "定位 libQtCarGUI 两个入口（用上次记录）", "ok": True,
                          "detail": "has@0x%X / enabled@0x%X" % (toffs[0], toffs[1])})

    if toffs is None:
        # 首次（或记录不符）：按动态符号名定位
        loc = _gui_locate()
        steps.append({"step": "定位 libQtCarGUI 两个入口（按符号名）",
                      "ok": bool(loc.get("ok")),
                      "detail": ("has@0x%X / enabled@0x%X" % (loc["has"]["off"], loc["en"]["off"]))
                                if loc.get("ok") else loc.get("msg", "")})
        if not loc.get("ok"):
            return steps, checks, False
        # hasMobileDashcamViewer：函数体里 CN 比较后的 jcc → jmp（保留非 CN 分支）；
        # 找不到 CN 比较（固件重构）才退回入口恒 true。
        hj = _gui_cn_jcc(loc["has"]["off"], loc["has"]["size"])
        if hj is None:
            hj = {"off": loc["has"]["off"], "old": loc["has"]["old"], "new": GUI_ENTRY_NEW}
        ep = {"off": loc["en"]["off"], "old": loc["en"]["old"], "new": GUI_ENTRY_NEW}
        toffs = [hj["off"], ep["off"]]
        tnew = [hj["new"], ep["new"]]
        told = [hj["old"], ep["old"]]

    # 1) 核对副本字节：只允许「原版」或「已打过」
    cur = _gui_bytes_at(toffs[0], len(tnew[0]) // 2, toffs[1], len(tnew[1]) // 2)
    bad = []
    for i, (nm, tn) in enumerate((("has 跳转", tnew[0]), ("enabled 入口", tnew[1]))):
        if cur[i] != told[i].lower() and cur[i] != tn.lower():
            bad.append("%s @0x%X 实得 %s（期望 %s 或 %s）"
                       % (nm, toffs[i], cur[i], told[i], tn))
    if not bad:
        n_new = sum(1 for i in range(2) if cur[i] == tnew[i].lower())
        n_old = sum(1 for i in range(2) if cur[i] == told[i].lower())
        det = "已打过" if n_new == 2 else ("原版" if n_old == 2 else "原版/已打过混合")
    else:
        det = "；".join(bad)
    steps.append({"step": "核对副本字节", "ok": not bad, "detail": det})
    if bad:
        return steps, checks, False

    # 3) 打补丁 + 回读
    cmds = [hexdd_at(GUI_COPY, toffs[i], tnew[i]) for i in range(2)]
    ok, o, e = ssh_ok(" && ".join(cmds), timeout=60)
    steps.append({"step": "写入 GUI 补丁（2 处）", "ok": ok, "detail": (o or e).strip()[-200:]})
    if not ok:
        return steps, checks, False
    got = _gui_bytes_at(toffs[0], len(tnew[0]) // 2, toffs[1], len(tnew[1]) // 2)
    checks = [
        {"id": 4, "expect": tnew[0].lower(), "got": got[0] or "", "ok": got[0] == tnew[0].lower()},
        {"id": 5, "expect": tnew[1].lower(), "got": got[1] or "", "ok": got[1] == tnew[1].lower()},
    ]
    okc = all(x["ok"] for x in checks)
    steps.append({"step": "回读校验 GUI 补丁字节", "ok": okc,
                  "detail": "has %s / enabled %s" % ("ok" if checks[0]["ok"] else "BAD",
                                                     "ok" if checks[1]["ok"] else "BAD")})
    if not okc:
        return steps, checks, False

    # 4) bind-mount（已挂着就不叠第二层，同 car_patch）
    ok, o, e = ssh_ok(
        "if awk -v t=%s '$2==t' /proc/mounts | grep -q .; then echo mounted; "
        "else mount --bind %s %s && mount -o remount,bind,exec,nosuid,nodev %s 2>/dev/null "
        "&& awk -v t=%s '$2==t{print \"mounted\"}' /proc/mounts; fi"
        % (GUI_LIB, GUI_COPY, GUI_LIB, GUI_LIB, GUI_LIB), timeout=60)
    steps.append({"step": "bind-mount libQtCarGUI", "ok": ok and "mounted" in (o or ""),
                  "detail": (o or e).strip()})
    if not (ok and "mounted" in (o or "")):
        return steps, checks, False

    # 5) 重启 qtcar（GUI），已映射旧库的进程要重启才生效
    if do_restart:
        ok, o, e = ssh_ok("sv restart %s 2>/dev/null || sv start %s 2>/dev/null; "
                          "sleep 8; sv status %s 2>/dev/null | head -1"
                          % (GUI_SVC, GUI_SVC, GUI_SVC), timeout=90)
        steps.append({"step": "重启 qtcar（GUI）", "ok": ok, "detail": (o or e).strip()})

    # 6) 记录偏移 + 原/新字节（回滚时用）
    m = json.dumps({"has_off": toffs[0], "has_old": told[0], "has_new": tnew[0],
                    "en_off": toffs[1], "en_old": told[1], "en_new": tnew[1]},
                   separators=(",", ":"))
    ok, o, e = ssh_ok("printf '%%s' '%s' > %s; echo ok" % (m, GUI_GUARD), timeout=30)
    steps.append({"step": "记录 GUI 守卫偏移", "ok": ok, "detail": (o or e).strip()})
    return steps, checks, ok


def revert_gui():
    """还原 GUI 两处补丁字节；副本没人用了就卸挂载 + 删副本。"""
    steps = []
    m = _gui_meta()
    if not m:
        steps.append({"step": "还原 GUI 侧补丁", "ok": True, "detail": "无 GUI 守卫记录，跳过"})
        return steps
    offs = [int(m["has_off"]), int(m["en_off"])]
    news = [(m.get("has_new") or "").lower(), (m.get("en_new") or "").lower()]
    olds = [m.get("has_old") or "", m.get("en_old") or ""]
    cur = _gui_bytes_at(offs[0], len(news[0]) // 2 or 6, offs[1], len(news[1]) // 2 or 6)
    cmds = []
    for i in range(2):
        if cur[i] == news[i] and news[i] and olds[i]:
            cmds.append(hexdd_at(GUI_COPY, offs[i], olds[i]))
    if cmds:
        ok, o, e = ssh_ok(" && ".join(cmds), timeout=60)
        steps.append({"step": "还原 GUI 原字节（%d 处）" % len(cmds), "ok": ok,
                      "detail": (o or e).strip()[-200:]})
    else:
        steps.append({"step": "还原 GUI 原字节", "ok": True, "detail": "已无守卫字节"})

    if _cg_patches_in_use():
        ok, _o, _e = ssh_ok("rm -f %s; echo ok" % GUI_GUARD, timeout=30)
        steps.append({"step": "保留 libQtCarGUI 副本", "ok": True,
                      "detail": "B 区库补丁组还在用这份副本/挂载"})
    else:
        ok, o, e = ssh_ok("n=$(awk -v t=%s '$2==t' /proc/mounts | wc -l); "
                          "while [ \"$n\" -gt 0 ]; do umount %s 2>&1 || break; n=$((n-1)); done; "
                          "rm -f %s %s; echo cleaned"
                          % (GUI_LIB, GUI_LIB, GUI_COPY, GUI_GUARD), timeout=60)
        steps.append({"step": "卸载并清理 libQtCarGUI 副本", "ok": ok, "detail": (o or e).strip()[:200]})

    ok, o, e = ssh_ok("sv restart %s 2>/dev/null; sleep 6; sv status %s 2>/dev/null | head -1"
                      % (GUI_SVC, GUI_SVC), timeout=90)
    steps.append({"step": "重启 qtcar（GUI）", "ok": ok, "detail": (o or e).strip()})
    return steps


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

    # GUI 守卫状态：副本两处补丁字节在，且已挂到原库上
    m = _gui_meta()
    gui_ok = gui_guard_active()
    okg, og, _ = ssh_ok("awk -v t=%s '$2==t{print 1}' /proc/mounts 2>/dev/null" % GUI_LIB,
                        timeout=30)
    flags["gui_mounted"] = bool((og or "").strip())
    flags["gui_guarded"] = gui_ok and flags["gui_mounted"]
    d["gui"] = "yes" if gui_ok else "no"
    d["guimount"] = "yes" if flags["gui_mounted"] else "no"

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

    # 6b) GUI 守卫：GUI 里第三份 mobileDashcamViewerEnabled 也打恒 true，
    #     否则 remoteFeaturesChanged 会把标志文件 clearSentinel 删掉（标志文件变灰）
    gsteps, gchecks, gok = apply_gui(do_restart=do_restart)
    steps.extend(gsteps)
    checks.extend(gchecks)
    if not gok:
        return {"ok": False,
                "msg": "GUI 守卫失败（QtCarServer 部分已打上）：%s"
                       % ", ".join(s["step"] for s in gsteps if not s["ok"]),
                "steps": steps, "checks": checks}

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
    # 先还原 GUI 侧（要在删标志文件之前；不然 qtcar 重启后可能又把它删了）
    steps.extend(revert_gui())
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
    return {"ok": True, "msg": "已回滚，车机恢复原版 QtCarServer / libQtCarGUI", "steps": steps}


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
