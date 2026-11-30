import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { DiagnosticPanel } from "./DiagnosticPanel";
import type { AgentEvent } from "@/lib/types";

vi.mock("@/lib/api", () => ({
  streamAgent: vi.fn(),
  getDiagnosis: vi.fn(),
  createHandoffTicket: vi.fn(),
  fetchHandoffTicket: vi.fn(),
}));

import { streamAgent, getDiagnosis, createHandoffTicket } from "@/lib/api";

const mockedStream = vi.mocked(streamAgent);
const mockedGet = vi.mocked(getDiagnosis);
const mockedCreate = vi.mocked(createHandoffTicket);

const STORAGE_KEY = "diagnostic_session_v1";

function snapshot(overrides: Record<string, unknown> = {}) {
  return {
    diagnosis_id: "dg-9",
    conversation_id: "c-9",
    user_id: "1001",
    status: "completed",
    version: 4,
    query: "机器不吸尘",
    slots: {},
    asked_questions: [],
    pending_question: null,
    completed_steps: [],
    evidence: [],
    report: "",
    ...overrides,
  } as never;
}

beforeEach(() => {
  vi.clearAllMocks();
  mockedStream.mockReset();
  mockedGet.mockReset();
  mockedCreate.mockReset();
  sessionStorage.clear();
});

describe("DiagnosticPanel 多轮诊断", () => {
  it("缺信息追问渲染，回答请求携带 diagnosis_id / expected_version / answers", async () => {
    const bodies: Record<string, any>[] = [];
    mockedStream.mockImplementation(async (_ep, body, onEvent) => {
      bodies.push(body as Record<string, any>);
      if (bodies.length > 1) {
        onEvent({ type: "done", data: { status: "running", version: 3 } } as AgentEvent);
        return;
      }
      onEvent({
        type: "session",
        data: { conversation_id: "c-1", diagnosis_id: "dg-1", status: "running", version: 1 },
      } as AgentEvent);
      onEvent({
        type: "question",
        content: "请提供扫地机型号",
        data: {
          question_id: "q-1",
          slots: ["model"],
          question: "请提供扫地机型号",
          options: ["T20", "X10"],
        },
      } as AgentEvent);
      onEvent({
        type: "done",
        data: { status: "waiting_user", version: 2 },
      } as AgentEvent);
    });

    const user = userEvent.setup();
    render(<DiagnosticPanel />);
    await user.type(
      screen.getByPlaceholderText(/描述您的设备故障/),
      "为什么我的扫地机不吸尘{enter}"
    );

    expect(await screen.findByText("需要补充信息")).toBeInTheDocument();
    expect(screen.getByText("请提供扫地机型号")).toBeInTheDocument();

    // 回答追问：输入框占位符变为问题文本，提交的是 answers 而非新 query
    await user.type(screen.getByPlaceholderText("请提供扫地机型号"), "T20{enter}");
    await waitFor(() => expect(bodies.length).toBe(2));
    expect(bodies[1]).toMatchObject({
      query: "",
      user_id: "1001",
      conversation_id: "c-1",
      diagnosis_id: "dg-1",
      expected_version: 2,
      answers: [{ slot: "model", value: "T20" }],
    });
    expect(typeof bodies[1].client_message_id).toBe("string");
  });

  it("执行中重复提交只发起一次请求", async () => {
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    mockedStream.mockImplementation(async (_ep, _body, onEvent) => {
      onEvent({
        type: "session",
        data: { conversation_id: "c-2", diagnosis_id: "dg-2", status: "running", version: 1 },
      } as AgentEvent);
      await gate;
    });

    const user = userEvent.setup();
    render(<DiagnosticPanel />);
    await user.type(screen.getByPlaceholderText(/描述您的设备故障/), "机器漏水{enter}");
    await waitFor(() => expect(mockedStream).toHaveBeenCalledTimes(1));
    expect(screen.getByLabelText("发送")).toBeDisabled();

    await user.type(screen.getByPlaceholderText(/描述您的设备故障/), "补充{enter}");
    expect(mockedStream).toHaveBeenCalledTimes(1);

    release();
    await waitFor(() => expect(screen.queryByText("排查进行中…")).not.toBeInTheDocument());
  });

  it("刷新恢复：sessionStorage 保留会话，挂载后以 GET 真实状态覆盖", async () => {
    sessionStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        conversationId: "c-9",
        diagnosisId: "dg-9",
        turns: [{ query: "机器不吸尘", events: [], pending: false }],
      })
    );
    mockedGet.mockResolvedValue(
      snapshot({
        report: "请更换滤网后重试。",
        evidence: [
          {
            evidence_id: "e-1",
            kind: "tool",
            source: "query_device_status",
            available: false,
            error_code: "TOOL_UNAVAILABLE",
          },
        ],
      })
    );

    render(<DiagnosticPanel />);
    expect(await screen.findByText("请更换滤网后重试。")).toBeInTheDocument();
    expect(screen.getByText("排查完成")).toBeInTheDocument();
    expect(screen.getByText("机器不吸尘")).toBeInTheDocument();
    expect(mockedGet).toHaveBeenCalledWith("dg-9", "1001", expect.any(AbortSignal));
    // 不可用证据必须标注为缺口，不能被当成已确认事实
    expect(screen.getByText(/不可用（TOOL_UNAVAILABLE）/)).toBeInTheDocument();
  });

  it("SSE 失败（如版本冲突）后重新读取后端真实状态", async () => {
    mockedStream.mockImplementation(async (_ep, _body, onEvent) => {
      onEvent({
        type: "session",
        data: { conversation_id: "c-5", diagnosis_id: "dg-5", status: "running", version: 5 },
      } as AgentEvent);
      throw new Error("诊断状态版本已变化，请刷新后重试");
    });
    mockedGet.mockResolvedValue(
      snapshot({
        diagnosis_id: "dg-5",
        conversation_id: "c-5",
        status: "waiting_user",
        version: 7,
        pending_question: {
          question_id: "q-2",
          slots: ["model"],
          question: "请补充设备型号",
          options: [],
        },
      })
    );

    const user = userEvent.setup();
    render(<DiagnosticPanel />);
    await user.type(screen.getByPlaceholderText(/描述您的设备故障/), "机器异响{enter}");

    // 失败后不再停留在旧状态：以后端真实状态（v7 / waiting_user）覆盖
    await waitFor(() => expect(mockedGet).toHaveBeenCalledWith("dg-5", "1001", expect.any(AbortSignal)));
    expect(await screen.findByText("请补充设备型号")).toBeInTheDocument();
    expect(await screen.findByText("状态版本 v7")).toBeInTheDocument();
    expect(screen.getByText("待补充信息")).toBeInTheDocument();
  });

  it("新会话清空当前诊断与恢复记录", async () => {
    sessionStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        conversationId: "c-9",
        diagnosisId: "dg-9",
        turns: [{ query: "机器不吸尘", events: [], pending: false }],
      })
    );
    mockedGet.mockResolvedValue(snapshot({ report: "请更换滤网后重试。" }));

    const user = userEvent.setup();
    render(<DiagnosticPanel />);
    await screen.findByText("请更换滤网后重试。");

    await user.click(screen.getByLabelText("新会话"));
    expect(screen.queryByText("请更换滤网后重试。")).not.toBeInTheDocument();
    expect(screen.getByText(/描述设备故障/)).toBeInTheDocument();

    const stored = JSON.parse(sessionStorage.getItem(STORAGE_KEY) || "{}");
    expect(stored.diagnosisId).toBeNull();
    expect(stored.turns).toEqual([]);
  });
});

