/* Real C stdio in the disposable windowed transport fixture, not product code. */
#include <stdio.h>
__declspec(dllexport) int fixture_fprintf(void) {
    int result = fprintf(stderr, "owned native fprintf before GUI\n");
    fflush(stderr);
    return result;
}
