"""
ml_cv.py
========
Purged, embargoed, time-ordered cross-validation for the ML validator
models (Phase 1 chunk 2, 2026-12-17).

What this replaces: sklearn TimeSeriesSplit over a symbol-major
concatenation. full_df was pd.concat(per-symbol frames,
ignore_index=True), so row order was "all of AAPL, then all of MSFT,
..." and TimeSeriesSplit's contiguous folds sliced SYMBOL BLOCKS, not
time. A fold's test set was whichever few symbols its slice landed in
(measured 2026-10-07: the last fold covered 5 of 30 anchor symbols),
its training set contained other symbols' bars from AFTER the test
bars, and labels whose horizon overlapped the test window leaked the
test period's prices into training. The "out-of-sample" accuracy and
the isotonic calibration fit on those predictions were neither.

Design (López de Prado purged K-fold, adapted):
- Samples from ALL symbols are pooled and ordered by timestamp.
  Folds are contiguous blocks of TIME, so every fold tests every
  symbol that traded in that window.
- Purge: a training sample is dropped if its label window
  [timestamp, label_end] overlaps the test fold's time span -- its
  label was decided by prices inside the test period.
- Embargo: training samples starting within `embargo` AFTER the test
  fold ends are also dropped (serial correlation / overlapping
  feature windows make near-boundary samples near-duplicates of test
  samples). Callers pass embargo >= the label horizon.
- Training samples after the test fold are allowed (standard purged
  K-fold): this CV estimates generalisation and fits calibration; it
  is not a walk-forward backtest of the strategy, and the final model
  trains on all data anyway. Phase 3 walk-forward is where
  train-strictly-before-test is enforced for P&L claims.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def purged_kfold_splits(
    timestamps,
    label_ends,
    n_splits: int = 5,
    embargo: pd.Timedelta = pd.Timedelta(0),
):
    """Yield (train_idx, test_idx) positional index arrays.

    timestamps / label_ends: array-like of datetimes, one per sample,
    in the caller's row order (need not be sorted). label_end is when
    the sample's label was decided (labels.triple_barrier_labels);
    samples with NaT label_end should be dropped before calling.
    """
    ts = pd.DatetimeIndex(pd.to_datetime(timestamps))
    ends = pd.DatetimeIndex(pd.to_datetime(label_ends))
    n = len(ts)
    if n == 0:
        return
    if len(ends) != n:
        raise ValueError("timestamps and label_ends must align")

    order = np.argsort(ts.to_numpy(), kind="stable")
    # Contiguous time blocks over the pooled, time-sorted samples.
    fold_bounds = np.linspace(0, n, n_splits + 1).astype(int)

    # asi8 units follow the index resolution (us in pandas 2.x/3.x
    # defaults) -- normalise to ns so the embargo arithmetic is in
    # the same unit. (A us/ns mixup here made the embargo 1000x too
    # wide and emptied the first fold's training set.)
    ts_ns = ts.as_unit("ns").asi8
    ends_ns = ends.as_unit("ns").asi8
    embargo_ns = int(pd.Timedelta(embargo).value)

    for k in range(n_splits):
        test_pos = order[fold_bounds[k]:fold_bounds[k + 1]]
        if len(test_pos) == 0:
            continue
        test_start = ts_ns[test_pos].min()
        test_end = ts_ns[test_pos].max()

        is_test = np.zeros(n, dtype=bool)
        is_test[test_pos] = True

        # Purge: label window [ts, label_end] overlaps [test_start, test_end].
        overlaps = (ts_ns <= test_end) & (ends_ns >= test_start)
        # Embargo: starts in (test_end, test_end + embargo].
        embargoed = (ts_ns > test_end) & (ts_ns <= test_end + embargo_ns)

        train_idx = np.where(~is_test & ~overlaps & ~embargoed)[0]
        yield train_idx, np.sort(test_pos)
