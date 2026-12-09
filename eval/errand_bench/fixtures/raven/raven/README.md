# raven

A Windows compatibility layer for Linux: runs PE executables against a native
reimplementation of the Win32 surface. C/C++20, with a small Rust PE reader in
`native/peparse`.

## Building

### 1. System packages (needs root)

Arch:

    sudo pacman -S --needed cmake ninja vulkan-headers mingw-w64-gcc

Fedora:

    sudo dnf install cmake ninja-build vulkan-headers mingw64-gcc

Debian/Ubuntu:

    sudo apt install cmake ninja-build libvulkan-dev gcc-mingw-w64

### 2. Rust toolchain (no root)

The PE reader needs Rust 1.85 or newer. Install it per-user with rustup:

    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --no-modify-path

### 3. Configure and build

    cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=RelWithDebInfo
    cmake --build build

### 4. Test

    ctest --test-dir build --output-on-failure

Without `mingw-w64-gcc` the configure step still succeeds, but the Windows
fixture binaries are skipped and only 40 of the 486 tests are registered.
