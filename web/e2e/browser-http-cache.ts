import { createServer, request as forwardRequest } from "node:http";
import { test } from "./test";

export interface BrowserHttpCache {
  origin: URL;
  cacheResponse: (url: URL, cacheControl?: string) => void;
  networkReads: (url: URL) => number;
}

// Playwright routing disables the HTTP cache. Keep the loopback-only proxy
// guard and count actual requests at the reverse proxy instead.
export const httpCacheTest = test.extend<{ httpCache: BrowserHttpCache }>({
  proxy: { server: "http://127.0.0.1:1", bypass: "<-loopback>,localhost,127.0.0.1,[::1]" },
  _offlineNetwork: async ({ proxy }, runTest) => {
    if (!proxy || process.env.OCTOPUS_E2E_MODE !== "offline") {
      throw new Error("Cache stories require the offline loopback-only proxy");
    }
    await runTest();
  },
  httpCache: async ({ page, baseURL }, provideCache) => {
    if (!baseURL) throw new Error("Cache stories require the offline runner");
    const upstream = new URL(baseURL);
    const networkReads = new Map<string, number>();
    const cachedHeaders = new Map<string, string>();
    const proxy = createServer((incoming, outgoing) => {
      const requested = incoming.url ?? "/";
      if (incoming.method === "GET") {
        networkReads.set(requested, (networkReads.get(requested) ?? 0) + 1);
      }
      const forwarded = forwardRequest(upstream, {
        path: requested, method: incoming.method, headers: { ...incoming.headers, host: upstream.host },
      }, (response) => {
        const headers = { ...response.headers };
        const cacheControl = cachedHeaders.get(requested);
        if (cacheControl && response.statusCode === 200) headers["cache-control"] = cacheControl;
        outgoing.writeHead(response.statusCode ?? 502, headers);
        response.pipe(outgoing);
      });
      forwarded.on("error", (error) => outgoing.destroy(error));
      incoming.pipe(forwarded);
    });
    try {
      await new Promise<void>((resolve, reject) => {
        proxy.once("error", reject);
        proxy.listen(0, "127.0.0.1", resolve);
      });
      const address = proxy.address();
      if (!address || typeof address === "string") throw new Error("Cache proxy has no loopback port");
      // Only HTTP needs the proxy. Keep the application sockets on the runner.
      await page.addInitScript((host) => {
        window.WebSocket = class extends WebSocket {
          constructor(input: string | URL, protocols?: string | string[]) {
            const url = new URL(input);
            if (url.host === location.host) url.host = host;
            super(url, protocols);
          }
        };
      }, upstream.host);
      await provideCache({
        origin: new URL(`http://127.0.0.1:${address.port}`),
        cacheResponse: (url, cacheControl = "private, max-age=600") => {
          cachedHeaders.set(url.pathname + url.search, cacheControl);
        },
        networkReads: (url) => networkReads.get(url.pathname + url.search) ?? 0,
      });
    } finally {
      proxy.closeAllConnections();
      await new Promise<void>((resolve) => proxy.close(() => resolve()));
    }
  },
});
