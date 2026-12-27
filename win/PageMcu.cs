using System;
using System.Collections.Generic;
using System.Drawing;
using System.Text.Json;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace TeslaRootSSH;

internal static class PageMcu
{
    public static Control Build()
    {
        var root = new Panel { Dock = DockStyle.Fill, BackColor = Ui.Bg, AutoScroll = true };
        int y = 16;
        void Add(Control c) => root.Controls.Add(c);

        var h1 = Ui.H1("远程哨兵录像回放"); h1.Location = new Point(20, y); Add(h1); y += 36;
        var sub = Ui.Sub1("让中国区车机在官方 Tesla App 里显示「行车记录仪查看器」。原理：QtCarServer 里 "
                        + "hasMobileDashcamViewer / mobileDashcamViewerEnabled 硬编码「CN → false」，"
                        + "patch 三处字节并绕过 xpin 与 dashcam-server 标志文件。");
        sub.Location = new Point(20, y); Add(sub); y += 28;
        var sub2 = Ui.Sub1("前置：① 页已完成 U 盘 Root，SSH 隧道（:2200）连通。");
        sub2.Location = new Point(20, y); Add(sub2); y += 26;

        // 状态芯片
        var chipXpin = Chip("xpin 已关", false); chipXpin.Location = new Point(20, y); Add(chipXpin);
        var chipBin = Chip("补丁文件在", false); chipBin.Location = new Point(130, y); Add(chipBin);
        var chipMount = Chip("已 bind-mount", false); chipMount.Location = new Point(240, y); Add(chipMount);
        var chipFlag = Chip("标志文件", false); chipFlag.Location = new Point(370, y); Add(chipFlag);
        y += 42;

        // 操作按钮
        var bStatus = Ui.Btn("读取现状", 100); bStatus.Location = new Point(20, y); Add(bStatus);
        var bApply = Ui.Primary("一键启用", 100); bApply.Location = new Point(128, y); Add(bApply);
        var bRevert = Ui.Btn("回滚", 80); bRevert.Location = new Point(236, y); Add(bRevert);
        var bLocate = Ui.Btn("定位偏移（换固件后用）", 190); bLocate.Location = new Point(324, y); Add(bLocate);
        var spin = new Label
        {
            Text = "", AutoSize = true, ForeColor = Ui.Accent,
            Location = new Point(524, y + 8)
        };
        Add(spin);
        y += 42;

        var locateBox = new TextBox
        {
            Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Vertical,
            Location = new Point(20, y), Width = 1044, Height = 92, Visible = false,
            BackColor = Color.FromArgb(20, 20, 22), ForeColor = Color.Gainsboro,
            Font = new Font("Consolas", 9F), WordWrap = false
        };
        Add(locateBox);

        var output = new TextBox
        {
            Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Both,
            Location = new Point(20, y + 100), Width = 1044, Height = 300,
            BackColor = Color.FromArgb(20, 20, 22), ForeColor = Color.Gainsboro,
            Font = new Font("Consolas", 9F), WordWrap = false,
            Text = "点「读取现状」查看车机当前补丁 / xpin / 标志文件状态"
        };
        Add(output);
        y += 410;

        var note = Ui.Sub1("注意：xpin、bind-mount、标志文件在车机重启后失效，重启后需重跑「一键启用」；"
                         + "固件升级会覆盖 QtCarServer，补丁偏移可能变化，请先「定位偏移」核对。"
                         + "实时画面（Live Camera）另有 App 端地区判断，本页不覆盖。");
        note.Location = new Point(20, y); Add(note);
        note.MaximumSize = new Size(1040, 0);

        void SetBusy(bool b)
        {
            bStatus.Enabled = !b; bApply.Enabled = !b; bRevert.Enabled = !b; bLocate.Enabled = !b;
            spin.Text = b ? "执行中…" : "";
        }

        void Show(string t)
        {
            output.Text = t.Replace("\r\n", "\n").Replace("\n", "\r\n");
        }

        // 把 mcu_mod.py 的 JSON 转成可读文本（与 macOS 的 Backend.mcuFriendly 对齐）
        static string Friendly(string raw)
        {
            int i = raw.IndexOf('{');
            if (i < 0) return raw.Length > 400 ? raw.Substring(raw.Length - 400) : raw;
            try
            {
                using var doc = JsonDocument.Parse(raw.Substring(i));
                var r = doc.RootElement;
                var sb = new System.Text.StringBuilder();
                if (r.TryGetProperty("msg", out var m) && m.ValueKind == JsonValueKind.String)
                    sb.Append(m.GetString());
                if (r.TryGetProperty("steps", out var steps) && steps.ValueKind == JsonValueKind.Array)
                {
                    foreach (var st in steps.EnumerateArray())
                    {
                        bool ok = st.TryGetProperty("ok", out var okv)
                                  && okv.ValueKind == JsonValueKind.True;
                        string name = st.TryGetProperty("step", out var sn) ? sn.GetString() ?? "" : "";
                        string det = st.TryGetProperty("detail", out var sd) ? sd.GetString() ?? "" : "";
                        sb.Append('\n').Append(ok ? "✅ " : "❌ ").Append(name);
                        if (det != "") sb.Append("  — ").Append(det);
                    }
                }
                if (r.TryGetProperty("checks", out var checks) && checks.ValueKind == JsonValueKind.Array)
                {
                    foreach (var c in checks.EnumerateArray())
                    {
                        bool ok = c.TryGetProperty("ok", out var okv)
                                  && okv.ValueKind == JsonValueKind.True;
                        sb.Append('\n').Append(ok ? "✅ " : "❌ ").Append("补丁#");
                        sb.Append(c.TryGetProperty("id", out var id) ? id.GetInt32() : 0);
                        sb.Append(" 期望 ").Append(c.TryGetProperty("expect", out var ex) ? ex.GetString() : "");
                        sb.Append(" 实得 ").Append(c.TryGetProperty("got", out var gt) ? gt.GetString() : "");
                    }
                }
                if (r.TryGetProperty("missing", out var miss) && miss.ValueKind == JsonValueKind.Array)
                {
                    var items = new List<string>();
                    foreach (var x in miss.EnumerateArray()) items.Add(x.GetString() ?? "");
                    if (items.Count > 0) sb.Append("\n⚠️ ").Append(string.Join("；", items));
                }
                var s = sb.ToString();
                return s == "" ? "（未返回内容）" : s;
            }
            catch { return raw.Length > 400 ? raw.Substring(raw.Length - 400) : raw; }
        }

        void UpdateChips(string raw)
        {
            int i = raw.IndexOf('{');
            if (i < 0) return;
            try
            {
                using var doc = JsonDocument.Parse(raw.Substring(i));
                var r = doc.RootElement;
                if (!r.TryGetProperty("flags", out var f) || f.ValueKind != JsonValueKind.Object) return;
                bool Get(string k) => f.TryGetProperty(k, out var v) && v.ValueKind == JsonValueKind.True;
                ChipSet(chipXpin, "xpin 已关", Get("xpin_off"));
                ChipSet(chipBin, "补丁文件在", Get("patched_bin"));
                ChipSet(chipMount, "已 bind-mount", Get("bind_mounted"));
                ChipSet(chipFlag, "标志文件", Get("flag_file"));
            }
            catch { }
        }

        async void Run(string arg, string busyText)
        {
            SetBusy(true);
            Show(busyText);
            var (rc, o) = await Task.Run(() => Backend.RunPython("mcu_mod.py", arg));
            if (rc != 0 && o.Length > 0 && !o.Contains("{")) Show(o);
            else Show(Friendly(o));
            if (arg == "--status") UpdateChips(o);
            SetBusy(false);
        }

        bStatus.Click += (s, e) => Run("--status", "正在读取车机状态…");
        bApply.Click += (s, e) => Run("--apply", "正在打补丁并重启 QtCarServer，约 30 秒…");
        bRevert.Click += (s, e) =>
        {
            if (MessageBox.Show("确认回滚？将卸载 bind-mount、删除补丁与标志文件、恢复 xpin 并重启用原版。",
                    "回滚确认", MessageBoxButtons.OKCancel, MessageBoxIcon.Warning) != DialogResult.OK) return;
            Run("--revert", "正在回滚…");
        };

        bLocate.Click += async (s, e) =>
        {
            SetBusy(true);
            locateBox.Visible = true;
            locateBox.Text = "正在从车机拉取 QtCarServer 并定位偏移…";
            var (rc, o) = await Task.Run(() => Backend.RunPython("mcu_mod.py", "--locate"));
            locateBox.Text = LocateText(o);
            SetBusy(false);
        };

        return root;
    }

