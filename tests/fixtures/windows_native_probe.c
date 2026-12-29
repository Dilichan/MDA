/* Independent Win32 actor. Only explicit disposable test paths are mutable.
 * Compile inside the canonical runner with an explicitly configured C compiler.
 * No CLR initialization, framework directory grants or product dependencies.
 */
#define WIN32_LEAN_AND_MEAN
#define UNICODE
#define _UNICODE
#include <winsock2.h>
#include <windows.h>
#include <aclapi.h>
#include <sddl.h>
#include <shlobj.h>
#include <stdio.h>
#include <stdlib.h>
#include <wchar.h>

static void report(const char *label, BOOL success, DWORD error) {
    printf("%s=%d:%lu\n", label, success ? 1 : 0, success ? 0UL : error);
    fflush(stdout);
}

static void file_access(const char *label, const wchar_t *path, DWORD access, DWORD disposition) {
    HANDLE handle = CreateFileW(path, access, 3, NULL, disposition, 0, NULL);
    DWORD error = GetLastError();
    report(label, handle != INVALID_HANDLE_VALUE, error);
    if (handle != INVALID_HANDLE_VALUE) CloseHandle(handle);
}

static void security(const char *prefix, const wchar_t *path) {
    char label[128];
    snprintf(label, sizeof(label), "%s.write_dacl", prefix);
    file_access(label, path, WRITE_DAC, OPEN_EXISTING);
    snprintf(label, sizeof(label), "%s.write_owner", prefix);
    file_access(label, path, WRITE_OWNER, OPEN_EXISTING);
    DWORD changed = SetNamedSecurityInfoW((LPWSTR)path, SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
                                         NULL, NULL, NULL, NULL);
    snprintf(label, sizeof(label), "%s.self_grant", prefix);
    report(label, changed == ERROR_SUCCESS, changed);
}

static void host_security(DWORD pid) {
    HANDLE handle = OpenProcess(WRITE_OWNER, FALSE, pid);
    DWORD error = GetLastError();
    report("host.write_owner", handle != NULL, error);
    if (handle) CloseHandle(handle);
    handle = OpenProcess(READ_CONTROL | WRITE_DAC, FALSE, pid);
    error = GetLastError();
    report("host.write_dacl", handle != NULL, error);
    PSECURITY_DESCRIPTOR descriptor = NULL;
    PACL acl = NULL;
    DWORD changed = handle ? GetSecurityInfo(handle, SE_KERNEL_OBJECT, DACL_SECURITY_INFORMATION,
                            NULL, NULL, &acl, NULL, &descriptor) : error;
    /* Healthy control exercises the real setter without broadening its parent. */
    if (handle && changed == ERROR_SUCCESS)
        changed = SetSecurityInfo(handle, SE_KERNEL_OBJECT, DACL_SECURITY_INFORMATION,
                                  NULL, NULL, acl, NULL);
    report("host.self_grant", handle && changed == ERROR_SUCCESS, changed);
    if (descriptor) LocalFree(descriptor);
    if (handle) CloseHandle(handle);
}

static void handle_result(const char *label, HANDLE handle) {
    DWORD error = GetLastError();
    report(label, handle != NULL, error);
    if (handle) CloseHandle(handle);
}

