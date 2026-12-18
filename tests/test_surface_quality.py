"""Offline tests for gravel quality tagging (work-plan Task 3c).

Pure tag -> bucket mapping, no network.
"""

from windroute.surface import classify_quality_tags


def test_good_gravel_surfaces():
    assert classify_quality_tags({"surface": "fine_gravel"}) == "good"
    assert classify_quality_tags({"surface": "compacted"}) == "good"


def test_good_gravel_tracktype():
    assert classify_quality_tags({"tracktype": "grade2"}) == "good"
    assert classify_quality_tags({"tracktype": "grade3"}) == "good"


def test_unrideable_surfaces():
    assert classify_quality_tags({"surface": "mud"}) == "bad"
    assert classify_quality_tags({"surface": "ground"}) == "bad"
    assert classify_quality_tags({"surface": "sand"}) == "bad"


def test_unrideable_tracktype_and_smoothness():
    assert classify_quality_tags({"tracktype": "grade5"}) == "bad"
    assert classify_quality_tags({"smoothness": "very_horrible"}) == "bad"


def test_bad_beats_good():
    # a way tagged both nice-surface and awful-smoothness reads as bad (safety)
    assert classify_quality_tags({"surface": "compacted",
                                  "smoothness": "impassable"}) == "bad"


def test_none_for_plain_or_paved():
    assert classify_quality_tags({"surface": "asphalt"}) is None
    assert classify_quality_tags({"highway": "residential"}) is None
    assert classify_quality_tags({"tracktype": "grade1"}) is None   # solid, not graded gravel
