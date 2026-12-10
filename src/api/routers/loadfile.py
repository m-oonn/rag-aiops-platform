from fastapi import APIRouter, UploadFile, File, HTTPException, BackgroundTasks, Depends
import shutil
import os
import uuid
from pathlib import Path
from starlette.concurrency import run_in_threadpool
from src.settings import settings
from src.services.pdf_processor import PDFProcessorService
from src.models.document import Document
from src.api.dependencies import get_current_user
from src.database.models import User
from src.utils.file_security import MAX_UPLOAD_SIZE as _MAX_FILE_SIZE, sanitize_filename

router = APIRouter()
processor_service = PDFProcessorService()

_ALLOWED_EXTENSIONS = {".pdf", ".docx", ".xlsx", ".xls", ".csv", ".pptx", ".md", ".txt", ".html"}
_ALLOWED_MIME_TYPES = {  # 白名单,防恶意文件
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel",
    "text/csv",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "text/markdown",
    "text/plain",
    "text/html",
    "application/octet-stream",  # fallback for some tooling
}


def _safe_extension(filename: str) -> str:
    return Path(filename).suffix.lower()


def _sanitize_filename(filename: str) -> str:
    """保留旧名作为薄包装；实现在 `src/utils/file_security.py`（唯一副本）。

    legacy 入口历史上没有独立的长度/控制字符清洗，现在统一走共用实现。
    """
    return sanitize_filename(filename)


def _write_upload(content: bytes, file_path: Path) -> None:
    """同步落盘，供 run_in_threadpool —— 最大 50MB 的写盘不该占住事件循环。"""
    with open(file_path, "wb") as buffer:
        buffer.write(content)


@router.post("/upload", response_model=Document)
async def upload_file(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    ext = _safe_extension(file.filename)
    if ext not in _ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"不支持的文件类型: {ext}")

    if file.content_type and file.content_type not in _ALLOWED_MIME_TYPES:
        raise HTTPException(status_code=400, detail=f"不支持的文件类型: {file.content_type}")

    # 读取文件内容并校验大小（上限与知识库上传共用同一个常量）
    content = await file.read()
    if len(content) > _MAX_FILE_SIZE:
        raise HTTPException(
            status_code=413,
            detail=f"文件超过最大限制 {_MAX_FILE_SIZE // (1024*1024)}MB",
        )

    file_id = str(uuid.uuid4())
    # 安全最佳实践: 净化文件名后再拼接路径，防止路径穿越
    safe_filename = _sanitize_filename(file.filename)
    filename = f"{file_id}_{safe_filename}"
    file_path = settings.UPLOAD_DIR / filename

    try:
        await run_in_threadpool(_write_upload, content, file_path)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"保存文件失败: {e}")

    document = Document(
        id=file_id,
        filename=safe_filename,
        status="processing"
    )

    background_tasks.add_task(processor_service.process_file, str(file_path))

    return document
