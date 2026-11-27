"""知识库文档、分块、向量SQL；文档与块在同一事务中写入。"""
from contextlib import contextmanager
from uuid import uuid4
from psycopg.errors import UniqueViolation
from langchain_core.documents import Document
from app.db import open_db
from app.errors import AppError


def to_document(row):
    did = str(row["document_id"])
    return Document(page_content=row["content"], metadata={
        "source": f"{row['filename']} [document:{did}]",
        "filename": row["filename"], "document_id": did, "chunk_id": row["chunk_id"],
    })


class DocumentRepository:
    def __init__(self, *, temporary_connection=None):
        self._temporary_connection = temporary_connection
        schema = "study" if temporary_connection is None else "pg_temp"
        self._documents_table = f"{schema}.api_documents"
        self._chunks_table = f"{schema}.api_document_chunks"

    @contextmanager
    def _connection(self):
        if self._temporary_connection is None:
            with open_db() as conn:
                yield conn
            return
        # The caller owns this session, so its temporary tables survive each transaction.
        with self._temporary_connection.transaction():
            yield self._temporary_connection

    def setup(self):
        with self._connection() as conn:
            table_kind = "TABLE"
            if self._temporary_connection is None:
                conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            else:
                table_kind = "TEMP TABLE"
            conn.execute(f"""CREATE {table_kind} IF NOT EXISTS {self._documents_table} (
                id UUID PRIMARY KEY, filename TEXT UNIQUE NOT NULL,
                content_fingerprint TEXT NOT NULL, embedding_model TEXT NOT NULL,
                chunk_count INTEGER NOT NULL CHECK(chunk_count>0),
                created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            conn.execute(f"""CREATE {table_kind} IF NOT EXISTS {self._chunks_table} (
                document_id UUID NOT NULL REFERENCES {self._documents_table}(id) ON DELETE CASCADE,
                chunk_id INTEGER NOT NULL CHECK(chunk_id>0), content TEXT NOT NULL,
                embedding vector(1024) NOT NULL,
                PRIMARY KEY(document_id,chunk_id)
            )""")

    def exists(self, name):
        with self._connection() as conn:
            return conn.execute(f"SELECT 1 FROM {self._documents_table} WHERE filename=%s",
                                (name,)).fetchone() is not None

    def list(self):
        with self._connection() as conn:
            return conn.execute(f"""SELECT id,filename,content_fingerprint,embedding_model,
                chunk_count,created_at FROM {self._documents_table} ORDER BY created_at,id
                LIMIT 100""").fetchall()

    def insert(self, name, digest, model, chunks, encoded):
        did = uuid4()
        try:
            with self._connection() as conn:
                row = conn.execute(f"""INSERT INTO {self._documents_table}
                    (id,filename,content_fingerprint,embedding_model,chunk_count)
                    VALUES (%s,%s,%s,%s,%s) RETURNING *""",
                    (did, name, digest, model, len(chunks))).fetchone()
                for index, (chunk, vector) in enumerate(zip(chunks, encoded, strict=True), 1):
                    conn.execute(f"""INSERT INTO {self._chunks_table}
                        (document_id,chunk_id,content,embedding)
                        VALUES (%s,%s,%s,CAST(%s AS vector))""",
                        (did, index, chunk.page_content, vector))
        except UniqueViolation as exc:
            raise AppError(409, "document_exists", "同名文档已存在，本课不自动覆盖。") from exc
        return row

    def delete(self, did):
        with self._connection() as conn:
            row = conn.execute(f"DELETE FROM {self._documents_table} WHERE id=%s RETURNING id",
                               (did,)).fetchone()
            if row is None:
                raise AppError(404, "document_not_found", "文档不存在。")

    def chunks(self):
        with self._connection() as conn:
            return conn.execute(f"""SELECT d.id AS document_id,d.filename,d.embedding_model,
                c.chunk_id,c.content FROM {self._chunks_table} c
                JOIN {self._documents_table} d ON d.id=c.document_id
                ORDER BY d.id,c.chunk_id""").fetchall()

    def vector_hits(self, encoded, model, limit=5):
        with self._connection() as conn:
            rows = conn.execute(f"""SELECT d.id AS document_id,d.filename,c.chunk_id,c.content,
                1-(c.embedding <=> CAST(%s AS vector)) AS score
                FROM {self._chunks_table} c
                JOIN {self._documents_table} d ON d.id=c.document_id
                WHERE d.embedding_model=%s
                ORDER BY c.embedding <=> CAST(%s AS vector),d.id,c.chunk_id LIMIT %s""",
                (encoded, model, encoded, limit)).fetchall()
        return [(float(row["score"]), to_document(row)) for row in rows]
