import { useCallback, useEffect, useRef, useState } from "react";
import { Headset, RotateCw, Send, Stethoscope } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Textarea } from "@/components/ui/textarea";
import { EventRenderer } from "./EventRenderer";
import { HandoffTicketCard } from "./HandoffTicketCard";
import { getDiagnosis, streamAgent } from "@/lib/api";
import { useHandoff } from "@/hooks/useHandoff";
import type {
  AgentEvent,
  DiagnosisEvidence,
  DiagnosisQuestion,
  DiagnosisSnapshot,
  DiagnosisStatus,
} from "@/lib/types";

interface Turn {
  query: string;
  events: AgentEvent[];
  pending: boolean;
}

interface StoredSession {
  conversationId: string | null;
  diagnosisId: string | null;
  turns: Turn[];
}

const STORAGE_KEY = "diagnostic_session_v1";
const USER_ID = "1001";
// 可能承载一次性凭证的字段（递归过滤，覆盖 handoff_created 等事件）
const SENSITIVE_KEY = /^(access_key|access_key_hash|admin_token|token|secret|password|authorization|cookie)$/i;

const STATUS_LABEL: Record<DiagnosisStatus, string> = {
  created: "已创建",
  running: "排查中",
  waiting_user: "待补充信息",
  completed: "排查完成",
  failed: "执行失败",
  handed_off: "已转人工",
  cancelled: "已取消",
};

function sanitizeValue(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(sanitizeValue);
  if (value !== null && typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [key, item] of Object.entries(value as Record<string, unknown>)) {
      if (SENSITIVE_KEY.test(key)) continue;
      out[key] = sanitizeValue(item);
    }
    return out;
  }
  return value;
}

/** 持久化 / 恢复前剥离凭证：access_key 等一次性字段绝不进入浏览器存储。 */
function sanitizeEvent(ev: AgentEvent): AgentEvent {
  const next: AgentEvent = { ...ev };
  if (ev.data) next.data = sanitizeValue(ev.data) as AgentEvent["data"];
  return next;
}

function sanitizeTurns(turns: Turn[]): Turn[] {
  return turns.map((turn) => ({
    ...turn,
    pending: false,
    events: (Array.isArray(turn.events) ? turn.events : []).map(sanitizeEvent),
  }));
}

function loadStored(): StoredSession | null {
  try {
    // 旧版本若曾写入 localStorage，这里顺手清理（当前只允许 sessionStorage 且不含凭证）
    localStorage.removeItem(STORAGE_KEY);
  } catch {
    /* 存储不可用时忽略 */
  }
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as StoredSession;
    if (!parsed || typeof parsed !== "object") return null;
    const stored: StoredSession = {
      conversationId: parsed.conversationId ?? null,
      diagnosisId: parsed.diagnosisId ?? null,
      turns: Array.isArray(parsed.turns) ? sanitizeTurns(parsed.turns.slice(-4)) : [],
    };
    // 旧快照可能残留凭证字段：立即以清理后的内容回写
    saveStored(stored);
    return stored;
  } catch {
    return null;
  }
}

function saveStored(session: StoredSession) {
  try {
    sessionStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ ...session, turns: sanitizeTurns(session.turns.slice(-4)) })
    );
  } catch {
    /* 存储不可用（隐私模式/超额）时仅影响刷新恢复，不影响当前会话 */
  }
}

function newClientMessageId(prefix: string) {
  const random = Math.random().toString(16).slice(2);
  return `${prefix}-${Date.now()}-${random}`;
}

