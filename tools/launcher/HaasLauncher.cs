// Haas 字幕工坊单文件启动壳：首次运行把轻量 GUI 运行时解压到本地缓存，后续启动直接复用；
// 20MB 的 VAD 运行时压缩包（tar.xz）只嵌入外壳，首次用到 VAD 时由内层 Python 流式解压并缓存。
using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;

[assembly: AssemblyTitle("Haas Subtitle Studio")]
[assembly: AssemblyDescription("Haas-ja-v1.5 local Japanese subtitle / lyrics generator")]
[assembly: AssemblyProduct("Haas Subtitle Studio")]
[assembly: AssemblyCompany("Haas Subtitle Studio")]
[assembly: AssemblyCopyright("Copyright © 2026")]
[assembly: AssemblyVersion("1.0.0.0")]
[assembly: AssemblyFileVersion("1.0.0.0")]

static class HaasLauncher
{
    const int FooterSize = 40;
    static readonly byte[] Magic = Encoding.ASCII.GetBytes("HAASTF01");
    const string InnerExeName = "HaasSubtitleStudio.exe";

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int MessageBoxW(IntPtr hWnd, string text, string caption, uint type);

    sealed class SegmentStream : Stream
    {
        readonly FileStream _fs;
        readonly long _start, _length;
        long _pos;
        public SegmentStream(FileStream fs, long start, long length)
        {
            _fs = fs; _start = start; _length = length; _pos = 0;
        }
        public override bool CanRead { get { return true; } }
        public override bool CanSeek { get { return true; } }
        public override bool CanWrite { get { return false; } }
        public override long Length { get { return _length; } }
        public override long Position
        {
            get { return _pos; }
            set { _pos = Math.Max(0, Math.Min(_length, value)); }
        }
        public override int Read(byte[] buffer, int offset, int count)
        {
            if (_pos >= _length) return 0;
            _fs.Position = _start + _pos;
            int n = _fs.Read(buffer, offset, (int)Math.Min(count, _length - _pos));
            _pos += n;
            return n;
        }
        public override long Seek(long offset, SeekOrigin origin)
        {
            long p = origin == SeekOrigin.Begin ? offset : (origin == SeekOrigin.Current ? _pos + offset : _length + offset);
            _pos = Math.Max(0, Math.Min(_length, p));
            return _pos;
        }
        public override void Flush() { }
        public override void SetLength(long value) { throw new NotSupportedException(); }
        public override void Write(byte[] buffer, int offset, int count) { throw new NotSupportedException(); }
        protected override void Dispose(bool disposing)
        {
            if (disposing) _fs.Dispose();
            base.Dispose(disposing);
        }
    }

    struct PayloadInfo
    {
        public string ExePath, Version, AppDir, VadDir;
        public long AppStart, AppLen, VadStart, VadLen, FileLen;
    }

