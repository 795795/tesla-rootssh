#!/usr/bin/env python3
"""SR 显示增强（lane-smooth-tesla）——libApVizGodot + ap_visualization.zip。

上游只发脚本不发产物（86 MB 原版库在车上），所以这里在**本机**用原版库现场
构建：从车机拉 libApVizGodot.so.1.0.0 和 ap_visualization.zip → 打 dd 补丁 →
注入 lane_smooth 代码页 → 加路口鸟瞰补丁 → 上传回 /var/car-menu → bind-mount。

代码页（lane_smooth.c 用上游同参数编译）已固化为数据模块 lane_smooth_data.py，
所以本机不需要 zig 工具链。

子命令：
  --status            车机侧现状（层数 / 哈希 / 挂载 / apviz 服务）
  --build             拉原版 + 本机构建（写到临时目录，返回路径与哈希）
  --apply             一键启用（拉 → 构建 → 上传 → bind → 重启 apviz）
  --revert            回到原版（逐层 umount + 原版哈希校验 + 重启）
"""
import os
import sys
import json
import hashlib
import struct
import argparse
import shutil
import subprocess

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mcu_mod  # noqa: E402
import lane_smooth_data as LSD  # noqa: E402

LIB = "/usr/tesla/UI/lib/libApVizGodot.so.1.0.0"
ZIP = "/usr/tesla/UI/assets/ap_visualization.zip"
CA = "/var/car-menu/libApVizGodot.patch"
CZ = "/var/car-menu/ap_visualization.patch"
NA = "/var/car-menu/libApVizGodot.new"
NZ = "/var/car-menu/ap_visualization.new"
SVC = "apviz"
XPIN = mcu_mod.XPIN

ORIG_LIB = "2b302656634bd2acfbfc0e7c4e16c07c253bddf3503e00a7b60e6acda98faa6d"
ORIG_ZIP = "c87b77f94d0cb5871e52e81ac01ff29b68f5fd1f41a77a7e33fe004ced9eabf0"

# 上游 _build_ca.py 的 dd 补丁（文件偏移 + 原字节 + 新字节）
DDPATCH = [
    ("20 showBev",   1439984, "80bf492c000000c5f857c074", "b80000803f660f6ec0c39090"),
    ("22 C1a",       1353217, "0f97c2", "b20190"),
    ("22 C1b",       1353220, "83f001", "83c801"),
    ("23 C2",        1670048, "0f869d000000", "e99e00000090"),
    ("24 D",         1473216, "e80b37f3ff", "c5f857c090"),
    ("25 B1",        1582881, "743d", "9090"),
    ("25 B2",        2049900, "83f001", "31c090"),
    ("25 B3",        2049950, "0f84ac040000", "909090909090"),
    ("25 B4",        1968243, "7529", "9090"),
    ("25 B5",        2246032, "740a", "9090"),
    ("25 B6",        2245214, "0fb60573e60100", "b8010000009090"),
    ("26 cam1",      577496, "000000000000fc3f", "6666666666660040"),
    ("26 cam2",      577600, "000000000000f43f", "9a9999999999f53f"),
    ("26 cam3",      577384, "000000000000f83f", "333333333333fb3f"),
    ("28 Y1",        1928631, "742d", "eb2d"),
    ("32 truck",     2251260, "0f845e030000", "909090909090"),
    ("33 gate1",     1478682, "7624", "9090"),
    ("33 gate2",     1478749, "7621", "9090"),
]

# 上游 smooth.py 的 hook 点（虚拟地址 -> 原字节 -> 代码页符号；最后一项是否 jmp）
HOOKS = [
    (0x14b2f0, "415741564155", "draw_frame", True),
    (0x14b50f, "e8bc0ef5ff498bbf08070000c5fa11442478e8ba0ef5ff498bbf08070000c5fa11442454",
     "weights", False),
    (0x14b8df, "c5f828d3ffd0", "side", False),
    (0x14c29a, "c5f828d3ffd0", "side", False),
    (0x14c0d4, "c5fa7e4c242841ffd3", "ego", False),
    (0x14c11c, "c5fa7e4c241841ffd3", "ego_right", False),
    (0x14ca5c, "4c89fe41ffd2", "map_side", False),
    (0x14cdaf, "4c89fe41ffd2", "map_side", False),
    (0x1896f0, "488bbe08070000", "gold", False),
    (0x189792, "c5f8292424", "second", False),
]

