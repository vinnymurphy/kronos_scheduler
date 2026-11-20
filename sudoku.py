#!/usr/bin/env python
"""
Solve Every Sudoku Puzzle

See http://norvig.com/sudoku.html

Throughout this program we have:
  r is a row,    e.g. 'A'
  c is a column, e.g. '3'
  s is a square, e.g. 'A3'
  d is a digit,  e.g. '9'
  u is a unit,   e.g. ['A1','B1','C1','D1','E1','F1','G1','H1','I1']
  grid is a grid,e.g. 81 non-blank chars, e.g. starting with '.18...7...
  values is a dict of possible values, e.g. {'A1':'12349', 'A2':'8', ...}
"""

import argparse
import random
import time
from itertools import chain


def cross(elements_a, elements_b):
    """Cross product of elements in A and elements in B."""
    return [a + b for a in elements_a for b in elements_b]


DIGITS = "123456789"
ROWS = "ABCDEFGHI"
COLUMNS = DIGITS
SQUARES = cross(ROWS, COLUMNS)
UNIT_LIST = (
    [cross(ROWS, c) for c in COLUMNS]
    + [cross(r, COLUMNS) for r in ROWS]
    + [cross(rs, cs) for rs in ("ABC", "DEF", "GHI") for cs in ("123", "456", "789")]
)
UNITS = {square: [unit for unit in UNIT_LIST if square in unit] for square in SQUARES}
PEERS = {
    square: set(chain.from_iterable(UNITS[square])) - {square} for square in SQUARES
}


def test():
    """A set of tests that must pass."""
    assert len(SQUARES) == 81
    assert len(UNIT_LIST) == 27
    assert all(len(UNITS[square]) == 3 for square in SQUARES)
    assert all(len(PEERS[square]) == 20 for square in SQUARES)
    assert UNITS["C2"] == [
        ["A2", "B2", "C2", "D2", "E2", "F2", "G2", "H2", "I2"],
        ["C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8", "C9"],
        ["A1", "A2", "A3", "B1", "B2", "B3", "C1", "C2", "C3"],
    ]
    assert PEERS["C2"] == {
        "A2",
        "B2",
        "D2",
        "E2",
        "F2",
        "G2",
        "H2",
        "I2",
        "C1",
        "C3",
        "C4",
        "C5",
        "C6",
        "C7",
        "C8",
        "C9",
        "A1",
        "A3",
        "B1",
        "B3",
    }
    print("All tests pass.")


def parse_grid(grid):
    """Convert grid to a dict of possible values, {square: DIGITS}, or
    return False if a contradiction is detected.
    To start, every square can be any digit; then assign values from the grid.
    """
    values = {square: DIGITS for square in SQUARES}
    for square, digit in grid_values(grid).items():
        if digit in DIGITS and not assign(values, square, digit):
            return False
    return values


def grid_values(grid):
    """Convert grid into a dict of {square: char} with '0' or '.' for empties."""
    chars = [char for char in grid if char in DIGITS or char in "0."]
    assert len(chars) == 81
    return dict(zip(SQUARES, chars))


def assign(values, square, digit):
    """Eliminate all other values except digit from square and propagate.
    Return values, except return False if a contradiction is detected."""
    other_digits = values[square].replace(digit, "")
    if all(eliminate(values, square, other_digit) for other_digit in other_digits):
        return values
    return False


def eliminate(values, square, digit):
    """Eliminate digit from square; propagate when values or places <= 2.
    Return values, except return False if a contradiction is detected."""
    if digit not in values[square]:
        return values  # Already eliminated
    values[square] = values[square].replace(digit, "")
    if not values[square]:
        return False  # Contradiction: removed last value
    if len(values[square]) == 1:
        remaining_digit = values[square]
        if not all(eliminate(values, peer, remaining_digit) for peer in PEERS[square]):
            return False
    for unit in UNITS[square]:
        digit_places = [place for place in unit if digit in values[place]]
        if not digit_places:
            return False  # Contradiction: no place for this value
        if len(digit_places) == 1 and not assign(values, digit_places[0], digit):
            return False
    return values


def display(values):
    """Display these values as a 2-D grid."""
    width = 1 + max(len(values[square]) for square in SQUARES)
    line = "+".join(["-" * (width * 3)] * 3)
    for row in ROWS:
        print(
            "".join(
                values[row + column].center(width) + ("|" if column in "36" else "")
                for column in COLUMNS
            )
        )
        if row in "CF":
            print(line)


def solve(grid):
    """Solve the grid by searching through it."""
    return search(parse_grid(grid))


def search(values):
    """Use depth-first search and propagation to try all possible values."""
    if values is False:
        return False  # Failed earlier
    if all(len(values[square]) == 1 for square in SQUARES):
        return values  # Solved!

    square = min(
        (square for square in SQUARES if len(values[square]) > 1),
        key=lambda square: len(values[square]),
    )
    return some(
        search(assign(values.copy(), square, digit)) for digit in values[square]
    )


def some(seq):
    """Return some element of seq that is true."""
    return next((item for item in seq if item), False)


def shuffled(seq):
    """Return a randomly shuffled copy of the input sequence."""
    seq = list(seq)
    random.shuffle(seq)
    return seq


def solve_all(grids, name="", showif=0.0):
    """Attempt to solve a sequence of grids. Report results.
    When showif is a number of seconds, display puzzles that take longer.
    When showif is None, don't display any puzzles."""

    times = []
    results = []
    for grid in grids:
        start = time.perf_counter()
        values = solve(grid)
        elapsed = time.perf_counter() - start
        if showif is not None and elapsed > showif:
            display(grid_values(grid))
            if values:
                display(values)
            print(f"({elapsed:.2f} seconds)\n")
        times.append(elapsed)
        results.append(solved(values))

    if len(times) > 1:
        average = sum(times) / len(times)
        print(
            f"Solved {sum(results)} of {len(times)} {name} puzzles "
            f"(avg {average:.2f} secs ({1 / average:.0f} Hz), "
            f"max {max(times):.2f} secs)."
        )


def solved(values):
    """A puzzle is solved if each unit is a permutation of the DIGITS
    1 to 9.
    """

    return values is not False and all(
        {values[square] for square in unit} == set(DIGITS) for unit in UNIT_LIST
    )


def random_puzzle(assignments=17):
    """Make a random puzzle with N or more assignments.  Restart on
    contradictions.  Note the resulting puzzle is not guaranteed to be
    solvable, but empirically about 99.8% of them are solvable. Some
    have multiple solutions.
    """
    while True:
        values = {square: DIGITS for square in SQUARES}
        for square in shuffled(SQUARES):
            if not assign(values, square, random.choice(values[square])):
                break
            digits = [values[square] for square in SQUARES if len(values[square]) == 1]
            if len(digits) >= assignments and len(set(digits)) >= 8:
                return "".join(
                    values[square] if len(values[square]) == 1 else "."
                    for square in SQUARES
                )


def parse_args():
    """Create command line parser
    :return: the arguments
    :rtype: parser.parse_args()
    """
    parser = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=__doc__,
    )
    parser.add_argument("-g", "--grid", help="81 character grid", required=True)
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    display(solve(args.grid))
