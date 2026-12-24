import assert from "node:assert/strict";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import test from "node:test";
import { withMachineStateLock } from "./machine-state-lock";

test("the machine lease serializes async updates and is released after an exception", async t => {
  const root = await mkdtemp(path.join(tmpdir(), "aa-desktop-lease-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const file = path.join(root, "测试 State.json");
  const alias = process.platform === "win32" ? path.join(root, "测试 STATE.JSON") : file;
  let active = false;
  const updates = await Promise.all(Array.from({ length: 6 }, (_, i) =>
    withMachineStateLock(i % 2 ? file : alias, async () => {
      assert.equal(active, false);
      active = true;
      await delay(8);
      active = false;
      return i;
    })
  ));
  assert.deepEqual(updates, [0, 1, 2, 3, 4, 5]);
  await assert.rejects(withMachineStateLock(file, () => { throw new Error("failed update"); }), /failed update/);
  assert.equal(await withMachineStateLock(alias, () => "next"), "next");
});

test("a concurrent transaction can time out but cannot replace a live owner", async t => {
  const root = await mkdtemp(path.join(tmpdir(), "aa-desktop-busy-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const file = path.join(root, "record.json");
  await withMachineStateLock(file, async () => {
    await assert.rejects(withMachineStateLock(file, () => assert.fail("entered"), 80), /busy/);
    await assert.rejects(withMachineStateLock(file, () => assert.fail("entered"), 0), /busy/);
  });
  for (const timeout of [-1, NaN, Infinity]) {
    await assert.rejects(withMachineStateLock(file, () => assert.fail("entered"), timeout), RangeError);
  }
});
