# Chipzen C++ starter bot.
#
# Build:
#   cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
#   cmake --build build
#   ctest --test-dir build        # strategy unit test
#
# Dependencies (see README.md, "Dependencies", for why these two):
#   * Boost.Beast + Boost.Asio (header-only, Boost Software License 1.0) for
#     WebSocket over TCP/TLS. Found on the system: `apt install libboost-dev`,
#     `brew install boost`, or vcpkg's `boost-beast`. 1.74 or newer.
#   * OpenSSL for wss:// (`libssl-dev` / `brew install openssl`).
#   * nlohmann/json 3.11.3 (single header, MIT). Fetched at configure time from
#     the pinned release tarball and checked against its SHA-256.
cmake_minimum_required(VERSION 3.20)

# Use Boost's own BoostConfig.cmake where CMake knows the policy (3.30+).
if(POLICY CMP0167)
  cmake_policy(SET CMP0167 NEW)
endif()
# Extracted files get the extraction time, so a re-fetch rebuilds cleanly.
if(POLICY CMP0135)
  cmake_policy(SET CMP0135 NEW)
endif()

project(chipzen_starter_cpp VERSION 0.1.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
  set(CMAKE_BUILD_TYPE Release CACHE STRING "Build type" FORCE)
endif()

find_package(Boost 1.74 REQUIRED)
find_package(OpenSSL REQUIRED)
find_package(Threads REQUIRED)

include(FetchContent)
FetchContent_Declare(
  nlohmann_json
  URL https://github.com/nlohmann/json/releases/download/v3.11.3/json.tar.xz
  URL_HASH SHA256=d6c65aca6b1ed68e7a182f4757257b107ae403032760ed6ef121c9d55e81757d
)
FetchContent_MakeAvailable(nlohmann_json)

# The strategy is its own library so the unit test can link it without the
# networking code.
add_library(strategy STATIC src/strategy.cpp)
target_include_directories(strategy PUBLIC src)
target_link_libraries(strategy PUBLIC nlohmann_json::nlohmann_json)

add_executable(bot src/main.cpp src/ws_client.cpp src/match.cpp src/external.cpp)
target_compile_definitions(bot PRIVATE CHIPZEN_STARTER_VERSION="${PROJECT_VERSION}")
target_link_libraries(bot PRIVATE strategy Boost::headers OpenSSL::SSL OpenSSL::Crypto Threads::Threads)

foreach(target strategy bot)
  if(MSVC)
    target_compile_options(${target} PRIVATE /W4)
  else()
    target_compile_options(${target} PRIVATE -Wall -Wextra -Wpedantic)
  endif()
endforeach()

include(CTest)
if(BUILD_TESTING)
  add_executable(strategy_test tests/strategy_test.cpp)
  target_link_libraries(strategy_test PRIVATE strategy)
  add_test(NAME strategy_test COMMAND strategy_test)
endif()
