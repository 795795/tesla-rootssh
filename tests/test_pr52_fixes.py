#!/usr/bin/env python3
"""PR #52 回归 + macOS 写盘提权链路（v1.1.15 改为 Terminal + sudo）。

重点：
- macOS「LVM 盘检查」要走管理员提权（现在走 Backend.runViaTerminal），私钥路径要加引号。
- 不允许再出现 AppleScript 的 `with administrator privileges`：那条 root 会话被 tccd 判
  「无图形访问」拒绝 FDA，euid=0 写 /dev/rdiskN 照样 EPERM。
"""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SWIFT = os.path.join(ROOT, "mac", "app", "RootSSH", "main.swift")
DISKW = os.path.join(ROOT, "mac", "app", "RootSSH", "DiskWriter.swift")


def _src():
    with open(SWIFT, encoding="utf-8") as f:
        return f.read()


def _disk():
    with open(DISKW, encoding="utf-8") as f:
        return f.read()


def _code_only(sw):
    """去掉整行 // 注释后的代码（注释里解释病因可以留着）。"""
    return "\n".join(l for l in sw.splitlines() if not l.lstrip().startswith("//"))


class TestPr52MacOsFixes(unittest.TestCase):
    def test_inspect_lvm_uses_admin_privileges(self):
        sw = _src()
        s = sw.index("func inspectLVM()")
        block = sw[s:sw.index("// MARK: Root SSH", s)]
        # 必须经管理员提权（Terminal + sudo），不能裸跑
        self.assertIn("runViaTerminal", block)
        self.assertIn("sudo ", block)
        self.assertIn("--inspect", block)
        # sudo env K=V python（env 跟在 sudo 后面，env_reset 才不会把 PYTHONPATH 抹掉）
        self.assertIn("sudo \\(Backend.envPrefix) \\(Paths.python)", block)
        # envPrefix 本身要带 PYTHONPATH 与 PYTHONDONTWRITEBYTECODE（后者防 root 写 __pycache__ 破封条）
        self.assertIn("env PYTHONPATH=", sw)
        self.assertIn("PYTHONDONTWRITEBYTECODE=1", sw)

    def test_no_applescript_admin_privileges_anywhere(self):
        """`with administrator privileges` 起的 root 会话被 TCC 判为无图形访问 → 全部改道。"""
        code = _code_only(_src())
        self.assertNotIn("do shell script", code)
        # 解释病因的提示文案里可以提到它，但不能出现在 osascript 命令串里
        self.assertNotIn('"do shell script', code)

    def test_terminal_runner_exists_and_quotes(self):
        sw = _src()
        self.assertIn("static func runViaTerminal(", sw)
        self.assertIn('tell application \\"Terminal\\"', sw)
        self.assertIn("do script \\(osaq(script))", sw)
        self.assertIn("__RC__", sw)

    def test_every_disk_write_entry_goes_through_terminal(self):
        """写盘/查盘/恢复 5 个入口（createUSB / inspectDisk / restoreDisk /
        createLVMUSB / inspectLVM）都必须走 Terminal + sudo。"""
        sw = _src()
        for fn in ("createUSB", "inspectDisk", "restoreDisk", "createLVMUSB", "inspectLVM"):
            s = sw.index("func %s(" % fn)
            # 找下一个顶层 func / MARK 作为 block 边界
            cands = [i for i in (sw.find("\n    func ", s + 10), sw.find("\n    // MARK:", s + 10),
                                 sw.find("\n}", s)) if i > 0]
            block = sw[s:min(cands)]
            self.assertIn("runViaTerminal", block, fn)
            self.assertIn("sudo ", block, fn)

    def test_open_root_ssh_quotes_key_path(self):
        sw = _src()
        s = sw.index("func openRootSSH()")
        block = sw[s:sw.index("// MARK: 日志", s)]
        self.assertIn('ssh -i \\(Backend.q(Paths.sshKey)) -p 2200', block)
        self.assertNotIn('ssh -i \\(Paths.sshKey) ', block)

    def test_perm_hint_points_to_terminal_fda(self):
        sw = _src()
        self.assertIn("static func permHint(", sw)
        self.assertIn("终端", sw)
        self.assertIn("完全磁盘访问", sw)
        # DiskWriter 里的 EPERM 文案也要指向终端而不是 RootSSH.app
        dw = _disk()
        self.assertNotIn("勾选 RootSSH.app 后彻底退出重开", dw)
        self.assertIn("终端", dw)

    def test_terminal_runner_traps_close_and_keeps_rc(self):
        """关掉终端窗口 / Ctrl-C 也要有 __RC__ 收尾（trap HUP TERM INT → __RC__ 130），
        否则 Swift 侧轮询会一直等到超时、界面卡在 busy。"""
        sw = _src()
        self.assertIn("trap \\\"printf", sw)
        self.assertIn("HUP TERM INT", sw)
        self.assertIn("__RC__ 130", sw)

    def test_terminal_command_uses_sudo_with_quoted_paths(self):
        """sudo 后面必须带引号后的可执行路径（含空格路径 unquoted 会被拆开）。"""
        sw = _src()
        for pat in ('sudo \\(Backend.q(exe)) --write-tail', 'sudo \\(Backend.q(exe)) --write-lvm'):
            self.assertIn(pat, sw)

    def test_disk_base_path_keeps_dev_prefix(self):
        """`/dev/rdiskN` → `/dev/diskN` 的替换不能把 `/dev/` 吃掉。
        以前写成 with: "disk"，base 变成 `disk16`：第二条 open 路径和
        diskutil unmountDisk 的参数都是裸名（unmount 失败 → 卷还挂着 → 写盘 EBUSY/EPERM）。"""
        dw = _disk()
        self.assertNotIn('replacingOccurrences(of: "/dev/rdisk", with: "disk")', dw)
        self.assertEqual(dw.count('replacingOccurrences(of: "/dev/rdisk", with: "/dev/disk")'), 4)
        self.assertIn('p.arguments = ["unmountDisk", "force", base]', dw)

    def test_sudo_env_prefix_survives_env_reset(self):
        """sudo 会丢环境变量（env_reset）：PYTHONPATH / PYTHONDONTWRITEBYTECODE 要跟在 sudo 后面的
        `env K=V` 上；否则 root 的 python 既 import 不到 _vendor，又会在 App 包里写 __pycache__ 破封条。"""
        sw = _src()
        self.assertIn('env PYTHONPATH=', sw)
        self.assertIn("PYTHONDONTWRITEBYTECODE=1", sw)
        # inspect / restore / lvm inspect 都是 sudo → env → python 的顺序
        for line in sw.splitlines():
            if "sudo " in line and "Paths.python" in line and ("make_usb.py" in line or "lvm_usb.py" in line):
                self.assertIn("sudo \\(Backend.envPrefix)", line)
                self.assertNotIn("sudo \\(Paths.python)", line)

    def test_sudo_home_falls_back_to_real_user(self):
        """sudo 后 HOME=/var/root：appdata_dir / backupDir 要按 SUDO_UID 的真实家目录取，
        否则备份落到 root 家目录、GUI 的「恢复原扇区」找不到。"""
        import sys
        mac = os.path.join(ROOT, "mac")
        if mac not in sys.path:
            sys.path.insert(0, mac)
        import sshkey
        from unittest import mock
        import pwd
        home = pwd.getpwuid(os.getuid()).pw_dir
        with mock.patch.dict(os.environ, {"HOME": "/var/root", "SUDO_UID": str(os.getuid())}), \
                mock.patch.object(os, "geteuid", return_value=0):
            self.assertEqual(sshkey.appdata_dir(),
                             os.path.join(home, "Library", "Application Support", "TeslaRootSSH"))
        dw = _disk()
        self.assertIn('environment["SUDO_UID"]', dw)
        self.assertIn("getpwuid(uid)", dw)


if __name__ == "__main__":
    unittest.main()
