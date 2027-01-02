#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本机 SSH 密钥：车机 root 登录用 id_tesla，反向隧道用 id_rev / host_rev_key。

仓库不再携带任何私钥：第一次用到时在本机用 ssh-keygen 生成 ed25519 密钥对，放在
app 私有目录（mac: ~/Library/Application Support/TeslaRootSSH/ssh；
win: %APPDATA%\\TeslaRootSSH\\ssh）。只有公钥会被写进 fixip.sh / ssh_agent.sh 下发。
"""
import json
import os
import subprocess

NAMES = ("id_tesla", "id_rev", "host_rev_key")


def appdata_dir():
    """app 私有目录（mac: ~/Library/Application Support/TeslaRootSSH；win: %APPDATA%\\TeslaRootSSH）。

    sudo 跑的（TCC 写盘走 `终端 + sudo`，sudoers 的 env_reset 会把 HOME 改成 /var/root）：
    这时 `~` 不是用户在 macOS 上的那个家目录 —— 备份 / 诊断日志会落到 /var/root 里用户看不见。
    有 SUDO_UID 就按它的 passwd 家目录取（拿不到再退回 `~`）。
    """
    if os.name == "nt":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "TeslaRootSSH")
    home = os.path.expanduser("~")
    uid = os.environ.get("SUDO_UID")
    if uid and os.geteuid() == 0:
        try:
            import pwd
            home = pwd.getpwuid(int(uid)).pw_dir or home
        except Exception:
            pass
    return os.path.join(home, "Library", "Application Support", "TeslaRootSSH")


def own_to_user(path):
    """sudo 下写出的文件（扇区备份）属主是 root：还给 SUDO_UID 的真用户，
    否则用户自己在访达里删不掉 / 打不开。非 sudo 或失败时什么也不做。"""
    uid = os.environ.get("SUDO_UID")
    if not (uid and os.geteuid() == 0):
        return
    try:
        import pwd
        pw = pwd.getpwuid(int(uid))
        os.chown(path, pw.pw_uid, pw.pw_gid)
    except Exception:
        pass


def key_dir():
    return os.path.join(appdata_dir(), "ssh")


def run_dir():
    """运行期可写目录：日志 / job.txt / remote / fixip.sh / 写盘诊断都可能写这里。

    不能写进 App 包内（Contents/Resources/scripts）：包里多出任何文件都会破坏
    代码签名封条（codesign 报 "a sealed resource is missing or invalid"），
    macOS 的 TCC 随即不再认「完全磁盘访问」授权，提权后写 /dev/rdiskN 仍 EPERM。
    """
    d = os.path.join(appdata_dir(), "run")
    os.makedirs(d, exist_ok=True)
    return d


def _keygen_exe():
    """Windows 自带 OpenSSH 在 System32\\OpenSSH；macOS/Linux 直接用 PATH 里的 ssh-keygen。"""
    if os.name == "nt":
        p = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                         "System32", "OpenSSH", "ssh-keygen.exe")
        if os.path.exists(p):
            return p
    return "ssh-keygen"


def ensure():
    """补齐缺的密钥（已有则不动），返回 ssh 目录。"""
    d = key_dir()
    os.makedirs(d, exist_ok=True)
    for name in NAMES:
        priv = os.path.join(d, name)
        if os.path.exists(priv):
            continue
        subprocess.run([_keygen_exe(), "-q", "-t", "ed25519", "-N", "", "-C", name,
                        "-f", priv], check=True, capture_output=True)
    return d


def path(name):
    """密钥文件绝对路径（name 可带 .pub）。"""
    return os.path.join(key_dir(), name)


def pubkey(name="id_tesla"):
    """公钥一行（ssh-ed25519 AAAA…）。"""
    ensure()
    with open(path(name + ".pub"), encoding="ascii") as f:
        return f.read().strip()


def privkey(name="id_rev"):
    """私钥全文（OpenSSH 格式）。"""
    ensure()
    with open(path(name), encoding="ascii") as f:
        return f.read().strip()


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true",
                    help="输出 JSON（供 C# / 其它脚本替换 fixip / ssh_agent 模板里的占位符）")
    a = ap.parse_args()
    d = ensure()
    if a.json:
        print(json.dumps({"dir": d, "id_tesla": path("id_tesla"),
                          "id_tesla_pub": pubkey("id_tesla"),
                          "id_rev_priv": privkey("id_rev")}))
    else:
        print(d)


if __name__ == "__main__":
    main()
