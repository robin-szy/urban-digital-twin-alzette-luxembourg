"""
Fix 2: node values (heights, depths, speeds) are computed only for the drawn nodes.

flood_grid._node_values_at must give, at the drawn nodes, bit for bit the values the whole-grid
computation gave there. The reference is a verbatim copy of _node_values as it was before the change
(2026-12-09), applied as _mesh applied it: np.where(own, values, nan), then indexed at the used nodes.
Small seeded grids with NaNs, factors 1 to 3.
"""
import numpy as np
import pytest

from eddie_water_level import flood_grid


def _reference_blocks(array, factor, rows, cols):
    return array[: rows * factor, : cols * factor].reshape(rows, factor, cols, factor)


def _reference_node_values(values, factor, rows, cols, reduce):
    """flood_grid._node_values before 2026-12-09, verbatim."""
    blocks = _reference_blocks(values, factor, rows, cols)
    with np.errstate(invalid="ignore"):
        if reduce == "max":
            per_cell = np.fmax.reduce(np.fmax.reduce(blocks, axis=3), axis=1)
        else:
            counts = np.isfinite(blocks).sum(axis=(1, 3))
            per_cell = np.where(counts > 0, np.nansum(blocks, axis=(1, 3)) / np.maximum(counts, 1), np.nan)
    padded = np.pad(per_cell, 1, constant_values=np.nan)
    picks = [padded[dr: dr + rows + 1, dc: dc + cols + 1] for dr in (0, 1) for dc in (0, 1)]
    if reduce == "max":
        out = picks[0]
        for pick in picks[1:]:
            out = np.fmax(out, pick)
        return out
    stack = np.stack(picks)
    counts = np.isfinite(stack).sum(axis=0)
    return np.where(counts > 0, np.nansum(stack, axis=0) / np.maximum(counts, 1), np.nan)


def _used_nodes(layer_cells):
    """The nodes of the drawn cells, as _mesh computes them (row-major order)."""
    rows, cols = layer_cells.shape
    used = np.zeros((rows + 1, cols + 1), dtype=bool)
    for dr in (0, 1):
        for dc in (0, 1):
            used[dr: dr + rows, dc: dc + cols] |= layer_cells
    return used


def _sample(seed, rows, cols, factor, extra=0, nan_share=0.3, cell_share=0.25):
    """Computation-grid values (float32 with NaN), an own mask and drawn mesh cells."""
    rng = np.random.default_rng(seed)
    shape = (rows * factor + extra, cols * factor + extra)
    values = rng.uniform(250.0, 320.0, shape).astype("float32")
    values[rng.random(shape) < nan_share] = np.nan
    own = rng.random(shape) < 0.7
    layer_cells = rng.random((rows, cols)) < cell_share
    return values, own, layer_cells


def _assert_same(values, own, layer_cells, factor, reduce):
    rows, cols = layer_cells.shape
    used = _used_nodes(layer_cells)
    expected = _reference_node_values(np.where(own, values, np.nan), factor, rows, cols, reduce).ravel()[used.ravel()]
    node_rows, node_cols = np.divmod(np.flatnonzero(used.ravel()), cols + 1)
    actual = flood_grid._node_values_at(values, own, factor, rows, cols, reduce, node_rows, node_cols)  # pylint: disable=protected-access
    assert actual.shape == expected.shape
    assert actual.dtype == expected.dtype, (actual.dtype, expected.dtype)
    # Bit for bit, NaN included.
    assert np.array_equal(actual.view(np.uint8), expected.view(np.uint8)), np.flatnonzero(~((actual == expected) | (np.isnan(actual) & np.isnan(expected))))


@pytest.mark.parametrize("reduce", ["max", "mean"])
@pytest.mark.parametrize("factor", [1, 2, 3])
@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_random_grids(seed, factor, reduce):
    values, own, layer_cells = _sample(seed, 30, 40, factor)
    _assert_same(values, own, layer_cells, factor, reduce)


@pytest.mark.parametrize("reduce", ["max", "mean"])
def test_grid_not_a_multiple_of_the_factor(reduce):
    """Computation rows and columns past the last whole mesh cell are left out, as before."""
    values, own, layer_cells = _sample(5, 30, 40, 2, extra=1)
    _assert_same(values, own, layer_cells, 2, reduce)


@pytest.mark.parametrize("reduce", ["max", "mean"])
def test_dense_and_sparse_layers(reduce):
    for share in (0.01, 0.95):
        values, own, layer_cells = _sample(6, 30, 40, 2, cell_share=share)
        _assert_same(values, own, layer_cells, 2, reduce)


@pytest.mark.parametrize("reduce", ["max", "mean"])
def test_empty_layer(reduce):
    values, own, layer_cells = _sample(7, 30, 40, 2)
    layer_cells[:] = False
    _assert_same(values, own, layer_cells, 2, reduce)


@pytest.mark.parametrize("reduce", ["max", "mean"])
def test_border_nodes(reduce):
    """Drawn cells along every edge and in the corners of the grid."""
    values, own, layer_cells = _sample(8, 30, 40, 2, cell_share=0.0)
    layer_cells[0, :] = layer_cells[-1, :] = layer_cells[:, 0] = layer_cells[:, -1] = True
    _assert_same(values, own, layer_cells, 2, reduce)


@pytest.mark.parametrize("reduce", ["max", "mean"])
def test_single_cell(reduce):
    for row, col in ((0, 0), (12, 17), (29, 39)):
        values, own, layer_cells = _sample(9, 30, 40, 2, cell_share=0.0)
        layer_cells[row, col] = True
        _assert_same(values, own, layer_cells, 2, reduce)


@pytest.mark.parametrize("reduce", ["max", "mean"])
def test_all_nan_and_no_own_cells(reduce):
    values, own, layer_cells = _sample(10, 30, 40, 2)
    _assert_same(np.full_like(values, np.nan), own, layer_cells, 2, reduce)
    _assert_same(values, np.zeros_like(own), layer_cells, 2, reduce)


@pytest.mark.parametrize("reduce", ["max", "mean"])
def test_values_of_mixed_magnitude(reduce):
    """Values whose float32 sum depends on the order of the additions."""
    rng = np.random.default_rng(11)
    values, own, layer_cells = _sample(11, 30, 40, 2)
    values = (values * rng.choice([1e-3, 1.0, 1e4], values.shape)).astype("float32")
    _assert_same(values, own, layer_cells, 2, reduce)
