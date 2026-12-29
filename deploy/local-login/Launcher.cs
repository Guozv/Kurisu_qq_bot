using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text.RegularExpressions;
using System.Windows.Forms;
using Microsoft.Win32;

internal static class Launcher {
    const string Key = @"Software\Classes\kurisu-auth";
    const string Title = "Kurisu 本机登录";
    static string Exe { get { return Assembly.GetExecutingAssembly().Location; } }
    static string Invocation { get { return "\"" + Exe + "\" \"%1\""; } }

    static bool Installed() {
        using (var k = Registry.CurrentUser.OpenSubKey(Key + @"\shell\open\command"))
            return k != null && (string)k.GetValue(null) == Invocation;
    }

    static void Register(bool remove) {
        using (var existing = Registry.CurrentUser.OpenSubKey(Key)) {
            if (existing != null && !Installed()) throw new InvalidOperationException();
        }
        if (remove) {
            Registry.CurrentUser.DeleteSubKeyTree(Key, false);
            return;
        }
        using (var k = Registry.CurrentUser.CreateSubKey(Key)) {
            k.SetValue(null, "URL:Kurisu account connection");
            k.SetValue("URL Protocol", "");
            using (var cmd = k.CreateSubKey(@"shell\open\command")) cmd.SetValue(null, Invocation);
        }
        if (!Installed()) throw new InvalidOperationException();
    }

    static void Notice(string s) { MessageBox.Show(s, Title); }
    static bool Confirm(string s) {
        return MessageBox.Show(s, Title, MessageBoxButtons.OKCancel, MessageBoxIcon.Information) == DialogResult.OK;
    }

    static int Run(string link, bool quiet) {
        bool check = link == "--doctor";
        var m = Regex.Match(link, @"\Akurisu-auth://connect/(gmail|chatgpt|pixiv)/([0-9a-f]{48})/?\z");
        if (!check && !m.Success) return 2;
        string provider = m.Groups[1].Value;
        string address = File.ReadAllText(Path.Combine(Path.GetDirectoryName(Exe),"destination.txt")).Trim();
        if (!check && !Confirm("正在为 " + address + " 连接 " + provider +
                "。仅在你刚刚从 Kurisu 账号中心发起此操作时继续。")) return 1;
        var start = new ProcessStartInfo(Path.Combine(Environment.SystemDirectory,"wsl.exe"),
            "--distribution @@DISTRO@@ --user @@USER@@ --exec /usr/bin/python3 -IB @@CLIENT@@ " + link);
        start.UseShellExecute = false;
        start.RedirectStandardInput = true;
        start.RedirectStandardOutput = true;
        start.CreateNoWindow = true;
        using (var p = Process.Start(start)) {
            try {
                string mode = p.StandardOutput.ReadLine();
                if (mode == "OPEN" && !check && provider != "pixiv") {
                    string origin = provider=="gmail" ? "http://localhost:18080" : "http://127.0.0.1:16456";
                    Process.Start(new ProcessStartInfo(origin+"/start/"+m.Groups[2].Value) {UseShellExecute=true});
                } else if (mode == "PIXIV" && provider=="pixiv") {
                    string edge = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86),
                                               @"Microsoft\Edge\Application\msedge.exe");
                    if (File.Exists(edge)) {
                        string profile=Path.Combine(Path.GetDirectoryName(Exe),"Pixiv");
                        Process.Start(new ProcessStartInfo(edge, "--user-data-dir=\"" + profile +
                            "\" --no-first-run https://accounts.pixiv.net/login") {UseShellExecute=false});
                    } else {
                        Notice("请在专用浏览器中登录 Pixiv。已有导出文件可直接继续。");
                    }
                    if (!Confirm("请在独立窗口登录 Pixiv，手动导出仅含 Pixiv 的 Netscape 格式文件。点确定后选择文件。" +
                                 "\n只发送指定站点的必要登录数据，验证通过后替换现有连接。")) return 1;
                    using (var file = new OpenFileDialog()) {
                        file.Title = "选择你导出的 Pixiv 登录文件";
                        file.Filter = "Netscape Cookie 文件|*.txt;*.cookies";
                        if (file.ShowDialog() != DialogResult.OK) return 1;
                        var info = new FileInfo(file.FileName);
                        if (info.Length > 262144 || info.Length == 0) throw new InvalidDataException();
                        p.StandardInput.WriteLine(Convert.ToBase64String(File.ReadAllBytes(info.FullName)));
                        p.StandardInput.Flush();
                    }
                } else if (!check) throw new InvalidDataException();
                if (!check) mode = p.StandardOutput.ReadLine();
                if (mode != "DONE" || !p.WaitForExit(6000) || p.ExitCode!=0) throw new InvalidDataException();
                if (!quiet) Notice(check ? "已连接到服务器，助手可用。" : "授权已验证，请返回 Kurisu 账号中心。");
                return 0;
            } finally {
                p.StandardInput.Close();
                if (!p.WaitForExit(500)) p.Kill();
            }
        }
    }

    [STAThread]
    public static int Main(string[] args) {
        Application.EnableVisualStyles();
        if (args.Length != 1) return 2;
        try {
            if (args[0]=="--register" || args[0]=="--unregister") {
                Register(args[0]=="--unregister"); return 0;
            }
            if (args[0]=="--registered") return Installed()?0:1;
            if (args[0]=="--self-test") return Run("--doctor",true);
            return Run(args[0],false);
        } catch {
            if (!args[0].StartsWith("--") || args[0]=="--doctor")
                Notice("未能完成连接。请检查 SSH、端口和账号中心状态。过期或已使用的请求需重新发起。");
            return 1;
        }
    }
}
