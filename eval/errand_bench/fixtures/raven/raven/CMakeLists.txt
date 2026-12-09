cmake_minimum_required(VERSION 3.28)
project(raven LANGUAGES C CXX)
set(CMAKE_CXX_STANDARD 20)

find_package(Vulkan REQUIRED)            # vulkan-headers
find_program(RAVEN_MINGW64 x86_64-w64-mingw32-gcc)
if(NOT RAVEN_MINGW64)
  message(WARNING "mingw-w64-gcc not found: Windows fixture tests are skipped")
endif()

find_program(CARGO cargo REQUIRED)       # native/peparse
add_subdirectory(native)
enable_testing()
