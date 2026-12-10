from typing import List, Dict, Any, Callable, Optional
import traceback
from sqlalchemy.orm import Session
from src.worker.celery_app import celery_app
from src.database.sql_session import SessionLocal
from src.database.models import KnowledgeDocument, DocumentChunk, KnowledgeBase
from src.processors.multi_doc_parser import MultiDocParser
from src.processors.text_chunker import TextChunker
from src.processors.parent_child_chunker import ParentChildChunker
from src.embedding import get_embedding_service
from src.database.vector_db import MilvusClient
from src.models.vector import VectorRecord
from src.utils.logger import logger
from src.settings import settings
import os
import re

# 进度回调签名: (state, progress_pct, message) -> None
ProgressCallback = Callable[[str, int, str], None]


@celery_app.task(bind=True, name="process_document_task")
def process_document_task(self, doc_id: int):
    """
    Celery task to process a document asynchronously.
    薄封装: 把 Celery 的 self.update_state 包成进度回调,交给纯函数 process_document。
    """
    return process_document(
        doc_id,
        progress=lambda state, pct, msg: self.update_state(
            state=state, meta={'progress': pct, 'message': msg}
        ),
    )


def process_document(doc_id: int, progress: Optional[ProgressCallback] = None) -> str:
    """
    文档处理纯函数(解析→分块→向量化→存 SQL→存 Milvus→更新状态)。

    不依赖 Celery,可被同步路径直接调用(broker 不可用时的降级)。
    progress 为可选进度回调,异步路径传 Celery 的 update_state,同步路径可不传。
    """
    logger.info(f"Starting processing for document ID: {doc_id}")

    # Helper to update task state
    def update_progress(state, progress_pct, message):
        if progress:
            progress(state, progress_pct, message)

    db = SessionLocal()
    try:
        # 1. Fetch Document
        doc = db.query(KnowledgeDocument).filter(KnowledgeDocument.id == doc_id).first()
        if not doc:
            logger.error(f"Document {doc_id} not found in DB")
            return "Document not found"
        
        # If status is already completed, skip (or force re-process if needed)
        # Assuming status 0=Pending/Uploading, 1=Processing, 2=Completed, 3=Failed
        
        # Update status to Processing (1)
        doc.status = 1 
        doc.error_msg = None
        db.commit()
        db.refresh(doc) # Refresh to get latest state
        
        update_progress('PROCESSING', 10, 'Started parsing')

        # 2. Parse File
        if not os.path.exists(doc.file_path):
            # Detailed logging for debugging
            logger.error(f"File not found: {doc.file_path}")
            try:
                dir_path = os.path.dirname(doc.file_path)
                if os.path.exists(dir_path):
                    files_in_dir = os.listdir(dir_path)
                    logger.error(f"Directory {dir_path} exists. Files: {files_in_dir}")
                else:
                    logger.error(f"Directory {dir_path} does not exist.")
                logger.error(f"Current Working Directory: {os.getcwd()}")
            except Exception as e:
                logger.error(f"Error inspecting directory: {e}")
                
            raise FileNotFoundError(f"File not found: {doc.file_path}")

        parser = MultiDocParser()
        # Parse returns a Pydantic Document object
        parsed_doc = parser.parse(doc.file_path)
        
        if hasattr(parsed_doc, 'status') and parsed_doc.status == "failed":
            raise Exception(f"Parsing failed: {getattr(parsed_doc, 'error_message', 'Unknown error')}")
            
        update_progress('PROCESSING', 30, 'Parsing completed, chunking...')
        
        # 3. Chunk Text
        # Priority: Document Config > KB Config > settings 默认值
        kb = db.query(KnowledgeBase).filter(KnowledgeBase.id == doc.kb_id).first()
        
        config = doc.chunking_config or (kb.chunking_config if kb else {})
        # Ensure config is a dict (it might be None or empty)
        if not isinstance(config, dict):
            config = {}
            
        chunk_size = int(config.get("chunk_size", settings.CHUNK_SIZE))
        chunk_overlap = int(config.get("chunk_overlap", settings.CHUNK_OVERLAP))
        chunk_method = str(config.get("chunk_method") or config.get("method") or "recursive").lower()

        # 父子块策略：子块用于 embedding/BM25 索引，父块原文存 metadata.parent_text，
        # 由 HybridRetriever 在检索返回时替换，模型看到的是父块上下文。
        if chunk_method == "parent_child":
            chunker = ParentChildChunker(
                parent_chunk_size=int(config.get("parent_chunk_size", chunk_size)),
                parent_overlap=int(config.get("parent_chunk_overlap", chunk_overlap)),
                child_chunk_size=int(config.get("child_chunk_size", max(chunk_size // 4, 100))),
                child_overlap=int(config.get("child_chunk_overlap", max(chunk_overlap // 4, 0))),
            )
        else:
            chunker = TextChunker(chunk_size=chunk_size, chunk_overlap=chunk_overlap)

        # split_document returns List[Chunk] (Pydantic models)
        # PDF 按真实页边界切分，避免跨页 chunk 的引用页码失真。
        if doc.file_type == "pdf":
            parts = re.split(r"\[Page (\d+)\]", parsed_doc.content or "")
            pages = [(int(parts[i]), parts[i + 1]) for i in range(1, len(parts), 2)]
            chunks = chunker.split_text_with_pages(pages, parsed_doc.id, parsed_doc.metadata.source)
        else:
            chunks = chunker.split_document(parsed_doc)
        
        doc.chunk_count = len(chunks)
        db.commit()
        
        if not chunks:
             logger.warning(f"No chunks created for doc {doc_id}")
             db.query(DocumentChunk).filter(DocumentChunk.doc_id == doc.id).delete()
             # Treat as completed but empty
             doc.status = 2
             db.commit()
             return "Completed (No content)"
        
        if config.get("retrieval_mode", "hybrid") == "bm25":
            db.query(DocumentChunk).filter(DocumentChunk.doc_id == doc.id).delete()
            for chunk in chunks:
                db.add(DocumentChunk(
                    chunk_uid=chunk.id, doc_id=doc.id, content=chunk.text,
                    page_num=chunk.metadata.page, vector_id="",  # 本地模式没有向量记录
                    parent_uid=chunk.metadata.parent_id, parent_text=chunk.metadata.parent_text,
                ))
            doc.status = 2
            db.commit()
            update_progress('SUCCESS', 100, 'Local keyword retrieval ready (no embeddings)')
            return "Success (BM25 only)"

        update_progress('PROCESSING', 50, f'Generated {len(chunks)} chunks, embedding...')

        # 4. Generate Embeddings
        embedding_service = get_embedding_service()
        texts = [chunk.text for chunk in chunks]
        embeddings = embedding_service.embed_documents(texts)
        
        if len(embeddings) != len(chunks):
            raise Exception(f"Mismatch between chunks ({len(chunks)}) and embeddings ({len(embeddings)}) count")
            
        update_progress('PROCESSING', 70, 'Storing chunks and vectors...')

        # 5. Prepare Vector Records & Save to SQL
        milvus_client = MilvusClient()
        vector_records = []
        
        # Clear existing chunks for this doc in SQL if any (for retry scenarios)
        db.query(DocumentChunk).filter(DocumentChunk.doc_id == doc.id).delete()
        
        # Also need to clear vectors in Milvus? 
        # Milvus doesn't support delete by field easily without ID. 
        # If we reuse IDs, upsert might work, but Milvus insert doesn't upsert by default in some versions.
        # But we generate new IDs usually? 
        # Let's assume we just insert new ones for now. 
        # Ideally we should delete old vectors associated with this doc_id first.
        # milvus_client.delete_by_doc_id(doc.id) # Need to implement this in MilvusClient

        # 一次性 add_all：原来是循环里逐条 db.add，数百到数千个对象全挂在 session 的
        # new 集合里，flush 时逐条 insert，且每个对象都要走一遍 unit-of-work 的级联检查。
        # 攒成列表统一 add_all 语义不变，省掉每轮的簿记开销。
        chunk_rows = []
        for i, chunk in enumerate(chunks):
            chunk_rows.append(DocumentChunk(
                chunk_uid=chunk.id,
                doc_id=doc.id,
                content=chunk.text,
                page_num=chunk.metadata.page if chunk.metadata.page is not None else 0, # Fix: ensure page is not None
                vector_id=chunk.id,
                parent_uid=chunk.metadata.parent_id,
                parent_text=chunk.metadata.parent_text,
            ))
            
            # Prepare for Milvus
            # We need to convert Pydantic model to dict for metadata
            metadata = chunk.metadata.model_dump()
            # Add extra fields needed for retrieval filtering
            metadata["doc_id"] = doc.id
            metadata["kb_id"] = doc.kb_id
            metadata["filename"] = doc.filename
            metadata["text"] = chunk.text # Ensure text is available for retrieval
            
            vector_records.append(VectorRecord(
                id=chunk.id,
                values=embeddings[i],
                metadata=metadata
            ))

        # 6. Store in Milvus（先写向量，再提交 SQL）
        #
        # 原来顺序是 db.commit() → milvus.insert()：两个存储没有事务边界，而
        # task_time_limit=600 到点会硬杀进程，一旦死在两者之间就留下「SQL 有 chunk、
        # Milvus 没有向量、且文档已是 Completed」的状态——检索静默漏内容，不报错。
        # 调换顺序后同样的硬杀只会留下孤儿向量（文档仍是 Processing/Failed，重试会用
        # 同一批确定性 chunk id 覆盖写），属于可发现、可重试的失败。
        # 注意：这里不能只看返回值就放心——降级模式下 insert() 返回 False 但数据已进本地
        # 存储，检索仍可用，所以仅在明确抛异常时才中断。
        milvus_client.insert(vector_records)

        # 7. Commit SQL chunks + final status together
        db.add_all(chunk_rows)
        doc.status = 2 # Completed
        db.commit()
        
        update_progress('SUCCESS', 100, 'Processing completed successfully')
        logger.info(f"Document {doc_id} processed successfully")
        return "Success"

    except Exception as e:
        logger.error(f"Error processing document {doc_id}: {e}")
        traceback.print_exc()
        
        # Re-query doc to avoid detached instance issues if rollback happened
        db.rollback()
        doc = db.query(KnowledgeDocument).filter(KnowledgeDocument.id == doc_id).first()
        if doc:
            doc.status = 3 # Failed
            doc.error_msg = str(e)
            db.commit()
        
        # 注意: 不能用 Celery 保留状态名 FAILURE。update_state(state='FAILURE') 会把
        # {'progress','message'} 当成异常信息写进 result backend，随后 mark_as_done
        # 回读该 meta 时 exception_to_python 取不到 exc_type，抛
        # ValueError: Exception information must include the exception type，导致任务结果丢失。
        # 这里只做进度上报，文档失败状态由 DB 的 doc.status=3 表达。
        update_progress('FAILED', 100, f'Failed: {str(e)}')
        # We don't raise exception here to avoid Celery retrying indefinitely if we don't want it to.
        # But if we want retry, we should raise. 
        # Let's not raise for now, as we handled the error state in DB.
        return f"Failed: {str(e)}"
        
    finally:
        db.close()
