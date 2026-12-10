from sqlalchemy import Column, Integer, String, Boolean, DateTime, ForeignKey, Text, JSON, Float
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from src.database.sql_session import Base
from src.settings import settings

class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, index=True, nullable=False)
    email = Column(String, unique=True, index=True, nullable=False)
    password_hash = Column(String, nullable=False)
    role = Column(String, default="user")  # admin, user, editor
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    knowledge_bases = relationship("KnowledgeBase", back_populates="owner")
    chat_sessions = relationship("ChatSession", back_populates="user")
    assistants = relationship("Assistant", back_populates="user")
    agents = relationship("Agent", back_populates="user")

class KnowledgeBase(Base):
    __tablename__ = "knowledge_bases"

    id = Column(Integer, primary_key=True, index=True)
    kb_uid = Column(String, unique=True, index=True, nullable=False)
    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    is_public = Column(Boolean, default=False)
    vector_store_collection = Column(String, nullable=True)
    chunking_config = Column(JSON, nullable=True) # New: Store chunking strategy config
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    owner = relationship("User", back_populates="knowledge_bases")
    documents = relationship("KnowledgeDocument", back_populates="knowledge_base", cascade="all, delete-orphan")
    generated_qas = relationship("GeneratedQAPair", back_populates="knowledge_base", cascade="all, delete-orphan")
    # Many-to-many with Assistant via association table if needed, or JSON in Assistant

