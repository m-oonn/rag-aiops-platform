from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List, Optional, Any
from pydantic import BaseModel, ConfigDict, Field, field_validator
import uuid
import json

from sse_starlette.sse import EventSourceResponse
from starlette.concurrency import run_in_threadpool

from src.database.sql_session import get_db, SessionLocal
from src.database.models import ChatSession, ChatInteraction, User, KnowledgeBase, Assistant, Agent
from src.services.rag_service import RAGService
from src.services.memory_service import MemorySystem
from src.api.dependencies import get_current_user
from src.utils.logger import logger

router = APIRouter()
rag_service = RAGService()
memory_system = MemorySystem()

class ChatRequest(BaseModel):
    query: str
    session_id: Optional[str] = None
    kb_id: Optional[int] = None # Deprecated/Override
    assistant_id: Optional[int] = None # New: Select Assistant
    # 留空则回落到助手 rag_config.top_k，再回落到默认 5；显式传值优先于助手配置。
    top_k: Optional[int] = Field(None, ge=1, le=50)
    llm_model: Optional[str] = None  # 前端手动切换模型，None 则用 Assistant 默认或全局默认

    @field_validator("llm_model")
    @classmethod
    def validate_llm_model(cls, v: str | None) -> str | None:
        """安全最佳实践: 校验 llm_model 在白名单内，防止注入任意模型名。"""
        if v is None:
            return v
        from src.settings import settings
        allowed = [m.strip() for m in settings.AVAILABLE_MODELS.split(",")]
        if v not in allowed:
            raise ValueError(f"不支持的模型: {v}，可用模型: {', '.join(allowed)}")
        return v

class ChatResponse(BaseModel):
    session_id: str
    query: str
    answer: str
    source_documents: List[Any]

class SessionOut(BaseModel):
    id: int
    session_uid: str
    title: Optional[str]
    created_at: Any
    assistant_id: Optional[int]
    
    model_config = ConfigDict(from_attributes=True)

class MessageOut(BaseModel):
    query: str
    answer: str
    created_at: Any

    model_config = ConfigDict(from_attributes=True)

def _resolve_request_context(
    request: ChatRequest, current_user: User, db: Session
) -> tuple:
    """解析助手、知识库、会话与助手配置；同步 /chat/ 与流式 /chat/stream 共用。

    返回 `(chat_session, valid_kb_ids, assistant_config)`。
    本函数是同步阻塞实现（一串 `db.query` / `commit` / `refresh`），两个 async
    端点都必须经 `run_in_threadpool` 调用，不要在事件循环里直接调。
    """
    # 0. Resolve Assistant & Configuration
    assistant = None
    kb_ids = []

    if request.assistant_id:
        assistant = db.query(Assistant).filter(Assistant.id == request.assistant_id).first()
        if not assistant:
             raise HTTPException(status_code=404, detail="Assistant not found")
        # Optional: check ownership or public
        if assistant.user_id != current_user.id:
             raise HTTPException(status_code=403, detail="Not authorized for this assistant")

        # Load config from assistant
        kb_ids = assistant.kb_ids or []
    elif request.kb_id:
        # Legacy/Direct KB mode
        kb_ids = [request.kb_id]

    # 1. Validate KBs (if any)
    valid_kb_ids = []
    if kb_ids:
        kbs = db.query(KnowledgeBase).filter(KnowledgeBase.id.in_(kb_ids)).all()
        for kb in kbs:
            if kb.owner_id == current_user.id or kb.is_public:
                valid_kb_ids.append(kb.id)

    # 2. Manage Session
    session_uid = request.session_id
    if not session_uid:
        session_uid = str(uuid.uuid4())
        chat_session = ChatSession(
            session_uid=session_uid,
            user_id=current_user.id,
            assistant_id=request.assistant_id,
            title=request.query[:50]  # Simple title generation
        )
        db.add(chat_session)
        db.commit()
        db.refresh(chat_session)
    else:
        chat_session = db.query(ChatSession).filter(ChatSession.session_uid == session_uid).first()
        if not chat_session:
            chat_session = ChatSession(
                session_uid=session_uid,
                user_id=current_user.id,
                assistant_id=request.assistant_id,
                title=request.query[:50]
            )
            db.add(chat_session)
            db.commit()
            db.refresh(chat_session)

        if chat_session.user_id != current_user.id:
            raise HTTPException(status_code=403, detail="Not authorized to access this session")

    # 3. Pre-load linked Agents if any
    agents = []
    if assistant and assistant.agent_ids:
        agents = db.query(Agent).filter(Agent.id.in_(assistant.agent_ids)).all()

    # Pass assistant config if available
    # Model resolution order: request.llm_model (前端手动切换) > assistant.llm_model (助手默认) > global default
    resolved_model = request.llm_model or (assistant.llm_model if assistant else None)
    assistant_config = {
        "llm_model": resolved_model,  # None means use global default
        "temperature": assistant.temperature if assistant else 0.7,
        "system_prompt": assistant.system_prompt if assistant else None,
        "memory_config": assistant.memory_config if assistant else None,
        "rag_config": assistant.rag_config if assistant else None,
        "tool_config": assistant.tool_config if assistant else None,
        "agent_ids": assistant.agent_ids if assistant else None,
        "agents": agents,
    }
    return chat_session, valid_kb_ids, assistant_config


