from knowledge.vector_store import chroma_store


def test_chroma_can_use_shared_http_service(monkeypatch):
    observed = {}

    class FakeClient:
        def get_or_create_collection(self, **kwargs):
            return object()

    def http_client(**kwargs):
        observed.update(kwargs)
        return FakeClient()

    monkeypatch.setattr(chroma_store.chromadb, "HttpClient", http_client)

    chroma_store.ChromaVectorStore(host="chroma.internal", port=8001, ssl=True)

    assert observed["host"] == "chroma.internal"
    assert observed["port"] == 8001
    assert observed["ssl"] is True
