"""测试套件离线护栏。

所有单测都必须在没有车机的情况下跑通。可一旦 tunnel 真的连上了车机（本机 2200 有监听，
如桌面 App / 手工 ssh -L 开着），任何漏了 mock 的 `mcu_mod.ssh_ok`（car_patch / eap_mod /
sr_enhance 的 ssh_ok 都转发到它）或 `car_config.ssh_run` 就会真的打到车机上 ——
改字节、重启服务、删副本。本模块把这两个最底层的 ssh 入口换成「隧道不通」的返回值，
复现离线环境，让这类泄漏既不碰车、又能保持单测结果一致。

需要跑真实车机（例如手工 e2e 验证脚本）时，可设环境变量 TRS_ALLOW_REAL_SSH=1 放行。
"""
import os

import mcu_mod

if not os.environ.get("TRS_ALLOW_REAL_SSH"):
    def _no_tunnel(cmd, timeout=90):
        return 255, "", "offline-test-guard: 测试套件不连真车（mock 掉 ssh_ok 再测）"

    mcu_mod.ssh = _no_tunnel

    try:
        import car_config

        car_config.ssh_run = _no_tunnel
    except Exception:
        pass
