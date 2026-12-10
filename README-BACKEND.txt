MazeDocs converter backend
==========================

- The Universal Converter posts to /api on the same site. On Vercel that is
  api/index.py, which serves the FastAPI app in server.py.
- Vercel Functions reject request and response bodies over 4.5 MB, so on Vercel
  (VERCEL env var set) uploads are capped at 4 MB and oversized results return
  a clear error. GET /api reports the active limit; the page reads it.
- LibreOffice is not available on Vercel, so legacy .doc / .ppt / .xls routes
  are hidden there. The Dockerfile build includes LibreOffice and a 200 MB limit
  for hosts that can run containers.
- PDF tools (merge, organize, compress, images, scan, OCR) run in the browser and
  never touch the server.
