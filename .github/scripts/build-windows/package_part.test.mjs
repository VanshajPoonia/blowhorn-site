import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { SIGNING_VARIABLES, missingHandoff, runPart, runSteps, splitPlan } from "./package_part.mjs";

// The product's plan as package-win.mjs returns it for an nsis build (desktop/scripts/package-win.mjs).
const PLAN = [
  { label: "the Rust-only engine", command: "cargo", args: ["xtask", "build-engine", "--rust-only", "--out", "..\\..\\desktop\\build\\engine"], cwd: "..\\engine\\rust" },
  { label: "the app", command: "pnpm", args: ["build"], cwd: "." },
  { label: "the installer", command: "pnpm", args: ["exec", "electron-builder", "--win", "nsis", "--x64", "--config", "electron-builder.win.yml", "-c.extraMetadata.version=3.0.5"], cwd: "." },
];
const MODULE = { packageWindowsPlan: () => PLAN, ENGINE_DIR: "build/engine" };

function recorder(statuses = []) {
  const calls = [];
  const spawn = (command, args, options) => {
    calls.push({ command, args, options });
    return { status: statuses.length ? statuses.shift() : 0 };
  };
  return { calls, spawn };
}

function quiet() {
  const lines = [];
  return { lines, log: (line) => lines.push(line), error: (line) => lines.push(line) };
}

function desktopWithHandoff({ out = true, engine = true } = {}) {
  const desktop = mkdtempSync(join(tmpdir(), "package-part-"));
  if (out) {
    mkdirSync(join(desktop, "out", "main"), { recursive: true });
    writeFileSync(join(desktop, "out", "main", "index.js"), "");
  }
  if (engine) {
    mkdirSync(join(desktop, "build", "engine", "bin"), { recursive: true });
    writeFileSync(join(desktop, "build", "engine", "RUST_ENGINE"), "");
  }
  return desktop;
}

test("the plan splits right before its one electron-builder step", () => {
  const { build, installer } = splitPlan(PLAN);
  assert.deepEqual(build.map((step) => step.label), ["the Rust-only engine", "the app"]);
  assert.deepEqual(installer.map((step) => step.label), ["the installer"]);
});

test("a plan of another shape is refused rather than split somewhere else", () => {
  const appLast = [PLAN[0], PLAN[2], PLAN[1]];
  const twoBuilders = [...PLAN, PLAN[2]];
  const noBuilder = PLAN.slice(0, 2);
  for (const plan of [appLast, twoBuilders, noBuilder, [PLAN[2]], [], null, [{ label: "x" }, PLAN[2]]]) {
    assert.throws(() => splitPlan(plan), { name: "PartError" });
  }
});

test("each step runs in its own folder through a shell, as package-win.mjs runs it", () => {
  const { calls, spawn } = recorder();
  const out = quiet();
  assert.equal(runSteps(PLAN.slice(0, 2), "/p/desktop", { spawn, ...out }), 0);
  assert.deepEqual(calls.map((call) => [call.command, call.args, call.options.shell, call.options.stdio]), [
    ["cargo", PLAN[0].args, true, "inherit"],
    ["pnpm", ["build"], true, "inherit"],
  ]);
  assert.match(calls[0].options.cwd, /engine.rust$/);
  assert.deepEqual(out.lines, ["package-win: the Rust-only engine", "package-win: the app"]);
});

test("the first failing step stops the part with its exit code and package-win's failure line", () => {
  const { calls, spawn } = recorder([0, 7]);
  const out = quiet();
  assert.equal(runSteps(PLAN, "/p/desktop", { spawn, ...out }), 7);
  assert.equal(calls.length, 2);
  assert.equal(out.lines.at(-1), "package-win: the app failed (exit 7)");
});

test("a step killed without a status still fails", () => {
  const out = quiet();
  assert.equal(runSteps(PLAN.slice(0, 1), "/p", { spawn: () => ({ status: null }), ...out }), 1);
  assert.equal(out.lines.at(-1), "package-win: the Rust-only engine failed (exit none)");
});

test("the build part runs the engine and the app and never the installer", async () => {
  const { calls, spawn } = recorder();
  const out = quiet();
  const code = await runPart("build", { desktop: "/p/desktop", platform: "win32", env: {}, load: async () => MODULE, spawn, ...out });
  assert.equal(code, 0);
  assert.deepEqual(calls.map((call) => call.command), ["cargo", "pnpm"]);
  assert.ok(!calls.some((call) => call.args.includes("electron-builder")));
});

test("the build part refuses to start while any signing variable is set", async () => {
  for (const name of SIGNING_VARIABLES) {
    const { calls, spawn } = recorder();
    const out = quiet();
    const code = await runPart("build", { desktop: "/p", platform: "win32", env: { [name]: "x" }, load: async () => MODULE, spawn, ...out });
    assert.equal(code, 1, name);
    assert.equal(calls.length, 0, name);
    assert.match(out.lines.at(-1), new RegExp(`^package-win: .*${name} is set$`));
  }
});

test("the installer part runs only electron-builder, over the build part's output", async () => {
  const desktop = desktopWithHandoff();
  try {
    const { calls, spawn } = recorder();
    const out = quiet();
    const code = await runPart("installer", { desktop, platform: "win32", env: { CSC_LINK: "set on the signing job" }, load: async () => MODULE, spawn, ...out });
    assert.equal(code, 0);
    assert.deepEqual(calls.map((call) => call.args), [PLAN[2].args]);
  } finally {
    rmSync(desktop, { recursive: true, force: true });
  }
});

test("the installer part refuses a missing or empty handoff before running anything", async () => {
  for (const shape of [{ out: false }, { engine: false }]) {
    const desktop = desktopWithHandoff(shape);
    try {
      mkdirSync(join(desktop, "out"), { recursive: true });
      const { calls, spawn } = recorder();
      const out = quiet();
      const code = await runPart("installer", { desktop, platform: "win32", env: {}, load: async () => MODULE, spawn, ...out });
      assert.equal(code, 1);
      assert.equal(calls.length, 0);
      assert.match(out.lines.at(-1), /^package-win: the build part's output is missing: /);
    } finally {
      rmSync(desktop, { recursive: true, force: true });
    }
  }
  const desktop = desktopWithHandoff();
  try {
    assert.deepEqual(missingHandoff(desktop, "build/engine"), []);
    assert.deepEqual(missingHandoff(desktop, "build/elsewhere"), ["build/elsewhere"]);
  } finally {
    rmSync(desktop, { recursive: true, force: true });
  }
});

test("an unknown part, another system or a plan module of another shape fails with one package-win line", async () => {
  const cases = [
    ["all", { platform: "win32", load: async () => MODULE }],
    ["build", { platform: "darwin", load: async () => MODULE }],
    ["build", { platform: "win32", load: async () => ({ packageWindowsPlan: () => PLAN }) }],
    ["build", { platform: "win32", load: async () => ({ ENGINE_DIR: "build/engine" }) }],
  ];
  for (const [part, options] of cases) {
    const { calls, spawn } = recorder();
    const out = quiet();
    assert.equal(await runPart(part, { desktop: "/p", env: {}, spawn, ...out, ...options }), 1, `${part} ${options.platform}`);
    assert.equal(calls.length, 0);
    assert.equal(out.lines.length, 1);
    assert.match(out.lines[0], /^package-win: /);
  }
});
