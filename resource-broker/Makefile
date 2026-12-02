CC ?= clang
CFLAGS ?= -O2 -std=c17 -Wall -Wextra -Wpedantic -Wno-gnu-zero-variadic-macro-arguments -Werror
CORE := Sources/ResourceBrokerCore
SOURCES := $(wildcard $(CORE)/*.c) Sources/resource-broker/main.c
HEADERS := $(wildcard $(CORE)/include/*.h)
BINARY := .build/cc/resource-broker

$(BINARY): $(SOURCES) $(HEADERS)
	@mkdir -p $(dir $@)
	$(CC) $(CFLAGS) -I $(CORE)/include -o $@ $(SOURCES)

.PHONY: clean
clean:
	rm -rf .build/cc
