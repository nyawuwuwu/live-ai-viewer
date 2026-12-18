import assert from "node:assert/strict";
import test from "node:test";
import {
  buildAgyMcpAddCommand,
  buildWatchCodexTomlConfig,
  buildWatchMcpJsonConfig,
} from "../src/watchMcpConfig.ts";

test("normalizes Windows paths with spaces and Chinese characters", () => {
  const py = "C:\\Program Files\\Python 312\\工具\\python.exe";
  const bridge = "D:\\直播陪看\\agent bridge\\mcp_bridge.py";
  const expectedPy = "C:/Program Files/Python 312/工具/python.exe";
  const expectedBridge = "D:/直播陪看/agent bridge/mcp_bridge.py";

  const parsed = JSON.parse(buildWatchMcpJsonConfig(py, bridge)) as {
    mcpServers: Record<string, { command: string; args: string[] }>;
  };
  const entry = parsed.mcpServers.live_companion;
  assert.ok(entry);
  assert.equal(entry.command, expectedPy);
  assert.deepEqual(entry.args, ["-I", "-B", "-X", "utf8", expectedBridge]);

  const toml = buildWatchCodexTomlConfig(py, bridge);
  assert.equal(
    toml,
    [
      "[mcp_servers.live_companion]",
      `command = "${expectedPy}"`,
      `args = ["-I", "-B", "-X", "utf8", "${expectedBridge}"]`,
      "startup_timeout_sec = 30",
      "tool_timeout_sec = 45",
    ].join("\n"),
  );

  const cmd = buildAgyMcpAddCommand(py, bridge);
  assert.equal(
    cmd,
    `agy mcp add live_companion -- "${expectedPy}" -I -B -X utf8 "${expectedBridge}"`,
  );
});

test("supports POSIX paths with spaces and Chinese characters without injecting secrets", () => {
  const py = "/opt/my python/环境/bin/python3";
  const bridge = "/Users/测试用户/live companion/bridge.py";

  const jsonText = buildWatchMcpJsonConfig(py, bridge);
  assert.equal(jsonText.includes("token"), false);
  assert.equal(jsonText.includes("secret"), false);
  const parsed = JSON.parse(jsonText) as {
    mcpServers: { live_companion: { command: string; args: string[] } };
  };
  assert.equal(parsed.mcpServers.live_companion.command, py);
  assert.deepEqual(parsed.mcpServers.live_companion.args, ["-I", "-B", "-X", "utf8", bridge]);
});

test("rejects dangerous or non-absolute paths", () => {
  const validBridge = "/opt/app/bridge.py";
  const dangerous = [
    "",
    "   ",
    "relative/python",
    "C:relative.exe",
    "/opt/bin/python\n--evil",
    "/opt/bin/python\r",
    "/opt/bin/python\u0000",
    'C:\\bad\\"quote\\python.exe',
    "C:\\bad\\`tick\\python.exe",
    "/opt/$HOME/python",
    "/opt/bin/py\u2028thon",
    "/opt/bin/py” & echo unsafe",
  ];
  for (const bad of dangerous) {
    assert.throws(() => buildWatchMcpJsonConfig(bad, validBridge));
    assert.throws(() => buildWatchCodexTomlConfig("/usr/bin/python3", bad));
    assert.throws(() => buildAgyMcpAddCommand(bad, validBridge));
  }
});
