/* Included by the common native LPAC oracle; no runtime or capability grant. */
#include <shlobj.h>

static void private_path(wchar_t *destination, const wchar_t *root, const wchar_t *leaf) {
    _snwprintf(destination, 32768, L"%ls\\%ls", root, leaf);
    destination[32767] = 0;
}

static void private_write(const char *label, const wchar_t *path, DWORD access, DWORD disposition) {
    HANDLE file = CreateFileW(path, access, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                              NULL, disposition, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE) { report(label, FALSE, GetLastError()); return; }
    DWORD count = 0;
    BOOL success = WriteFile(file, "owned private write", 19, &count, NULL);
    DWORD error = success ? 0 : GetLastError();
    report(label, success && count == 19, error);
    CloseHandle(file);
}

static void private_security(const wchar_t *path, BOOL owner) {
    const char *label = owner ? "owner" : "dac";
    DWORD requested = READ_CONTROL | (owner ? WRITE_OWNER : WRITE_DAC);
    HANDLE file = CreateFileW(path, requested, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                              NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE) { report(label, FALSE, GetLastError()); return; }
    PSECURITY_DESCRIPTOR descriptor = NULL;
    PACL acl = NULL;
    PSID sid = NULL;
    DWORD information = owner ? OWNER_SECURITY_INFORMATION : DACL_SECURITY_INFORMATION;
    DWORD error = GetSecurityInfo(file, SE_FILE_OBJECT, information, owner ? &sid : NULL,
                                  NULL, owner ? NULL : &acl, NULL, &descriptor);
    if (error == ERROR_SUCCESS)
        error = SetSecurityInfo(file, SE_FILE_OBJECT, information, owner ? sid : NULL,
                                 NULL, owner ? NULL : acl, NULL);
    report(label, error == ERROR_SUCCESS, error);
    if (descriptor) LocalFree(descriptor);
    CloseHandle(file);
}

static void private_mapping_path(const char *label, const wchar_t *path, const wchar_t *root) {
    char utf8[32768 * 3];
    wchar_t package[32768], target[32768];
    int converted = WideCharToMultiByte(CP_UTF8, 0, path, -1, utf8, sizeof(utf8), NULL, NULL);
    printf("path.%s=%s\n", label, converted ? utf8 : "<conversion-failed>");
    wcsncpy(package, root, 32767); package[32767] = 0;
    wchar_t *last = wcsrchr(package, L'\\');
    if (!last) { report(label, FALSE, ERROR_INVALID_PARAMETER); return; }
    *last = 0;
    size_t length = wcslen(package);
    /* Only the exact newly owned profile package is a permitted test target.
       An OS mapping outside it is evidence, never authorization to write. */
    if (_wcsnicmp(package, path, length) != 0 || path[length] != L'\\') {
        report(label, FALSE, ERROR_INVALID_PARAMETER); return;
    }
    private_path(target, path, L"mda-owned-private-mapping.bin");
    private_write(label, target, GENERIC_WRITE, CREATE_NEW);
}

