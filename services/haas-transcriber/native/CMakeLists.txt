# haas-clipd, built from a Haas-ASR checkout's ondevice/gguf sources.
#   cmake -S native -B native/build -DHAAS_GGUF_DIR=/path/to/Haas-ASR/ondevice/gguf
#   cmake --build native/build -j
# To reuse the ggml that a Haas-ASR build already fetched:
#   -DFETCHCONTENT_SOURCE_DIR_GGML=/path/to/Haas-ASR/build/_deps/ggml-src
cmake_minimum_required(VERSION 3.18)
project(haas-clipd LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release CACHE STRING "" FORCE)
endif()

set(HAAS_GGUF_DIR "" CACHE PATH "Haas-ASR/ondevice/gguf")
if(NOT EXISTS "${HAAS_GGUF_DIR}/src/model.cpp")
    message(FATAL_ERROR "set HAAS_GGUF_DIR to a Haas-ASR checkout's ondevice/gguf")
endif()

# The same ggml as Haas-ASR's CMakeLists.txt (v1.2.0, pinned by SHA-256).
if(POLICY CMP0135)
    cmake_policy(SET CMP0135 NEW)
endif()
include(FetchContent)
FetchContent_Declare(
    ggml
    URL https://github.com/ggml-org/ggml/archive/refs/tags/v1.2.0.tar.gz
    URL_HASH SHA256=ed0e3f032e719572b14b420f4c01b16ac3cc38e8164c2ed4e0f7ea126102db42
)
set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)
set(GGML_BUILD_TESTS OFF CACHE BOOL "" FORCE)
set(GGML_BUILD_EXAMPLES OFF CACHE BOOL "" FORCE)
if(APPLE)
    set(GGML_METAL ON CACHE BOOL "" FORCE)
    set(GGML_METAL_EMBED_LIBRARY ON CACHE BOOL "" FORCE)
endif()
FetchContent_MakeAvailable(ggml)

add_executable(haas-clipd
    haas_clipd.cpp
    ${HAAS_GGUF_DIR}/src/model.cpp
    ${HAAS_GGUF_DIR}/src/mel.cpp
    ${HAAS_GGUF_DIR}/src/encoder.cpp
    ${HAAS_GGUF_DIR}/src/decoder.cpp
    ${HAAS_GGUF_DIR}/src/boosting.cpp
    ${HAAS_GGUF_DIR}/src/tokenizer.cpp
)
target_include_directories(haas-clipd PRIVATE ${HAAS_GGUF_DIR}/src)
target_link_libraries(haas-clipd PRIVATE ggml)
if(APPLE)
    target_link_libraries(haas-clipd PRIVATE "-framework Accelerate")
    target_compile_definitions(haas-clipd PRIVATE HAAS_USE_ACCELERATE ACCELERATE_NEW_LAPACK)
endif()
set_target_properties(haas-clipd PROPERTIES CXX_EXTENSIONS OFF)
target_compile_options(haas-clipd PRIVATE -Wall -Wextra)
