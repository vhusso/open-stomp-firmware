#pragma once
#include <stdint.h>
enum unlz_profile { UNLZ_CODE, UNLZ_FONT };
uint32_t unlz(const uint8_t *s, uint32_t zn, uint8_t *d, uint32_t n, enum unlz_profile profile);   /* n bytes to d out of the zn in s: n, or 0 */
