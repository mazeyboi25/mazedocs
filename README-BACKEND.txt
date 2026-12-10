MazeDocs converter
==================

Most conversions run in the browser (script.js, "BROWSER CONVERSIONS"), so
there is no upload and no size limit beyond the device's memory:
  PDF -> text, PNG/JPG pages (.zip)
  DOCX -> text, HTML        PPTX -> text
  XLSX/XLS/CSV/JSON -> each other
  TXT -> PDF                HTML -> text
  JPG/PNG/WEBP -> each other and PDF
PDF tools (merge, organize, compress, images, scan, OCR) also run in the browser.

Everything else (PDF -> Word/PowerPoint, Word/PowerPoint/Excel -> PDF, etc.)
goes to server.py, served by Vercel at /api (api/index.py). The converter takes
files up to 200 MB.
- Up to 4 MB: the file is posted straight to /api and the result comes back.
- Bigger: Vercel Functions reject bodies over 4.5 MB, so the browser uploads
  the file to Vercel Blob (store "mazedocs-files") with a token from
  api/blob-upload.mjs. /api downloads it, deletes it, converts it, and puts a
  result over 4 MB back in Blob (results/); the browser downloads it and asks
  /api to delete it. Uploads expire after 1 day anyway; a daily cron
  (vercel.json) removes results older than an hour.
- LibreOffice is not available on Vercel, so .doc/.ppt -> anything and
  .xls -> PDF are disabled. Conversions must finish within Vercel's 300 s.

To run server.py elsewhere (any Docker host; the Dockerfile includes
LibreOffice, default limit 200 MB, env MAZEDOCS_MAX_UPLOAD_MB), set
window.MAZEDOCS_API_BASE to its https address before script.js loads.
GET /api reports the server's limit.
