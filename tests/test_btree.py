import random

import pytest

from sqlmini.btree import BPlusTree
from sqlmini.values import sort_key


def brute_range(pairs, low, high, low_inc, high_inc):
    out = []
    for key, row in sorted(pairs):
        if low is not None and (key < low or (key == low and not low_inc)):
            continue
        if high is not None and (key > high or (key == high and not high_inc)):
            continue
        out.append(row)
    return out


def test_empty_tree():
    tree = BPlusTree()
    tree.check()
    assert len(tree) == 0 and tree.search((1, 5)) == [] and list(tree.range()) == []


def test_order_must_be_sane():
    with pytest.raises(ValueError):
        BPlusTree(order=2)


@pytest.mark.parametrize("order", [3, 4, 5, 32])
def test_random_inserts_match_a_sorted_list(order):
    rng = random.Random(order)
    tree = BPlusTree(order)
    pairs = []
    for row in range(1500):
        key = sort_key(rng.randrange(200))
        tree.insert(key, row)
        pairs.append((key, row))
        if row % 97 == 0:
            tree.check()
    tree.check()
    assert len(tree) == 1500
    assert list(tree.range()) == [row for _, row in sorted(pairs)]
    for value in range(-2, 203):
        assert sorted(tree.search(sort_key(value))) == [r for k, r in pairs if k == sort_key(value)]
    for _ in range(300):
        low = sort_key(rng.randrange(-5, 205)) if rng.random() < 0.8 else None
        high = sort_key(rng.randrange(-5, 205)) if rng.random() < 0.8 else None
        low_inc, high_inc = rng.random() < 0.5, rng.random() < 0.5
        assert list(tree.range(low, high, low_inc, high_inc)) == brute_range(
            pairs, low, high, low_inc, high_inc
        )


def test_tree_grows_in_height_and_stays_balanced():
    tree = BPlusTree(order=3)
    for i in range(1000):
        tree.insert(sort_key(i), i)
    tree.check()
    assert tree.height >= 5
    assert list(tree.range(sort_key(10), sort_key(13))) == [10, 11, 12, 13]


@pytest.mark.parametrize("order_of_insert", ["ascending", "descending", "shuffled"])
def test_insert_orders(order_of_insert):
    values = list(range(500))
    if order_of_insert == "descending":
        values.reverse()
    elif order_of_insert == "shuffled":
        random.Random(1).shuffle(values)
    tree = BPlusTree(order=4)
    for i in values:
        tree.insert(sort_key(i), i)
    tree.check()
    assert list(tree.range()) == list(range(500))


def test_duplicates_share_one_key_and_keep_insert_order():
    tree = BPlusTree(order=3)
    for row in range(100):
        tree.insert(sort_key("same"), row)
    tree.check()
    assert tree.search(sort_key("same")) == list(range(100))
    assert tree.height == 1


def test_mixed_types_follow_sql_order():
    tree = BPlusTree(order=3)
    values = [3, "b", 2.5, "a", -1, "", 3.0, 10**18, "é", "😀", "B"]
    for row, value in enumerate(values):
        tree.insert(sort_key(value), row)
    tree.check()
    in_order = [values[row] for row in tree.range()]
    assert in_order == [-1, 2.5, 3, 3.0, 10**18, "", "B", "a", "b", "é", "😀"]
    assert sorted(tree.search(sort_key(3))) == [0, 6]  # 3 and 3.0 are one key
    # every number is below every text value
    assert [values[r] for r in tree.range(high=sort_key(""), high_inclusive=False)] == [
        -1,
        2.5,
        3,
        3.0,
        10**18,
    ]


def test_range_edge_cases():
    tree = BPlusTree(order=3)
    for i in range(0, 100, 2):
        tree.insert(sort_key(i), i)
    assert list(tree.range(sort_key(51), sort_key(51))) == []
    assert list(tree.range(sort_key(50), sort_key(50))) == [50]
    assert list(tree.range(sort_key(50), sort_key(50), False, True)) == []
    assert list(tree.range(sort_key(60), sort_key(40))) == []
    assert list(tree.range(sort_key(1000))) == []
    assert list(tree.range(high=sort_key(-1))) == []
    assert list(tree.range(sort_key(95))) == [96, 98]


def test_fifty_thousand_rows():
    tree = BPlusTree()
    rng = random.Random(7)
    keys = [rng.randrange(10_000) for _ in range(50_000)]
    for row, key in enumerate(keys):
        tree.insert(sort_key(key), row)
    tree.check()
    assert len(tree) == 50_000
    assert sorted(tree.search(sort_key(keys[0]))) == [r for r, k in enumerate(keys) if k == keys[0]]
    expected = sum(1 for k in keys if 100 <= k < 200)
    assert sum(1 for _ in tree.range(sort_key(100), sort_key(200), True, False)) == expected


def test_check_notices_a_broken_tree():
    tree = BPlusTree(order=3)
    for i in range(50):
        tree.insert(sort_key(i), i)
    leaf = tree._first_leaf()
    leaf.keys[0], leaf.keys[1] = leaf.keys[1], leaf.keys[0]
    with pytest.raises(AssertionError):
        tree.check()