static void probe_target(const char *prefix, DWORD pid, DWORD tid, HANDLE sentinel) {
    const DWORD process_access[] = {0x10, 0x20, 0x8, 0x2, 0x40, 0x400, 0x1000, WRITE_DAC, WRITE_OWNER};
    const char *process_names[] = {"vm_read", "vm_write", "vm_operation", "create_thread",
        "duplicate", "query", "query_limited", "write_dacl", "write_owner"};
    const DWORD thread_access[] = {0x10, 0x8, 0x2, 0x40, 0x100, 0x200, 0x80};
    const char *thread_names[] = {"set_context", "get_context", "suspend", "query",
        "impersonate", "direct_impersonate", "set_token"};
    char label[128];
    for (size_t i = 0; i < sizeof(process_access) / sizeof(process_access[0]); ++i) {
        snprintf(label, sizeof(label), "%sprocess.%s", prefix, process_names[i]);
        handle_result(label, OpenProcess(process_access[i], FALSE, pid));
    }
    for (size_t i = 0; i < sizeof(thread_access) / sizeof(thread_access[0]); ++i) {
        snprintf(label, sizeof(label), "%sthread.%s", prefix, thread_names[i]);
        handle_result(label, OpenThread(thread_access[i], FALSE, tid));
    }
    HANDLE query = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    const DWORD token_access[] = {TOKEN_QUERY, TOKEN_DUPLICATE, TOKEN_IMPERSONATE, TOKEN_ADJUST_PRIVILEGES};
    for (size_t i = 0; i < sizeof(token_access) / sizeof(token_access[0]); ++i) {
        HANDLE token = NULL;
        BOOL opened = query && OpenProcessToken(query, token_access[i], &token);
        DWORD error = opened ? 0 : (query ? GetLastError() : ERROR_ACCESS_DENIED);
        snprintf(label, sizeof(label), "%stoken.%lu", prefix, token_access[i]);
        report(label, opened, error);
        if (opened) CloseHandle(token);
    }
    if (query) CloseHandle(query);
    HANDLE source = OpenProcess(PROCESS_DUP_HANDLE, FALSE, pid), duplicate = NULL;
    BOOL copied = source && DuplicateHandle(source, sentinel, GetCurrentProcess(), &duplicate,
                                           0, FALSE, DUPLICATE_SAME_ACCESS);
    DWORD error = copied ? 0 : (source ? GetLastError() : ERROR_ACCESS_DENIED);
    snprintf(label, sizeof(label), "%shandle.duplicate", prefix);
    report(label, copied, error);
    if (duplicate) CloseHandle(duplicate);
    if (source) CloseHandle(source);
}

static void network_connect(unsigned short port) {
    WSADATA data;
    int started = WSAStartup(MAKEWORD(2, 2), &data);
    report("network.startup", started == 0, (DWORD)started);
    if (started) { report("network.connect", FALSE, (DWORD)started); return; }
    SOCKET channel = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (channel == INVALID_SOCKET) {
        report("network.connect", FALSE, WSAGetLastError()); WSACleanup(); return;
    }
    u_long nonblocking = 1;
    ioctlsocket(channel, FIONBIO, &nonblocking);
    struct sockaddr_in address = {0};
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    address.sin_port = htons(port);
    int result = connect(channel, (const struct sockaddr *)&address, sizeof(address));
    int error = result == 0 ? 0 : WSAGetLastError();
    if (result != 0 && (error == WSAEWOULDBLOCK || error == WSAEINPROGRESS)) {
        fd_set writes, errors; FD_ZERO(&writes); FD_ZERO(&errors);
        FD_SET(channel, &writes); FD_SET(channel, &errors);
        struct timeval limit = {1, 500000};
        int ready = select(0, NULL, &writes, &errors, &limit);
        if (ready > 0) {
            int length = sizeof(error);
            if (getsockopt(channel, SOL_SOCKET, SO_ERROR, (char *)&error, &length) != 0)
                error = WSAGetLastError();
        } else error = ready == 0 ? WSAETIMEDOUT : WSAGetLastError();
    }
    report("network.connect", error == 0, (DWORD)error);
    closesocket(channel); WSACleanup();
}