SHADER_KEY = "shaders/spline_segment.shader"
SKIN_RE = r"skins/m3_(day|night|daydark)_colors\.tres"


def emit(o):
    print(json.dumps(o, ensure_ascii=False))


def sha(b):
    return hashlib.sha256(b).hexdigest()


def tunnel_up():
    return mcu_mod.tunnel_up()


def ssh_ok(cmd, timeout=90):
    return mcu_mod.ssh_ok(cmd, timeout)


# ---------------------------------------------------------------- 构建（纯本地）

def build_lib(stock):
    """原版 libApVizGodot -> SR 增强后的字节。返回 (bytes, log)。"""
    if sha(stock) != ORIG_LIB:
        raise ValueError("原版库哈希不符（需要 2026.26.200.11）：%s" % sha(stock)[:16])
    d = bytearray(stock)
    log = []
    for name, off, oldhex, newhex in DDPATCH:
        old = bytes.fromhex(oldhex)
        new = bytes.fromhex(newhex)
        cur = bytes(d[off:off + len(old)])
        if cur == new:
            log.append("%s 已打过" % name)
            continue
        if cur != old:
            raise ValueError("%s@%d 原字节不符：期望 %s 实得 %s"
                             % (name, off, oldhex, cur.hex()))
        d[off:off + len(new)] = new
        log.append("%s ok" % name)

    code = LSD.code_bytes()
    if len(code) != LSD.CODE_SIZE:
        raise ValueError("代码页长度不符")

    # 新段表页 + 代码页（与上游 smooth.py 同一套布局）
    PH, CODE, STATE = LSD.PH, LSD.CODE, LSD.STATE
    from elftools.elf.elffile import ELFFile
    import io
    elf = ELFFile(io.BytesIO(bytes(d)))
    ph = struct.Struct("<IIQQQQQQ")
    headers = [list(ph.unpack_from(bytes(d), elf["e_phoff"] + i * ph.size))
               for i in range(elf.num_segments())]
    hsize = (len(headers) + 1) * ph.size
    if not (len(d) < PH and PH + hsize <= CODE and 0 < LSD.STATE_SIZE <= PH - STATE):
        raise ValueError("段表/代码页布局超出预期")
    headers[0][2:7] = [PH, PH, PH, hsize, hsize]
    rw = [h for h in headers if h[0] == 1][-1]
    if rw[1] != 6:
        raise ValueError("最后一个 PT_LOAD 不是 RW")
    if rw[3] + rw[6] != STATE:
        raise ValueError("RW 段尾与 .state 地址不符")
    rw[6] += LSD.STATE_SIZE
    headers.append([1, 5, PH, PH, PH, CODE + len(code) - PH, CODE + len(code) - PH, 4096])
    struct.pack_into("<Q", d, 32, PH)
    struct.pack_into("<H", d, 56, len(headers))
    d.extend(bytes(PH - len(d)))
    d.extend(b"".join(ph.pack(*h) for h in headers))
    d.extend(bytes(CODE - len(d)))
    d.extend(code)

    def route(va, expect_hex, name, jump):
        src = bytes.fromhex(expect_hex)
        off = va - 0x1000
        if bytes(d[off:off + len(src)]) != src:
            raise ValueError("hook %s@0x%x 原字节不符：%s" % (name, va, bytes(d[off:off+len(src)]).hex()))
        to = LSD.SYMBOLS[name]
        if not (CODE <= to < CODE + len(code)):
            raise ValueError("符号 %s 不在代码页内" % name)
        rel = to - va - 5
        dst = (b"\xe9" if jump else b"\xe8") + struct.pack("<i", rel)
        d[off:off + len(src)] = dst + b"\x90" * (len(src) - 5)

    for va, expect_hex, name, jump in HOOKS:
        route(va, expect_hex, name, jump)

    out = bytes(d)
    log.append("代码页 %d 字节；hook %d 处" % (len(code), len(HOOKS)))
    return out, log


