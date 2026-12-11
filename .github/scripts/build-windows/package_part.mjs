// The product's Windows packaging in two parts, for build-windows.yml's win11 path.
//
// The product's desktop/scripts/package-win.mjs exports packageWindowsPlan(): the commands
// `pnpm package:win` runs, in order (the Rust-only engine, the app, the installer). Its last
// step, the installer (electron-builder), is the only one that signs: electron-builder packs the
// app, signs Blowhorn.exe and every .exe it copies in (the engine's binaries), then writes and
// signs the installer. So the plan splits right before it:
//
//   build      every step before the installer, on the self-hosted win11 runner, which never holds
//              the signing certificate. Refuses to start when a signing variable is set.
//   installer  the installer step alone, on the GitHub-hosted job that holds the certificate, over
//              the build part's output (HANDOFF, carried between the two jobs as an artifact).
//
// Together they run exactly what `pnpm package:win` runs; the GitHub-hosted path still runs that
// itself. Each step runs as package-win.mjs runs it (a shell, the step's folder, inherited output)
// and prints the same "package-win: <label>" lines, so build-windows.yml picks the same failure
// lines from the private log.
//
// Usage, on Windows, from product/desktop: node package_part.mjs build|installer

import { spawnSync } from "node:child_process";
import { existsSync, readdirSync } from "node:fs";
import { join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

export const PARTS = Object.freeze(["build", "installer"]);
/** The product's plan, relative to product/desktop. */
export const PLAN_MODULE = "scripts/package-win.mjs";
/** What the installer step reads that the build part writes: the app's bundle (electron-vite's out/) and the engine. */
export const handoffPaths = (engineDir) => ["out", engineDir];
/** electron-builder's own variables for a certificate and its password: the build part runs with none of them. */
export const SIGNING_VARIABLES = Object.freeze(["CSC_LINK", "CSC_KEY_PASSWORD", "WIN_CSC_LINK", "WIN_CSC_KEY_PASSWORD"]);

export class PartError extends Error {
  constructor(message) {
    super(message);
    this.name = "PartError";
  }
}

/** The plan cut before its installer step: `{ build, installer }`. Throws when the plan no longer has that shape. */
export function splitPlan(plan) {
  if (!Array.isArray(plan) || plan.length < 2) {
    throw new PartError("the product's packageWindowsPlan is not a list of at least two steps");
  }
  for (const step of plan) {
    if (typeof step?.label !== "string" || typeof step?.command !== "string" || !Array.isArray(step?.args) || typeof step?.cwd !== "string") {
      throw new PartError("a step of the product's packageWindowsPlan has no label, command, args or cwd");
    }
  }
  const signing = plan.filter((step) => step.args.includes("electron-builder"));
  if (signing.length !== 1 || signing[0] !== plan.at(-1)) {
    throw new PartError("the product's packageWindowsPlan no longer ends in its one electron-builder step; update package_part.mjs");
  }
  return { build: plan.slice(0, -1), installer: plan.slice(-1) };
}

/** The handoff paths that are missing or empty under desktop (the installer part's input). */
export function missingHandoff(desktop, engineDir, { exists = existsSync, list = readdirSync } = {}) {
  return handoffPaths(engineDir).filter((path) => {
    const full = join(desktop, path);
    return !exists(full) || list(full).length === 0;
  });
}

/** The signing variables set (to anything) in env. */
export function signingVariablesSet(env) {
  return SIGNING_VARIABLES.filter((name) => (env[name] ?? "") !== "");
}

/** Run steps in order as package-win.mjs does; returns the first failure's exit code, or 0. */
export function runSteps(steps, desktop, { spawn = spawnSync, log = console.log, error = console.error } = {}) {
  for (const step of steps) {
    log(`package-win: ${step.label}`);
    // A bare command name, resolved by the shell on Windows (cargo.exe, pnpm.cmd), as package-win.mjs does.
    const done = spawn(step.command, step.args, { cwd: resolve(desktop, step.cwd), stdio: "inherit", shell: true });
    if (done.status !== 0) {
      error(`package-win: ${step.label} failed (exit ${done.status ?? "none"})`);
      return done.status || 1;
    }
  }
  return 0;
}

/**
 * One part, from product/desktop (`desktop`). `load` imports the product's plan module and returns
 * `{ packageWindowsPlan, ENGINE_DIR }`. Returns the exit code.
 */
export async function runPart(part, { desktop, platform = process.platform, env = process.env, load, spawn, log = console.log, error = console.error }) {
  try {
    if (!PARTS.includes(part)) throw new PartError(`the part is build or installer, got ${JSON.stringify(part)}`);
    if (platform !== "win32") throw new PartError(`the Windows installer is built on Windows (this is ${platform})`);
    if (part === "build") {
      const set = signingVariablesSet(env);
      if (set.length) throw new PartError(`the build part never holds a signing certificate, but ${set.join(", ")} is set`);
    }
    const module = await (load ?? ((path) => import(pathToFileURL(path).href)))(resolve(desktop, PLAN_MODULE));
    if (typeof module?.packageWindowsPlan !== "function" || typeof module?.ENGINE_DIR !== "string") {
      throw new PartError(`${PLAN_MODULE} no longer exports packageWindowsPlan and ENGINE_DIR; update package_part.mjs`);
    }
    const parts = splitPlan(module.packageWindowsPlan());
    if (part === "installer") {
      const missing = missingHandoff(desktop, module.ENGINE_DIR);
      if (missing.length) throw new PartError(`the build part's output is missing: ${missing.join(", ")}`);
    }
    log(`package-win: ${part} part: ${parts[part].map((step) => step.label).join(", ")}`);
    return runSteps(parts[part], desktop, { spawn, log, error });
  } catch (caught) {
    if (!(caught instanceof PartError)) throw caught;
    error(`package-win: ${caught.message}`);
    return 1;
  }
}

const invokedAsScript = process.argv[1] !== undefined && resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (invokedAsScript) {
  process.exitCode = await runPart(process.argv[2], { desktop: process.cwd() });
}
