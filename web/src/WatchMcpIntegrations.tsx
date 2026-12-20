import { useCallback, useEffect, useRef, useState } from "react";
import type { OperatorApi } from "./api";
import {
  buildAgyMcpAddCommand,
  buildWatchCodexTomlConfig,
  buildWatchMcpJsonConfig,
} from "./watchMcpConfig";
import { watchTask } from "./watchShared";
import { copyText } from "./clipboard";

interface WatchMcpInfo {
  python_path: string;
  bridge_path: string;
  watch_id: string;
  runner_kind: string;
  source: string;
  status: string;
  bridge_ready: boolean;
  watch_active: boolean;
  watch_ready: boolean;
  auth_mode: "" | "managed_cli" | "managed_api" | "external";
  external_connected: boolean;
  runner_active: boolean;
  agent_age: number | null;
}

type GeneratorKind = "json" | "toml" | "ps";

const TOOL_ROWS: ReadonlyArray<{ name: string; scope: string; detail: string }> = [
  {
    name: "watch_live",
    scope: "只读 · 已授权",
    detail: "获取本轮新增的画面、弹幕、语音转写及人设。",
  },
  {
    name: "reply_to_live",
    scope: "写入 · 独立开关",
    detail: "默认只留本地。开启弹幕后，实发须登录、房号匹配且通过冷却、长度和去重检查。",
  },
  {
    name: "gift_to_live",
    scope: "付费 · 独立开关",
    detail: "开启后消耗真实电池。检查登录、房号、已核实价格、礼物白名单、单次及每日上限，冷却 60 秒。",
  },
];