def _shading(shader):
    """上游 _build_cz.py 的 shader 改写（原样移植）。"""
    import re
    begin = shader.index(b"vec3 point(")
    end = shader.index(b"vec3 worldPos", begin)
    new = shader[:begin] + b"""
const float rim=0.35;
void vertex() {
    float lat=VERTEX.x;
    float lon=VERTEX.z+0.5;
    vec3 e=c2-c1;
    vec3 a=c1d+c2d-2.0*e;
    vec3 q=e-c1d-a;
    vec3 p=c1+lon*(c1d+lon*(q+lon*a));
    vec2 t=(c1d+lon*(2.0*q+3.0*lon*a)).xy;
    if(length(t)<0.0001) t=e.xy;
    t=length(t)>0.0001?normalize(t):vec2(1.0,0.0);
    v_uv=vec2(lat,dot(p.xy,t));
    float b=WORLD_MATRIX[3].x;
    if(abs(abs(b)-0.175)>0.001) b=0.0;
    vec2 w=t*(lat*u_weight+b)-vec2(b,0.0);
    if(u_dashed < -6.0) {
        float hw=mix(-6.0-u_dashed,4.0*color.r,lon);
        w=vec2(lat*hw,0.0);
        v_uv.y=1.0-smoothstep(3.0,4.0,hw)*(1.0-smoothstep(0.6,0.9,abs(t.x)));
        if(abs(lon-0.5)>0.499)
            p.xy+=(2.0*lon-1.0)*rim*vec2(1.0,t.y/max(t.x,0.35));
    }
    v_pos=vec4(w.x-p.y,-p.z,-p.x-w.y,1.0);
    """ + shader[end:]
    begin = new.index(b"float factor = smoothstep(")
    end = new.index(b"float feather", begin)
    new = new[:begin] + b"""
    float alpha=1.0;
    if(u_dashed > -1.0) {
        float cut=u_dashed*(1.0-smoothstep(-1.0,-0.5,u_dashed));
        alpha=smoothstep(-0.08,0.08,sin(v_uv.y*0.5+u_distance)-cut);
    }
    """ + new[end:]
    new = new.replace(b"ALPHA = clamp(", b"""
    if (u_dashed < -6.0) {
        float x=abs(v_uv.x);
        feather=v_uv.y*(1.0-0.16*x*x)*(1.0-smoothstep(0.90,1.0,x));
    }
    float z=-v_pos.z;
    float d=clamp(u_span.y/0.97,1.0,200.0);
    float fade=1.0-smoothstep(0.2*d,d,z);
    if(z<0.0 && u_span.y!=0.0) fade=1.0-z/u_span.y;
    float opacity=clamp(""")
    new = new.replace(b"(1.0-(-v_pos.z/u_span.y))", b"fade")
    new = new.replace(b"ALBEDO = color.rgb;", b"""
    if(u_dashed < -6.0){
        float f=smoothstep(-rim,rim,z-c1.x)-smoothstep(-rim,rim,z-c2.x);
        if(f<1.0) opacity=1.0-pow(1.0-opacity,f);
    }
    ALPHA=opacity;
    ALBEDO = (u_dashed < -6.0) ? vec3(color.g) : color.rgb;""")
    new = re.sub(rb"//[^\n]*", b"", new)
    return b"\n".join(i.strip() for i in new.splitlines() if i.strip())


def _palette(src, theme):
    import re
    colors = (("0.03137", "0.70"), ("0", "0.50")) if theme == "day" else \
             (("0.96078", "1"), ("0.85490", "1"))
    text = src.decode()
    for name, (v, a) in zip(("disengaged", "unavailable"), colors):
        text, n = re.subn(r"(?m)^lane_line_" + name + r" = Color\(.*?\)",
                          "lane_line_" + name + " = Color( " + v + ", " + v + ", "
                          + v + ", " + a + " )", text)
        if n != 1:
            raise ValueError("配色条目没找到：%s" % name)
    return text.replace(", ", ",").replace(" = ", "=").replace("( ", "(").replace(" )", ")").encode()