    static PayloadInfo ReadPayload()
    {
        string exe = Assembly.GetExecutingAssembly().Location;
        var info = new PayloadInfo();
        info.ExePath = exe;
        using (var fs = new FileStream(exe, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
        {
            long len = fs.Length;
            if (len < FooterSize) throw new InvalidDataException("启动壳缺少运行时载荷");
            fs.Seek(len - FooterSize, SeekOrigin.Begin);
            byte[] footer = new byte[FooterSize];
            int got = 0;
            while (got < FooterSize)
            {
                int n = fs.Read(footer, got, FooterSize - got);
                if (n <= 0) throw new EndOfStreamException();
                got += n;
            }
            for (int i = 0; i < Magic.Length; i++)
                if (footer[i] != Magic[i]) throw new InvalidDataException("运行时载荷标识无效");
            info.Version = Encoding.ASCII.GetString(footer, 8, 16).Trim('\0');
            info.AppLen = (long)BitConverter.ToUInt64(footer, 24);
            info.VadLen = (long)BitConverter.ToUInt64(footer, 32);
            info.FileLen = len;
            info.AppStart = len - FooterSize - info.AppLen - info.VadLen;
            info.VadStart = info.AppStart + info.AppLen;
            if (info.AppStart < 0 || info.Version.Length == 0)
                throw new InvalidDataException("运行时载荷长度无效");
            string root = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                                       "HaasSubtitleStudio", "runtime");
            info.AppDir = Path.Combine(root, "app-" + info.Version);
            info.VadDir = Path.Combine(root, "vad-" + info.Version);
        }
        return info;
    }

    static void ExtractZip(FileStream self, long start, long length, string destDir)
    {
        string tmp = destDir + ".tmp-" + Process.GetCurrentProcess().Id;
        if (Directory.Exists(tmp)) Directory.Delete(tmp, true);
        Directory.CreateDirectory(tmp);
        string fullTmp = Path.GetFullPath(tmp);
        using (var sub = new SegmentStream(self, start, length))
        using (var zip = new ZipArchive(sub, ZipArchiveMode.Read, false, Encoding.UTF8))
        {
            foreach (var entry in zip.Entries)
            {
                string rel = entry.FullName.Replace('/', Path.DirectorySeparatorChar);
                if (string.IsNullOrEmpty(rel)) continue;
                string full = Path.GetFullPath(Path.Combine(tmp, rel));
                if (!full.StartsWith(fullTmp, StringComparison.OrdinalIgnoreCase)) continue;
                if (entry.FullName.EndsWith("/")) { Directory.CreateDirectory(full); continue; }
                string parent = Path.GetDirectoryName(full);
                if (!string.IsNullOrEmpty(parent)) Directory.CreateDirectory(parent);
                using (var src = entry.Open())
                using (var dst = new FileStream(full, FileMode.Create, FileAccess.Write, FileShare.None))
                    src.CopyTo(dst);
            }
        }
        File.WriteAllText(Path.Combine(tmp, ".complete"), "ok");
        if (Directory.Exists(destDir)) Directory.Delete(destDir, true);
        try { Directory.Move(tmp, destDir); }
        catch { Directory.Delete(tmp, true); throw; }
    }

    static void EnsureApp(PayloadInfo info)
    {
        string inner = Path.Combine(info.AppDir, InnerExeName);
        if (File.Exists(Path.Combine(info.AppDir, ".complete")) && File.Exists(inner)) return;
        using (var self = new FileStream(info.ExePath, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
            ExtractZip(self, info.AppStart, info.AppLen, info.AppDir);
    }

    static string QuoteArg(string s)
    {
        if (s.Length > 0 && s.IndexOfAny(new[] { ' ', '\t', '"', '\\' }) < 0) return s;
        var sb = new StringBuilder("\"");
        int bs = 0;
        foreach (char c in s)
        {
            if (c == '\\') { bs++; continue; }
            if (c == '"')
            {
                sb.Append('\\', bs * 2 + 1); sb.Append('"'); bs = 0; continue;
            }
            sb.Append('\\', bs); bs = 0; sb.Append(c);
        }
        sb.Append('\\', bs * 2); sb.Append('"');
        return sb.ToString();
    }

    static string JoinArgs(string[] args)
    {
        if (args == null || args.Length == 0) return "";
        for (int i = 0; i < args.Length; i++) args[i] = QuoteArg(args[i]);
        return string.Join(" ", args);
    }

    static void Main(string[] args)
    {
        try
        {
            var info = ReadPayload();
            EnsureApp(info);
            string resDir = Path.GetDirectoryName(info.ExePath);
            string innerExe = Path.Combine(info.AppDir, InnerExeName);
            bool cli = args.Length > 0 && args[0] == "--cli";
            var psi = new ProcessStartInfo(innerExe, JoinArgs(args));
            psi.UseShellExecute = false;
            psi.WorkingDirectory = resDir;
            psi.EnvironmentVariables["HAAS_RESOURCE_DIR"] = resDir;
            psi.EnvironmentVariables["HAAS_LAUNCHER_EXE"] = info.ExePath;
            psi.EnvironmentVariables["HAAS_VAD_RUNTIME_DIR"] = info.VadDir;
            psi.EnvironmentVariables["HAAS_VAD_BLOB_OFFSET"] = info.VadStart.ToString(CultureInfo.InvariantCulture);
            psi.EnvironmentVariables["HAAS_VAD_BLOB_LEN"] = info.VadLen.ToString(CultureInfo.InvariantCulture);
            var proc = Process.Start(psi);
            if (cli && proc != null)
            {
                proc.WaitForExit();
                Environment.ExitCode = proc.ExitCode;
            }
        }
        catch (Exception ex)
        {
            try
            {
                string log = Path.Combine(Path.GetTempPath(), "haas_launcher_error.log");
                File.WriteAllText(log, DateTime.Now.ToString("s") + " " + ex.ToString(), Encoding.UTF8);
            }
            catch { }
            bool zh = CultureInfo.CurrentUICulture.TwoLetterISOLanguageName == "zh";
            MessageBoxW(IntPtr.Zero,
                        (zh ? "启动失败：\n" : "Failed to start:\n") + ex.Message +
                        (zh ? "\n\n日志：%TEMP%\\haas_launcher_error.log" : "\n\nLog: %TEMP%\\haas_launcher_error.log"),
                        "Haas Subtitle Studio", 0x10);
            Environment.ExitCode = 1;
        }
    }
}