"""Shared serialization for the thread-unsafe PDFium runtime."""
import threading

PDFIUM_LOCK = threading.RLock()