class KnowledgeDocument(Base):
    __tablename__ = "knowledge_documents"

    id = Column(Integer, primary_key=True, index=True)
    doc_uid = Column(String, unique=True, index=True, nullable=False)
    kb_id = Column(Integer, ForeignKey("knowledge_bases.id"), nullable=False)
    filename = Column(String, nullable=False)
    file_path = Column(String, nullable=False)
    file_type = Column(String, nullable=False)
    file_size = Column(Integer, nullable=True)
    status = Column(Integer, default=0)  # 0: Uploading, 1: Processing, 2: Completed, 3: Failed
    chunk_count = Column(Integer, default=0)
    chunking_config = Column(JSON, nullable=True) # Override KB config
    error_msg = Column(Text, nullable=True)
    celery_task_id = Column(String, nullable=True) # 真实 Celery task id，用于 Monitor
    # 采集器来源标识(如 "minio://bucket/object")：RAG 知识源接入的增量同步依据
    source_url = Column(String, nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # 状态变化时间：超时回收要靠它区分「还在处理」和「卡住了」。
    # 只看 created_at 的话，一个正常处理了 20 分钟的大文档会被误判成卡住。
    updated_at = Column(DateTime(timezone=True), server_default=func.now(),
                        onupdate=func.now())

    knowledge_base = relationship("KnowledgeBase", back_populates="documents")
    chunks = relationship("DocumentChunk", back_populates="document", cascade="all, delete-orphan")
    qa_pairs = relationship("GeneratedQAPair", back_populates="document", cascade="all, delete-orphan")

class DocumentChunk(Base):
    __tablename__ = "document_chunks"

    id = Column(Integer, primary_key=True, index=True)
    chunk_uid = Column(String, unique=True, index=True, nullable=False)
    doc_id = Column(Integer, ForeignKey("knowledge_documents.id"), nullable=False)
    content = Column(Text, nullable=False)
    page_num = Column(Integer, nullable=True)
    # 父子块策略：parent_uid 标识所属父块（同父块的子块共享），parent_text 为父块原文。
    # 检索命中子块后用 parent_text 替换返回文本，模型看到完整上下文。
    parent_uid = Column(String, nullable=True)
    parent_text = Column(Text, nullable=True)
    vector_id = Column(String, nullable=False)  # ID in Milvus
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    document = relationship("KnowledgeDocument", back_populates="chunks")

class GeneratedQAPair(Base):
    __tablename__ = "generated_qa_pairs"

    id = Column(Integer, primary_key=True, index=True)
    kb_id = Column(Integer, ForeignKey("knowledge_bases.id"), nullable=False)
    doc_id = Column(Integer, ForeignKey("knowledge_documents.id"), nullable=True)
    question = Column(Text, nullable=False)
    answer = Column(Text, nullable=False)
    qa_type = Column(String, default="single_hop")  # single_hop, multi_hop, summary, error
    status = Column(Integer, default=0)  # 0: Pending, 1: Confirmed, 2: Rejected
    created_by = Column(String, default="system")
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    knowledge_base = relationship("KnowledgeBase", back_populates="generated_qas")
    document = relationship("KnowledgeDocument", back_populates="qa_pairs")

class ChatSession(Base):
    __tablename__ = "chat_sessions"

    id = Column(Integer, primary_key=True, index=True)
    session_uid = Column(String, unique=True, index=True, nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    assistant_id = Column(Integer, ForeignKey("assistants.id"), nullable=True)
    title = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("User", back_populates="chat_sessions")
    assistant = relationship("Assistant", back_populates="chat_sessions")
    interactions = relationship("ChatInteraction", back_populates="session")

class ChatInteraction(Base):
    __tablename__ = "chat_interactions"

    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(Integer, ForeignKey("chat_sessions.id"), nullable=False)
    kb_id = Column(Integer, ForeignKey("knowledge_bases.id"), nullable=True) # Optional override
    query = Column(Text, nullable=False)
    answer = Column(Text, nullable=False)
    retrieved_docs = Column(JSON, nullable=True)
    metrics = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    session = relationship("ChatSession", back_populates="interactions")

class EvaluationTask(Base):
    __tablename__ = "evaluation_tasks"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    kb_id = Column(Integer, ForeignKey("knowledge_bases.id"), nullable=True)
    config = Column(JSON, nullable=True)
    status = Column(Integer, default=0)  # 0: Pending, 1: Running, 2: Completed, 3: Failed, 4: DatasetGenerated
    completed_count = Column(Integer, default=0)
    total_count = Column(Integer, default=0)
    report_path = Column(String, nullable=True)
    dataset_path = Column(String, nullable=True) # New: Path to generated or uploaded dataset file
    is_custom_dataset = Column(Boolean, default=False) # New: Flag for custom upload
    error_msg = Column(Text, nullable=True) # New: Record task-level error reason
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    # 安全最佳实践: 记录任务创建者，用于 custom task（无 kb_id）的所有权检查
    created_by = Column(Integer, nullable=True)  # 存 User.id

    results = relationship("EvaluationResult", back_populates="task")


class EvaluationResult(Base):
    __tablename__ = "evaluation_results"

    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(Integer, ForeignKey("evaluation_tasks.id"), nullable=False)
    question = Column(Text, nullable=True)
    ground_truth = Column(Text, nullable=True)
    generated_answer = Column(Text, nullable=True)
    metrics = Column(JSON, nullable=True)
    latency = Column(Float, nullable=True)
    error_msg = Column(Text, nullable=True) # New: Record error reason

    task = relationship("EvaluationTask", back_populates="results")

class EvaluationDatasetItem(Base):
    __tablename__ = "evaluation_dataset_items"

    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(Integer, ForeignKey("evaluation_tasks.id"), nullable=False)
    question = Column(Text, nullable=False)
    ground_truth = Column(Text, nullable=True)
    qa_type = Column(String, default="single_hop")
    doc_id = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

class Assistant(Base):
    __tablename__ = "assistants"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    
    # Configuration
    llm_model = Column(String, default=lambda: settings.LLM_MODEL)
    temperature = Column(Float, default=0.7)
    system_prompt = Column(Text, nullable=True)
    greeting_message = Column(Text, nullable=True) # New: Opening remarks
    
    # Memory Config
    memory_config = Column(JSON, nullable=True) # e.g. {"enable": true, "window_size": 10}
    
    # RAG Config
    kb_ids = Column(JSON, nullable=True) # List of KB IDs associated
    rag_config = Column(JSON, nullable=True) # e.g. {"top_k": 5, "enable_rerank": true}
    
    # Tool/Agent Config
    tool_config = Column(JSON, nullable=True) # List of tool names or configs
    agent_ids = Column(JSON, nullable=True) # List of linked Agent IDs
    
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    user = relationship("User", back_populates="assistants")
    chat_sessions = relationship("ChatSession", back_populates="assistant")
    versions = relationship(
        "AssistantVersion", back_populates="assistant", cascade="all, delete-orphan"
    )

class AssistantVersion(Base):
    __tablename__ = "assistant_versions"

    id = Column(Integer, primary_key=True, index=True)
    assistant_id = Column(Integer, ForeignKey("assistants.id"), nullable=False)
    version = Column(String, nullable=False)
    config = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    assistant = relationship("Assistant", back_populates="versions")

class Agent(Base):
    __tablename__ = "agents"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    type = Column(String, nullable=False) # function_call, react, plan_execute
    
    # 1. 基础元配置
    # name, description, type already exist
    
    # 2. 核心能力配置
    system_prompt = Column(Text, nullable=True)
    tools_config = Column(JSON, nullable=True) # List of tools and their permissions
    knowledge_config = Column(JSON, nullable=True) # KB binding, recall strategy
    memory_config = Column(JSON, nullable=True) # Short/Long term memory settings
    
    # 3. 执行逻辑配置
    reasoning_config = Column(JSON, nullable=True) # Max steps, mode specific settings
    security_config = Column(JSON, nullable=True) # Allowed actions, safety level
    
    # 4. 输出与交互配置
    interaction_config = Column(JSON, nullable=True) # Output format, style, clarify settings
    
    # 5. 调度与部署配置
    llm_config = Column(JSON, nullable=True) # Model name, temperature, etc. (Renamed from model_config to avoid Pydantic conflict)
    execution_config = Column(JSON, nullable=True) # Timeout, retry, fallback
    
    # Legacy/Simple config field (can be kept for backward compatibility or migrated)
    config = Column(JSON, nullable=True) 
    
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    user = relationship("User", back_populates="agents")


class AgentExecutionLog(Base):
    __tablename__ = "agent_execution_logs"

    id = Column(Integer, primary_key=True, index=True)
    agent_id = Column(Integer, ForeignKey("agents.id"), nullable=False)
    trace_id = Column(String, nullable=True, index=True)
    query = Column(Text, nullable=False)
    answer = Column(Text, nullable=False)
    tool_calls = Column(JSON, nullable=True)
    tool_count = Column(Integer, default=0)
    degradation = Column(String, nullable=True)
    latency_ms = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class AiopsRun(Base):
    """AIOps 诊断运行记录（HITL 挂起/恢复支撑）。"""

    __tablename__ = "aiops_runs"

    id = Column(Integer, primary_key=True, index=True)
    thread_id = Column(String, unique=True, index=True, nullable=False)
    user_id = Column(Integer, nullable=True)
    query = Column(Text, nullable=False)
    # running / pending_review / approved / rejected / completed / failed
    status = Column(String(32), default="running", nullable=False)
    report = Column(Text, nullable=True)
    terminal_approval = Column(JSON, nullable=True)
    degraded = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AiopsExperience(Base):
    """Immutable source snapshot; only reviewed publications enter retrieval."""

    __tablename__ = "aiops_experiences"

    id = Column(Integer, primary_key=True)
    candidate_uid = Column(String(40), unique=True, nullable=False)
    thread_id = Column(String(96), unique=True, index=True, nullable=False)
    version = Column(Integer, nullable=False, default=1)
    status = Column(String(24), nullable=False, default="pending")
    payload = Column(JSON, nullable=False)
    document_id = Column(Integer, nullable=True)  # Retain the audit reference after document deletion.
    history = Column(JSON, nullable=False, default=list)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class AiopsApproval(Base):
    """AIOps 诊断人工审批记录（HITL）。"""

    __tablename__ = "aiops_approvals"

    id = Column(Integer, primary_key=True, index=True)
    run_id = Column(Integer, nullable=False)
    reviewer_id = Column(Integer, nullable=True)
    # approve / reject
    action = Column(String(16), nullable=False)
    instruction = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class AiopsStepSnapshot(Base):
    """AIOps 诊断步级快照（B3：可回放/可审计；以 thread_id 为键，独立于 HITL run 记录）。"""

    __tablename__ = "aiops_step_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    thread_id = Column(String(64), index=True, nullable=False)
    step_index = Column(Integer, nullable=False)
    # planner / executor / replanner / human_review
    node = Column(String(32), nullable=False)
    # JSON: 本步节点输出摘要（计划 / 观测 digest / 决策）
    payload = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class ProbeTarget(Base):
    """Registered probe summary.  Secrets are deliberately not persisted."""

    __tablename__ = "probe_targets"

    id = Column(Integer, primary_key=True, index=True)
    target_id = Column(String(128), unique=True, index=True, nullable=False)
    platform = Column(String(32), nullable=False, default="windows")
    hostname = Column(String(255), nullable=True)
    agent_version = Column(String(64), nullable=True)
    capabilities = Column(JSON, nullable=True)
    status = Column(String(32), nullable=False, default="offline")
    last_seen = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ProbeSnapshot(Base):
    """Bounded baseline payload retained for 24 hours."""

    __tablename__ = "probe_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    target_id = Column(String(128), index=True, nullable=False)
    kind = Column(String(64), nullable=False)
    collected_at = Column(DateTime(timezone=True), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    payload = Column(JSON, nullable=True)
    raw_hash = Column(String(80), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class OpsWatchServiceState(Base):
    """Latest persisted state for one explicitly monitored service."""

    __tablename__ = "ops_watch_service_states"

    id = Column(Integer, primary_key=True, index=True)
    service_name = Column(String(128), unique=True, index=True, nullable=False)
    status = Column(String(16), nullable=False, default="unknown")
    latest_observation = Column(String(16), nullable=False, default="unknown")
    breach_count = Column(Integer, nullable=False, default=0)
    recovery_count = Column(Integer, nullable=False, default=0)
    latest_value = Column(Float, nullable=True)
    latest_sample_at = Column(DateTime(timezone=True), nullable=True)
    latest_sample_signature = Column(JSON, nullable=True)
    last_observed_at = Column(DateTime(timezone=True), nullable=True)
    data_source = Column(String(32), nullable=True)
    last_error = Column(Text, nullable=True)
    active_incident_id = Column(String(64), nullable=True, index=True)
    recent_observations = Column(JSON, nullable=False, default=list)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class OpsWatchIncident(Base):
    """Durable incident opened by consecutive real Prometheus samples."""

    __tablename__ = "ops_watch_incidents"

    id = Column(Integer, primary_key=True, index=True)
    incident_uid = Column(String(64), unique=True, index=True, nullable=False)
    service_name = Column(String(128), index=True, nullable=False)
    status = Column(String(16), nullable=False, default="open")
    opened_at = Column(DateTime(timezone=True), nullable=False)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    evidence = Column(JSON, nullable=False, default=dict)
    diagnosis_status = Column(String(24), nullable=False, default="disabled")
    diagnosis_thread_id = Column(String(96), nullable=True)
    diagnosis_report = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AiopsEvidence(Base):
    """Evidence ledger row; raw data stays in a protected file directory."""

    __tablename__ = "aiops_evidence"

    id = Column(Integer, primary_key=True, index=True)
    evidence_id = Column(String(80), unique=True, index=True, nullable=False)
    thread_id = Column(String(64), index=True, nullable=False)
    user_id = Column(Integer, nullable=True, index=True)
    target_id = Column(String(128), index=True, nullable=False)
    source = Column(String(64), nullable=False)
    kind = Column(String(64), nullable=False)
    collected_at = Column(DateTime(timezone=True), nullable=True)
    summary_redacted = Column(Text, nullable=True)
    raw_ref = Column(String(512), nullable=True)
    raw_hash = Column(String(80), nullable=False)
    stored_hash = Column(String(80), nullable=True)
    fresh_until = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class AiopsToolCall(Base):
    """Redacted lifecycle record for one proposed AIOps tool call."""

    __tablename__ = "aiops_tool_calls"

    id = Column(Integer, primary_key=True, index=True)
    call_uid = Column(String(40), unique=True, index=True, nullable=False)
    thread_id = Column(String(96), index=True, nullable=False)
    user_id = Column(Integer, nullable=True, index=True)
    step_index = Column(Integer, nullable=True)
    step = Column(Text, nullable=True)
    tool_call_id = Column(String(128), nullable=True)
    tool_name = Column(String(128), nullable=False)
    status = Column(String(24), nullable=False, default="running")
    reason = Column(Text, nullable=True)
    arguments = Column(JSON, nullable=False, default=dict)
    result = Column(Text, nullable=True)
    result_truncated = Column(Boolean, nullable=False, default=False)
    started_at = Column(DateTime(timezone=True), nullable=False)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    elapsed_ms = Column(Float, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
