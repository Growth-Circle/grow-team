const MAX_MIME_BYTES = 5 * 1024 * 1024;
const MAX_REQUEST_BYTES = 7 * 1024 * 1024;
const ALLOWED_SENDER = "noreply@growc.id";
const DEFAULT_MAX_RECIPIENTS = 10;
const encoder = new TextEncoder();

// Never returns early on a length mismatch: that would leak the secret's length through timing.
function tokensMatch(timingSafeEqual, given, expected) {
  const givenBytes = encoder.encode(given);
  const expectedBytes = encoder.encode(expected);
  return givenBytes.byteLength === expectedBytes.byteLength
    ? timingSafeEqual(givenBytes, expectedBytes)
    : !timingSafeEqual(givenBytes, givenBytes);
}

function headerValues(raw, names) {
  const head = raw.split(/\r?\n\r?\n/, 1)[0].replaceAll(/\r?\n[ \t]+/g, " ");
  const values = [];
  for (const line of head.split(/\r?\n/)) {
    const colon = line.indexOf(":");
    if (colon > 0 && names.includes(line.slice(0, colon).toLowerCase())) {
      values.push(line.slice(colon + 1));
    }
  }
  return values;
}

// Quoted display names and comments may contain "<" or ",", so strip them before splitting.
function addresses(headerValue) {
  const stripped = headerValue.replaceAll(/"(?:\\.|[^"\\])*"/g, '""').replaceAll(/\((?:\\.|[^)\\])*\)/g, "");
  return stripped.split(",").map((part) => {
    const angle = part.match(/<([^<>]*)>/);
    return (angle ? angle[1] : part).trim().toLowerCase();
  }).filter(Boolean);
}

function maxRecipients(env) {
  const configured = Number(env.MAX_RECIPIENTS);
  return Number.isInteger(configured) && configured > 0 ? configured : DEFAULT_MAX_RECIPIENTS;
}

export function createHandler(EmailMessage, timingSafeEqual) {
  return async (request, env) => {
    if (!env.RELAY_TOKEN) return new Response("Unavailable", { status: 503 });
    if (!tokensMatch(timingSafeEqual, request.headers.get("Authorization") ?? "", `Bearer ${env.RELAY_TOKEN}`)) {
      return new Response("Unauthorized", { status: 401 });
    }
    if (new URL(request.url).pathname !== "/send") return new Response("Not found", { status: 404 });
    if (request.method !== "POST") return new Response("Method not allowed", { status: 405 });
    if (Number(request.headers.get("Content-Length")) > MAX_REQUEST_BYTES) {
      return new Response("Too large", { status: 413 });
    }
    let payload;
    try {
      const body = await request.arrayBuffer();
      if (body.byteLength > MAX_REQUEST_BYTES) return new Response("Too large", { status: 413 });
      payload = JSON.parse(new TextDecoder().decode(body));
    } catch {
      return new Response("Invalid JSON", { status: 400 });
    }
    if (!payload || payload.from !== ALLOWED_SENDER ||
        typeof payload.to !== "string" || !/^[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+$/.test(payload.to) ||
        typeof payload.raw !== "string" || !payload.raw) {
      return new Response("Invalid message", { status: 400 });
    }
    if (encoder.encode(payload.raw).byteLength > MAX_MIME_BYTES) {
      return new Response("Too large", { status: 413 });
    }
    const from = headerValues(payload.raw, ["from"]).flatMap((value) => addresses(value));
    if (from.length !== 1 || from[0] !== ALLOWED_SENDER) {
      return new Response("Invalid sender", { status: 400 });
    }
    const recipients = headerValues(payload.raw, ["to", "cc", "bcc"]).flatMap((value) => addresses(value));
    if (recipients.length > maxRecipients(env)) {
      return new Response("Too many recipients", { status: 400 });
    }
    try {
      await env.EMAIL.send(new EmailMessage(payload.from, payload.to, payload.raw));
      return Response.json({ success: true });
    } catch (error) {
      const code = error.code || "E_DELIVERY_FAILED";
      console.error("Email delivery failed", code, error.message);
      return Response.json({ success: false, error: code }, { status: 502 });
    }
  };
}
