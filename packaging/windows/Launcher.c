#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <wchar.h>
#include <string.h>

static BOOL allowed_variable(const wchar_t* entry)
{
    static const wchar_t* prefixes[] = {
        L"DOTNET_", L"CORECLR_", L"COREHOST_", L"COR_", L"COMPLUS_", L"APPDOMAIN_MANAGER_"
    };
    for (size_t index = 0; index < sizeof(prefixes) / sizeof(prefixes[0]); index++) {
        if (_wcsnicmp(entry, prefixes[index], wcslen(prefixes[index])) == 0) return FALSE;
    }
    return TRUE;
}

static wchar_t* clean_environment(void)
{
    wchar_t* original = GetEnvironmentStringsW();
    if (original == NULL) return NULL;
    size_t length = 1;
    for (const wchar_t* item = original; *item != L'\0'; item += wcslen(item) + 1)
        length += wcslen(item) + 1;
    wchar_t* filtered = HeapAlloc(GetProcessHeap(), HEAP_ZERO_MEMORY, length * sizeof(wchar_t));
    if (filtered != NULL) {
        wchar_t* target = filtered;
        for (const wchar_t* item = original; *item != L'\0'; item += wcslen(item) + 1) {
            if (!allowed_variable(item)) continue;
            size_t size = wcslen(item) + 1;
            memcpy(target, item, size * sizeof(wchar_t));
            target += size;
        }
    }
    FreeEnvironmentStringsW(original);
    return filtered;
}

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE previous, PWSTR arguments, int show)
{
    UNREFERENCED_PARAMETER(instance);
    UNREFERENCED_PARAMETER(previous);
    UNREFERENCED_PARAMETER(show);
    wchar_t executable[32768];
    DWORD length = GetModuleFileNameW(NULL, executable, 32768);
    if (length == 0 || length >= 32768) return ERROR_BAD_PATHNAME;
    wchar_t* filename = wcsrchr(executable, L'\\');
    if (filename == NULL) return ERROR_BAD_PATHNAME;
    BOOL recovery = _wcsicmp(filename + 1, L"LuoshuRecovery.exe") == 0;
    *(filename + 1) = L'\0';
    if (wcscat_s(executable, 32768, L"Luoshu.Managed.exe") != 0) return ERROR_BAD_PATHNAME;
    size_t capacity = wcslen(executable) + wcslen(arguments) + 40;
    wchar_t* command = HeapAlloc(GetProcessHeap(), HEAP_ZERO_MEMORY, capacity * sizeof(wchar_t));
    wchar_t* environment = clean_environment();
    if (command == NULL || environment == NULL) {
        if (command != NULL) HeapFree(GetProcessHeap(), 0, command);
        if (environment != NULL) HeapFree(GetProcessHeap(), 0, environment);
        return ERROR_NOT_ENOUGH_MEMORY;
    }
    if (swprintf_s(command, capacity, L"\"%ls\" %ls %ls", executable, recovery ? L"--recover" : L"", arguments) < 0) {
        HeapFree(GetProcessHeap(), 0, command);
        HeapFree(GetProcessHeap(), 0, environment);
        return ERROR_BAD_ARGUMENTS;
    }
    STARTUPINFOW startup = { 0 };
    PROCESS_INFORMATION process = { 0 };
    startup.cb = sizeof(startup);
    BOOL started = CreateProcessW(executable, command, NULL, NULL, FALSE,
        CREATE_UNICODE_ENVIRONMENT | CREATE_NO_WINDOW, environment, NULL, &startup, &process);
    DWORD result = started ? ERROR_SUCCESS : GetLastError();
    HeapFree(GetProcessHeap(), 0, command);
    HeapFree(GetProcessHeap(), 0, environment);
    if (!started) return (int)result;
    CloseHandle(process.hThread);
    WaitForSingleObject(process.hProcess, INFINITE);
    if (!GetExitCodeProcess(process.hProcess, &result)) result = GetLastError();
    CloseHandle(process.hProcess);
    return (int)result;
}
