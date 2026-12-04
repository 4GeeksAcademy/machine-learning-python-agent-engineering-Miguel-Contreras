"""Retrieval-augmented search for Banco Faro documentation."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any
from uuid import uuid5, NAMESPACE_URL

import requests
from dotenv import load_dotenv
from langchain_text_splitters import (
    MarkdownHeaderTextSplitter,
    RecursiveCharacterTextSplitter,
)
from qdrant_client import QdrantClient, models


ROOT = Path(__file__).resolve().parents[1]
DOCS_DIR = ROOT / "data" / "raw" / "docs"
QDRANT_DIR = ROOT / "models" / "qdrant_faro"
COLLECTION_NAME = "banco_faro"
AVISO_FIESTAS = "aviso-fiestas.md"
AVISO_SECTION = "Aviso de horarios especiales de los Espacios Faro"
_qdrant_client: QdrantClient | None = None
load_dotenv(ROOT / ".env")


def _setting(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Falta la variable de entorno {name!r} en .env")
    return value.rstrip("/")


def _embedding(texts: list[str]) -> list[list[float]]:
    response = requests.post(
        f"{_setting('LLM_API_URL')}/v1/embeddings",
        headers={"Authorization": f"Bearer {_setting('LLM_API_KEY')}"},
        json={"model": _setting("EMBEDDING_MODEL"), "input": texts},
        timeout=120,
    )
    response.raise_for_status()
    payload = response.json()
    data = payload.get("data")
    if not isinstance(data, list) or len(data) != len(texts):
        raise RuntimeError("La respuesta de embeddings no contiene un vector por texto")
    return [item["embedding"] for item in sorted(data, key=lambda item: item["index"])]


def _get_qdrant_client() -> QdrantClient:
    global _qdrant_client
    if _qdrant_client is None:
        _qdrant_client = QdrantClient(path=str(QDRANT_DIR))
    return _qdrant_client


def _document_chunks() -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    for path in sorted(DOCS_DIR.glob("*.md")):
        idioma = "en" if path.name == "international-clients.md" else "es"
        content = path.read_text(encoding="utf-8")
        if path.name == AVISO_FIESTAS:
            splitter = RecursiveCharacterTextSplitter(
                chunk_size=900, chunk_overlap=120
            )
            documents = splitter.create_documents(
                [content], [{"seccion": AVISO_SECTION}]
            )
        else:
            splitter = MarkdownHeaderTextSplitter(
                headers_to_split_on=[
                    ("#", "Header 1"),
                    ("##", "Header 2"),
                    ("###", "Header 3"),
                ],
                strip_headers=True,
            )
            documents = splitter.split_text(content)

        document_title = next(
            (line.removeprefix("#").strip() for line in content.splitlines()
             if line.startswith("#")),
            path.stem.replace("-", " ").title(),
        )
        for document in documents:
            section = (
                document.metadata.get("Header 3")
                or document.metadata.get("Header 2")
                or document.metadata.get("Header 1")
                or document.metadata.get("seccion")
                or document_title
            )
            text = f"Documento: {document_title}\nSección: {section}\n\n{document.page_content}"
            chunks.append(
                {
                    "texto": text,
                    "fuente": path.name,
                    "seccion": section,
                    "idioma": idioma,
                }
            )
    return chunks


def reconstruir() -> int:
    chunks = _document_chunks()
    if not chunks:
        raise RuntimeError(f"No se encontraron documentos Markdown en {DOCS_DIR}")
    vectors = _embedding([chunk["texto"] for chunk in chunks])
    client = _get_qdrant_client()
    client.recreate_collection(
        collection_name=COLLECTION_NAME,
        vectors_config=models.VectorParams(
            size=len(vectors[0]), distance=models.Distance.COSINE
        ),
    )
    points = [
        models.PointStruct(
            id=str(uuid5(NAMESPACE_URL, f"{chunk['fuente']}:{index}")),
            vector=vector,
            payload=chunk,
        )
        for index, (chunk, vector) in enumerate(zip(chunks, vectors))
    ]
    client.upsert(collection_name=COLLECTION_NAME, points=points)
    print(f"Chunks almacenados: {len(chunks)}")
    return len(chunks)


def buscar(
    pregunta: str, k: int = 3, idioma: str | None = None, min_score: float = 0.52
) -> list[dict[str, Any]]:
    client = _get_qdrant_client()
    vector = _embedding([pregunta])[0]
    query_filter = (
        models.Filter(must=[models.FieldCondition(
            key="idioma", match=models.MatchValue(value=idioma)
        )])
        if idioma
        else None
    )
    result = client.query_points(
        collection_name=COLLECTION_NAME,
        query=vector,
        query_filter=query_filter,
        limit=k,
        with_payload=True,
    )
    return [
        {
            "score": point.score,
            "fuente": point.payload["fuente"],
            "seccion": point.payload["seccion"],
            "texto": point.payload["texto"],
        }
        for point in result.points
        if point.score >= min_score
    ]


def _answer(pregunta: str, resultados: list[dict[str, Any]]) -> str:
    contexto = "\n\n".join(
        f"[{item['fuente']} — {item['seccion']}]\n{item['texto']}"
        for item in resultados
    )
    prompt = (
        "Responde usando únicamente el contexto. Si no basta, dilo claramente. "
        "Cita cada afirmación con [fuente — sección].\n\n"
        f"Contexto:\n{contexto}\n\nPregunta: {pregunta}"
    )
    response = requests.post(
        f"{_setting('LLM_API_URL')}/v1/chat/completions",
        headers={"Authorization": f"Bearer {_setting('LLM_API_KEY')}"},
        json={
            "model": _setting("LLM_MODEL"),
            "messages": [
                {"role": "system", "content": "Eres el asistente de Banco Faro."},
                {"role": "user", "content": prompt},
            ],
        },
        timeout=120,
    )
    response.raise_for_status()
    return response.json()["choices"][0]["message"]["content"]


def responder(pregunta: str) -> str:
    resultados = buscar(pregunta)
    if not resultados:
        return "No tengo información suficiente en los documentos de Banco Faro."

    respuesta = _answer(pregunta, resultados)
    fuentes = "\n".join(
        f"- {item['fuente']} — {item['seccion']} (score={item['score']:.4f})"
        for item in resultados
    )
    return f"{respuesta}\n\nFragmentos usados:\n{fuentes}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--reconstruir", action="store_true")
    parser.add_argument("pregunta", nargs="?")
    args = parser.parse_args()
    if args.reconstruir:
        reconstruir()
        return
    if not args.pregunta:
        parser.error("indica una pregunta o usa --reconstruir")
    print(responder(args.pregunta))


if __name__ == "__main__":
    try:
        main()
    except requests.RequestException as exc:
        print(f"Error al llamar al servicio LLM: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc