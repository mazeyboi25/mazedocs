MazeDocs converter backend
==========================

Two places can run the converter (server.py):

1. Container host (Railway, Render, Fly) - files up to 500 MB, all formats.
   - Deploy this repo; the Dockerfile builds it with LibreOffice included.
   - Optional env var MAZEDOCS_MAX_UPLOAD_MB changes the 500 MB limit.
   - Give the service a public domain, then set CONTAINER_URL near the top of
     the Universal Converter section in script.js to that address
     (e.g. "https://mazedocs-converter.up.railway.app") and push.

2. Vercel (api/index.py) - fallback, files up to 4 MB.
   Vercel Functions reject request and response bodies over 4.5 MB, and
   LibreOffice is not available there, so old .doc/.ppt/.xls are hidden.

The page asks CONTAINER_URL first and falls back to the site's own /api if the
container does not answer. GET /api reports each server's limit.

Uploads and results are streamed to disk and the temporary folder is deleted
after each job, so large files do not sit in memory.

PDF tools (merge, organize, compress, images, scan, OCR) run in the browser and
never touch either server.