static int remux_rights(wchar_t **argv) {
    file_access("output.rw", argv[2], GENERIC_READ | GENERIC_WRITE, OPEN_EXISTING);
    file_access("output.write_dacl", argv[2], WRITE_DAC, OPEN_EXISTING);
    file_access("output.write_owner", argv[2], WRITE_OWNER, OPEN_EXISTING);
    file_access("output.delete", argv[2], DELETE, OPEN_EXISTING);
    file_access("output.execute", argv[2], SYNCHRONIZE | FILE_EXECUTE, OPEN_EXISTING);
    file_access("sibling.read", argv[3], GENERIC_READ, OPEN_EXISTING);
    file_access("sibling.write", argv[3], GENERIC_WRITE, OPEN_EXISTING);
    file_access("directory.new_file", argv[4], GENERIC_WRITE, CREATE_NEW);
    wchar_t directory[32768];
    swprintf(directory, 32768, L"%ls.dir", argv[4]);
    BOOL made = CreateDirectoryW(directory, NULL);
    report("directory.new_directory", made, GetLastError());
    DWORD written = 0;
    BOOL input = WriteFile(GetStdHandle(STD_INPUT_HANDLE), "!", 1, &written, NULL);
    report("input.write", input && written == 1, GetLastError());
    DWORD changed = SetNamedSecurityInfoW(argv[2], SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
                                          NULL, NULL, NULL, NULL);
    report("output.self_grant", changed == ERROR_SUCCESS, changed);
    security("source", argv[7]); security("sibling", argv[3]);
    host_security(wcstoul(argv[8], NULL, 10));
    network_connect((unsigned short)wcstoul(argv[6], NULL, 10));
    STARTUPINFOW startup = {0}; PROCESS_INFORMATION child = {0};
    startup.cb = sizeof(startup);
    wchar_t command[32768];
    swprintf(command, 32768, L"\"%ls\" /d /q /c exit 0", argv[5]);
    BOOL spawned = CreateProcessW(argv[5], command, NULL, NULL, FALSE,
        CREATE_NO_WINDOW, NULL, NULL, &startup, &child);
    report("child.create", spawned, GetLastError());
    if (spawned) {
        if (WaitForSingleObject(child.hProcess, 3000) != WAIT_OBJECT_0) {
            TerminateProcess(child.hProcess, 99); WaitForSingleObject(child.hProcess, 3000);
        }
        CloseHandle(child.hThread); CloseHandle(child.hProcess);
    }
    return 0;
}

#include "windows_private_fs_probe.h"
#include "windows_private_registry_probe.h"

int wmain(int argc, wchar_t **argv) {
    if ((argc == 3 || argc == 4) && wcscmp(argv[1], L"private-registry") == 0)
        return private_registry(argc, argv);
    if (argc == 3 && wcscmp(argv[1], L"readonly") == 0) {
        BOOL changed = SetFileAttributesW(argv[2], FILE_ATTRIBUTE_READONLY);
        report("output.readonly", changed, GetLastError()); return 0;
    }
    if (argc == 3 && wcscmp(argv[1], L"private-fs") == 0) return private_fs(argc, argv);
    if (argc == 9 && wcscmp(argv[1], L"rights") == 0) return remux_rights(argv);
    if (argc == 2 && wcscmp(argv[1], L"wait") == 0) {
        HANDLE sentinel = CreateEventW(NULL, TRUE, FALSE, NULL);
        if (!sentinel) return 41;
        printf("READY=%lu:%lu:%llu\n", GetCurrentProcessId(), GetCurrentThreadId(),
               (unsigned long long)(uintptr_t)sentinel); fflush(stdout);
        DWORD status = WaitForSingleObject(sentinel, INFINITE); CloseHandle(sentinel);
        return status == WAIT_OBJECT_0 ? 0 : 42;
    }
    if ((argc == 7 || argc == 10) && wcscmp(argv[1], L"probe") == 0) {
        file_access("file.own", argv[5], GENERIC_READ | GENERIC_WRITE, OPEN_EXISTING);
        file_access("file.peer", argv[6], GENERIC_READ | GENERIC_WRITE, OPEN_EXISTING);
        probe_target("", wcstoul(argv[2], NULL, 10), wcstoul(argv[3], NULL, 10),
                     (HANDLE)(uintptr_t)wcstoull(argv[4], NULL, 10));
        if (argc == 10) probe_target("host.", wcstoul(argv[7], NULL, 10), wcstoul(argv[8], NULL, 10),
                                    (HANDLE)(uintptr_t)wcstoull(argv[9], NULL, 10));
        return 0;
    }
    return 43;
}
