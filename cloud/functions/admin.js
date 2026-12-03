export async function onRequestGet(context) {
  const url = new URL(context.request.url);
  url.pathname = "/index.html";
  const resp = await context.env.ASSETS.fetch(new Request(url.toString(), context.request));
  const headers = new Headers(resp.headers);
  headers.set("Cache-Control", "no-store, no-cache, must-revalidate");
  return new Response(resp.body, { status: resp.status, headers });
}
