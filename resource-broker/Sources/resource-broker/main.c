#include "resource_broker.h"

int main(int argc, char *argv[]) {
    return rb_cli_main(argc - 1, argv + 1);
}
