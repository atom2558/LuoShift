using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;

namespace Luoshu;

public static class NativeProxy
{
    [StructLayout(LayoutKind.Sequential)]
    private struct Option { public int Id; public IntPtr Value; }
    [StructLayout(LayoutKind.Sequential)]
    private struct OptionList
    {
        public int Size;
        public IntPtr Connection;
        public int Count;
        public int Error;
        public IntPtr Options;
    }
    [DllImport("wininet.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool InternetQueryOptionW(IntPtr internet, int option, ref OptionList data, ref int size);
    [DllImport("wininet.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool InternetSetOptionW(IntPtr internet, int option, ref OptionList data, int size);
    [DllImport("wininet.dll", EntryPoint = "InternetSetOptionW", SetLastError = true)]
    private static extern bool NotifyOption(IntPtr internet, int option, IntPtr data, int size);
    [DllImport("kernel32.dll")] private static extern IntPtr GlobalFree(IntPtr pointer);

    public static ProxyState Read()
    {
        int itemSize = Marshal.SizeOf<Option>();
        var list = new OptionList { Size = Marshal.SizeOf<OptionList>(), Count = 4 };
        list.Options = Marshal.AllocHGlobal(itemSize * list.Count);
        var strings = new List<IntPtr>();
        try
        {
            for (int index = 0; index < 4; index++)
                Marshal.StructureToPtr(new Option { Id = index + 1 }, list.Options + index * itemSize, false);
            int size = list.Size;
            if (!InternetQueryOptionW(IntPtr.Zero, 75, ref list, ref size)) throw new Win32Exception();
            var values = Enumerable.Range(0, 4).Select(index => Marshal.PtrToStructure<Option>(list.Options + index * itemSize)).ToArray();
            strings.AddRange(values.Skip(1).Select(value => value.Value).Where(value => value != IntPtr.Zero));
            return new ProxyState(values[0].Value.ToInt32(), Text(values[1].Value), Text(values[2].Value), Text(values[3].Value));
        }
        finally
        {
            foreach (var pointer in strings) GlobalFree(pointer);
            Marshal.FreeHGlobal(list.Options);
        }
    }

    public static void Write(ProxyState state)
    {
        int itemSize = Marshal.SizeOf<Option>();
        var values = new[] { state.Server, state.Bypass, state.Pac }.Select(Marshal.StringToHGlobalUni).ToArray();
        var list = new OptionList { Size = Marshal.SizeOf<OptionList>(), Count = 4, Options = Marshal.AllocHGlobal(itemSize * 4) };
        try
        {
            Marshal.StructureToPtr(new Option { Id = 1, Value = (IntPtr)state.Flags }, list.Options, false);
            for (int index = 1; index < 4; index++)
                Marshal.StructureToPtr(new Option { Id = index + 1, Value = values[index - 1] }, list.Options + index * itemSize, false);
            if (!InternetSetOptionW(IntPtr.Zero, 75, ref list, list.Size)) throw new Win32Exception();
            NotifyOption(IntPtr.Zero, 39, IntPtr.Zero, 0);
            NotifyOption(IntPtr.Zero, 37, IntPtr.Zero, 0);
            if (Read() != state) throw new InvalidOperationException(Translate("系统代理未保持，请检查组织策略或其他代理客户端。"));
        }
        finally
        {
            foreach (var value in values) Marshal.FreeHGlobal(value);
            Marshal.FreeHGlobal(list.Options);
        }
    }
    private static string Text(IntPtr pointer) => Marshal.PtrToStringUni(pointer) ?? "";
}

public static class TokenProtection
{
    [StructLayout(LayoutKind.Sequential)]
    private struct Blob { public int Length; public IntPtr Data; }
    [DllImport("crypt32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool CryptProtectData(ref Blob input, string description, IntPtr entropy, IntPtr reserved, IntPtr prompt, int flags, out Blob output);
    [DllImport("crypt32.dll", SetLastError = true)]
    private static extern bool CryptUnprotectData(ref Blob input, IntPtr description, IntPtr entropy, IntPtr reserved, IntPtr prompt, int flags, out Blob output);
    [DllImport("kernel32.dll")] private static extern IntPtr LocalFree(IntPtr pointer);

    public static string Protect(string value) => value.Length == 0 ? "" : Convert.ToBase64String(Transform(Encoding.UTF8.GetBytes(value), true));
    public static string Unprotect(string value) => value.Length == 0 ? "" : Encoding.UTF8.GetString(Transform(Convert.FromBase64String(value), false));
    private static byte[] Transform(byte[] bytes, bool protect)
    {
        var input = new Blob { Length = bytes.Length, Data = Marshal.AllocHGlobal(bytes.Length) };
        Blob output = default;
        try
        {
            Marshal.Copy(bytes, 0, input.Data, bytes.Length);
            bool success = protect
                ? CryptProtectData(ref input, "Luoshu controller", IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, 1, out output)
                : CryptUnprotectData(ref input, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, 1, out output);
            if (!success) throw new Win32Exception();
            var result = new byte[output.Length];
            Marshal.Copy(output.Data, result, 0, result.Length);
            return result;
        }
        finally { Marshal.FreeHGlobal(input.Data); if (output.Data != IntPtr.Zero) LocalFree(output.Data); }
    }
}
