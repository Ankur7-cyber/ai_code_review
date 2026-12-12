import hashlib
import re
from io import BytesIO

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from pypdf import PdfReader

from app.rag.knowledge_base import seed_knowledge_base
from app.rag.vector_store import collection, search_knowledge

router = APIRouter(prefix="/rag", tags=["RAG"])

MAX_FILE_SIZE = 25 * 1024 * 1024  # 25 MB
CHUNK_SIZE = 1200
CHUNK_OVERLAP = 200


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=5000)
    limit: int = Field(default=3, ge=1, le=10)


def split_text(text: str) -> list[str]:
    text = re.sub(r"\s+", " ", text).strip()

    if not text:
        return []

    chunks = []
    start = 0

    while start < len(text):
        end = min(start + CHUNK_SIZE, len(text))
        chunks.append(text[start:end])

        if end == len(text):
            break

        start = end - CHUNK_OVERLAP

    return chunks


@router.post("/initialize")
def initialize_knowledge():
    try:
        return seed_knowledge_base()
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail="Failed to initialize the knowledge base",
        ) from exc


@router.post("/search")
def retrieve_knowledge(request: SearchRequest):
    try:
        results = search_knowledge(
            request.query,
            limit=request.limit,
        )

        return {
            "query": request.query,
            "results_count": len(results),
            "results": results,
        }
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail="Knowledge retrieval failed",
        ) from exc


@router.post("/upload")
async def upload_book(file: UploadFile = File(...)):
    filename = (file.filename or "").replace("\\", "/").split("/")[-1]

    if not filename.lower().endswith(".pdf"):
        raise HTTPException(
            status_code=400,
            detail="Only PDF files are supported.",
        )

    content = await file.read(MAX_FILE_SIZE + 1)

    if not content:
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")

    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(
            status_code=413,
            detail="PDF is too large. Maximum size is 25 MB.",
        )

    if not content.startswith(b"%PDF-"):
        raise HTTPException(
            status_code=400,
            detail="The uploaded file is not a valid PDF.",
        )

    try:
        reader = PdfReader(BytesIO(content))

        if reader.is_encrypted:
            raise HTTPException(
                status_code=400,
                detail="Password-protected PDFs are not supported.",
            )

        source_hash = hashlib.sha256(content).hexdigest()
        ids = []
        documents = []
        metadatas = []

        for page_index, page in enumerate(reader.pages):
            page_text = page.extract_text() or ""

            for chunk_index, chunk in enumerate(split_text(page_text)):
                ids.append(
                    f"book-{source_hash}-p{page_index + 1}-c{chunk_index}"
                )
                documents.append(chunk)
                metadatas.append({
                    "category": "book",
                    "source": filename[:200],
                    "source_hash": source_hash,
                    "page": page_index + 1,
                    "chunk_index": chunk_index,
                })

        if not documents:
            raise HTTPException(
                status_code=400,
                detail=(
                    "No extractable text was found. "
                    "This may be a scanned PDF requiring OCR."
                ),
            )

        # Insert in batches so large books do not create one huge request.
        batch_size = 100

        for start in range(0, len(documents), batch_size):
            end = start + batch_size

            collection.upsert(
                ids=ids[start:end],
                documents=documents[start:end],
                metadatas=metadatas[start:end],
            )

        return {
            "message": "PDF indexed successfully",
            "filename": filename,
            "pages": len(reader.pages),
            "chunks_indexed": len(documents),
            "total_chunks_in_knowledge_base": collection.count(),
        }

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail="Could not process this PDF. Check that it is valid and readable.",
        ) from exc


@router.get("/status")
def knowledge_base_status():
    return {
        "collection": collection.name,
        "total_chunks": collection.count(),
    }