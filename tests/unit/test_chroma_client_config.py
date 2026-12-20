from knowledge.vector_store import chroma_store


def test_chroma_can_use_shared_http_service(monkeypatch):
    observed = {}

    class FakeCollection:
        metadata = {}

        def modify(self, **kwargs):
            pass

    class FakeClient:
        def get_or_create_collection(self, **kwargs):
            return FakeCollection()

    def http_client(**kwargs):
        observed.update(kwargs)
        return FakeClient()

    monkeypatch.setattr(chroma_store.chromadb, "HttpClient", http_client)

    chroma_store.ChromaVectorStore(host="chroma.internal", port=8001, ssl=True)

    assert observed["host"] == "chroma.internal"
    assert observed["port"] == 8001
    assert observed["ssl"] is True


def test_existing_collection_metadata_is_rebranded(monkeypatch):
    observed = {}

    class FakeCollection:
        metadata = {
            "description": "AI Support Agent Knowledge Base",
            "tenant": "shared",
        }

        def modify(self, **kwargs):
            observed.update(kwargs)

    class FakeClient:
        def get_or_create_collection(self, **kwargs):
            return FakeCollection()

    monkeypatch.setattr(
        chroma_store.chromadb, "PersistentClient", lambda **kwargs: FakeClient()
    )

    chroma_store.ChromaVectorStore(persist_directory="/tmp/cecilia-test")

    assert observed["metadata"] == {
        "description": "Cecilia Knowledge Base",
        "tenant": "shared",
    }
