// tools/deep_clean.py is Python, so its tests are too. This runs them as part of `npm test`.
const test = require("node:test");
const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const { join } = require("node:path");

test("deep clean (tools/deep_clean_test.py)", () => {
  const r = spawnSync("python3", [join(__dirname, "..", "tools", "deep_clean_test.py")], { encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr || String(r.error));
});