export default function WatchMcpIntegrations({
  api,
}: {
  api: OperatorApi;
}) {
  const [info, setInfo] = useState<WatchMcpInfo | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [copied, setCopied] = useState("");
  const [busy, setBusy] = useState(false);
  const [generator, setGenerator] = useState<GeneratorKind>("json");
  const reqSeqRef = useRef(0);
  const activeAbortRef = useRef<AbortController | null>(null);

  const loadInfo = useCallback(async () => {
    activeAbortRef.current?.abort();
    const controller = new AbortController();
    activeAbortRef.current = controller;
    const seq = ++reqSeqRef.current;
    try {
      const data = await api.get<WatchMcpInfo>("/v1/watch/mcp-info", controller.signal);
      if (controller.signal.aborted || seq !== reqSeqRef.current) return;
      setInfo(data);
      setError("");
    } catch {
      if (controller.signal.aborted || seq !== reqSeqRef.current) return;
      setError("暂时无法获取本机桥接状态。");
    }
  }, [api]);

  useEffect(() => {
    let alive = true;
    let timer = 0;
    async function poll() {
      await loadInfo();
      if (alive) timer = window.setTimeout(poll, 4000);
    }
    void poll();
    return () => {
      alive = false;
      window.clearTimeout(timer);
      activeAbortRef.current?.abort();
    };
  }, [loadInfo]);

  const externalGranted = info?.auth_mode === "external";
  const managedGranted = info?.auth_mode === "managed_cli" || info?.auth_mode === "managed_api";
  const hasValidWatch = Boolean(info?.watch_id && info.watch_active);
  const canRevokeOnly = Boolean(info && (!info.bridge_ready || !info.watch_ready));
  let disableReason = "";
  if (!info) {
    disableReason = "正在等待 MCP 状态加载。";
  } else if (!hasValidWatch) {
    disableReason = "请先在「直播陪看」开始观看，再允许外部客户端读取。";
  } else if (managedGranted || info.runner_active) {
    disableReason = "内置陪看正在运行。切换前请先在「直播陪看」停止当前客户端。";
  } else if (canRevokeOnly && !externalGranted) {
    disableReason = !info.bridge_ready ? "本机桥接未就绪，请重新启动工作台。" : "等直播画面或弹幕就绪后即可允许陪看。";
  }
  const accessDisabled = busy || Boolean(error) || disableReason.length > 0;

  async function handleToggleAccess() {
    if (!info || accessDisabled) return;
    setBusy(true);
    setNotice("");
    try {
      await api.post("/v1/watch/access", { id: info.watch_id, allow: !externalGranted });
      setNotice(externalGranted ? "已撤销外部访问授权。" : "已允许外部 MCP 访问当前陪看。");
      await loadInfo();
    } catch {
      setNotice("授权未更新，请检查观看状态后重试。");
      await loadInfo();
    } finally {
      setBusy(false);
    }
  }

  async function handleSyncWorkspace() {
    setBusy(true);
    setNotice("");
    try {
      await api.post("/v1/watch/mcp-sync");
      setNotice("已同步更新工作区 MCP 配置。");
      await loadInfo();
    } catch {
      setNotice("同步失败，请检查桥接脚本与「陪看助手」目录写入权限。");
    } finally {
      setBusy(false);
    }
  }

  let configText = "";
  let configError = "";
  if (info?.python_path && info.bridge_path) {
    try {
      if (generator === "json") {
        configText = buildWatchMcpJsonConfig(info.python_path, info.bridge_path);
      } else if (generator === "toml") {
        configText = buildWatchCodexTomlConfig(info.python_path, info.bridge_path);
      } else {
        configText = buildAgyMcpAddCommand(info.python_path, info.bridge_path);
      }
    } catch {
      configError = "路径中有不支持的字符，无法安全生成配置。";
    }
  }

  async function handleCopy(text: string, label: string) {
    const id = label === "配置" ? "watch-mcp-preview" : "watch-mcp-task";
    const ok = await copyText(text, document.querySelector<HTMLTextAreaElement>("#" + id));
    setCopied(ok ? "已复制" + label : "请选中文字手动复制。");
  }

  return (
    <section className="watch-tools" aria-label="直播陪看 MCP 集成">
      <header className="section-header">
        <div>
          <p className="eyebrow">MCP INTEGRATIONS</p>
          <h1>外部接入</h1>
          <p className="muted">将本机 live_companion MCP 桥接接入 Claude Desktop、Cursor、Windsurf、Codex 或反重力等外部客户端。</p>
        </div>
      </header>
      <article className="card">
        <header className="section-header">
          <div>
            <h2>连接状态</h2>
            <p className="muted">
              允许后，外部客户端可读取直播内容与人设，可能消耗模型额度。撤销会关闭互动。
            </p>
          </div>
          <span className="tag">live_companion</span>
        </header>

        {error && (
          <div className="notice" role="alert">
            <span>{error}</span>
            <button type="button" className="button secondary" onClick={() => void loadInfo()}>
              重试
            </button>
          </div>
        )}

        <div className="metric-grid">
          <div>
            <small>MCP 桥接</small>
            <strong>{info?.bridge_ready ? "已就绪" : "未就绪"}</strong>
          </div>
          <div>
            <small>当前直播源</small>
            <strong>{info?.watch_active ? ({page:"后台网页",share:"共享标签页"} as Record<string,string>)[info.source] : "未观看"}</strong>
          </div>
          <div>
            <small>外部客户端最近读取</small>
            <strong>
              {externalGranted && info?.external_connected
                ? `${info.agent_age ?? 0} 秒前`
                : "未连接"}
            </strong>
          </div>
          <div>
            <small>访问授权</small>
            <strong>{managedGranted ? "内置客户端使用中 · 未授权外部" : externalGranted ? "已允许外部 MCP" : "未允许外部 MCP"}</strong>
          </div>
        </div>

        {disableReason && <p className="notice">{disableReason}</p>}
        {notice && <p className="notice">{notice}</p>}

        <div className="actions">
          <button
            type="button"
            className="button"
            disabled={accessDisabled}
            onClick={() => void handleToggleAccess()}
          >
            {externalGranted ? "撤销授权" : "允许外部 MCP 客户端陪看"}
          </button>
          <button
            type="button"
            className="button secondary"
            disabled={busy}
            onClick={() => void handleSyncWorkspace()}
          >
            同步工作区配置
          </button>
        </div>
      </article>

      <article className="card">
        <header className="section-header">
          <h2>客户端配置</h2>
          <span role="status">{!copied.includes("指令") && copied}</span>
        </header>
        <div className="field">
          <label htmlFor="watch-mcp-generator">目标客户端格式</label>
          <select
            id="watch-mcp-generator"
            value={generator}
            onChange={(e) => {setGenerator(e.target.value as GeneratorKind); setCopied("")}}
          >
            <option value="json">Claude Desktop / Cursor / Windsurf / Antigravity JSON</option>
            <option value="toml">Codex CLI TOML</option>
            <option value="ps">Antigravity CLI PowerShell</option>
          </select>
        </div>
        <div className="field">
          <label htmlFor="watch-mcp-preview">配置预览（只读）</label>
          <textarea
            id="watch-mcp-preview"
            readOnly
            rows={generator === "ps" ? 2 : generator === "toml" ? 6 : 14}
            value={configText}
            placeholder={configError || "等待有效的 Python 与桥接路径…"}
          />
          {configError && <p className="notice">{configError}</p>}
        </div>
        <div className="actions">
          <button
            type="button"
            className="button"
            disabled={!configText}
            onClick={() => void handleCopy(configText, "配置")}
          >
            复制配置
          </button>
        </div>
      </article>
      <article className="card">
        <header className="section-header"><h2>外部陪看指令</h2></header>
        <p className="muted">接入并授权后，将这段指令发给客户端。请只运行一个陪看会话。</p>
        <textarea id="watch-mcp-task" aria-label="外部陪看指令" readOnly rows={5} value={watchTask} />
        <div className="actions">
          <button
            type="button"
            className="button secondary"
            onClick={() => void handleCopy(watchTask, "外部陪看指令")}
          >
            复制外部陪看指令
          </button>
          <span role="status">{copied.includes("指令") && copied}</span>
        </div>
      </article>

      <article className="card">
        <header className="section-header">
          <h2>MCP 工具与权限</h2>
          <span className="tag">{TOOL_ROWS.length} 个工具</span>
        </header>
        <table>
          <thead>
            <tr>
              <th>工具名称</th>
              <th>权限与约束</th>
              <th>说明</th>
            </tr>
          </thead>
          <tbody>
            {TOOL_ROWS.map((row) => (
              <tr key={row.name}>
                <td>
                  <code>{row.name}</code>
                </td>
                <td>{row.scope}</td>
                <td className="muted">{row.detail}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </article>
    </section>
  );
}
