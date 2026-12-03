export async function onRequestGet() {
  return new Response(
    JSON.stringify({ status: "ok", mode: "cloudflare-pages", time: Math.floor(Date.now() / 1000) }),
    { headers: { "Content-Type": "application/json", "Cache-Control": "no-store" } },
  );
}
