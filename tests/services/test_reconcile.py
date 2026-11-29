from haven_cli.services.reconcile import classify


def test_classify_tri_state():
    assert classify(15, 15, 5) == "proven"
    assert classify(13, 15, 5) == "degraded"
    assert classify(5, 15, 5) == "degraded"
    assert classify(4, 15, 5) == "degraded"
    assert classify(1, 15, 5) == "degraded"
    assert classify(0, 15, 1) == "failed"
