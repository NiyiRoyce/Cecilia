#!/usr/bin/env python3
# rebuild vector index script

"""Script to rebuild the vector index from existing documents."""

import asyncio
import sys
from pathlib import Path
import argparse

# Add the project root to Python path
sys.path.insert(0, str(Path(__file__).parent.parent))

from knowledge.vector_store import ChromaVectorStore
from knowledge.ingestion import DocumentIngestor, TextChunker
from knowledge.embeddings import OpenAIEmbedder
from knowledge.retrieval import KnowledgeRetriever
from config import settings


async def main():
    """Rebuild vector index."""
    parser = argparse.ArgumentParser(description="Rebuild vector index")
    parser.add_argument(
        "--docs-path", default="./docs", help="Path to documentation directory"
    )
    parser.add_argument("--pattern", default="*.md", help="File pattern for documents")
    parser.add_argument(
        "--tenant-id",
        required=True,
        help="Tenant that owns the documents being indexed",
    )

    args = parser.parse_args()

    print("Rebuilding vector index...")

    if not settings.openai_api_key:
        print("Error: OPENAI_API_KEY not set")
        return 1

    # Initialize components
    vector_store = ChromaVectorStore(persist_directory=settings.rag_vector_store_path)
    embedder = OpenAIEmbedder(api_key=settings.openai_api_key)
    retriever = KnowledgeRetriever(vector_store=vector_store, embedder=embedder)
    ingestor = DocumentIngestor(
        chunker=TextChunker(
            chunk_size=settings.rag_chunk_size,
            chunk_overlap=settings.rag_chunk_overlap,
        )
    )

    # Check if docs path exists
    docs_path = Path(args.docs_path)
    if not docs_path.exists():
        print(f"Docs path {docs_path} does not exist. Creating sample docs...")
        docs_path.mkdir(parents=True, exist_ok=True)
        # Create sample docs
        create_sample_docs(docs_path)

    # Re-ingest all documents
    print(f"Ingesting documents from {docs_path}...")
    documents = ingestor.ingest_directory(
        directory_path=str(docs_path),
        file_pattern=args.pattern,
        tenant_id=args.tenant_id,
    )
    if not documents:
        print("No documents found to rebuild")
        return 1

    print(f"Clearing existing index for tenant {args.tenant_id}...")
    if not await retriever.clear_knowledge_base(tenant_id=args.tenant_id):
        print("Failed to clear tenant knowledge base")
        return 1

    success = await retriever.add_documents(documents)

    if not success:
        print("Failed to rebuild tenant knowledge index")
        return 1

    print(f"Rebuild completed. Ingested {len(documents)} document chunks.")

    return 0


def create_sample_docs(docs_path: Path):
    """Create sample documentation files for testing."""
    sample_files = {
        "api.md": "# Cecilia API Documentation\n\nThis is the API documentation for Cecilia.\n\n## Endpoints\n\n- GET /health\n- POST /api/v1/chat\n\n## Authentication\n\nUse API key in headers.",
        "architecture.md": "# Architecture\n\n## Components\n\n- FastAPI app\n- Orchestration router\n- Agent implementations\n- Knowledge base with RAG\n- Memory store\n\n## Data Flow\n\nUser request -> Intent classification -> Agent execution -> Response",
        "deployment.md": "# Deployment\n\n## Requirements\n\n- Python 3.12+\n- Redis for memory\n- ChromaDB for vectors\n\n## Steps\n\n1. Install dependencies\n2. Set environment variables\n3. Run migrations\n4. Start server",
    }

    for filename, content in sample_files.items():
        (docs_path / filename).write_text(content)


if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)
