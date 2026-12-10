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
goes to server.py, served by Vercel at /api (api/index.py). Vercel Functions
reject request and response bodies over 4.5 MB, so those routes take files up
to 4 MB, and LibreOffice is not available there, so .doc/.ppt -> anything and
.xls -> PDF are disabled.

To run server.py elsewhere (any Docker host; the Dockerfile includes
LibreOffice, default limit 500 MB, env MAZEDOCS_MAX_UPLOAD_MB), set
window.MAZEDOCS_API_BASE to its https address before script.js loads.
GET /api reports the server's limit.