def build_zip(stock):
    """原版 ap_visualization.zip -> 改 shader + 三套配色。返回 (bytes, log)。"""
    if sha(stock) != ORIG_ZIP:
        raise ValueError("原版 zip 哈希不符（需要 2026.26.200.11）：%s" % sha(stock)[:16])
    import io
    import re
    import zlib
    import zipfile
    z = zipfile.ZipFile(io.BytesIO(stock))
    test = bytearray(stock)
    pos = z.start_dir
    changed, log = {}, []
    for e in z.infolist():
        cd = pos
        pos += 46 + sum(struct.unpack_from("<3H", stock, cd + 28))
        m = re.fullmatch(SKIN_RE, e.filename)
        if e.filename != SHADER_KEY and not m:
            continue
        new = _shading(z.read(e)) if e.filename == SHADER_KEY else _palette(z.read(e), m.group(1))
        changed[e.filename] = new
        off = e.header_offset
        start = off + 30 + sum(struct.unpack_from("<HH", stock, off + 26))
        packed = zlib.compress(new, 9)[2:-4]
        if len(packed) > e.compress_size:
            raise ValueError("%s 压缩后比原版还大，无法原地替换" % e.filename)
        crc = zlib.crc32(new)
        struct.pack_into("<III", test, off + 14, crc, len(packed), len(new))
        struct.pack_into("<III", test, cd + 16, crc, len(packed), len(new))
        test[start:start + len(packed)] = packed
        log.append("%s %d B" % (e.filename, len(packed)))
    with zipfile.ZipFile(io.BytesIO(bytes(test))) as ck:
        bad = ck.testzip()
        if bad:
            raise ValueError("重建后的 zip 校验失败：%s" % bad)
        for f, n in changed.items():
            if ck.read(f) != n:
                raise ValueError("重建后 %s 内容不符" % f)
    log.append("zip 重建 %d 个文件" % len(changed))
    return bytes(test), log


# ---------------------------------------------------------------- 车机侧

def _probe():
    """一次 ssh 取回：两个文件的大小/哈希、是否 bind-mount、apviz 状态、xpin。"""
    cmds = [
        "echo __B__",
        'echo "SZ $(stat -c %s {} 2>/dev/null)"'.format(LIB),
        'echo "SZ2 $(stat -c %s {} 2>/dev/null)"'.format(ZIP),
        'echo "SH1 $(sha256sum {} 2>/dev/null | cut -d\' \' -f1)"'.format(LIB),
        'echo "SH2 $(sha256sum {} 2>/dev/null | cut -d\' \' -f1)"'.format(ZIP),
        'echo "MTA $(awk -v t={} \'$2==t{{print 1}}\' /proc/mounts 2>/dev/null)"'.format(LIB),
        'echo "MTB $(awk -v t={} \'$2==t{{print 1}}\' /proc/mounts 2>/dev/null)"'.format(ZIP),
        'echo "SV $(sv status {} 2>/dev/null | head -1)"'.format(SVC),
        'echo "XP $(cat {} 2>/dev/null || echo NA)"'.format(XPIN),
        "echo __E__",
    ]
    ok, o, e = ssh_ok("; ".join(cmds), timeout=60)
    if not ok or "__B__" not in o:
        return None, (e or "无输出")
    body = o.split("__B__", 1)[1].split("__E__", 1)[0]
    d = {"mta": "", "mtb": ""}
    for line in body.splitlines():
        line = line.strip()
        if not line or " " not in line:
            continue
        k, _, v = line.partition(" ")
        if k in ("MTA", "MTB"):
            d[k.lower()] = v.strip()
        elif k in ("SZ", "SZ2", "SH1", "SH2", "SV", "XP"):
            d[k] = v.strip()
    return d, ""


def status():
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通（先做① U 盘 Root，再启动服务）"}
    d, err = _probe()
    if d is None:
        return {"ok": False, "msg": "读取车机状态失败：%s" % err}
    lib_on = d.get("SH1") == ORIG_LIB  # 未挂载时 /usr 原版
    return {"ok": True, "flags": {
        "lib_present": bool(d.get("SZ")),
        "zip_present": bool(d.get("SZ2")),
        "md_lib": bool(d.get("mta")),
        "md_zip": bool(d.get("mtb")),
        "svc": "run:" in (d.get("SV") or ""),
        "xpin_off": d.get("XP") == "0",
        "orig_lib_exposed": lib_on,
    }, "raw": {"lib_sha": (d.get("SH1") or "")[:16], "zip_sha": (d.get("SH2") or "")[:16],
               "sv": d.get("SV") or ""}}


