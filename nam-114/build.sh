set -eu
flags="-mcpu=cortex-m7 -mthumb -mfpu=fpv5-d16 -mfloat-abi=hard -O3 -ffunction-sections -fdata-sections -fno-math-errno"
arm-none-eabi-gcc $flags -c firmware/apps/common/mini_libc.c -o mini.o
for v in "$@"; do
arm-none-eabi-g++ $flags -Ifirmware/dsp -std=c++17 -fno-exceptions -fno-rtti -fno-threadsafe-statics -fno-use-cxa-atexit -Wall -Wextra -Werror -c "$v.cpp" -o "$v.o"
arm-none-eabi-g++ $flags -nostdlib -Wl,-Ttext=0x10000,-Tdata=0x40000,-e,nam_load_at "$v.o" mini.o -lgcc -o "$v.elf"
arm-none-eabi-size "$v.o"|tail -1
done
