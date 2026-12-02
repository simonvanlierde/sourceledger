import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import process from "node:process";
import { fileURLToPath } from "node:url";

// Count each local font once and ignore commented styles.
const root = mkdtempSync(join(tmpdir(), "page-weight-"));
try {
  writeFileSync(join(root, "index.html"), `
    <link rel="stylesheet" href="site.css">
    <link rel="stylesheet" href="site.css">
    <!-- <style>@font-face { src: url(unused.woff2); }</style> -->
  `);
  writeFileSync(join(root, "site.css"), `
    @font-face { src: url("font.woff2"); }
    @font-face { src: url('font.woff2'); }
    @font-face { src: url(font.woff2); }
  `);
  const script = fileURLToPath(new URL("./page-weight.mjs", import.meta.url));
  const run = () => {
    const result = spawnSync(process.execPath, [script, root], { encoding: "utf8" });
    if (result.error) throw result.error;
    return result;
  };
  writeFileSync(join(root, "font.woff2"), randomBytes(100_000));
  const within = run();
  assert.equal(within.status, 0, within.stderr);
  assert.match(within.stdout, /index\.html\s+100\.\d\s+200/);
  writeFileSync(join(root, "font.woff2"), randomBytes(200_000));
  const over = run();
  assert.equal(over.status, 1, over.stderr);
  assert.match(over.stderr, /over budget: index\.html/);
} finally {
  rmSync(root, { force: true, recursive: true });
}