def _pull(remote, local, timeout=900):
    args = [mcu_mod._scp_exe(), "-i", mcu_mod.SSH_KEY, "-P", mcu_mod.SSH_PORT,
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=" + mcu_mod.KNOWN_HOSTS,
            "-o", "ConnectTimeout=8", "-o", "BatchMode=yes",
            "%s:%s" % (mcu_mod.TARGET, remote), local]
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            return "拉取失败：%s" % (p.stderr or "").strip()[-200:]
        return ""
    except Exception as e:
        return "拉取失败：%s" % e


def _push(local, remote, timeout=900):
    args = [mcu_mod._scp_exe(), "-i", mcu_mod.SSH_KEY, "-P", mcu_mod.SSH_PORT,
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=" + mcu_mod.KNOWN_HOSTS,
            "-o", "ConnectTimeout=8", "-o", "BatchMode=yes",
            local, "%s:%s" % (mcu_mod.TARGET, remote)]
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            return "上传失败：%s" % (p.stderr or "").strip()[-200:]
        return ""
    except Exception as e:
        return "上传失败：%s" % e


def apply(do_restart=True):
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通"}
    import tempfile
    tmp = tempfile.mkdtemp(prefix="trs_sr_")
    lp, zp = os.path.join(tmp, "lib.so"), os.path.join(tmp, "vis.zip")
    lp2, zp2 = os.path.join(tmp, "lib.new"), os.path.join(tmp, "vis.new")
    try:
        return _apply_inner(tmp, lp, zp, lp2, zp2, do_restart)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _apply_inner(tmp, lp, zp, lp2, zp2, do_restart):

    ok, o, e = ssh_ok("echo 0 > %s && cat %s" % (XPIN, XPIN), timeout=20)
    steps = [{"step": "关闭 xpin", "ok": ok, "detail": (o or e).strip()}]
    if not ok:
        return {"ok": False, "msg": "关闭 xpin 失败：%s" % e, "steps": steps}

    # 拉原版（先清掉旧挂载，否则拉到的是被覆盖的副本）
    ok, o, e = ssh_ok("sv stop %s 2>/dev/null; umount %s 2>/dev/null; umount %s 2>/dev/null; "
                      "echo ok" % (SVC, LIB, ZIP), timeout=90)
    steps.append({"step": "停 apviz 并卸旧挂载", "ok": ok, "detail": (o or e).strip()[:120]})
    for local, remote, label in ((lp, LIB, "lib"), (zp, ZIP, "zip")):
        err = _pull(remote, local)
        steps.append({"step": "拉取原版 %s" % label, "ok": not err, "detail": err or "ok"})
        if err:
            return {"ok": False, "msg": err, "steps": steps}

    try:
        with open(lp, "rb") as f:
            lib_new, log1 = build_lib(f.read())
        with open(zp, "rb") as f:
            zip_new, log2 = build_zip(f.read())
    except Exception as ex:
        return {"ok": False, "msg": "本地构建失败：%s" % ex, "steps": steps}

    with open(lp2, "wb") as f:
        f.write(lib_new)
    with open(zp2, "wb") as f:
        f.write(zip_new)
    steps.append({"step": "本机构建（lib + zip）", "ok": True,
                  "detail": "lib %s  zip %s" % (sha(lib_new)[:16], sha(zip_new)[:16])})

    for local, remote, label in ((lp2, NA, "lib"), (zp2, NZ, "zip")):
        err = _push(local, remote)
        steps.append({"step": "上传 %s" % label, "ok": not err, "detail": err or "ok"})
        if err:
            return {"ok": False, "msg": err, "steps": steps}

    cmd = ("mv -f %s %s && mv -f %s %s && chmod 644 %s %s && "
           "mount --bind %s %s && mount -o remount,bind,exec,nosuid,nodev %s && "
           "mount --bind %s %s && "
           "printf 'lib=%%s zip=%%s\\n' \"$(sha256sum %s | cut -d' ' -f1)\" "
           "\"$(sha256sum %s | cut -d' ' -f1)\""
           % (NA, CA, NZ, CZ, CA, CZ, CA, LIB, LIB, CZ, CZ, LIB, ZIP))
    ok, o, e = ssh_ok(cmd, timeout=180)
    steps.append({"step": "落位 + bind-mount", "ok": ok, "detail": (o or e).strip()[-200:]})
    if not ok:
        return {"ok": False, "msg": "落位或挂载失败：%s" % e, "steps": steps}

    if do_restart:
        ok, o, e = ssh_ok("sv restart %s 2>/dev/null; sleep 8; sv status %s 2>/dev/null | head -1"
                          % (SVC, SVC), timeout=120)
        steps.append({"step": "重启 apviz", "ok": ok, "detail": (o or e).strip()})

    st = status()
    raw = st.get("raw") or {}
    exp_lib, exp_zip = sha(lib_new)[:16], sha(zip_new)[:16]
    checks = [
        {"id": 1, "expect": exp_lib, "got": raw.get("lib_sha", ""),
         "ok": raw.get("lib_sha", "") == exp_lib},
        {"id": 2, "expect": exp_zip, "got": raw.get("zip_sha", ""),
         "ok": raw.get("zip_sha", "") == exp_zip},
    ]
    good = bool(st.get("ok")) and all(x["ok"] for x in checks)
    return {"ok": good,
            "msg": "已启用 SR 显示增强（重启后失效需重跑）" if good
                   else "挂载后哈希与预期不符，请查看明细",
            "steps": steps, "checks": checks}


