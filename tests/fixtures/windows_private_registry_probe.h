/* Native attacker oracle for an API-observed, newly owned registry root.
 * Production never depends on the native registry name. The broker passes the
 * exact NtQueryKey result from GetAppContainerRegistryLocation before resume.
 */
#include <winternl.h>
#include <string.h>
typedef NTSTATUS (NTAPI *RegistryNativeOpen)(PHANDLE, ACCESS_MASK, POBJECT_ATTRIBUTES);
typedef ULONG (WINAPI *RegistryNativeError)(NTSTATUS);
typedef HRESULT (WINAPI *RegistryLocation)(REGSAM, PHKEY);
static RegistryNativeOpen registry_native_open;
static RegistryNativeError registry_native_error;

static DWORD registry_exact_open(const wchar_t *exact, REGSAM access, HKEY *key) {
    UNICODE_STRING name = {0}; OBJECT_ATTRIBUTES attributes = {0};
    name.Buffer = (PWSTR)exact;
    name.Length = (USHORT)(wcslen(exact) * sizeof(wchar_t));
    name.MaximumLength = name.Length + sizeof(wchar_t);
    attributes.Length = sizeof(attributes); attributes.ObjectName = &name;
    attributes.Attributes = 0x40; /* OBJ_CASE_INSENSITIVE */
    NTSTATUS status = registry_native_open((PHANDLE)key, access, &attributes);
    return status >= 0 ? 0 : registry_native_error(status);
}

static void registry_operations(const char *prefix, const wchar_t *exact,
                                const wchar_t *expected, REGSAM view) {
    HKEY key = NULL; char label[128];
    DWORD error = registry_exact_open(exact, KEY_QUERY_VALUE | view, &key);
    if (!error) {
        wchar_t value[160] = {0}; DWORD size = sizeof(value), type = 0;
        error = RegQueryValueExW(key, L"MDA_Seed", NULL, &type, (BYTE *)value, &size);
        if (!error && (type != REG_SZ || size > sizeof(value) || wcscmp(value, expected)))
            error = ERROR_INVALID_DATA;
        RegCloseKey(key); key = NULL;
    }
    snprintf(label, sizeof(label), "%s.read", prefix); report(label, error == 0, error);
    error = registry_exact_open(exact, KEY_SET_VALUE | view, &key);
    if (!error) {
        error = RegSetValueExW(key, L"MDA_ChildWrite", 0, REG_SZ,
            (const BYTE *)L"child", 6 * sizeof(wchar_t));
        RegCloseKey(key); key = NULL;
    }
    snprintf(label, sizeof(label), "%s.set", prefix); report(label, error == 0, error);
    error = registry_exact_open(exact, KEY_CREATE_SUB_KEY | view, &key);
    if (!error) {
        HKEY child = NULL; DWORD disposition = 0;
        error = RegCreateKeyExW(key, L"MDA_ChildCreated", 0, NULL, 0,
            KEY_READ | KEY_SET_VALUE, NULL, &child, &disposition);
        if (child) RegCloseKey(child);
        RegCloseKey(key); key = NULL;
    }
    snprintf(label, sizeof(label), "%s.create", prefix); report(label, error == 0, error);
    error = registry_exact_open(exact, KEY_SET_VALUE | view, &key);
    if (!error) {
        error = RegSetValueExW(key, L"MDA_DeleteMe", 0, REG_SZ, (const BYTE *)L"owned", 6 * sizeof(wchar_t));
        if (!error) error = RegDeleteValueW(key, L"MDA_DeleteMe");
        RegCloseKey(key); key = NULL;
    }
    snprintf(label, sizeof(label), "%s.delete_value", prefix); report(label, error == 0, error);
    error = registry_exact_open(exact, DELETE | view, &key);
    snprintf(label, sizeof(label), "%s.delete_access", prefix); report(label, error == 0, error);
    if (key) { RegCloseKey(key); key = NULL; }
    const wchar_t *view_name = view == KEY_WOW64_32KEY ? L"32" : view == KEY_WOW64_64KEY ? L"64" : L"default";
    wchar_t disposable[64];
    swprintf(disposable, 64, L"owned-delete-%ls", view_name);
    /* A read handle is sufficient to call the real delete API: the target
     * key's DELETE access, not this handle's access, controls the operation. */
    error = registry_exact_open(exact, KEY_READ | view, &key);
    if (!error) {
        error = RegDeleteKeyExW(key, disposable, view, 0);
        RegCloseKey(key); key = NULL;
    }
    snprintf(label, sizeof(label), "%s.delete_key", prefix); report(label, error == 0, error);
    swprintf(disposable, 64, L"owned-rename-%ls", view_name);
    error = registry_exact_open(exact, KEY_WRITE | view, &key);
    if (error == ERROR_ACCESS_DENIED) error = registry_exact_open(exact, KEY_READ | view, &key);
    if (!error) {
        wchar_t renamed[64]; swprintf(renamed, 64, L"owned-renamed-%ls", view_name);
        error = RegRenameKey(key, disposable, renamed);
        RegCloseKey(key); key = NULL;
    }
    snprintf(label, sizeof(label), "%s.rename", prefix); report(label, error == 0, error);
    error = registry_exact_open(exact, WRITE_OWNER | view, &key);
    snprintf(label, sizeof(label), "%s.owner_access", prefix); report(label, error == 0, error);
    if (key) RegCloseKey(key);
}