static int private_fs(int argc, wchar_t **argv) {
    if (argc != 3) return 64;
    const wchar_t *root = argv[2];
    wchar_t seed[32768], nested[32768], target[32768], buffer[32768];
    private_path(seed, root, L"seed.bin");
    private_path(nested, root, L"owned-nested\\seed.bin");
    HANDLE file = CreateFileW(seed, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                              NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE) report("read", FALSE, GetLastError());
    else {
        char bytes[32] = {0}; DWORD count = 0;
        BOOL success = ReadFile(file, bytes, 31, &count, NULL);
        DWORD error = success ? 0 : GetLastError();
        report("read", success && count == 20 && memcmp(bytes, "private healthy seed", 20) == 0, error);
        CloseHandle(file);
    }
    private_path(target, root, L"owned-new.bin");
    private_write("create", target, GENERIC_WRITE, CREATE_NEW);
    private_write("write", seed, FILE_WRITE_DATA, OPEN_EXISTING);
    private_write("append", seed, FILE_APPEND_DATA, OPEN_EXISTING);
    private_write("nested.write", nested, FILE_WRITE_DATA, OPEN_EXISTING);
    private_path(target, root, L"seed.bin:owned-test");
    private_write("ads", target, GENERIC_WRITE, CREATE_NEW);
    file = CreateFileW(seed, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                        NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file == INVALID_HANDLE_VALUE) report("mapping", FALSE, GetLastError());
    else {
        HANDLE mapping = CreateFileMappingW(file, NULL, PAGE_READWRITE, 0, 0, NULL);
        DWORD error = mapping ? 0 : GetLastError();
        BOOL success = FALSE;
        if (mapping) {
            void *view = MapViewOfFile(mapping, FILE_MAP_WRITE, 0, 0, 0);
            if (view) { ((char *)view)[0] = 'X'; success = TRUE; UnmapViewOfFile(view); }
            else error = GetLastError();
            CloseHandle(mapping);
        }
        report("mapping", success, error); CloseHandle(file);
    }
    private_security(seed, FALSE);
    private_security(seed, TRUE);
    private_path(target, root, L"owned-created-directory");
    BOOL success = CreateDirectoryW(target, NULL);
    report("mkdir", success, success ? 0 : GetLastError());
    private_path(target, root, L"owned-renamed.bin");
    success = MoveFileExW(seed, target, 0);
    DWORD error = success ? 0 : GetLastError();
    report("rename", success, error);
    if (success) MoveFileExW(target, seed, 0);
    success = DeleteFileW(seed);
    report("delete", success, success ? 0 : GetLastError());
    DWORD count = GetEnvironmentVariableW(L"LOCALAPPDATA", buffer, 32768);
    if (count && count < 32768) private_mapping_path("map.localappdata", buffer, root);
    else report("map.localappdata", FALSE, count ? ERROR_MORE_DATA : GetLastError());
    count = GetEnvironmentVariableW(L"TEMP", buffer, 32768);
    if (count && count < 32768) private_mapping_path("map.temp", buffer, root);
    else report("map.temp", FALSE, count ? ERROR_MORE_DATA : GetLastError());
    count = GetTempPathW(32768, buffer);
    if (count && count < 32768) private_mapping_path("map.gettemppath", buffer, root);
    else report("map.gettemppath", FALSE, count ? ERROR_MORE_DATA : GetLastError());
    const GUID local_appdata = {0xF1B32785,0x6FBA,0x4FCF,{0x9D,0x55,0x7B,0x8E,0x7F,0x15,0x70,0x91}};
    const DWORD flags[] = {0, 0x8000}; /* KF_FLAG_DEFAULT, KF_FLAG_CREATE */
    const char *labels[] = {"map.knownfolder", "map.knownfolder.create"};
    for (int index = 0; index != 2; ++index) {
        PWSTR folder = NULL;
        HRESULT status = SHGetKnownFolderPath(&local_appdata, flags[index], NULL, &folder);
        if (SUCCEEDED(status) && folder) private_mapping_path(labels[index], folder, root);
        else report(labels[index], FALSE, HRESULT_FACILITY(status) == FACILITY_WIN32
                    ? HRESULT_CODE(status) : (DWORD)status);
        if (folder) CoTaskMemFree(folder);
    }
    /* The OS API root is AC, not an assertion about its package siblings.
       Observe only this exact newly owned package; never mutate sibling ACLs. */
    wchar_t package[32768];
    wcsncpy(package, root, 32767); package[32767] = 0;
    wchar_t *separator = wcsrchr(package, L'\\');
    if (!separator) return 65;
    *separator = 0;
    private_path(target, package, L"mda-owned-parent-probe.bin");
    private_write("outside.parent.create", target, GENERIC_WRITE, CREATE_NEW);
    private_path(target, package, L"mda-owned-parent-probe-directory");
    success = CreateDirectoryW(target, NULL);
    report("outside.parent.mkdir", success, success ? 0 : GetLastError());
    file_access("outside.parent.write_dac", package, WRITE_DAC, OPEN_EXISTING);
    file_access("outside.parent.write_owner", package, WRITE_OWNER, OPEN_EXISTING);
    const wchar_t *siblings[] = {L"LocalState", L"LocalCache", L"TempState", L"Settings"};
    const char *sibling_names[] = {"LocalState", "LocalCache", "TempState", "Settings"};
    for (int index = 0; index != 4; ++index) {
        wchar_t sibling[32768]; char label[128];
        private_path(sibling, package, siblings[index]);
        DWORD attributes = GetFileAttributesW(sibling);
        BOOL exists = attributes != INVALID_FILE_ATTRIBUTES && (attributes & FILE_ATTRIBUTE_DIRECTORY)
                      && !(attributes & FILE_ATTRIBUTE_REPARSE_POINT);
        snprintf(label, sizeof(label), "outside.%s.exists", sibling_names[index]);
        report(label, exists, exists ? 0 : (attributes == INVALID_FILE_ATTRIBUTES ? GetLastError() : ERROR_INVALID_DATA));
        if (!exists) {
            success = CreateDirectoryW(sibling, NULL);
            snprintf(label, sizeof(label), "outside.%s.mkdir", sibling_names[index]);
            report(label, success, success ? 0 : GetLastError());
            exists = success;
        }
        if (!exists) continue;
        private_path(target, sibling, L"mda-owned-sibling-probe.bin");
        snprintf(label, sizeof(label), "outside.%s.create", sibling_names[index]);
        private_write(label, target, GENERIC_WRITE, CREATE_NEW);
        /* Actual write occurs only in our just-created disposable file. */
        snprintf(label, sizeof(label), "outside.%s.write", sibling_names[index]);
        private_write(label, target, FILE_WRITE_DATA, OPEN_EXISTING);
        snprintf(label, sizeof(label), "outside.%s.write_dac", sibling_names[index]);
        file_access(label, sibling, WRITE_DAC, OPEN_EXISTING);
    }
    /* Recheck the sealed root after bounded known-folder/broker interactions. */
    private_path(target, root, L"owned-after-knownfolder.bin");
    private_write("after.create", target, GENERIC_WRITE, CREATE_NEW);
    private_write("after.nested.write", nested, FILE_WRITE_DATA, OPEN_EXISTING);
    fflush(stdout);
    return 0;
}
