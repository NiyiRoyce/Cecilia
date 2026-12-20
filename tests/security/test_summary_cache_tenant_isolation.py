from memory.summarizer import SummaryCache


def test_summary_cache_is_scoped_by_tenant():
    cache = SummaryCache()
    cache.set_summary("same-session", 2, "tenant A summary", tenant_id="tenant-a")
    cache.set_summary("same-session", 2, "tenant B summary", tenant_id="tenant-b")

    assert (
        cache.get_summary("same-session", 2, tenant_id="tenant-a") == "tenant A summary"
    )
    assert (
        cache.get_summary("same-session", 2, tenant_id="tenant-b") == "tenant B summary"
    )

    cache.invalidate("same-session", tenant_id="tenant-a")
    assert cache.get_summary("same-session", 2, tenant_id="tenant-a") is None
    assert (
        cache.get_summary("same-session", 2, tenant_id="tenant-b") == "tenant B summary"
    )
