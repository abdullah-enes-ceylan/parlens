"""Writes a Windows shortcut (.lnk). Through COM, because WScript.Shell can't handle every file name."""

from __future__ import annotations

import ctypes
import uuid
from pathlib import Path
from typing import Any

SHELL_LINK = "00021401-0000-0000-C000-000000000046"
I_SHELL_LINK = "000214F9-0000-0000-C000-000000000046"
I_PERSIST_FILE = "0000010b-0000-0000-C000-000000000046"
IN_PROCESS = 1
NO_PACKAGE = 15700


def in_store_app() -> bool:
    """Does this process belong to a Microsoft Store app, such as the Store's Python?"""
    length = ctypes.c_uint32(0)
    return ctypes.windll.kernel32.GetCurrentPackageFullName(ctypes.byref(length), None) != NO_PACKAGE


def _guid(text: str) -> Any:
    return ctypes.create_string_buffer(uuid.UUID(text).bytes_le, 16)


def _call(obj: ctypes.c_void_p, index: int, types: tuple[Any, ...], *args: Any) -> None:
    """Calls a COM method by its place in the interface; OSError if it fails."""
    table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *types)(table[index])(obj, *args)


def _release(obj: ctypes.c_void_p) -> None:
    if obj:
        table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(table[2])(obj)


def write_link(path: Path, target: str, arguments: str, icon: Path, comment: str) -> None:
    text, number, pointer = ctypes.c_wchar_p, ctypes.c_int, ctypes.c_void_p
    ole32 = ctypes.OleDLL("ole32")
    ole32.CoInitialize(None)
    link, file = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        ole32.CoCreateInstance(_guid(SHELL_LINK), None, IN_PROCESS, _guid(I_SHELL_LINK), ctypes.byref(link))
        _call(link, 20, (text,), target)  # SetPath
        _call(link, 11, (text,), arguments)  # SetArguments
        _call(link, 17, (text, number), str(icon), 0)  # SetIconLocation
        _call(link, 7, (text,), comment)  # SetDescription
        _call(link, 0, (pointer, pointer), _guid(I_PERSIST_FILE), ctypes.byref(file))  # QueryInterface
        _call(file, 6, (text, number), str(path), 1)  # Save
    finally:
        _release(file)
        _release(link)
        ole32.CoUninitialize()
