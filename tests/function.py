from __future__ import annotations


def function(x: int) -> bool:
    if x % 2 == 0:
        for i in range(1, 3):
            print("even")
        return True
    else:
        print("odd")
        return False
