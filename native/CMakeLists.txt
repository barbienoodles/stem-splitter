cmake_minimum_required(VERSION 3.15)
project(bs_stretch CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_VISIBILITY_PRESET hidden)
set(CMAKE_VISIBILITY_INLINES_HIDDEN ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

set(TP ${CMAKE_CURRENT_SOURCE_DIR}/../third_party)

add_library(bs_stretch SHARED bs_stretch.cpp)
# signalsmith-stretch.h include "signalsmith-linear/stft.h": la cartella
# include/ di signalsmith-linear contiene i rimandi alle intestazioni vere.
target_include_directories(bs_stretch PRIVATE
  ${TP}/signalsmith-stretch
  ${TP}/signalsmith-linear/include)
if(MSVC)
  target_compile_options(bs_stretch PRIVATE /O2 /bigobj)
else()
  target_compile_options(bs_stretch PRIVATE -O2)
endif()
# Nome file: libbs_stretch.so / libbs_stretch.dylib / bs_stretch.dll
set_target_properties(bs_stretch PROPERTIES
  WINDOWS_EXPORT_ALL_SYMBOLS OFF)
