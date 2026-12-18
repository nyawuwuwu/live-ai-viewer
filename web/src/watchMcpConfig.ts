const SERVER_NAME = "live_companion";
const BASE_ARGS = ["-I", "-B", "-X", "utf8"] as const;
const DANGEROUS_PATH_RE = /[\u0000-\u001f\u007f-\u009f\u2028\u2029“”„‟"`$]/;
const ABS_PATH_RE = /^(?:[A-Za-z]:\/|\/)[^/].*$/;

function normalizePath(rawPath: string, label: string): string {
  if (typeof rawPath !== "string" || rawPath.trim().length === 0) {
    throw new Error(`${label} must be a non-empty path`);
  }
  if (DANGEROUS_PATH_RE.test(rawPath)) {
    throw new Error(`${label} contains forbidden characters`);
  }
  const normalized = rawPath.trim().replace(/\\/g, "/");
  if (!ABS_PATH_RE.test(normalized)) {
    throw new Error(`${label} must be an absolute Windows or POSIX path`);
  }
  return normalized;
}

function resolveCommandParts(pythonPath: string, bridgePath: string): {
  command: string;
  args: string[];
} {
  const command = normalizePath(pythonPath, "pythonPath");
  const bridge = normalizePath(bridgePath, "bridgePath");
  return { command, args: [...BASE_ARGS, bridge] };
}

export function buildWatchMcpJsonConfig(pythonPath: string, bridgePath: string): string {
  const { command, args } = resolveCommandParts(pythonPath, bridgePath);
  return JSON.stringify(
    {
      mcpServers: {
        [SERVER_NAME]: { command, args },
      },
    },
    null,
    2,
  );
}

export function buildWatchCodexTomlConfig(pythonPath: string, bridgePath: string): string {
  const { command, args } = resolveCommandParts(pythonPath, bridgePath);
  const tomlArgs = args.map((item) => `"${item}"`).join(", ");
  return [
    `[mcp_servers.${SERVER_NAME}]`,
    `command = "${command}"`,
    `args = [${tomlArgs}]`,
    "startup_timeout_sec = 30",
    "tool_timeout_sec = 45",
  ].join("\n");
}

export function buildAgyMcpAddCommand(pythonPath: string, bridgePath: string): string {
  const { command, args } = resolveCommandParts(pythonPath, bridgePath);
  const bridge = args[args.length - 1] ?? "";
  return `agy mcp add ${SERVER_NAME} -- "${command}" -I -B -X utf8 "${bridge}"`;
}
