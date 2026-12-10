// Copy the built UI into the Python package so `kodex desktop` (browser mode) and offline wheels include it.
import { cpSync, rmSync, existsSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const dist = resolve(here, "../dist");
const target = resolve(here, "../../../src/kodex/server/ui");
if (!existsSync(resolve(dist, "index.html"))) throw new Error("dist/index.html missing; run vite build first");
rmSync(target, { recursive: true, force: true });
cpSync(dist, target, { recursive: true });
console.log(`UI copied to ${target}`);