describe("DiagnosticPanel 凭证过滤与跨会话恢复", () => {
  it("持久化前剥离 handoff_created 的一次性凭证", async () => {
    mockedStream.mockImplementation(async (_ep, _body, onEvent) => {
      onEvent({
        type: "session",
        data: { conversation_id: "c-h", diagnosis_id: "dg-h", status: "running", version: 1 },
      } as AgentEvent);
      onEvent({
        type: "handoff_created",
        content: "人工工单已创建",
        data: { ticket_id: "tk-1", access_key: "LEAK-KEY-123", status: "pending" },
      } as AgentEvent);
      onEvent({ type: "done", data: { status: "completed", version: 2 } } as AgentEvent);
    });

    const user = userEvent.setup();
    render(<DiagnosticPanel />);
    await user.type(screen.getByPlaceholderText(/描述您的设备故障/), "机器不吸尘{enter}");

    await waitFor(() => {
      const raw = sessionStorage.getItem(STORAGE_KEY) ?? "";
      expect(raw).toContain("tk-1");
      expect(raw).not.toContain("LEAK-KEY-123");
      expect(raw).not.toContain("access_key");
    });
  });

  it("旧快照中的凭证字段在恢复时被清理", async () => {
    sessionStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        conversationId: "c-old",
        diagnosisId: null,
        turns: [
          {
            query: "旧问题",
            pending: false,
            events: [
              {
                type: "handoff_created",
                content: "人工工单已创建",
                data: { ticket_id: "tk-old", access_key: "OLD-KEY-456" },
              },
            ],
          },
        ],
      })
    );

    render(<DiagnosticPanel />);
    await waitFor(() => {
      const raw = sessionStorage.getItem(STORAGE_KEY) ?? "";
      expect(raw).toContain("tk-old");
      expect(raw).not.toContain("OLD-KEY-456");
    });
  });

  it("新会话后迟到的恢复响应不得覆盖界面", async () => {
    sessionStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({
        conversationId: "c-slow",
        diagnosisId: "dg-slow",
        turns: [{ query: "旧问题", events: [], pending: false }],
      })
    );
    let release!: (value: unknown) => void;
    mockedGet.mockImplementation(
      () => new Promise((resolve) => {
        release = resolve;
      }) as never
    );

    const user = userEvent.setup();
    render(<DiagnosticPanel />);
    await waitFor(() => expect(mockedGet).toHaveBeenCalled());

    await user.click(screen.getByLabelText("新会话"));
    release(snapshot({ diagnosis_id: "dg-slow", conversation_id: "c-slow", report: "迟到的旧报告" }));
    await new Promise((r) => setTimeout(r, 0));

    expect(screen.queryByText("迟到的旧报告")).not.toBeInTheDocument();
    expect(screen.getByText(/描述设备故障/)).toBeInTheDocument();
  });

  it("工单重试复用同一幂等键，handed_off 只依据服务端状态", async () => {
    vi.spyOn(window, "confirm").mockReturnValue(true);
    mockedStream.mockImplementation(async (_ep, _body, onEvent) => {
      onEvent({
        type: "session",
        data: { conversation_id: "c-h2", diagnosis_id: "dg-h2", status: "running", version: 1 },
      } as AgentEvent);
      onEvent({
        type: "question",
        content: "请提供型号",
        data: { question_id: "q-1", slots: ["model"], question: "请提供型号" },
      } as AgentEvent);
      onEvent({ type: "done", data: { status: "waiting_user", version: 2 } } as AgentEvent);
    });
    mockedCreate
      .mockRejectedValueOnce(new Error("数据库繁忙"))
      .mockResolvedValue({
        ticket_id: "tk-h2",
        status: "pending",
        user_question: "机器不吸尘",
        access_key: "KEY-H2",
        diagnosis_linked: true,
      } as never);
    mockedGet.mockResolvedValue(
      snapshot({ diagnosis_id: "dg-h2", conversation_id: "c-h2", status: "handed_off", version: 3 })
    );

    const user = userEvent.setup();
    render(<DiagnosticPanel />);
    await user.type(screen.getByPlaceholderText(/描述您的设备故障/), "机器不吸尘{enter}");
    await screen.findByText("请提供型号");

    await user.click(screen.getByLabelText("转人工客服"));
    await screen.findByText(/人工转接失败/);
    await user.click(screen.getByLabelText("转人工客服"));
    await screen.findByText(/人工工单创建成功/);

    const calls = mockedCreate.mock.calls;
    expect(calls).toHaveLength(2);
    const firstBody = calls[0][0] as {
      client_message_id?: string;
      evidence_summary?: unknown;
      diagnostic_result?: unknown;
    };
    const retryBody = calls[1][0] as { client_message_id?: string };
    expect(firstBody.client_message_id).toBe(retryBody.client_message_id);
    // 摘要不来自客户端：不携带 evidence_summary / diagnostic_result
    expect(firstBody.evidence_summary).toBeUndefined();
    expect(firstBody.diagnostic_result).toBeUndefined();
    // handed_off 来自服务端快照，而非前端自行置位
    expect(await screen.findByText("已转人工")).toBeInTheDocument();
    expect(mockedGet).toHaveBeenCalledWith("dg-h2", "1001", expect.any(AbortSignal));
  });

  it("服务端未确认转人工时不展示已转人工", async () => {
    vi.spyOn(window, "confirm").mockReturnValue(true);
    mockedStream.mockImplementation(async (_ep, _body, onEvent) => {
      onEvent({
        type: "session",
        data: { conversation_id: "c-h3", diagnosis_id: "dg-h3", status: "running", version: 1 },
      } as AgentEvent);
      onEvent({
        type: "question",
        content: "请提供型号",
        data: { question_id: "q-1", slots: ["model"], question: "请提供型号" },
      } as AgentEvent);
      onEvent({ type: "done", data: { status: "waiting_user", version: 2 } } as AgentEvent);
    });
    mockedCreate.mockResolvedValue({
      ticket_id: "tk-h3",
      status: "pending",
      user_question: "机器不吸尘",
      diagnosis_linked: false,
    } as never);
    mockedGet.mockResolvedValue(
      snapshot({
        diagnosis_id: "dg-h3",
        conversation_id: "c-h3",
        status: "waiting_user",
        version: 2,
        pending_question: { question_id: "q-1", slots: ["model"], question: "请提供型号" },
      })
    );

    const user = userEvent.setup();
    render(<DiagnosticPanel />);
    await user.type(screen.getByPlaceholderText(/描述您的设备故障/), "机器不吸尘{enter}");
    await screen.findByText("请提供型号");
    await user.click(screen.getByLabelText("转人工客服"));
    await screen.findByText(/已存在该诊断对应的工单/);

    expect(screen.queryByText("已转人工")).not.toBeInTheDocument();
    expect(screen.getByText("待补充信息")).toBeInTheDocument();
  });
});
