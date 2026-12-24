"""A B+tree index, written from scratch.

Shape:

* Internal nodes hold separator keys and child pointers and nothing else.
* Leaves hold the keys in order, and for each key the list of row numbers
  that have that value (so duplicate values share one key).
* Leaves are chained left to right, so a range scan finds the first leaf by
  walking down from the root and then just follows the chain.

Keys are ``values.sort_key`` tuples, which gives the same order the query
engine uses everywhere else: numbers before text, integers and reals compared
by value. NULLs are never put in an index, because ``=`` and ``<`` are never
true for NULL, so no lookup could return them.

The tree only supports insert and search; sqlmini has no DELETE or UPDATE.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterator

DEFAULT_ORDER = 32  # maximum number of keys in one node


class _Leaf:
    __slots__ = ("keys", "rows", "next")

    def __init__(self) -> None:
        self.keys: list = []
        self.rows: list[list[int]] = []
        self.next: _Leaf | None = None


class _Internal:
    __slots__ = ("keys", "children")

    def __init__(self) -> None:
        # children[i] holds keys < keys[i]; children[-1] holds keys >= keys[-1]
        self.keys: list = []
        self.children: list = []


class BPlusTree:
    def __init__(self, order: int = DEFAULT_ORDER) -> None:
        if order < 3:
            raise ValueError("order must be at least 3")
        self.order = order
        self.root: _Leaf | _Internal = _Leaf()
        self.entries = 0  # number of (key, row) pairs
        self.height = 1

    def __len__(self) -> int:
        return self.entries

    # --------------------------------------------------------------- insert

    def insert(self, key: tuple, row: int) -> None:
        """Add one (key, row number) pair."""
        split = self._insert(self.root, key, row)
        if split is not None:
            separator, right = split
            new_root = _Internal()
            new_root.keys = [separator]
            new_root.children = [self.root, right]
            self.root = new_root
            self.height += 1
        self.entries += 1

    def _insert(self, node, key: tuple, row: int):
        """Insert below ``node``. Returns (separator, new right sibling) if it split."""
        if isinstance(node, _Leaf):
            i = bisect_left(node.keys, key)
            if i < len(node.keys) and node.keys[i] == key:
                node.rows[i].append(row)
                return None
            node.keys.insert(i, key)
            node.rows.insert(i, [row])
            if len(node.keys) <= self.order:
                return None
            mid = len(node.keys) // 2
            right = _Leaf()
            right.keys = node.keys[mid:]
            right.rows = node.rows[mid:]
            del node.keys[mid:]
            del node.rows[mid:]
            right.next = node.next
            node.next = right
            return right.keys[0], right  # the separator is copied up
        i = bisect_right(node.keys, key)
        split = self._insert(node.children[i], key, row)
        if split is None:
            return None
        separator, child = split
        node.keys.insert(i, separator)
        node.children.insert(i + 1, child)
        if len(node.keys) <= self.order:
            return None
        mid = len(node.keys) // 2
        up = node.keys[mid]  # the middle key moves up, it is not kept below
        right = _Internal()
        right.keys = node.keys[mid + 1 :]
        right.children = node.children[mid + 1 :]
        del node.keys[mid:]
        del node.children[mid + 1 :]
        return up, right

    # --------------------------------------------------------------- search

    def _leaf_for(self, key: tuple) -> _Leaf:
        node = self.root
        while isinstance(node, _Internal):
            node = node.children[bisect_right(node.keys, key)]
        return node

    def _first_leaf(self) -> _Leaf:
        node = self.root
        while isinstance(node, _Internal):
            node = node.children[0]
        return node

    def search(self, key: tuple) -> list[int]:
        """Row numbers whose value equals ``key`` (empty list if none)."""
        leaf = self._leaf_for(key)
        i = bisect_left(leaf.keys, key)
        if i < len(leaf.keys) and leaf.keys[i] == key:
            return leaf.rows[i]
        return []

    def range(
        self,
        low: tuple | None = None,
        high: tuple | None = None,
        low_inclusive: bool = True,
        high_inclusive: bool = True,
    ) -> Iterator[int]:
        """Row numbers with low <= key <= high, in key order. None means unbounded."""
        if low is None:
            leaf: _Leaf | None = self._first_leaf()
            i = 0
        else:
            leaf = self._leaf_for(low)
            i = bisect_left(leaf.keys, low) if low_inclusive else bisect_right(leaf.keys, low)
        while leaf is not None:
            keys = leaf.keys
            while i < len(keys):
                if high is not None:
                    key = keys[i]
                    if key > high or (key == high and not high_inclusive):
                        return
                yield from leaf.rows[i]
                i += 1
            leaf = leaf.next
            i = 0

    # ----------------------------------------------------------- self-check

    def check(self) -> None:
        """Verify every structural rule of the tree. Raises AssertionError if broken.

        Used by the tests after random inserts; it is the tree's own proof that
        it is still a valid B+tree.
        """
        leaves: list[_Leaf] = []

        def visit(node, low, high, depth: int) -> int:
            keys = node.keys
            if node is not self.root and not keys:
                raise AssertionError("empty non-root node")
            if len(keys) > self.order:
                raise AssertionError("node has too many keys")
            for a, b in zip(keys, keys[1:], strict=False):
                if not a < b:
                    raise AssertionError("keys out of order inside a node")
            if keys and low is not None and keys[0] < low:
                raise AssertionError("key below the range its parent allows")
            if keys and high is not None and not keys[-1] < high:
                raise AssertionError("key above the range its parent allows")
            if isinstance(node, _Leaf):
                if len(node.rows) != len(keys) or any(not r for r in node.rows):
                    raise AssertionError("leaf keys and row lists do not line up")
                leaves.append(node)
                return depth
            if len(node.children) != len(keys) + 1:
                raise AssertionError("internal node has the wrong number of children")
            bounds = [low, *keys, high]
            depths = {
                visit(child, bounds[i], bounds[i + 1], depth + 1)
                for i, child in enumerate(node.children)
            }
            if len(depths) != 1:
                raise AssertionError("leaves are at different depths")
            return depths.pop()

        depth = visit(self.root, None, None, 1)
        if depth != self.height:
            raise AssertionError("recorded height is wrong")
        chained = []
        leaf: _Leaf | None = self._first_leaf()
        while leaf is not None:
            chained.append(leaf)
            leaf = leaf.next
        if chained != leaves:
            raise AssertionError("leaf chain does not visit the leaves in order")
        if sum(len(r) for leaf in leaves for r in leaf.rows) != self.entries:
            raise AssertionError("entry count is wrong")
