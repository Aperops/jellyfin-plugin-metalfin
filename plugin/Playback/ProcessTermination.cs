using System.Diagnostics;
using System.Runtime.InteropServices;

namespace Jellyfin.Plugin.MetalFin.Playback;

/// <summary>
/// Terminates helper process trees without calling .NET's macOS Kill(entireProcessTree: true),
/// whose SIGSTOP sequence can trigger kernel SIGHUP on LaunchServices (SID=1) hosts.
/// </summary>
internal static class ProcessTermination
{
    private const int SigKill = 9;
    private const int ChildBufferLength = 256;

    [DllImport("libSystem.B.dylib", EntryPoint = "getpgid")]
    private static extern int GetPgid(int pid);

    [DllImport("libSystem.B.dylib", EntryPoint = "kill")]
    private static extern int PosixKill(int pid, int sig);

    [DllImport("libSystem.B.dylib", EntryPoint = "proc_listchildpids")]
    private static extern int ProcListChildPids(int ppid, [Out] int[] buffer, int buffersize);

    public static void KillTree(Process process)
    {
        if (!OperatingSystem.IsMacOS())
        {
            process.Kill(entireProcessTree: true);
            return;
        }

        int pid;
        try
        {
            if (process.HasExited) return;
            pid = process.Id;
        }
        catch (InvalidOperationException)
        {
            return;
        }

        if (pid <= 0) return;

        var selfPid = Environment.ProcessId;
        if (pid == selfPid) return;

        var selfPgid = GetPgid(0);
        var childPgid = GetPgid(pid);
        if (childPgid > 0 && childPgid == pid && childPgid != selfPgid)
        {
            _ = PosixKill(-childPgid, SigKill);
            return;
        }

        var descendants = CollectDescendants(pid, selfPid);
        _ = PosixKill(pid, SigKill);
        foreach (var child in descendants)
            _ = PosixKill(child, SigKill);

        var stragglers = CollectDescendants(pid, selfPid, descendants);
        foreach (var child in stragglers)
            _ = PosixKill(child, SigKill);
    }

    private static List<int> CollectDescendants(int rootPid, int selfPid, IReadOnlyCollection<int>? extraRoots = null)
    {
        var visited = new HashSet<int> { rootPid, selfPid };
        var queue = new Queue<int>();
        var result = new List<int>();
        var buffer = new int[ChildBufferLength];

        queue.Enqueue(rootPid);
        if (extraRoots is not null)
        {
            foreach (var extra in extraRoots)
            {
                if (extra > 0 && visited.Add(extra))
                    queue.Enqueue(extra);
            }
        }

        while (queue.Count > 0)
        {
            var parent = queue.Dequeue();
            var bytes = ProcListChildPids(parent, buffer, buffer.Length * sizeof(int));
            if (bytes <= 0) continue;

            var count = Math.Min(bytes / sizeof(int), buffer.Length);
            for (int i = 0; i < count; i++)
            {
                var child = buffer[i];
                if (child > 0 && visited.Add(child))
                {
                    result.Add(child);
                    queue.Enqueue(child);
                }
            }
        }

        return result;
    }
}
