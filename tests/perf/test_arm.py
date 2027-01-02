"""Verify the instruction counter on a known Thumb loop before trusting firmware measurements."""
from arm import Machine, SCRATCH


def check_counter(path):
    machine = Machine(path)
    machine.symbols["test_loop"] = SCRATCH
    # subs r0, #1 / bne .-2 / bx lr. Two instructions per iteration and one return.
    machine.mu.mem_write(SCRATCH, bytes.fromhex("0138 fdd1 7047"))
    for count, iterations in [(False, 1), (True, 500), (True, 7), (False, 3), (True, 1)]:
        result = machine.call("test_loop", iterations, count=count)
        expected = 2 * iterations + 1 if count else 0
        if result != 0 or machine.ticks != expected:
            raise RuntimeError(f"Thumb counter expected r0=0 and {expected} instructions, "
                               f"got r0={result} and {machine.ticks}")


if __name__ == "__main__":
    import sys
    check_counter(sys.argv[1])
