/* Trusted FFprobe / copy-remux launcher.
 * Build in the Linux build environment; never preexec_fn in the Qt process.
 * Requires Landlock ABI >=3. No weaker fallback. Media is regular readonly
 * stdin; probe captures stdout/stderr, remux uses regular readwrite stdout.
 * Landlock protects contents/changes, not all pathname metadata disclosure.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/audit.h>
#include <linux/capability.h>
#include <linux/filter.h>
#include <linux/landlock.h>
#include <linux/seccomp.h>
#include <linux/sched.h>
#include <limits.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

#if !defined(__x86_64__)
#error This launcher targets the shipped x86_64 Linux package only.
#endif
#ifndef LANDLOCK_ACCESS_FS_TRUNCATE
#define LANDLOCK_ACCESS_FS_TRUNCATE (1ULL << 14)
#endif

static void fail(const char *stage) {
    fprintf(stderr, "MDA media isolation unavailable: %s (%d)\n", stage, errno);
    _exit(126);
}

static void limit(int resource, rlim_t maximum) {
    struct rlimit value = {maximum, maximum};
    if (setrlimit(resource, &value)) fail("resource limit");
}

static void rule(int ruleset, int descriptor, uint64_t access) {
    struct landlock_path_beneath_attr value = {
        .allowed_access = access, .parent_fd = descriptor
    };
    if (syscall(SYS_landlock_add_rule, ruleset, LANDLOCK_RULE_PATH_BENEATH, &value, 0))
        fail("filesystem rule");
}

static void runtime_rule(int ruleset, const char *path, uint64_t access) {
    int descriptor = open(path, O_PATH | O_CLOEXEC);
    if (descriptor < 0) {
        if (errno == ENOENT) return; /* This public runtime path is optional. */
        fail("runtime path");
    }
    rule(ruleset, descriptor, access);
    close(descriptor);
}

#define ALLOW(name) \
    BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_##name, 0, 1), \
    BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW)
#define FCNTL_COMMAND(command) \
    BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, command, 0, 1), \
    BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW)

static void syscalls(int file_output) {
    /* Default deny includes networking, process creation, IPC, ptrace, namespaces,
     * filesystem administration, device ioctls and unknown/new syscalls.
     * No GUI/audio/GPU sockets are inherited or made available.
     * execveat remains allowed under the inherited Landlock policy; it does
     * not create another process or undo either restriction.
     */
    struct sock_filter filter[] = {
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, arch)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, AUDIT_ARCH_X86_64, 1, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL_PROCESS),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, nr)),
        /* Reject the x32 ABI too, before comparing native syscall numbers. */
        BPF_JUMP(BPF_JMP | BPF_JGE | BPF_K, 0x40000000, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | ENOSYS),
        /* clone3 passes flags through a pointer, which classic seccomp
         * cannot inspect. File output asks libc to fall back to clone; its
         * flags are directly inspectable. The probe still denies both.
         */
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_clone3, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | (file_output ? ENOSYS : EPERM)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_clone, 0, 10),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, args[0]) + 4),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 0, 0, 7),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, args[0])),
        BPF_STMT(BPF_ALU | BPF_AND | BPF_K, (uint32_t)~(CLONE_VM | CLONE_FS |
                 CLONE_FILES | CLONE_SIGHAND | CLONE_THREAD | CLONE_SYSVSEM |
                 CLONE_SETTLS | CLONE_PARENT_SETTID | CLONE_CHILD_CLEARTID | CLONE_CHILD_SETTID)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 0, 0, 4),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, args[0])),
        BPF_STMT(BPF_ALU | BPF_AND | BPF_K, CLONE_VM | CLONE_SIGHAND | CLONE_THREAD),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, CLONE_VM | CLONE_SIGHAND | CLONE_THREAD, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, file_output ? SECCOMP_RET_ALLOW : (SECCOMP_RET_ERRNO | EPERM)),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
        /* F_SETOWN/F_SETSIG/O_ASYNC could signal unrelated same-UID
         * processes through an otherwise harmless inherited pipe. The probe
         * only needs descriptor duplication/lifetime and readonly queries.
         */
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_fcntl, 0, 12),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, args[1])),
        FCNTL_COMMAND(F_GETFD), FCNTL_COMMAND(F_SETFD), FCNTL_COMMAND(F_GETFL),
        FCNTL_COMMAND(F_DUPFD), FCNTL_COMMAND(F_DUPFD_CLOEXEC),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
        /* glibc uses prlimit64(0, ...) for its own resource queries. Never
         * authorize changing another same-UID process's limits.
         */
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_prlimit64, 0, 4),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, args[0])),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 0, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM),
        ALLOW(read), ALLOW(write), ALLOW(readv), ALLOW(writev),
        ALLOW(pread64), ALLOW(pwrite64), ALLOW(lseek), ALLOW(close),
        ALLOW(open), ALLOW(openat), ALLOW(openat2),
        ALLOW(fstat), ALLOW(newfstatat), ALLOW(statx),
        ALLOW(access), ALLOW(faccessat), ALLOW(faccessat2),
        ALLOW(getdents64), ALLOW(readlink), ALLOW(readlinkat),
        ALLOW(mmap), ALLOW(mprotect), ALLOW(munmap), ALLOW(mremap),
        ALLOW(brk), ALLOW(madvise), ALLOW(arch_prctl),
        ALLOW(rt_sigaction), ALLOW(rt_sigprocmask), ALLOW(rt_sigreturn),
        ALLOW(sigaltstack), ALLOW(set_tid_address), ALLOW(set_robust_list),
        ALLOW(futex), ALLOW(rseq), ALLOW(restart_syscall),
        ALLOW(clock_gettime), ALLOW(clock_getres), ALLOW(clock_nanosleep),
        ALLOW(nanosleep), ALLOW(gettimeofday), ALLOW(time), ALLOW(times),
        ALLOW(getpid), ALLOW(getppid), ALLOW(gettid),
        ALLOW(getuid), ALLOW(geteuid), ALLOW(getgid), ALLOW(getegid),
        ALLOW(getrandom), ALLOW(sched_getaffinity), ALLOW(sched_yield),
        ALLOW(getrlimit), ALLOW(getrusage), ALLOW(sysinfo), ALLOW(uname),
        ALLOW(dup), ALLOW(dup2), ALLOW(dup3),
        ALLOW(poll), ALLOW(ppoll), ALLOW(select), ALLOW(pselect6),
        ALLOW(fadvise64), ALLOW(execveat), ALLOW(exit), ALLOW(exit_group),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | EPERM)
    };
    struct sock_fprog program = {
        .len = sizeof(filter) / sizeof(filter[0]), .filter = filter
    };
    if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &program)) fail("syscall policy");
}

