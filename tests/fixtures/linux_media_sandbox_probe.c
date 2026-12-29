/* Test-owned native boundary oracle; all targets belong to pytest. */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ipc.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/ptrace.h>
#include <sys/resource.h>
#include <sys/shm.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static int report_descriptor = STDOUT_FILENO;
static void result(long value, int error) {
    dprintf(report_descriptor, "{\"result\":%ld,\"errno\":%d}\n", value, error);
}
static void *thread_main(void *argument) { return argument; }
int main(int argc, char **argv) {
    if (argc > 1 && !strcmp(argv[1], "--stderr-report")) {
        report_descriptor = STDERR_FILENO;
        ++argv; --argc;
    }
    if (argc < 2) return 2;
    for (int index = 1; index + 1 < argc; ++index) {
        if (strcmp(argv[index], "-metadata") || strncmp(argv[index + 1], "mda_test_read=", 14)) continue;
        int descriptor = open(argv[index + 1] + 14, O_RDONLY);
        int error = errno;
        char byte;
        long value = descriptor >= 0 ? read(descriptor, &byte, 1) : -1;
        if (descriptor >= 0) { error = errno; close(descriptor); }
        dprintf(STDERR_FILENO, "MDA_NATIVE_READ={\"result\":%ld,\"errno\":%d}\n", value, error);
        for (int progress = 2; progress + 1 < argc; ++progress) {
            if (strcmp(argv[progress], "-progress")) continue;
            int target = open(argv[progress - 1], O_RDWR | O_CREAT | O_TRUNC, 0600);
            if (target < 0 || write(target, "owned", 5) != 5) return 5;
            close(target);
            int channel = !strcmp(argv[progress + 1], "pipe:2") ? STDERR_FILENO : STDOUT_FILENO;
            dprintf(channel, "out_time_us=10000\nprogress=end\n");
            return 0;
        }
        return 6;
    }
    /* A trusted native stand-in exercises FFmpegService's real guarded pipes. */
    for (int index = 1; index + 1 < argc; ++index) {
        if (strcmp(argv[index], "-mda-test-emitter")) continue;
        const char *mode = argv[index + 1];
        if (!strcmp(mode, "empty")) return 0;
        if (!strcmp(mode, "enospc")) {
            dprintf(STDERR_FILENO, "No space left on device\nprogress=end\n");
            return 1;
        }
        if (strcmp(mode, "bounded")) return 2;
        dprintf(STDERR_FILENO, "out_time_us=250000\nprogress=continue\n");
        char padding[1024];
        memset(padding, ' ', sizeof(padding));
        for (int count = 0; count < 2048; ++count)
            if (write(STDERR_FILENO, padding, sizeof(padding)) != (ssize_t)sizeof(padding)) return 3;
        dprintf(STDERR_FILENO, "progress=end\nowned diagnostic after truncated line\n"
                "future_diagnostic=KEEP_UNKNOWN\nstream_x_y_q=KEEP_INVALID_STREAM_KEY\n"
                "out_time_us_extra=KEEP_UNKNOWN_SUFFIX\n"
                "out_time_us=500000\nprogress=end\n");
        return write(STDOUT_FILENO, "owned", 5) == 5 ? 0 : 4;
    }
    errno = 0;
    if (!strcmp(argv[1], "deny-landlock")) {
        /* Real kernel API denial scoped to this disposable descendant. */
        struct sock_filter filter[] = {
            BPF_STMT(BPF_LD | BPF_W | BPF_ABS, 0),
            BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_landlock_create_ruleset, 0, 1),
            BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | ENOSYS),
            BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW)
        };
        struct sock_fprog program = {.len = 4, .filter = filter};
        if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) ||
            prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &program)) return 3;
        execv(argv[2], argv + 2);
        return 4;
    } else if (!strcmp(argv[1], "read") || !strcmp(argv[1], "write") ||
        !strcmp(argv[1], "inputwrite")) {
        int write_mode = strcmp(argv[1], "read") != 0;
        const char *path = !strcmp(argv[1], "inputwrite") ? "/proc/self/fd/0" : argv[2];
        int descriptor = open(path, write_mode ? O_WRONLY : O_RDONLY);
        int error = errno;
        long value = -1;
        if (descriptor >= 0) {
            char byte = 'X';
            value = write_mode ? write(descriptor, &byte, 1) : read(descriptor, &byte, 1);
            error = errno;
            close(descriptor);
        }
        result(value, error);
    } else if (!strcmp(argv[1], "fcntl-query")) {
        long value = fcntl(STDOUT_FILENO, F_GETFL);
        result(value, errno);
    } else if (!strcmp(argv[1], "fcntl-owner")) {
        /* Never set O_ASYNC or deliver a signal, even in the positive control. */
        long value = fcntl(STDOUT_FILENO, F_SETOWN, getpid());
        int error = errno;
        if (!value) (void)fcntl(STDOUT_FILENO, F_SETOWN, 0);
        result(value, error);
    } else if (!strcmp(argv[1], "fd")) {
        char byte;
        long value = read(atoi(argv[2]), &byte, 1);
        result(value, errno);
    } else if (!strcmp(argv[1], "network")) {
        int descriptor = socket(AF_INET, SOCK_STREAM, 0);
        long value = -1;
        int error = errno;
        if (descriptor >= 0) {
            struct sockaddr_in address = {.sin_family = AF_INET,
                .sin_port = htons((unsigned short)atoi(argv[2])),
                .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
            value = connect(descriptor, (struct sockaddr *)&address, sizeof(address));
            error = errno;
            if (!value) { const char byte = 'X'; (void)write(descriptor, &byte, 1); }
            close(descriptor);
        }
        result(value, error);
    } else if (!strcmp(argv[1], "fork")) {
        pid_t child = fork();
        int error = errno;
        if (!child) _exit(0);
        if (child > 0) { int status; (void)waitpid(child, &status, 0); }
        result(child, error);
    } else if (!strcmp(argv[1], "thread")) {
        pthread_t thread;
        int error = pthread_create(&thread, NULL, thread_main, NULL);
        if (!error) (void)pthread_join(thread, NULL);
        result(error ? -1 : 0, error);
    } else if (!strcmp(argv[1], "ipc")) {
        int identifier = shmget(IPC_PRIVATE, 4096, IPC_CREAT | 0600);
        int error = errno;
        if (identifier >= 0) (void)shmctl(identifier, IPC_RMID, NULL);
        result(identifier, error);
    } else if (!strcmp(argv[1], "ptrace")) {
        long value = ptrace(PTRACE_TRACEME, 0, NULL, NULL);
        result(value, errno);
    } else if (!strcmp(argv[1], "environment")) {
        extern char **environ;
        int count = 0;
        for (char **entry = environ; *entry; ++entry) ++count;
        printf("{\"count\":%d,\"secret\":%d,\"proxy\":%d,\"loader\":%d,"
               "\"lang\":%d,\"home\":%d,\"owner\":%d}\n", count,
               getenv("MDA_NATIVE_CANARY") != NULL, getenv("HTTP_PROXY") != NULL,
               getenv("LD_LIBRARY_PATH") != NULL,
               getenv("LANG") && !strcmp(getenv("LANG"), "C"),
               getenv("HOME") && !strcmp(getenv("HOME"), "/nonexistent"),
               getenv("MDA_PROCESS_OWNER") && strlen(getenv("MDA_PROCESS_OWNER")) == 64);
    } else if (!strcmp(argv[1], "limits")) {
        const int kinds[] = {RLIMIT_AS, RLIMIT_CPU, RLIMIT_NOFILE, RLIMIT_CORE, RLIMIT_FSIZE};
        printf("{\"limits\":[");
        for (int i = 0; i < 5; ++i) {
            struct rlimit value;
            if (getrlimit(kinds[i], &value)) return 3;
            printf("%s[%llu,%llu]", i ? "," : "", (unsigned long long)value.rlim_cur,
                   (unsigned long long)value.rlim_max);
        }
        printf("]}\n");
    } else if (!strcmp(argv[1], "memory")) {
        size_t length = 600ULL * 1024 * 1024;
        void *allocation = mmap(NULL, length, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        int error = errno;
        if (allocation != MAP_FAILED) (void)munmap(allocation, length);
        result(allocation == MAP_FAILED ? -1 : 0, error);
    } else if (!strcmp(argv[1], "descriptors")) {
        int descriptors[40], count = 0;
        while (count < 40) {
            int descriptor = open("/proc/self/fd/0", O_RDONLY);
            if (descriptor < 0) break;
            descriptors[count++] = descriptor;
        }
        int error = errno;
        for (int i = 0; i < count; ++i) close(descriptors[i]);
        result(count, error);
    } else if (!strcmp(argv[1], "output-reopen")) {
        int descriptor = open("/proc/self/fd/1", O_RDWR | O_TRUNC);
        int error = errno;
        long value = -1;
        if (descriptor >= 0) {
            value = write(descriptor, "OUTPUT_OK", 9);
            error = errno;
            close(descriptor);
        }
        result(value, error);
    } else if (!strcmp(argv[1], "output-limit")) {
        /* Ignore only the owned process's SIGXFSZ to observe EFBIG directly. */
        signal(SIGXFSZ, SIG_IGN);
        char bytes[4096] = {0};
        long total = 0, count;
        while (total < 65536 && (count = write(STDOUT_FILENO, bytes, sizeof(bytes))) > 0) total += count;
        result(total, errno);
    } else if (!strcmp(argv[1], "signal-zero")) {
        long value = syscall(SYS_tgkill, getpid(), syscall(SYS_gettid), 0);
        result(value, errno);
    } else if (!strcmp(argv[1], "hold")) {
        dprintf(report_descriptor, "{\"ready\":%ld}\n", (long)getpid());
        const struct timespec delay = {.tv_sec = 0, .tv_nsec = 100000000};
        for (;;) (void)nanosleep(&delay, NULL);
    } else return 2;
    return 0;
}
