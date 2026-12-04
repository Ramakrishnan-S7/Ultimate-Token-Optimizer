// codemode/harness.ts
// ---------------------------------------------------------------------------
// Runs inside Deno with NO permissions (no net, file, env, or subprocess).
// The Python side (codemode/runner.py) appends the agent's script to this file
// as the body of `__codemodeUser`, then talks to it over stdin/stdout:
//
//   sandbox -> gateway  (stdout)  <MARK>{"t":"call","id":1,"tool":"srv__tool","args":{...}}
//   gateway -> sandbox  (stdin)   {"id":1,"ok":true,"result":...}
//   sandbox -> gateway  (stdout)  <MARK>{"t":"done","ok":true,"result":...,"stdout":"..."}
//
// The only way out of the sandbox is `tools.call`, which asks the gateway to
// run the tool. The gateway applies policy and audit to every call.
// ---------------------------------------------------------------------------

declare const __CODEMODE_CONFIG__: {
  maxOutputBytes?: number;
  maxToolCalls?: number;
  context?: Record<string, unknown>;
};
type UserFn = (tools: unknown, context: Record<string, unknown>) => Promise<unknown>;

// Everything the harness needs lives inside this closure, so the agent's
// script (declared at module scope below) cannot reach the raw stdin/stdout.
const __codemodeRun = (() => {
const MARK = "\u001eCODEMODE ";
const encoder = new TextEncoder();
const decoder = new TextDecoder();

// Keep private handles to I/O before the user's code can touch `Deno`.
const stdoutWriter = Deno.stdout.writable.getWriter();
const stdinReader = Deno.stdin.readable.getReader();
const exit = Deno.exit.bind(Deno);

const cfg = __CODEMODE_CONFIG__ ?? {};
const maxOutput: number = cfg.maxOutputBytes ?? 64000;
const maxCalls: number = cfg.maxToolCalls ?? 50;
const contextValue: Record<string, unknown> = cfg.context ?? {};

async function send(msg: unknown): Promise<void> {
  await stdoutWriter.write(encoder.encode(MARK + JSON.stringify(msg) + "\n"));
}

// ── Captured console ───────────────────────────────────────────────────────
let captured = "";
let truncated = false;
function fmt(v: unknown): string {
  if (typeof v === "string") return v;
  try {
    return JSON.stringify(v, null, 2) ?? String(v);
  } catch {
    return String(v);
  }
}
function capture(...args: unknown[]): void {
  if (truncated) return;
  captured += args.map(fmt).join(" ") + "\n";
  if (encoder.encode(captured).length > maxOutput) {
    captured = captured.slice(0, Math.max(0, maxOutput - 64)) + "\n[output truncated]\n";
    truncated = true;
  }
}
const sandboxConsole = Object.freeze({
  log: capture, info: capture, warn: capture, error: capture, debug: capture,
});

// ── Responses from the gateway (stdin, one JSON object per line) ───────────
const pending = new Map<number, { resolve: (v: unknown) => void; reject: (e: Error) => void }>();
let buffered = "";
(async () => {
  while (true) {
    const { value, done } = await stdinReader.read();
    if (done) break;
    buffered += decoder.decode(value, { stream: true });
    let nl: number;
    while ((nl = buffered.indexOf("\n")) >= 0) {
      const line = buffered.slice(0, nl);
      buffered = buffered.slice(nl + 1);
      if (!line.trim()) continue;
      const msg = JSON.parse(line);
      const waiter = pending.get(msg.id);
      if (!waiter) continue;
      pending.delete(msg.id);
      if (msg.ok) waiter.resolve(msg.result);
      else {
        const err = new Error(msg.error ?? "tool call failed");
        err.name = msg.error_type ?? "ToolCallError";
        waiter.reject(err);
      }
    }
  }
})();

// ── The tool bridge ────────────────────────────────────────────────────────
let nextId = 1;
let callCount = 0;
function callTool(name: string, args: Record<string, unknown> = {}): Promise<unknown> {
  if (typeof name !== "string" || !name.includes("__")) {
    return Promise.reject(new TypeError(`tool name must look like "server__tool", got ${String(name)}`));
  }
  callCount += 1;
  if (callCount > maxCalls) {
    const err = new Error(`tool call limit reached (${maxCalls})`);
    err.name = "LimitError";
    return Promise.reject(err);
  }
  const id = nextId++;
  return new Promise((resolve, reject) => {
    pending.set(id, { resolve, reject });
    send({ t: "call", id, tool: name, args: args ?? {} }).catch(reject);
  });
}

// tools.call("server__tool", args)  or  tools.server.tool(args)
const tools = new Proxy(Object.freeze({ call: callTool }), {
  get(target, server) {
    if (server === "call") return target.call;
    if (typeof server !== "string") return undefined;
    return new Proxy({}, {
      get(_t, tool) {
        if (typeof tool !== "string") return undefined;
        return (args: Record<string, unknown> = {}) => callTool(`${server}__${tool}`, args);
      },
    });
  },
});

// ── Lock down the global scope before running user code ─────────────────────
// Deno permissions already block net/file/env/subprocess. These steps also
// remove ways to load or compile code at runtime (eval, Function, Worker),
// because dynamic import() of local modules is not covered by permissions.
function lockDown(): void {
  const blocked = () => {
    throw new Error("code generation is disabled in Code Mode");
  };
  const protos = [
    Function.prototype,
    Object.getPrototypeOf(async function () {}),
    Object.getPrototypeOf(function* () {}),
    Object.getPrototypeOf(async function* () {}),
  ];
  // Keep `x instanceof Function` working, but make calling it throw.
  const FakeFunction = function Function() { blocked(); } as unknown as FunctionConstructor;
  Object.defineProperty(FakeFunction, "prototype", { value: Function.prototype });
  Object.defineProperty(globalThis, "Function", { value: FakeFunction, writable: false, configurable: false });
  for (const name of ["eval", "Worker", "SharedWorker", "WebSocket", "fetch", "Deno"]) {
    try {
      Object.defineProperty(globalThis, name, { value: undefined, writable: false, configurable: false });
    } catch { /* ignore */ }
  }
  for (const proto of protos) {
    try {
      Object.defineProperty(proto, "constructor", { get: blocked, configurable: false });
    } catch { /* ignore */ }
  }
  Object.defineProperty(globalThis, "console", { value: sandboxConsole, writable: false, configurable: false });
}

function toJsonSafe(value: unknown): unknown {
  if (value === undefined) return null;
  try {
    return JSON.parse(JSON.stringify(value));
  } catch {
    return String(value);
  }
}

async function main(userFn: UserFn): Promise<void> {
  let ok = true;
  let result: unknown = null;
  let error: string | null = null;
  let errorType: string | null = null;
  try {
    lockDown();
    result = await userFn(tools, contextValue);
  } catch (e) {
    ok = false;
    const err = e instanceof Error ? e : new Error(String(e));
    errorType = err.name === "LimitError" || err.name === "ToolDeniedError" ? err.name : "RuntimeError";
    error = `${err.name}: ${err.message}`;
    if (err.stack) error = err.stack.split("\n").slice(0, 6).join("\n");
  }
  await send({
    t: "done",
    ok,
    result: toJsonSafe(result),
    stdout: captured,
    error,
    error_type: errorType,
    tool_calls: callCount,
  });
  exit(0);
}

return (userFn: UserFn) => {
  setTimeout(() => main(userFn), 0);
};
})();

// ── Agent script (appended by codemode/runner.py) ───────────────────────────
