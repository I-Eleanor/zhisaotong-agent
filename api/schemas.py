"""API 请求/响应模型（Pydantic）。"""
from typing import Literal

from pydantic import BaseModel, field_validator


class ChatRequest(BaseModel):
    """对话请求。history 为多轮记忆（客户端管理，兼容旧格式），mode 可强制 routing，
    conversation_id 为前端会话内稳定的会话标识（转人工关联也用）。

    会话模式（推荐）：携带 conversation_id 时由服务端会话存储管理历史
    （request.history 被忽略）；未携带时沿用 request.history 并新建会话。
    user_id 未传时使用默认演示用户 1001。
    """
    query: str
    history: list[dict] | None = None
    mode: Literal["conversation", "diagnostic"] | None = None
    conversation_id: str | None = None
    user_id: str | None = None


class DiagnosisAnswer(BaseModel):
    """诊断追问的用户回答：slot 必须属于待答问题声明的槽位。"""
    slot: str
    value: str

    @field_validator("slot", "value")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("slot / value 不能为空")
        return v.strip()


class DiagnoseRequest(BaseModel):
    """诊断请求（支持新建、恢复、幂等重试）。

    user_id 未传时使用默认演示用户 1001；conversation_id 未传时新建会话，
    响应（SSE 首个 session 事件）中返回。设备状态与日志来自模拟设备数据
    （经 MCP Client / Server 工具层查询 CSV / Mock 数据源）。

    diagnosis_id：恢复指定诊断（必须属于当前用户与会话）；
    expected_version：乐观并发控制，版本不一致返回 409 + current_version；
    answers：回答上一次 question 事件中的槽位；
    client_message_id：客户端消息幂等键，同一键重复提交只执行一次。
    """
    query: str
    user_id: str | None = None
    conversation_id: str | None = None
    diagnosis_id: str | None = None
    expected_version: int | None = None
    answers: list[DiagnosisAnswer] | None = None
    client_message_id: str | None = None


class DiagnosisCancelRequest(BaseModel):
    """取消诊断：expected_version 可选（乐观并发），已取消时幂等返回。"""
    expected_version: int | None = None


class HandoffCreateRequest(BaseModel):
    """创建人工转接工单请求。

    conversation_id 仅用于会话关联展示，不作为访问凭证；
    访问凭证 access_key 由服务端生成并在创建响应中返回一次。

    user_id 为演示身份标识（非认证）：只用于归属校验与幂等作用域，
    客户端可自报，不能当作登录态。

    诊断上下文（可选）：diagnosis_id / diagnosis_version 关联来源诊断，
    服务端按该快照校验归属与版本，并据此生成排查摘要；
    客户端提交的 evidence_summary 不作为事实来源（仅在无诊断关联时透传）。
    client_message_id 与 user_id + conversation_id 组成幂等作用域，
    同一作用域重复提交不重复建单。
    """
    user_question: str
    user_id: str | None = None
    conversation_id: str | None = None
    recent_conversations: list | str | None = None
    conversation_summary: str = ""
    retrieval_sources: list | str | None = None
    diagnostic_result: str = ""
    handoff_reason: str = "user_request"
    diagnosis_id: str | None = None
    diagnosis_version: int | None = None
    evidence_summary: dict | None = None
    pending_question: dict | None = None
    client_message_id: str | None = None

    @field_validator("user_question")
    @classmethod
    def _question_not_blank(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("user_question 不能为空")
        return v


class AdminLoginRequest(BaseModel):
    """管理端登录请求。提交 ADMIN_TOKEN 换取服务端会话。"""
    admin_token: str


class HandoffReplyRequest(BaseModel):
    """管理端回复工单请求。status 缺省时置为 resolved。"""
    human_reply: str
    status: Literal["pending", "processing", "resolved", "closed"] | None = None


class KnowledgeUploadItem(BaseModel):
    """单个上传结果：稳定的文档身份 + 展示名 + 落盘动作。"""
    document_id: str
    source_file: str
    size: int = 0
    action: Literal["created", "replaced", "unchanged", "duplicate_name", "rejected"] = "created"


class KnowledgeSyncTicket(BaseModel):
    """同步排队结果：只表示已入队/已合并，不代表索引已生效。"""
    status: str
    job_id: str | None = None
    message: str = ""


class KnowledgeUploadResponse(BaseModel):
    success: bool
    file_count: int
    # 兼容字段之外的状态：saved（全部保存）/ partial（部分失败）/ failed（全部失败）
    status: str = "saved"
    items: list[KnowledgeUploadItem] = []
    errors: list[str] = []
    sync: KnowledgeSyncTicket | None = None


class KnowledgeRebuildResponse(BaseModel):
    success: bool
    chunk_count: int
    # 代号化重建的可观测字段：本次发布的代号与复用/重算块数
    generation: int | None = None
    build_id: str | None = None
    status: str | None = None
    document_count: int | None = None
    reused_chunk_count: int | None = None
    embedded_chunk_count: int | None = None
    # 阶段 3：是否真的发布了新代、扫描代号与构建阶段
    changed: bool = False
    job_id: str | None = None
    source_generation: int | None = None
    active_generation: int | None = None
    counts: dict | None = None
    phase: str | None = None
    last_success_at: str | None = None


class KnowledgeDocumentInfo(BaseModel):
    """清单中的一份文档（不返回绝对路径）。"""
    document_id: str
    source_file: str
    status: str
    size_bytes: int = 0
    last_change: str = ""
    last_seen_at: str = ""


class KnowledgeDocumentListResponse(BaseModel):
    documents: list[KnowledgeDocumentInfo]
    total: int
    active_generation: int | None = None
    indexed_document_count: int | None = None


class KnowledgeDeleteResponse(BaseModel):
    success: bool
    document_id: str
    removed: bool
    note: str = ""
    sync: KnowledgeSyncTicket | None = None


class KnowledgeSyncResponse(BaseModel):
    accepted: bool
    job_id: str | None = None
    status: str
    message: str = ""


class HealthResponse(BaseModel):
    status: str
    model: str
    embedding: str