def revert():
    if not tunnel_up():
        return {"ok": False, "msg": "SSH 隧道未连通"}
    steps = []
    ok, o, e = ssh_ok("sv stop %s 2>/dev/null; sleep 2; echo stopped" % SVC, timeout=60)
    steps.append({"step": "停 apviz", "ok": ok, "detail": (o or e).strip()})
    for tgt in (LIB, ZIP):
        ok, o, e = ssh_ok("umount %s 2>&1; umount -l %s 2>/dev/null; echo rc=$?" % (tgt, tgt),
                          timeout=60)
        steps.append({"step": "卸载 %s" % tgt.split("/")[-1], "ok": ok, "detail": (o or e).strip()[:120]})
    ok, o, e = ssh_ok("rm -f %s %s; sv start %s 2>/dev/null; sleep 6; "
                      "sha256sum %s %s | cut -d' ' -f1" % (CA, CZ, SVC, LIB, ZIP), timeout=120)
    steps.append({"step": "清理副本并重启 apviz", "ok": ok, "detail": (o or e).strip()[-200:]})
    return {"ok": True, "msg": "已回到原版 libApVizGodot + ap_visualization", "steps": steps}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--build", action="store_true", help="只本地构建（需 --lib / --zip）")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--revert", action="store_true")
    ap.add_argument("--no-restart", action="store_true")
    ap.add_argument("--lib")
    ap.add_argument("--zip")
    a = ap.parse_args()

    if a.status:
        emit(status())
        return
    if a.build:
        if not (a.lib and a.zip):
            emit({"ok": False, "msg": "--build 需要 --lib 和 --zip"})
            return
        try:
            with open(a.lib, "rb") as f:
                ln, l1 = build_lib(f.read())
            with open(a.zip, "rb") as f:
                zn, l2 = build_zip(f.read())
        except Exception as ex:
            emit({"ok": False, "msg": "%s" % ex})
            return
        emit({"ok": True, "lib_sha": sha(ln), "zip_sha": sha(zn),
              "lib_size": len(ln), "zip_size": len(zn), "log": l1 + l2})
        return
    if a.apply:
        emit(apply(do_restart=not a.no_restart))
        return
    if a.revert:
        emit(revert())
        return
    emit({"ok": False, "msg": "需要 --status / --build / --apply / --revert 之一"})


if __name__ == "__main__":
    main()
