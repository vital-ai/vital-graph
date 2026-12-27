"""The write-path histogram rebuild is gated on growth, not batch size (`issues/377`).

The rebuild scans the whole space inside the write's transaction, under the
caller's entity lock. Gated on `>= 10,000` quads alone, every decision-sized
write into a large production space paid a 10-103 s rebuild. A batch is a bulk
load only relative to what the space already holds.
"""

from vitalgraph.db.sparql_sql.sync_value_stats import (
    WRITE_REBUILD_MIN_GROWTH, write_rebuilds_histograms)

MIN = 10_000


def test_a_small_batch_never_rebuilds():
    assert not write_rebuilds_histograms(MIN - 1, MIN, 0)
    assert not write_rebuilds_histograms(MIN - 1, MIN, None)


def test_a_large_batch_into_an_empty_or_unanalysed_space_rebuilds():
    assert write_rebuilds_histograms(MIN, MIN, 0)
    assert write_rebuilds_histograms(MIN, MIN, None)


def test_a_decision_sized_write_into_a_large_space_does_not_rebuild():
    # The production shape: ~10,300 quads into a space of tens of millions.
    assert not write_rebuilds_histograms(10_286, MIN, 40_000_000)


def test_a_batch_that_grows_the_space_by_the_threshold_rebuilds():
    before = 100_000
    at = int(WRITE_REBUILD_MIN_GROWTH * before)
    assert write_rebuilds_histograms(at, MIN, before)
    assert not write_rebuilds_histograms(at - 1, MIN, before)