@router.post("/", response_model=ChatResponse)
async def chat(
    request: ChatRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    chat_session, valid_kb_ids, assistant_config = await run_in_threadpool(
        _resolve_request_context, request, current_user, db
    )
    session_uid = chat_session.session_uid

    result = await rag_service.query(
        query_text=request.query,
        top_k=request.top_k,
        session_id=session_uid,
        kb_ids=valid_kb_ids, # Pass list of IDs
        assistant_config=assistant_config,
        user_id=str(current_user.id),  # 长期记忆按用户隔离，session 会变、用户不会
    )
    
    # 4. Save Interaction
    # 同步 DB 写，丢线程池，别在事件循环里 commit。
    await run_in_threadpool(
        _save_chat_interaction,
        chat_session.id,
        request.query,
        result["answer"],
        result.get("source_documents"),
        valid_kb_ids[0] if valid_kb_ids else None,
    )

    return ChatResponse(
        session_id=session_uid,
        query=request.query,
        answer=result["answer"],
        source_documents=result.get("source_documents", [])
    )

def _save_chat_interaction(
    session_db_id: int,
    query_text: str,
    answer: str,
    retrieved_docs: Optional[Any] = None,
    kb_id: Optional[int] = None,
) -> None:
    """保存一条 ChatInteraction(同步 DB 操作,供 run_in_threadpool 丢线程池)。"""
    db = SessionLocal()
    try:
        interaction = ChatInteraction(
            session_id=session_db_id,
            kb_id=kb_id,
            query=query_text,
            answer=answer,
            retrieved_docs=retrieved_docs,
            metrics={},
        )
        db.add(interaction)
        db.commit()
    finally:
        db.close()


@router.post("/stream")
async def chat_stream(
    request: ChatRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """统一流式端点：纯聊天与带知识库/助手的 RAG 问答都走这里。

    事件序列（SSE `data:` 行为单个 JSON，`type` 区分）：
    - `meta`    立即下发 {"session_id", "intent"}
    - `sources` 检索命中后、首个 token 前下发 {"documents": [...]}；纯聊天不出现
    - `token`   逐 token 下发 {"content"}
    - `done`    收尾下发 {"session_id"}
    - `error`   异常时下发 {"message"}

    检索、重排、记忆读写与 LLM 同步调用都在 `RAGService.query_stream` 里经
    `asyncio.to_thread` / `iterate_in_threadpool` 执行，事件循环不被阻塞。
    """
    chat_session, valid_kb_ids, assistant_config = await run_in_threadpool(
        _resolve_request_context, request, current_user, db
    )
    session_uid = chat_session.session_uid
    session_db_id = chat_session.id
    query_text = request.query

    def _sse(payload: dict) -> dict:
        return {"event": "message", "data": json.dumps(payload, ensure_ascii=False)}

    async def event_generator():
        full_answer = ""
        retrieved_docs: List[Any] = []
        try:
            async for kind, payload in rag_service.query_stream(
                query_text=query_text,
                top_k=request.top_k,
                session_id=session_uid,
                kb_ids=valid_kb_ids,
                assistant_config=assistant_config,
                user_id=str(current_user.id),
            ):
                if kind == "meta":
                    yield _sse({"type": "meta", "session_id": session_uid,
                                "intent": payload.get("intent")})
                elif kind == "sources":
                    retrieved_docs = payload
                    yield _sse({"type": "sources", "documents": payload})
                elif kind == "token":
                    full_answer += payload
                    yield _sse({"type": "token", "content": payload})
                elif kind == "done":
                    full_answer = payload.get("answer", full_answer)

            # 收尾: 落库(同步 DB 操作丢线程池)
            await run_in_threadpool(
                _save_chat_interaction, session_db_id, query_text, full_answer
            )

            yield _sse({"type": "done", "session_id": session_uid})
        except Exception as e:
            logger.error(f"[chat/stream] SSE 流异常: {e}", exc_info=True)
            yield _sse({"type": "error", "message": f"聊天异常: {e}"})

    return EventSourceResponse(event_generator())

class SessionCreate(BaseModel):
    assistant_id: Optional[int] = None

@router.post("/sessions", response_model=SessionOut)
def create_session(
    payload: SessionCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """显式创建一个空会话(首条消息之前),供助手页"会话/新会话"按钮调用。

    会话真正落库由 POST /chat/ 在首条消息时完成;这里只预建 shell,
    让前端能立刻拿到 session_uid。
    """
    if payload.assistant_id is not None:
        assistant = db.query(Assistant).filter(Assistant.id == payload.assistant_id).first()
        if not assistant:
            raise HTTPException(status_code=404, detail="Assistant not found")
        if assistant.user_id != current_user.id:
            raise HTTPException(status_code=403, detail="Not authorized for this assistant")

    chat_session = ChatSession(
        session_uid=str(uuid.uuid4()),
        user_id=current_user.id,
        assistant_id=payload.assistant_id,
        title=None,
    )
    db.add(chat_session)
    db.commit()
    db.refresh(chat_session)
    return chat_session

@router.get("/sessions", response_model=List[SessionOut])
def list_sessions(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    return db.query(ChatSession).filter(ChatSession.user_id == current_user.id).order_by(ChatSession.created_at.desc()).all()

@router.get("/sessions/{session_id}/messages", response_model=List[MessageOut])
def get_session_messages(
    session_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    chat_session = db.query(ChatSession).filter(ChatSession.session_uid == session_id).first()
    if not chat_session:
        raise HTTPException(status_code=404, detail="Session not found")
    if chat_session.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized")
        
    return db.query(ChatInteraction).filter(ChatInteraction.session_id == chat_session.id).order_by(ChatInteraction.created_at.asc()).all()

@router.delete("/sessions/{session_id}")
def delete_session(
    session_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    chat_session = db.query(ChatSession).filter(ChatSession.session_uid == session_id).first()
    if not chat_session:
        raise HTTPException(status_code=404, detail="Session not found")
    if chat_session.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Delete interactions first
    db.query(ChatInteraction).filter(ChatInteraction.session_id == chat_session.id).delete()
    db.delete(chat_session)
    db.commit()
    
    # Clear short term memory from Redis
    try:
        memory_system.clear_short_term_memory(session_id)
    except Exception as e:
        print(f"Error clearing memory: {e}")
    
    return {"message": "Session deleted"}

@router.delete("/sessions")
def batch_delete_sessions(
    session_ids: List[str], # List of session_uids
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    sessions = db.query(ChatSession).filter(ChatSession.session_uid.in_(session_ids)).all()
    deleted_count = 0
    
    for session in sessions:
        if session.user_id == current_user.id:
            db.query(ChatInteraction).filter(ChatInteraction.session_id == session.id).delete()
            db.delete(session)
            deleted_count += 1
            
    db.commit()
    return {"message": f"Deleted {deleted_count} sessions"}
