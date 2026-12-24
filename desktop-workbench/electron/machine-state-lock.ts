import { createHash } from "node:crypto";
import { mkdir, realpath } from "node:fs/promises";
import { createServer, type ListenOptions } from "node:net";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";

function leaseAddress(canonical: string): ListenOptions {
  const windows = process.platform === "win32";
  const identity = windows
    ? canonical.toLowerCase().replace(/^\\\\\?\\unc\\/, "\\\\").replace(/^\\\\\?\\/, "")
    : canonical;
  const digest = createHash("sha256").update(`aa-machine-state-v1\n${identity}`).digest();
  if (windows) {
    // libuv binds the first pipe instance exclusively. Python claims the same
    // name with FILE_FLAG_FIRST_PIPE_INSTANCE. Neither side needs a TCP port.
    return { path: "\\\\.\\pipe\\AgentsAnywhere.MachineState." + digest.toString("hex"), exclusive: true };
  }
  return { host: "127.0.0.1", port: 49152 + digest.readUInt16BE(0) % 16384, exclusive: true };
}

/** Short file transaction shared with Python: contracts/local-machine/2.0. */
export async function withMachineStateLock<T>(
  filePath: string,
  update: () => T | Promise<T>,
  timeoutMs = 5_000,
): Promise<T> {
  if (!Number.isFinite(timeoutMs) || timeoutMs < 0) throw new RangeError("Invalid machine state lock timeout");
  await mkdir(path.dirname(filePath), { recursive: true, mode: 0o700 });
  const directory = await realpath(path.dirname(filePath));
  const address = leaseAddress(path.join(directory, path.basename(filePath)));
  const deadline = performance.now() + timeoutMs;

  for (;;) {
    // Release on completion or process exit. Never exchange user data.
    const lease = createServer(socket => socket.destroy());
    try {
      await new Promise<void>((resolve, reject) => {
        lease.once("error", reject);
        lease.listen(address, () => {
          lease.off("error", reject);
          resolve();
        });
      });
    } catch (error) {
      const code = (error as NodeJS.ErrnoException).code;
      if (code !== "EADDRINUSE" && !(process.platform === "win32" && (code === "EACCES" || code === "EPERM" || code === "EBUSY"))) throw error;
      const remaining = deadline - performance.now();
      if (remaining <= 0) throw new Error("The local machine record is busy. Please retry.", { cause: error });
      await delay(Math.min(20, remaining));
      continue;
    }
    try {
      return await update();
    } finally {
      await new Promise<void>((resolve, reject) => lease.close(error => error ? reject(error) : resolve()));
    }
  }
}
