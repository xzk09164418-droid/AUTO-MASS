// Windows x64 便携包入口。双击优先唤起同一目录的 Qt，带参数的请求由 Qt 解析。
#define WIN32_LEAN_AND_MEAN
#define _WIN32_WINNT 0x0A00
#include <windows.h>
#include <bcrypt.h>
#include <string>

using std::wstring;

// 与 Qt 的 instance_id 对齐。目录有别名或大小写转换不一致时，退回 Qt 自身的单实例判断。
static wstring pipeName(wstring root) {
    for (auto& ch : root) if (ch == L'\\') ch = L'/';
    int length = LCMapStringEx(LOCALE_NAME_INVARIANT, LCMAP_LOWERCASE, root.c_str(), -1,
                               nullptr, 0, nullptr, nullptr, 0);
    if (!length) return {};
    wstring lower(length, L'\0');
    if (!LCMapStringEx(LOCALE_NAME_INVARIANT, LCMAP_LOWERCASE, root.c_str(), -1,
                       lower.data(), length, nullptr, nullptr, 0)) return {};
    std::string bytes(3 * length, '\0');
    int size = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, lower.c_str(), -1,
                                   bytes.data(), static_cast<int>(bytes.size()), nullptr, nullptr);
    BYTE hash[32];
    if (!size || !BCRYPT_SUCCESS(BCryptHash(BCRYPT_SHA256_ALG_HANDLE, nullptr, 0,
             reinterpret_cast<PUCHAR>(bytes.data()), size - 1, hash, sizeof(hash)))) return {};
    constexpr auto digits = L"0123456789abcdef";
    wstring name = L"\\\\.\\pipe\\AUTO-MAS-Qt-";
    for (int i = 0; i < 12; ++i) {
        name += digits[hash[i] >> 4];
        name += digits[hash[i] & 15];
    }
    return name;
}

static bool transfer(HANDLE pipe, bool write, char* data, DWORD size) {
    OVERLAPPED op{};
    DWORD count = 0;
    BOOL ok = write ? WriteFile(pipe, data, size, &count, &op)
                    : ReadFile(pipe, data, size, &count, &op);
    if (!ok && GetLastError() == ERROR_IO_PENDING) {
        ok = GetOverlappedResultEx(pipe, &op, &count, 350, FALSE);
        if (!ok) {
            CancelIoEx(pipe, &op);
            GetOverlappedResult(pipe, &op, &count, TRUE);
        }
    }
    return ok && count == size;
}

static bool showExisting(const wstring& root) {
    const auto name = pipeName(root);
    if (name.empty()) return false;
    HANDLE pipe = CreateFileW(name.c_str(), GENERIC_READ | GENERIC_WRITE, 0, nullptr,
                              OPEN_EXISTING, FILE_FLAG_OVERLAPPED | SECURITY_SQOS_PRESENT |
                              SECURITY_IDENTIFICATION, nullptr);
    if (pipe == INVALID_HANDLE_VALUE) return false;
    char request[] = "{\"show\":true,\"ack\":true}\n";
    char answer = 0;
    bool shown = transfer(pipe, true, request, sizeof(request) - 1) &&
                 transfer(pipe, false, &answer, 1) && answer == '1';
    CloseHandle(pipe);
    return shown;
}

static bool isFile(const wstring& path) {
    DWORD attrs = GetFileAttributesW(path.c_str());
    return attrs != INVALID_FILE_ATTRIBUTES && !(attrs & FILE_ATTRIBUTE_DIRECTORY);
}

int WINAPI wWinMain(HINSTANCE, HINSTANCE, PWSTR args, int) {
    wstring root(32768, L'\0');
    DWORD len = GetModuleFileNameW(nullptr, root.data(), static_cast<DWORD>(root.size()));
    if (!len || len >= root.size()) return 1;
    root.resize(len);
    const auto separator = root.find_last_of(L'\\');
    if (separator == wstring::npos) return 1;
    root.resize(separator);
    if (!*args && showExisting(root)) return 0;

    wstring python = root + L"\\python\\pythonw.exe";
    if (!isFile(python)) python = root + L"\\.venv\\Scripts\\pythonw.exe";
    const wstring entry = root + L"\\qt\\main.py";
    if (!isFile(python) || !isFile(entry)) {
        MessageBoxW(nullptr, L"请先完整解压 AUTO-MASS 运行包。", L"AUTO-MASS", MB_ICONERROR);
        return 1;
    }
    // 直接保留原始参数尾部，不经 shell 再解析。只修改本次启动继承的环境。
    wstring command = L"\"" + python + L"\" -I \"" + entry + L"\" " + args;
    for (auto name : { L"PYTHONHOME", L"PYTHONPATH", L"VIRTUAL_ENV", L"QT_PLUGIN_PATH", L"QML2_IMPORT_PATH" })
        SetEnvironmentVariableW(name, nullptr);
    SetEnvironmentVariableW(L"PYTHONNOUSERSITE", L"1");
    SetEnvironmentVariableW(L"AUTO_MAS_STARTUP_BOOST", L"1");
    STARTUPINFOW startup{};
    startup.cb = sizeof(startup);
    PROCESS_INFORMATION child{};
    const wstring workingDirectory = root + L"\\";
    if (!CreateProcessW(python.c_str(), command.data(), nullptr, nullptr, FALSE,
                        CREATE_NO_WINDOW | ABOVE_NORMAL_PRIORITY_CLASS, nullptr, workingDirectory.c_str(),
                        &startup, &child)) {
        const auto error = GetLastError();
        wchar_t message[512]{};
        FormatMessageW(FORMAT_MESSAGE_FROM_SYSTEM | FORMAT_MESSAGE_IGNORE_INSERTS,
                       nullptr, error, 0, message, 512, nullptr);
        MessageBoxW(nullptr, message, L"AUTO-MASS", MB_ICONERROR);
        return 1;
    }
    CloseHandle(child.hThread);
    CloseHandle(child.hProcess);
    return 0;
}
