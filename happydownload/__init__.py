"""Happydownload - Resilient, adaptive multi-connection downloader for massive files and web videos."""

__version__ = "2.1.0"
__author__ = "Aswin Lal S Y"

RELEASE_HIGHLIGHTS = [
    "Major download speed boost: eliminated mid-stream NTFS fsync stalls, cached TLS context, 4 MiB socket buffers, 8 initial connections, and faster adaptive scaling.",
    "Real Windows File Explorer folder picker (COM IFileOpenDialog) and proper ~/Downloads/Happydownload folder defaults when installed via pip.",
    "Single-click Open Folder using native Shell Explorer focus plus SSE DOM diffing so clicks are never dropped.",
    "Windows Toast & browser completion notifications now display the Happydownload logo and readable file sizes.",
    "One-time post-update acknowledgement banner so new releases are highlighted once after installation.",
]