static rlim_t positive_limit(const char *value, unsigned long long maximum, const char *label) {
    char *end = NULL;
    errno = 0;
    unsigned long long parsed = strtoull(value, &end, 10);
    if (errno || !value[0] || strspn(value, "0123456789") != strlen(value) ||
        *end || !parsed || parsed > maximum) { errno = EINVAL; fail(label); }
    return (rlim_t)parsed;
}

int main(int argc, char **argv) {
    if (argc < 4) { errno = EINVAL; fail("arguments"); }
    int encode = !strcmp(argv[2], "--encode");
    int file_output = encode || !strcmp(argv[2], "--remux");
    int command = encode ? 5 : (file_output ? 4 : 2);
    if (argc <= command + 1 || argv[command][0] != '/') { errno = EINVAL; fail("arguments"); }
    rlim_t output_limit = file_output ? positive_limit(argv[3], INT64_MAX, "output limit") : 0;
    rlim_t cpu_seconds = encode ? positive_limit(argv[4], INT_MAX, "encode CPU limit") : 60;
    char *end = NULL;
    errno = 0;
    long expected_parent = strtol(argv[1], &end, 10);
    if (errno || !argv[1][0] || *end || expected_parent <= 0 || expected_parent > INT_MAX ||
        getppid() != expected_parent) {
        errno = EINVAL; fail("parent identity");
    }
    if (prctl(PR_SET_PDEATHSIG, SIGKILL, 0, 0, 0)) fail("parent death signal");
    if (getppid() != expected_parent) { errno = ESRCH; fail("parent identity"); }
    struct stat input, image, output, diagnostic;
    if (fstat(STDIN_FILENO, &input) || !S_ISREG(input.st_mode) ||
        (fcntl(STDIN_FILENO, F_GETFL) & O_ACCMODE) != O_RDONLY) {
        errno = EACCES; fail("readonly input");
    }
    if (fstat(STDERR_FILENO, &diagnostic) || !S_ISFIFO(diagnostic.st_mode) ||
        (fcntl(STDERR_FILENO, F_GETFL) & O_ACCMODE) != O_WRONLY ||
        (!file_output && (fstat(STDOUT_FILENO, &output) || !S_ISFIFO(output.st_mode) ||
        (fcntl(STDOUT_FILENO, F_GETFL) & O_ACCMODE) != O_WRONLY))) {
        errno = EACCES; fail("captured diagnostic pipes");
    }
    if (file_output && (fstat(STDOUT_FILENO, &output) || !S_ISREG(output.st_mode) ||
        (fcntl(STDOUT_FILENO, F_GETFL) & O_ACCMODE) != O_RDWR ||
        (input.st_dev == output.st_dev && input.st_ino == output.st_ino))) {
        errno = EACCES; fail("separate readwrite output");
    }
    int binary = open(argv[command], O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (binary < 0 || fstat(binary, &image) || !S_ISREG(image.st_mode)) fail("executable");
    if (syscall(SYS_landlock_create_ruleset, NULL, 0, LANDLOCK_CREATE_RULESET_VERSION) < 3)
        fail("Landlock ABI 3");
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)) fail("no new privileges");
    if (prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0)) fail("ambient capabilities");
    struct __user_cap_header_struct header = {_LINUX_CAPABILITY_VERSION_3, 0};
    struct __user_cap_data_struct capabilities[2] = {{0}};
    if (syscall(SYS_capset, &header, capabilities)) fail("capabilities");
    limit(RLIMIT_CORE, 0);
    limit(RLIMIT_FSIZE, output_limit);
    limit(RLIMIT_NOFILE, 32);
    /* Software encoding keeps decoder references and x264 lookahead frames
     * resident together. Keep the existing smaller budget for probe/remux. */
    limit(RLIMIT_AS, (encode ? 1536ULL : 512ULL) * 1024 * 1024);
    limit(RLIMIT_CPU, cpu_seconds);
    if (chdir("/")) fail("working directory");
    struct landlock_ruleset_attr filesystem = {.handled_access_fs = (1ULL << 15) - 1};
    int ruleset = syscall(SYS_landlock_create_ruleset, &filesystem, sizeof(filesystem), 0);
    if (ruleset < 0) fail("filesystem policy");
    rule(ruleset, binary, LANDLOCK_ACCESS_FS_READ_FILE | LANDLOCK_ACCESS_FS_EXECUTE);
    rule(ruleset, STDIN_FILENO, LANDLOCK_ACCESS_FS_READ_FILE);
    if (file_output)
        rule(ruleset, STDOUT_FILENO, LANDLOCK_ACCESS_FS_READ_FILE |
             LANDLOCK_ACCESS_FS_WRITE_FILE | LANDLOCK_ACCESS_FS_TRUNCATE);
    const char *libraries[] = {"/usr/lib", "/usr/lib64", "/lib", "/lib64"};
    for (size_t i = 0; i < sizeof(libraries) / sizeof(libraries[0]); ++i)
        runtime_rule(ruleset, libraries[i], LANDLOCK_ACCESS_FS_READ_FILE |
                     LANDLOCK_ACCESS_FS_READ_DIR | LANDLOCK_ACCESS_FS_EXECUTE);
    runtime_rule(ruleset, "/etc/ld.so.cache", LANDLOCK_ACCESS_FS_READ_FILE);
    runtime_rule(ruleset, "/dev/null", LANDLOCK_ACCESS_FS_READ_FILE);
    runtime_rule(ruleset, "/dev/urandom", LANDLOCK_ACCESS_FS_READ_FILE);
    if (syscall(SYS_landlock_restrict_self, ruleset, 0)) fail("filesystem enforcement");
    close(ruleset);
    /* Preopened descriptors bypass Landlock's open-time access check. Keep
     * only the selected readonly stdin, captured outputs and exact executable;
     * the latter closes automatically after exec. Never trust caller hygiene.
     */
    if (binary != 3) {
        if (dup3(binary, 3, O_CLOEXEC) < 0) fail("executable descriptor");
        close(binary);
        binary = 3;
    }
    if (syscall(SYS_close_range, 4U, UINT_MAX, 0)) fail("inherited descriptors");
    char marker[96];
    const char *owner = getenv("MDA_PROCESS_OWNER");
    if (!owner || strlen(owner) != 64 || strspn(owner, "0123456789abcdef") != 64) {
        errno = EINVAL; fail("process ownership");
    }
    snprintf(marker, sizeof(marker), "MDA_PROCESS_OWNER=%s", owner);
    /* Several default glibc arenas can exhaust the address-space budget
     * while the encoder still has ample committed memory. */
    char *environment[] = {"LANG=C", "LC_ALL=C", "HOME=/nonexistent",
                           "TMPDIR=/nonexistent", marker, encode ? "MALLOC_ARENA_MAX=2" : NULL, NULL};
    syscalls(file_output);
    fexecve(binary, argv + command, environment);
    fail("codec execution");
}
