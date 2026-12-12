# Publishing CSV golden files

The schemas and byte conventions come from the files used for the December 2026 manual imports. Adobe Stock used the successfully imported `adobe_fixed.csv`, with LF line endings and the official five headers. Pond5 used the priced publishing CSV, with CRLF line endings and eight headers. Both files used UTF-8 without a BOM and quoted the comma-separated keyword field.

The rows here contain synthetic metadata and filenames. The expected bytes are maintained by hand independently of the exporter. Keep the line endings when editing these files.
