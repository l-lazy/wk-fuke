/*
 * qwen-launcher.exe —— 把 Qwen Code 的 .cmd 启动器包成真正的 exe。
 *
 * 背景：Craft Anything 引擎用 CreateProcess 拉起编码代理时不接受 .cmd
 *       （报 "batch file arguments are invalid"）。本程序转手调用
 *       qwen-code\node\node.exe + lib\cli-entry.js，原样转发参数与 stdio，
 *       让引擎以为自己在跟一个普通 exe 说话。
 *
 * 编译：gcc -O2 -o qwen-launcher.exe qwen-launcher.c
 */
#include <windows.h>
#include <stdio.h>

static const wchar_t *NODE = L"D:\\softwear\\Qwen Code\\qwen-code\\node\\node.exe";
static const wchar_t *ENTRY = L"D:\\softwear\\Qwen Code\\qwen-code\\lib\\cli-entry.js";

int main(void)
{
    wchar_t *cmdline = GetCommandLineW();

    /* 跳过 argv[0]，保留后面原样的引号与参数 */
    wchar_t *p = cmdline;
    if (*p == L'"') {
        p++;
        while (*p && *p != L'"') p++;
        if (*p) p++;
    } else {
        while (*p && *p != L' ' && *p != L'\t') p++;
    }
    while (*p == L' ' || *p == L'\t') p++;

    static wchar_t full[65536];
    _snwprintf(full, 65535, L"\"%s\" \"%s\" %s", NODE, ENTRY, p);

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESTDHANDLES;
    si.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
    si.hStdOutput = GetStdHandle(STD_OUTPUT_HANDLE);
    si.hStdError = GetStdHandle(STD_ERROR_HANDLE);
    ZeroMemory(&pi, sizeof(pi));

    if (!CreateProcessW(NULL, full, NULL, NULL, TRUE, 0, NULL, NULL, &si, &pi)) {
        fwprintf(stderr, L"qwen-launcher: CreateProcess failed (%lu)\n", GetLastError());
        return 127;
    }

    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD code = 1;
    GetExitCodeProcess(pi.hProcess, &code);
    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);
    return (int)code;
}
