"""Pure-ctypes Win32 layer (Qt-free).

Modules: ``api`` (shared declarations), ``hotkeys`` (RegisterHotKey on an own thread),
``input_hooks`` (WH_KEYBOARD_LL / WH_MOUSE_LL on an own thread), ``monitors`` (monitor geometry, DPI),
``window_style`` (extended styles, topmost, foreground, reduce-motion).

Callbacks into the application are made from the threads owned by these modules; the app marshals them
to the Qt GUI thread itself (signals / queued calls).
"""
