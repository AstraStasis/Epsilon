// Epsilon Architecture Upgrade — Native C#/.NET Windows Capability Host (Protocol v1)
//
// Listens on Windows Named Pipe `epsilon-winhost` (\\.\pipe\epsilon-winhost) with a versioned
// JSON-lines RPC protocol so Python never has to fight WinRT/COM/UIA threading locks directly.
//
// Build locally (optional):
//   dotnet build winhost -c Release
//
// Enable in epsilon.json:
//   "win_host_enabled": true

using System.Diagnostics;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;

namespace EpsilonWinHost;

internal static class NativeWin32
{
    internal delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")]
    internal static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    internal static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);

    [DllImport("user32.dll")]
    internal static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

    [DllImport("user32.dll")]
    internal static extern bool IsWindowVisible(IntPtr hWnd);

    [DllImport("user32.dll")]
    internal static extern bool IsIconic(IntPtr hWnd);

    [DllImport("user32.dll")]
    internal static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

    [DllImport("user32.dll")]
    internal static extern bool SetForegroundWindow(IntPtr hWnd);

    [DllImport("user32.dll")]
    internal static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

    internal static Dictionary<string, object> DescribeWindow(IntPtr hwnd)
    {
        if (hwnd == IntPtr.Zero) return new Dictionary<string, object>();
        var sb = new StringBuilder(256);
        GetWindowText(hwnd, sb, sb.Capacity);
        GetWindowThreadProcessId(hwnd, out uint pid);
        string app = "";
        try { app = Process.GetProcessById((int)pid).ProcessName; } catch { }
        return new Dictionary<string, object>
        {
            ["hwnd"] = hwnd.ToInt64(),
            ["pid"] = pid,
            ["app"] = app,
            ["title"] = sb.ToString(),
            ["minimized"] = IsIconic(hwnd),
        };
    }

    internal static List<Dictionary<string, object>> ListWindows()
    {
        var list = new List<Dictionary<string, object>>();
        EnumWindows((hwnd, _) =>
        {
            if (!IsWindowVisible(hwnd)) return true;
            var info = DescribeWindow(hwnd);
            if (!string.IsNullOrWhiteSpace(info["title"]?.ToString()))
                list.Add(info);
            return list.Count < 40;
        }, IntPtr.Zero);
        return list;
    }
}

internal static class Program
{
    private const int ProtocolVersion = 1;

    public static async Task Main(string[] args)
    {
        string pipeName = "epsilon-winhost";
        for (int i = 0; i < args.Length - 1; i++)
        {
            if (args[i] == "--pipe")
            {
                pipeName = args[i + 1].Replace(@"\\.\pipe\", "", StringComparison.OrdinalIgnoreCase);
            }
        }

        bool running = true;
        while (running)
        {
            using var server = new NamedPipeServerStream(
                pipeName, PipeDirection.InOut, 4, PipeTransmissionMode.Byte, PipeOptions.Asynchronous);
            await server.WaitForConnectionAsync();

            using var reader = new StreamReader(server, Encoding.UTF8, false, 4096, leaveOpen: true);
            using var writer = new StreamWriter(server, new UTF8Encoding(false), 4096, leaveOpen: true) { AutoFlush = true };

            string? line = await reader.ReadLineAsync();
            if (string.IsNullOrWhiteSpace(line)) continue;

            var response = HandleRequest(line, ref running);
            await writer.WriteLineAsync(JsonSerializer.Serialize(response));
        }
    }

    private static Dictionary<string, object> HandleRequest(string jsonLine, ref bool running)
    {
        int id = 0;
        string action = "";
        try
        {
            using var doc = JsonDocument.Parse(jsonLine);
            var root = doc.RootElement;
            id = root.TryGetProperty("id", out var idEl) ? idEl.GetInt32() : 0;
            action = root.TryGetProperty("action", out var actEl) ? (actEl.GetString() ?? "") : "";
            JsonElement parms = root.TryGetProperty("params", out var pEl) ? pEl : default;

            var before = NativeWin32.DescribeWindow(NativeWin32.GetForegroundWindow());
            bool ok = true;
            string message = "ok";
            object data = new Dictionary<string, object>();

            switch (action)
            {
                case "ping":
                    data = new Dictionary<string, object> { ["host"] = "EpsilonWinHost", ["protocol"] = ProtocolVersion };
                    message = "pong";
                    break;
                case "foreground_window":
                    data = before;
                    break;
                case "list_windows":
                    data = new Dictionary<string, object> { ["windows"] = NativeWin32.ListWindows() };
                    break;
                case "focus_window":
                    string target = parms.ValueKind == JsonValueKind.Object && parms.TryGetProperty("query", out var qEl)
                        ? (qEl.GetString() ?? "").ToLowerInvariant()
                        : "";
                    var match = NativeWin32.ListWindows().FirstOrDefault(w =>
                        (w["app"]?.ToString() ?? "").Contains(target, StringComparison.OrdinalIgnoreCase) ||
                        (w["title"]?.ToString() ?? "").Contains(target, StringComparison.OrdinalIgnoreCase));
                    if (match != null && match.TryGetValue("hwnd", out var hObj))
                    {
                        var h = new IntPtr(Convert.ToInt64(hObj));
                        NativeWin32.ShowWindow(h, 9); // SW_RESTORE
                        NativeWin32.SetForegroundWindow(h);
                        message = $"Focused {match["app"]}.";
                        data = match;
                    }
                    else
                    {
                        ok = false;
                        message = $"No visible window matched '{target}'.";
                    }
                    break;
                case "shutdown":
                    running = false;
                    message = "shutting down";
                    break;
                default:
                    ok = false;
                    message = $"Unknown action '{action}'.";
                    break;
            }

            var after = NativeWin32.DescribeWindow(NativeWin32.GetForegroundWindow());
            return new Dictionary<string, object>
            {
                ["protocol"] = ProtocolVersion,
                ["id"] = id,
                ["ok"] = ok,
                ["message"] = message,
                ["before"] = before,
                ["after"] = after,
                ["data"] = data,
            };
        }
        catch (Exception ex)
        {
            return new Dictionary<string, object>
            {
                ["protocol"] = ProtocolVersion,
                ["id"] = id,
                ["ok"] = false,
                ["message"] = ex.Message,
                ["before"] = new Dictionary<string, object>(),
                ["after"] = new Dictionary<string, object>(),
                ["data"] = new Dictionary<string, object>(),
            };
        }
    }
}