    private static string LocateText(string raw)
    {
        int i = raw.IndexOf('{');
        if (i < 0) return raw;
        try
        {
            using var doc = JsonDocument.Parse(raw.Substring(i));
            var r = doc.RootElement;
            bool ok = r.TryGetProperty("ok", out var okv) && okv.ValueKind == JsonValueKind.True;
            if (!ok)
                return "定位失败：" + (r.TryGetProperty("msg", out var m) ? m.GetString() : "未知原因");
            var sb = new System.Text.StringBuilder();
            sb.Append("来源：").Append(r.TryGetProperty("source", out var src) ? src.GetString() : "?");
            if (r.TryGetProperty("note", out var nt) && nt.ValueKind == JsonValueKind.String
                && !string.IsNullOrEmpty(nt.GetString()))
                sb.Append("（").Append(nt.GetString()).Append("）");
            if (r.TryGetProperty("patches", out var ps) && ps.ValueKind == JsonValueKind.Array)
            {
                foreach (var p in ps.EnumerateArray())
                {
                    sb.Append("\r\n#").Append(p.TryGetProperty("id", out var id) ? id.GetInt32() : 0);
                    sb.Append(' ').Append(p.TryGetProperty("what", out var w) ? w.GetString() : "");
                    sb.AppendFormat("  偏移 0x{0:X}  {1} → {2}",
                        p.TryGetProperty("offset", out var off) ? off.GetInt32() : 0,
                        p.TryGetProperty("old", out var od) ? od.GetString() : "",
                        p.TryGetProperty("new", out var nw) ? nw.GetString() : "");
                }
            }
            return sb.ToString();
        }
        catch { return raw; }
    }

    private static Label Chip(string text, bool on)
    {
        var l = new Label
        {
            AutoSize = true, Font = new Font("Microsoft YaHei UI", 9F),
            Padding = new Padding(6, 3, 6, 3)
        };
        l.Text = text;
        Style(l, on);
        l.Tag = text;
        return l;
    }

    private static void Style(Label l, bool on)
    {
        l.ForeColor = on ? Ui.Accent : Ui.Sub;
        l.BackColor = on ? Color.FromArgb(34, 60, 46) : Color.FromArgb(44, 45, 49);
    }

    private static void ChipSet(Label l, string text, bool on)
    {
        l.Text = (on ? "● " : "○ ") + text;
        Style(l, on);
    }
}
