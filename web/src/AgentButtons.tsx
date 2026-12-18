import { useState } from "react";

type LaunchKind = "codex" | "agy" | "api" | "stop";
type CompanionMode = "codex" | "agy" | "api";

interface RunnerState {
  kind: string;
  phase: string;
  detail: string;
  resumed?: boolean;
}

export interface SessionFlags {
  codex: boolean;
  agy: boolean;
  api?: boolean;
}

export interface AgentButtonsProps {
  runner: RunnerState;
  allowed: boolean;
  ready: boolean;
  busy: boolean;
  reason: string;
  sessions?: SessionFlags;
  apiReady?: boolean;
  onSettings?: () => void;
  onResetSession?: () => void;
  launch: (kind: LaunchKind) => void;
}

const PHASE_LABELS: Record<string, string> = {
  idle: "空闲",
  starting: "正在启动",
  running: "运行中",
  stopping: "正在停止",
  done: "已完成",
  error: "执行出错",
};

const KIND_LABELS: Record<string, string> = {
  codex: "Codex",
  agy: "反重力",
  api: "自定义 API",
};

const MODE_OPTIONS: [CompanionMode, string][] = [
  ["codex", "Codex CLI"],
  ["agy", "反重力 CLI"],
  ["api", "自定义 API"],
];

const ACTIVE_PHASES = new Set(["starting", "running", "stopping"]);

export default function AgentButtons(props: AgentButtonsProps) {
  const {
    runner,
    allowed,
    ready,
    busy,
    reason,
    sessions,
    apiReady,
    onSettings,
    onResetSession,
    launch,
  } = props;
  const { kind, phase, detail, resumed } = runner;

  const [selectedKind, setSelectedKind] = useState<CompanionMode>(() => {
    try {
      const saved = localStorage.getItem("watch-launch-kind");
      if (saved === "codex" || saved === "agy" || saved === "api") {
        return saved;
      }
    } catch {
      /* optional */
    }
    return "codex";
  });

  function chooseKind(next: CompanionMode) {
    setSelectedKind(next);
    try {
      localStorage.setItem("watch-launch-kind", next);
    } catch {
      /* optional */
    }
  }

  const isActive = ACTIVE_PHASES.has(phase);
  const disabled = !ready || busy;
  const kindLabel = KIND_LABELS[kind] ?? "";
  const phaseLabel = PHASE_LABELS[phase] ?? phase;
  const sessionLabel = isActive
    ? (resumed ? " · 复用会话" : resumed === false ? " · 新会话" : "")
    : "";
  const statusText = (kindLabel ? `${kindLabel} · ${phaseLabel}` : phaseLabel) + sessionLabel;

  const reusableClients: string[] = [];
  if (sessions?.codex) reusableClients.push("Codex");
  if (sessions?.agy) reusableClients.push("反重力");
  if (sessions?.api) reusableClients.push("自定义 API");

  const hasApiReady = Boolean(apiReady);
  const selectedLabel = MODE_OPTIONS.find(([id]) => id === selectedKind)?.[1] ?? "Codex CLI";
  const launchBlocked = disabled || (selectedKind === "api" && !hasApiReady);

  return (
    <div>
      {!isActive && (
        <div
          className="watch-switch"
          role="group"
          aria-label="选择启动方式"
          style={{ marginBottom: "0.75rem" }}
        >
          {MODE_OPTIONS.map(([mode, label]) => (
            <button
              key={mode}
              type="button"
              aria-pressed={selectedKind === mode}
              disabled={busy}
              onClick={() => chooseKind(mode)}
            >
              {label}
            </button>
          ))}
        </div>
      )}

      {isActive ? (
        <div className="actions">
          <button
            type="button"
            className="button danger"
            disabled={busy || phase === "stopping"}
            onClick={() => launch("stop")}
          >
            {phase === "stopping" ? "正在停止…" : "停止陪看并关闭互动"}
          </button>
        </div>
      ) : (
        <div className="actions watch-launch">
          <button
            type="button"
            className="button"
            disabled={launchBlocked}
            title={
              selectedKind === "api" && !hasApiReady
                ? "请先前往「模型与感知」配置自定义 API 的模型名称与密钥"
                : undefined
            }
            onClick={() => launch(selectedKind)}
          >
            {allowed ? `启动 ${selectedLabel}` : `允许并启动 ${selectedLabel}`}
          </button>
          {onSettings && (
            <button
              type="button"
              className="button secondary"
              disabled={busy}
              onClick={onSettings}
            >
              模型与感知设置
            </button>
          )}
        </div>
      )}

      {!isActive && selectedKind === "api" && !hasApiReady && (
        <p className="muted">请先进入「模型与感知」配置自定义 API 的模型名称与密钥。</p>
      )}

      {(isActive || phase === "done" || phase === "error" || detail) && (
        <div role="status" className={phase === "error" ? "notice error" : "notice"}>
          <div>{statusText}</div>
          {detail && <div className="muted">{detail}</div>}
        </div>
      )}

      {!isActive && reusableClients.length > 0 && (
        <div className="actions">
          <small>下次默认复用会话：{reusableClients.join(" / ")}</small>
          {onResetSession && (
            <button
              type="button"
              className="button compact secondary"
              disabled={busy}
              onClick={onResetSession}
            >
              新开会话
            </button>
          )}
        </div>
      )}

      {!isActive && reason && (
        <div className="notice" role="status">{reason}</div>
      )}

      <p className="muted">
        默认复用当前直播间会话，持续陪看直到手动停止或下播（后台保持运行不休眠）。CLI 模型与自定义 API 参数请在「模型与感知」调整。
      </p>
    </div>
  );
}
