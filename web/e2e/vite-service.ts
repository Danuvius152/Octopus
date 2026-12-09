import { writeFileSync } from "node:fs";
import { connect } from "node:net";
import { createServer } from "vite";

// The runner starts this process through the same port lease as webServer.
// Report readiness only after this process has bound the required port.
const ready = process.argv[2];
if (!ready) throw new Error("Shared Vite requires a readiness file");
const port = 5174;
// Match Playwright webServer's check across both loopback addresses.
const occupied = await Promise.all(["127.0.0.1", "::1"].map((host) => new Promise<boolean>((resolve) => {
  const socket = connect(port, host);
  socket.once("error", () => resolve(false));
  socket.once("connect", () => {
    socket.destroy();
    resolve(true);
  });
})));
if (occupied.some(Boolean)) throw new Error(`Shared E2E Vite port ${port} is already in use`);
const server = await createServer({ server: { port, strictPort: true } });
try {
  await server.listen();
  writeFileSync(ready, String(process.pid), { flag: "wx", mode: 0o600 });
} catch (error) {
  await server.close();
  throw error;
}
