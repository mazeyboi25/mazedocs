// Issues short-lived tokens so the browser can upload big files straight to
// Vercel Blob (Functions only accept 4.5 MB bodies). /api (server.py) then
// downloads the file, deletes it, and converts it.
import { handleUpload } from "@vercel/blob/client";

const MAX_BYTES = 200 * 1024 * 1024;

export async function POST(request) {
  try {
    const body = await request.json();
    const result = await handleUpload({
      body,
      request,
      onBeforeGenerateToken: async (pathname) => {
        if (!pathname.startsWith("uploads/")) {
          throw new Error("Uploads only.");
        }

        return {
          maximumSizeInBytes: MAX_BYTES,
          addRandomSuffix: true,
          // Safety net: the server deletes each upload right after reading it.
          ttlDays: 1
        };
      }
    });

    return Response.json(result);
  }
  catch (error) {
    return Response.json({ error: error.message }, { status: 400 });
  }
}


// Daily sweep (vercel.json crons): removes converted files the browser never
// picked up. Only touches results/ older than an hour, so calling it is harmless.
export async function GET() {
  const { list, del } = await import("@vercel/blob");
  const cutoff = Date.now() - 60 * 60 * 1000;
  let cursor;
  let removed = 0;

  do {
    const page = await list({ prefix: "results/", cursor, limit: 1000 });
    const old = page.blobs.filter((blob) => new Date(blob.uploadedAt).getTime() < cutoff).map((blob) => blob.url);

    if (old.length) {
      await del(old);
      removed += old.length;
    }

    cursor = page.hasMore ? page.cursor : undefined;
  } while (cursor);

  return Response.json({ removed });
}
