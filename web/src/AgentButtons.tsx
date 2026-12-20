import { companionModes, type CompanionMode } from "./watchQuickStart";

type LaunchKind = CompanionMode | "stop";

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
  activeWatch?: boolean;
  allowed: boolean;
  ready: boolean;
  busy: boolean;
  selectionOnly?: boolean;
  selectedKind: CompanionMode;
  chooseKind: (kind: CompanionMode) => void;
  reason: string;
  sessions?: SessionFlags;
  apiReady?: boolean;
  onSettings?: () => void;
  onResetSession?: () => void;
  resetFailed?: boolean;
  launch: (kind: LaunchKind) => void;
}

const PHASE_LABELS: Record<string, string> = {
  idle: "空闲",
  starting: "正在启动",
  waiting: "等待恢复",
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

const ACTIVE_PHASES = new Set(["starting", "waiting", "running", "stopping"]);

export default function AgentButtons(props: AgentButtonsProps) {
  const {
    runner,
    activeWatch,
    allowed,
    ready,
    busy,
    selectionOnly,
    selectedKind,
    chooseKind,
    reason,
    sessions,
    apiReady,
    onSettings,
    onResetSession,
    resetFailed,
    launch,
  } = props;
  const { kind, phase, detail, resumed } = runner;

  const isActive = ACTIVE_PHASES.has(phase);
  const disabled = !ready || busy;
  const kindLabel = KIND_LABELS[kind] ?? "";
  const phaseLabel = PHASE_LABELS[phase] ?? phase;
  const sessionLabel = phase === "running"
    ? (resumed ? " · 复用会话" : resumed === false ? " · 新会话" : "")
    : "";
  const statusText = (kindLabel ? `${kindLabel} · ${phaseLabel}` : phaseLabel) + sessionLabel;

  const hasSavedSession = Boolean(sessions?.[selectedKind]);
  const canResetSession = Boolean(
    activeWatch && !isActive && hasSavedSession && onResetSession,
  );
  const hasApiReady = Boolean(apiReady);
  const selectedLabel = companionModes.find(([id]) => id === selectedKind)?.[1] ?? "Codex CLI";
  const launchBlocked = disabled || (selectedKind === "api" && !hasApiReady);

  return (
    <div className="watch-agent-body">
      {!isActive && (
        <div
          className="watch-switch"
          role="group"
          aria-label="选择启动方式"
        >
          {companionModes.map(([mode, label]) => (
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

      {selectionOnly ? null : isActive ? (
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
        </div>
      )}

      {!isActive && selectedKind === "api" && !hasApiReady && (
        <div className="notice actions">
          <span>尚未配置自定义 API 模型与密钥。</span>
          {onSettings && (
            <button
              type="button"
              className="button compact secondary"
              disabled={busy}
              onClick={onSettings}
            >
              前往配置 API
            </button>
          )}
        </div>
      )}

      {(isActive || phase === "done" || phase === "error" || detail) && (
        <div role="status" className={phase === "error" ? "notice error" : "notice"}>
          <div><strong>{statusText}</strong></div>
          {detail && <div className="muted">{detail}</div>}
        </div>
      )}

      {canResetSession && (
        <div className="actions">
          <small>
            {selectedKind === "api"
              ? "该房间已有直连 API 对话记忆，下次将自动续接。"
              : `该房间已有 ${selectedLabel} 上次会话，下次启动将默认复用。`}
          </small>
          <button
            type="button"
            className="button compact secondary"
            disabled={busy}
            onClick={onResetSession}
          >
            清除并新开会话
          </button>
        </div>
      )}

      {resetFailed && !selectionOnly && !isActive && (
        <p className="notice error" role="alert">
          清除会话失败：本机历史记录未能写入，旧会话可能仍会续用。请检查磁盘空间和目录写入权限后重试。
        </p>
      )}

      {!selectionOnly && !isActive && reason && (
        <div className="notice" role="status">{reason}</div>
      )}

      {!isActive && (
        <p className="muted">
          {selectedKind === "api"
            ? "直连 API 按已核验房间记忆上下文；共享标签页每次重新开始。"
            : "默认按已核验房间复用上次 CLI 会话（共享标签页每次新开）；模型与思考深度可在左侧「模型与感知」调整。"}
        </p>
      )}
    </div>
  );
}