export function DiagnosticPanel() {
  const [turns, setTurns] = useState<Turn[]>([]);
  const [input, setInput] = useState("");
  const [loading, setLoading] = useState(false);
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [diagnosisId, setDiagnosisId] = useState<string | null>(null);
  const [version, setVersion] = useState<number | null>(null);
  const [status, setStatus] = useState<DiagnosisStatus | null>(null);
  const [pendingQuestion, setPendingQuestion] = useState<DiagnosisQuestion | null>(null);
  const [evidence, setEvidence] = useState<DiagnosisEvidence[]>([]);
  const [report, setReport] = useState("");
  const [error, setError] = useState<string | null>(null);

  const bottomRef = useRef<HTMLDivElement>(null);
  const abortRef = useRef<AbortController | null>(null);
  // 恢复 GET / 轮询共用的中止控制器（新会话时整体中止）
  const restoreAbortRef = useRef<AbortController | null>(null);
  // 会话代次：任何异步回调落地前都要校验，迟到响应不得覆盖新会话
  const generationRef = useRef(0);
  const clientMessageIdRef = useRef<string | null>(null);
  // 工单幂等提交键：同一诊断的失败重试复用同一个键，新会话/新诊断才重置
  const handoffKeyRef = useRef<string | null>(null);
  const activeDiagnosisIdRef = useRef<string | null>(null);
  const restoredRef = useRef(false);
  const handoff = useHandoff();
  const { state: handoffState, requestHandoff, handleEvent, refreshStatus, reset: resetHandoff } = handoff;

  const applySnapshot = useCallback((snapshot: DiagnosisSnapshot) => {
    setConversationId(snapshot.conversation_id);
    setDiagnosisId(snapshot.diagnosis_id);
    activeDiagnosisIdRef.current = snapshot.diagnosis_id;
    setVersion(snapshot.version);
    setStatus(snapshot.status);
    setPendingQuestion(snapshot.pending_question ?? null);
    setEvidence(Array.isArray(snapshot.evidence) ? snapshot.evidence : []);
    setReport(snapshot.report || "");
    if (snapshot.status !== "running") setLoading(false);
  }, []);

  /** 从后端拉取真实状态（刷新 / SSE 断线 / 版本冲突后统一走这里）。 */
  const restore = useCallback(
    async (id: string, showError: boolean) => {
      const gen = generationRef.current;
      if (!restoreAbortRef.current) restoreAbortRef.current = new AbortController();
      try {
        const snapshot = await getDiagnosis(id, USER_ID, restoreAbortRef.current.signal);
        // 会话已切换（新会话/新诊断）：丢弃迟到响应
        if (gen !== generationRef.current) return null;
        applySnapshot(snapshot);
        setError(null);
        return snapshot;
      } catch (e) {
        if (gen !== generationRef.current) return null;
        if (e instanceof Error && e.name === "AbortError") return null;
        if (showError) {
          const msg = e instanceof Error ? e.message : "状态同步失败";
          setError(msg);
        }
        return null;
      }
    },
    [applySnapshot]
  );

  // 首次挂载：从 sessionStorage 恢复标识，再以后端状态为准覆盖
  useEffect(() => {
    if (restoredRef.current) return;
    restoredRef.current = true;
    const stored = loadStored();
    if (!stored) return;
    setConversationId(stored.conversationId);
    setDiagnosisId(stored.diagnosisId);
    setTurns(stored.turns.map((t) => ({ ...t, pending: false })));
    if (stored.diagnosisId) {
      void restore(stored.diagnosisId, false);
    }
  }, [restore]);

  useEffect(() => {
    saveStored({ conversationId, diagnosisId, turns });
  }, [conversationId, diagnosisId, turns]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [turns, pendingQuestion, report]);

  // 执行中（如 SSE 断开后仍在跑）：短轮询同步真实状态，避免 UI 停在旧状态
  useEffect(() => {
    if (!diagnosisId || status !== "running") return;
    const id = window.setInterval(() => {
      void restore(diagnosisId, false);
    }, 2500);
    return () => window.clearInterval(id);
  }, [diagnosisId, status, restore]);

  const appendEvent = (turnIndex: number, ev: AgentEvent) => {
    handleEvent(ev);
    const data = ev.data ?? {};
    if (ev.type === "session") {
      if (typeof data.conversation_id === "string") setConversationId(data.conversation_id);
      if (typeof data.diagnosis_id === "string") {
        setDiagnosisId(data.diagnosis_id);
        activeDiagnosisIdRef.current = data.diagnosis_id;
      }
      if (typeof data.version === "number") setVersion(data.version);
      if (typeof data.status === "string") setStatus(data.status as DiagnosisStatus);
    } else if (ev.type === "question") {
      setPendingQuestion({
        question_id: String(data.question_id ?? ""),
        slots: Array.isArray(data.slots) ? data.slots : [],
        question: String(data.question ?? ev.content ?? ""),
        options: Array.isArray(data.options) ? data.options : [],
      });
      setStatus("waiting_user");
      if (typeof data.version === "number") setVersion(data.version);
      clientMessageIdRef.current = null;
    } else if (ev.type === "report") {
      setReport(ev.content || "");
      setStatus("completed");
      clientMessageIdRef.current = null;
    } else if (ev.type === "evidence") {
      setEvidence((prev) => [...prev, data as DiagnosisEvidence]);
    } else if (ev.type === "done") {
      if (typeof data.status === "string") setStatus(data.status as DiagnosisStatus);
      if (typeof data.version === "number") setVersion(data.version);
      if (clientMessageIdRef.current) clientMessageIdRef.current = null;
    } else if (ev.type === "error") {
      setError(ev.content || "诊断执行失败");
    }

    setTurns((prev) => {
      if (turnIndex < 0 || turnIndex >= prev.length) return prev;
      const next = [...prev];
      next[turnIndex] = { ...next[turnIndex], events: [...next[turnIndex].events, ev] };
      return next;
    });
  };

  const send = async (answerText?: string) => {
    if (loading) return;
    const isAnswer = pendingQuestion !== null && pendingQuestion.slots.length > 0;
    const text = (answerText ?? input).trim();
    if (!text) return;

    const clientMessageId = clientMessageIdRef.current ?? newClientMessageId("msg");
    clientMessageIdRef.current = clientMessageId;
    const body: Record<string, unknown> = {
      query: isAnswer ? "" : text,
      user_id: USER_ID,
      client_message_id: clientMessageId,
    };
    if (conversationId) body.conversation_id = conversationId;
    if (isAnswer) {
      body.diagnosis_id = diagnosisId;
      body.expected_version = version;
      body.answers = [{ slot: pendingQuestion!.slots[0], value: text }];
      setPendingQuestion(null);
    }

    setError(null);
    setInput("");
    // loading 守卫保证同一时刻只有一个提交，turns.length 即新回合下标
    const turnIndex = turns.length;
    setTurns((prev) => [...prev, { query: text, events: [], pending: true }]);
    setLoading(true);
    if (!isAnswer) {
      // 新诊断：上一条诊断的恢复响应与工单状态都不再属于当前会话
      generationRef.current += 1;
      restoreAbortRef.current?.abort();
      restoreAbortRef.current = null;
      resetHandoff();
      handoffKeyRef.current = null;
      setDiagnosisId(null);
      activeDiagnosisIdRef.current = null;
      setVersion(null);
      setStatus("running");
      setEvidence([]);
      setReport("");
    } else {
      setStatus("running");
    }
    const gen = generationRef.current;

    const controller = new AbortController();
    abortRef.current = controller;
    try {
      await streamAgent(
        "/api/diagnose",
        body,
        (ev) => {
          // 新会话开始后，旧 SSE 流迟到的事件不得写入当前 turns / 工单状态
          if (gen !== generationRef.current) return;
          appendEvent(turnIndex, ev);
        },
        controller.signal
      );
    } catch (e) {
      if (gen !== generationRef.current) return;
      const msg = e instanceof Error ? e.message : String(e);
      setError(msg);
      // 409/网络中断：重新读取真实状态，避免前端停留在旧版本
      const id = activeDiagnosisIdRef.current;
      if (id) {
        const snapshot = await restore(id, false);
        if (!snapshot) clientMessageIdRef.current = null;
      } else {
        clientMessageIdRef.current = null;
      }
    } finally {
      if (gen === generationRef.current) {
        setLoading(false);
        setTurns((prev) =>
          prev.map((t, i) => (i === turnIndex ? { ...t, pending: false } : t))
        );
      }
    }
  };

  const resetSession = () => {
    // 先切换代次并中止在途请求，确保旧响应不会再写回
    generationRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    restoreAbortRef.current?.abort();
    restoreAbortRef.current = null;
    resetHandoff();
    handoffKeyRef.current = null;
    clientMessageIdRef.current = null;
    setTurns([]);
    setInput("");
    setLoading(false);
    setConversationId(null);
    setDiagnosisId(null);
    activeDiagnosisIdRef.current = null;
    setVersion(null);
    setStatus(null);
    setPendingQuestion(null);
    setEvidence([]);
    setReport("");
    setError(null);
    try {
      sessionStorage.removeItem(STORAGE_KEY);
    } catch {
      /* ignore */
    }
  };

  const onHandoffClick = async () => {
    const lastUser = [...turns].reverse().find((t) => t.query)?.query;
    const question = pendingQuestion?.question || lastUser || input.trim() || "用户请求转人工";
    const targetDiagnosisId = diagnosisId;
    // 幂等提交键：失败重试复用同一个，服务端据此返回已建工单而不重复建单
    const key = handoffKeyRef.current ?? newClientMessageId("handoff");
    handoffKeyRef.current = key;
    const ok = await requestHandoff({
      user_question: lastUser || question,
      conversation_id: conversationId ?? undefined,
      conversation_summary: turns.map((t) => t.query).join("\n").slice(-1000),
      diagnosis_id: targetDiagnosisId ?? undefined,
      diagnosis_version: version ?? undefined,
      client_message_id: key,
    });
    if (!ok || !targetDiagnosisId) return;
    // 排查摘要与关联结果都以服务端为准：不在这里自行置 handed_off，
    // 只有 GET 返回的真实状态才允许驱动「已转人工」展示。
    await restore(targetDiagnosisId, false);
  };

  const lastTurn = turns[turns.length - 1];
  const lastTurnHasReport = !!lastTurn?.events.some((e) => e.type === "report");
  const lastTurnHasQuestion = !!lastTurn?.events.some((e) => e.type === "question");
  const hasEvidenceEvent = turns.some((t) => t.events.some((e) => e.type === "evidence"));

  return (
    <div className="flex h-full flex-col">
      <div className="flex items-center justify-between pb-2">
        <div className="flex items-center gap-2 text-xs text-muted-foreground">
          {status ? <Badge variant="secondary">{STATUS_LABEL[status]}</Badge> : null}
          {version ? <span>状态版本 v{version}</span> : null}
          {diagnosisId ? <span className="font-mono">{diagnosisId}</span> : null}
        </div>
        <Button
          onClick={resetSession}
          variant="ghost"
          size="sm"
          aria-label="新会话"
          title="新会话（不串上一次诊断）"
        >
          <RotateCw className="h-4 w-4" /> 新会话
        </Button>
      </div>

      <ScrollArea className="flex-1 px-1">
        <div className="space-y-4 py-4 pr-2">
          {handoffState.notice || handoffState.error || handoffState.ticketId ? (
            <HandoffTicketCard state={handoffState} onRefresh={() => refreshStatus()} />
          ) : null}

          {error ? (
            <div className="rounded-lg border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive">
              {error}
            </div>
          ) : null}

          {turns.length === 0 ? (
            <div className="mt-10 text-center text-sm text-muted-foreground">
              🛠 描述设备故障，例如「最近清洁效率很低」，我会逐步排查并给出报告。
            </div>
          ) : (
            turns.map((turn, ti) => (
              <div key={ti} className="space-y-2">
                <div className="flex justify-end">
                  <div className="max-w-[80%] rounded-2xl rounded-tr-sm bg-primary px-4 py-2.5 text-sm text-primary-foreground">
                    {turn.query}
                  </div>
                </div>
                <div className="space-y-2 pl-2">
                  {turn.events.map((ev, ei) => (
                    <EventRenderer key={ei} event={ev} />
                  ))}
                  {turn.pending ? (
                    <div className="text-xs text-muted-foreground">排查进行中…</div>
                  ) : null}
                </div>
              </div>
            ))
          )}

          {/* 刷新/断线后从后端恢复的状态（事件流里没有对应事件时才补充展示） */}
          {pendingQuestion && !lastTurnHasQuestion && !loading ? (
            <EventRenderer
              event={{
                type: "question",
                content: pendingQuestion.question,
                data: { ...pendingQuestion },
              }}
            />
          ) : null}
          {evidence.length > 0 && !hasEvidenceEvent
            ? evidence.map((ev, i) => (
                <EventRenderer key={`ev-${i}`} event={{ type: "evidence", data: { ...ev } }} />
              ))
            : null}
          {report && !lastTurnHasReport ? (
            <EventRenderer event={{ type: "report", content: report }} />
          ) : null}

          <div ref={bottomRef} />
        </div>
      </ScrollArea>

      <div className="mt-3 flex items-end gap-2 border-t pt-3">
        <Textarea
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              void send();
            }
          }}
          placeholder={pendingQuestion?.question || "描述您的设备故障，例如「最近清洁效率很低」"}
          className="max-h-32 min-h-[44px] flex-1 resize-none"
        />
        <Button
          onClick={onHandoffClick}
          disabled={!!handoffState.creating || !handoffState.canRequest}
          variant="outline"
          size="icon"
          aria-label="转人工客服"
          title="转人工客服"
          className="h-11 w-11 shrink-0"
        >
          <Headset className="h-5 w-5" />
        </Button>
        <Button
          onClick={() => void send()}
          disabled={loading || !input.trim()}
          size="icon"
          className="h-11 w-11 shrink-0"
          aria-label="发送"
        >
          {loading ? <Send className="h-5 w-5 animate-pulse" /> : <Stethoscope className="h-5 w-5" />}
        </Button>
      </div>
    </div>
  );
}
