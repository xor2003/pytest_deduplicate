from __future__ import annotations

import unittest

from tests.function import function


def function2(x: int) -> bool:
    if x % 2 == 0:
        print("even")
        return True
    else:
        print("odd")
        return False


class TestSimple(unittest.TestCase):

    def test_even0(self) -> None:
        self.assertEqual(function(0), True)

    def test_even2(self) -> None:
        self.assertEqual(function(2), True)

    def test_odd(self) -> None:
        self.assertEqual(function(3), False)

    def test_evenodd(self) -> None:
        self.assertEqual(function(2), True)
        self.assertEqual(function(3), False)


    def test_even0_(self) -> None:
        self.assertEqual(function2(0), True)

    def test_even2_(self) -> None:
        self.assertEqual(function2(2), True)
