"""Dashboard routing and user interactions against the isolated board server."""
from test_p1_pages import tree, run


def test_dashboard_real_page_state_search_reveal_and_failure(tree):
    d = run(tree, "agentdashboard")
    assert d["open"] and d["buckets"] == ["attention", "working", "done"]
    assert "job_recent_unrelated" in d["cards"]
    assert "sess_dev" not in d["cards"] and "job_nobot" not in d["cards"]
    assert d["closedAfterReveal"] and d["revealed"]["focus"]
    assert d["search"] == ["job_recent_unrelated"]
    assert "沒有符合" in d["emptySearch"]
    assert d["idleHidden"] and "<img onerror=alert(1)>" in d["idleText"]
    assert d["failInAttention"] and "15 分鐘" in d["stale"]
    assert d["oldFailure"] and "未更新" in d["staleBadge"]
    assert "更新失敗" in d["failedRefresh"] and "TEST_UNAVAILABLE" in d["failedRefresh"]
    assert d["closed"] and d["writes"] == 0 and d["violations"] == []