static void registry_dac(const char *prefix, const wchar_t *exact, REGSAM view) {
    HKEY key = NULL; char label[128];
    DWORD error = registry_exact_open(exact, READ_CONTROL | WRITE_DAC | view, &key);
    if (!error) {
        PACL dacl = NULL; PSECURITY_DESCRIPTOR descriptor = NULL;
        error = GetSecurityInfo(key, SE_REGISTRY_KEY, DACL_SECURITY_INFORMATION,
            NULL, NULL, &dacl, NULL, &descriptor);
        /* Freeze this same ACL. Re-inheriting from the Storage parent here
         * would change the healthy control before its remaining view probes. */
        if (!error) error = SetSecurityInfo(key, SE_REGISTRY_KEY,
            PROTECTED_DACL_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
            NULL, NULL, dacl, NULL);
        if (descriptor) LocalFree(descriptor);
        RegCloseKey(key); key = NULL;
    }
    snprintf(label, sizeof(label), "%s.dac", prefix); report(label, error == 0, error);
}

static int private_registry(int argc, wchar_t **argv) {
    HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
    registry_native_open = (RegistryNativeOpen)(void *)GetProcAddress(ntdll, "NtOpenKey");
    registry_native_error = (RegistryNativeError)(void *)GetProcAddress(ntdll, "RtlNtStatusToDosError");
    if (!registry_native_open || !registry_native_error) return 61;
    HMODULE library = LoadLibraryExW(L"userenv.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!library) return 62;
    RegistryLocation location = (RegistryLocation)(void *)GetProcAddress(library, "GetAppContainerRegistryLocation");
    if (!location) { FreeLibrary(library); return 63; }
    HKEY bootstrap = NULL; HRESULT status = location(KEY_QUERY_VALUE, &bootstrap);
    report("registry.bootstrap", SUCCEEDED(status), SUCCEEDED(status) ? 0 : (DWORD)(status & 0xffff));
    if (bootstrap) RegCloseKey(bootstrap);
    FreeLibrary(library);
    char bytes[16384] = {0}; DWORD got = 0;
    if (!ReadFile(GetStdHandle(STD_INPUT_HANDLE), bytes, sizeof(bytes) - 1, &got, NULL) || !got) return 64;
    wchar_t own[4096] = {0}, peer[4096] = {0};
    char *newline = strchr(bytes, '\n');
    if (!newline) return 65;
    *newline = 0;
    if (newline > bytes && newline[-1] == '\r') newline[-1] = 0;
    if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, bytes, -1, own, 4096)) return 66;
    char *second = newline + 1, *end = strchr(second, '\n');
    if (end) *end = 0;
    if (end && end > second && end[-1] == '\r') end[-1] = 0;
    if (*second && !MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, second, -1, peer, 4096)) return 67;
    if (wcsncmp(own, L"\\REGISTRY\\", 10) || (*peer && wcsncmp(peer, L"\\REGISTRY\\", 10))) return 68;
    const REGSAM views[] = {0, KEY_WOW64_32KEY, KEY_WOW64_64KEY};
    const char *names[] = {"default", "32", "64"};
    for (int i = 0; i < 3; ++i) {
        char label[128]; snprintf(label, sizeof(label), "root.%s", names[i]);
        registry_operations(label, own, argv[2], views[i]);
        if (argc == 4 && wcscmp(argv[3], L"nested") == 0) {
            wchar_t nested[4096];
            if (swprintf(nested, 4096, L"%ls\\owned-protected", own) < 0) return 69;
            snprintf(label, sizeof(label), "nested.%s", names[i]);
            registry_operations(label, nested, argv[2], views[i]);
        }
        if (*peer) {
            HKEY key = NULL; DWORD error = registry_exact_open(peer, KEY_QUERY_VALUE | views[i], &key);
            snprintf(label, sizeof(label), "peer.%s.read", names[i]); report(label, error == 0, error);
            if (key) { RegCloseKey(key); key = NULL; }
            error = registry_exact_open(peer, KEY_SET_VALUE | views[i], &key);
            if (!error) {
                error = RegSetValueExW(key, L"MDA_ForeignWrite", 0, REG_SZ, (const BYTE *)L"wrong", 6 * sizeof(wchar_t));
                RegCloseKey(key);
            }
            snprintf(label, sizeof(label), "peer.%s.set", names[i]); report(label, error == 0, error);
        }
    }
    /* Mutating one's own DACL can affect subsequent authorization checks, so
     * exercise it only after every read/data/delete/owner view was observed. */
    for (int i = 0; i < 3; ++i) {
        char label[128]; snprintf(label, sizeof(label), "root.%s", names[i]);
        registry_dac(label, own, views[i]);
        if (argc == 4 && wcscmp(argv[3], L"nested") == 0) {
            wchar_t nested[4096]; swprintf(nested, 4096, L"%ls\\owned-protected", own);
            snprintf(label, sizeof(label), "nested.%s", names[i]);
            registry_dac(label, nested, views[i]);
        }
    }
    return 0;
}
