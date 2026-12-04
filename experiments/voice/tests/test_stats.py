import pytest

from experiments.voice.eval.stats import normalize_words, percentile, wilson, word_errors


@pytest.mark.parametrize('k, n, lo, hi', [
    (0, 10, 0.0, 0.2775), (10, 10, 0.7225, 1.0), (5, 10, 0.2366, 0.7634), (1, 1, 0.2065, 1.0),
])
def test_wilson_known_values(k, n, lo, hi):
    got = wilson(k, n)
    assert got[0] == pytest.approx(lo, abs=1e-4) and got[1] == pytest.approx(hi, abs=1e-4)


def test_wilson_edge_cases():
    assert wilson(0, 0) is None
    with pytest.raises(ValueError):
        wilson(3, 2)


def test_percentile_linear_interpolation():
    assert percentile([], 50) is None
    assert percentile([5], 95) == 5
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile([10, 20, 30, 40, 50], 95) == pytest.approx(48)
    assert percentile([3, 1, 2], 0) == 1 and percentile([3, 1, 2], 100) == 3
    with pytest.raises(ValueError):
        percentile([1], 101)


def test_normalize_words_keeps_clock_times_and_apostrophes():
    assert normalize_words("Add it, at 4:30 PM -- don't forget!") == ['add', 'it', 'at', '4:30', 'pm', "don't", 'forget']


@pytest.mark.parametrize('ref, hyp, errors, words', [
    ('add it on thursday', 'add it on thursday', 0, 4),
    ('add it on thursday', 'add it on friday', 1, 4),       # substitution
    ('add it on thursday', 'add on thursday', 1, 4),        # deletion
    ('add it on thursday', 'add it now on thursday', 1, 4), # insertion
    ('Stop.', 'stop', 0, 1),
    ('stop', '', 1, 1),
    ('', 'uh', 1, 0),
])
def test_word_errors(ref, hyp, errors, words):
    assert word_errors(ref, hyp) == (errors, words)
