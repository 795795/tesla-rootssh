using System;
using System.IO;
using System.Text;

namespace TeslaRootSSH;

// 生成车机侧用的 fixip.sh：把 fixip.template.sh 里的 __PC_IPS__ / __PC_MAC__
// 换成选定网卡的 IP / MAC。Windows 版此前漏了这一步（macOS 由 make_fixip.py 做），
// 导致 agent_server.py 读不到 fixip.sh → 车机 GET /fixip.sh 404，隧道建立不起来。
public static class Fixip
{
    public static string TemplatePath => Path.Combine(Backend.ScriptsDir, "fixip.template.sh");
    // 输出到运行期目录（agent_server.py 也从那里读，见 sshkey.run_dir）
    public static string OutputPath => Path.Combine(Backend.RunDir, "fixip.sh");

    public static bool Ensure(string ips, string mac, out string err)
    {
        err = "";
        try
        {
            if (!File.Exists(TemplatePath)) { err = "缺少模板 " + TemplatePath; return false; }
            if (string.IsNullOrWhiteSpace(ips)) ips = ServiceMgr.LocalIps();
            if (string.IsNullOrWhiteSpace(ips)) { err = "没有可用的局域网 IP（检查电脑网络连接）"; return false; }

            var tpl = File.ReadAllText(TemplatePath, Encoding.UTF8);

            // 密钥不再随仓库 / 发布物分发：本机首次运行时生成（sshkey.py），只把公钥和
            // id_rev 私钥渲染进下发的 fixip.sh。
            var (krc, ko) = Backend.RunPython("sshkey.py", "--json", 60000);
            if (krc != 0) { err = "生成 ssh 密钥失败：" + ko.Trim(); return false; }
            string pub, revPriv;
            try
            {
                using var doc = System.Text.Json.JsonDocument.Parse(ko);
                pub = doc.RootElement.GetProperty("id_tesla_pub").GetString() ?? "";
                revPriv = doc.RootElement.GetProperty("id_rev_priv").GetString() ?? "";
            }
            catch (Exception ex) { err = "解析 sshkey.py 输出失败：" + ex.Message; return false; }
            if (pub.Length == 0 || revPriv.Length == 0) { err = "sshkey.py 返回空密钥"; return false; }

            var txt = tpl.Replace("__PC_IPS__", ips).Replace("__PC_MAC__", mac ?? "")
                        .Replace("__AUTHORIZED_KEY__", pub).Replace("__ID_REV_PRIV__", revPriv);
            // 车机 /bin/sh 不吃 CRLF：统一成 LF；不写 BOM（带 BOM 的 #!/bin/sh 会报 not found）
            txt = txt.Replace("\r\n", "\n").Replace("\r", "\n");
            File.WriteAllText(OutputPath, txt, new UTF8Encoding(false));
            return true;
        }
        catch (Exception ex) { err = ex.Message; return false; }
    }
}
