export default {
  async fetch(request) {
    const url = new URL(request.url);

    console.log(JSON.stringify({
      stage: "incoming",
      path: url.pathname,
      method: request.method,
      ua: request.headers.get("user-agent") || null,
      ts: Date.now()
    }));

    // diag
    if (url.pathname === "/__diag") {
      return new Response(
        JSON.stringify({ ok: true, host: url.host, path: url.pathname, ts: Date.now() }),
        { headers: { "content-type": "application/json" } }
      );
    }

    if (url.pathname === "/") {
      return Response.redirect(`${url.origin}/mcp`, 307);
    }

    if (url.pathname === "/.well-known/mcp/manifest.json") {
      // The proxy owns the snapshot shared with tools/list. Do not overlay it
      // with an independently published KV document or edge fallback tools.
      return fetch(request, { cache: "no-store" });
    }

    // everything else goes to origin (/mcp etc.)
    console.log(JSON.stringify({
      stage: "proxy",
      path: url.pathname,
      method: request.method,
      forwardTo: "origin"
    }));
    return fetch(request);
  },
};
