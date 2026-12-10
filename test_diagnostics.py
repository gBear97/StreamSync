"""Checks the diagnostics report says the right thing about VLC,
redacts sensitive paths/URLs, safely rotates logs, and catches missing
stdlib imports across the whole repository (including ui/).

    python3 test_diagnostics.py
"""

import ast
import io
import logging
import os
import platform
import queue
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import types
from pathlib import Path

import diagnostics

HERE = os.path.dirname(os.path.abspath(__file__))

STDLIB = {"subprocess", "os", "sys", "json", "time", "threading", "tempfile",
          "queue", "platform", "ctypes", "traceback", "shutil", "webbrowser",
          "math", "base64", "ssl", "socket", "hashlib", "plistlib", "shlex",
          "re", "struct", "logging"}


def _collect_target_names(node, out):
    """Collect Name(Store) identifiers from an assignment/for/with target."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
            out.add(sub.id)


def _direct_bindings(stmts):
    """Names bound directly in a scope's statement list (without descending
    into nested functions, classes, lambdas, or comprehensions)."""
    bound = set()

    def walk_stmt(node):
        if isinstance(node, ast.Import):
            for a in node.names:
                bound.add((a.asname or a.name).split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                if a.name != "*":
                    bound.add(a.asname or a.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
            return  # do not descend into child scope body
        elif isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                _collect_target_names(t, bound)
            if getattr(node, "value", None) is not None:
                walk_expr_for_walrus(node.value)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            _collect_target_names(node.target, bound)
            walk_expr_for_walrus(node.iter)
            for s in node.body + node.orelse:
                walk_stmt(s)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                walk_expr_for_walrus(item.context_expr)
                if item.optional_vars is not None:
                    _collect_target_names(item.optional_vars, bound)
            for s in node.body:
                walk_stmt(s)
        elif isinstance(node, ast.Try):
            for s in node.body + node.orelse + node.finalbody:
                walk_stmt(s)
            for h in node.handlers:
                if isinstance(h.name, str):
                    bound.add(h.name)
                for s in h.body:
                    walk_stmt(s)
        elif isinstance(node, (ast.If, ast.While)):
            walk_expr_for_walrus(node.test)
            for s in node.body + node.orelse:
                walk_stmt(s)
        elif isinstance(node, (ast.Expr, ast.Return, ast.Assert, ast.Raise)):
            for child in ast.iter_child_nodes(node):
                walk_expr_for_walrus(child)
        else:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.stmt):
                    walk_stmt(child)
                elif isinstance(child, ast.expr):
                    walk_expr_for_walrus(child)

    def walk_expr_for_walrus(node):
        if isinstance(node, ast.Lambda):
            return
        if isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            bound.add(node.target.id)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                walk_expr_for_walrus(child)

    for s in stmts:
        walk_stmt(s)
    return bound


def _arg_names(args):
    names = set()
    for a in (list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs)):
        names.add(a.arg)
    if args.vararg:
        names.add(args.vararg.arg)
    if args.kwarg:
        names.add(args.kwarg.arg)
    return names


def find_missing_stdlib_imports(tree):
    """Per-scope check for STDLIB names accessed via Attribute without being
    bound in any enclosing visible scope (module or enclosing functions)."""
    missing = set()
    # Stack of (is_class_scope, bound_names_set)
    scopes = [(False, _direct_bindings(tree.body))]

    def is_bound(name):
        # In Python, the innermost scope is always visible; enclosing class
        # bodies are NOT visible to nested functions/methods inside them.
        for idx in range(len(scopes) - 1, -1, -1):
            is_cls, names = scopes[idx]
            if idx < len(scopes) - 1 and is_cls:
                continue
            if name in names:
                return True
        return False

    def visit(node):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # Decorators, defaults, annotations are evaluated in enclosing scope
            for d in node.decorator_list:
                visit(d)
            for d in node.args.defaults:
                visit(d)
            for d in node.args.kw_defaults:
                if d is not None:
                    visit(d)
            for a in (list(node.args.posonlyargs) + list(node.args.args)
                      + list(node.args.kwonlyargs)
                      + ([node.args.vararg] if node.args.vararg else [])
                      + ([node.args.kwarg] if node.args.kwarg else [])):
                if a.annotation is not None:
                    visit(a.annotation)
            if node.returns is not None:
                visit(node.returns)
            fn_bound = _arg_names(node.args) | _direct_bindings(node.body)
            scopes.append((False, fn_bound))
            try:
                for s in node.body:
                    visit(s)
            finally:
                scopes.pop()
            return

        if isinstance(node, ast.ClassDef):
            for d in node.decorator_list:
                visit(d)
            for b in node.bases:
                visit(b)
            for kw in node.keywords:
                visit(kw.value)
            cls_bound = _direct_bindings(node.body)
            scopes.append((True, cls_bound))
            try:
                for s in node.body:
                    visit(s)
            finally:
                scopes.pop()
            return

        if isinstance(node, ast.Lambda):
            for d in node.args.defaults:
                visit(d)
            for d in node.args.kw_defaults:
                if d is not None:
                    visit(d)
            scopes.append((False, _arg_names(node.args)))
            try:
                visit(node.body)
            finally:
                scopes.pop()
            return

        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            # First generator's iter runs in the enclosing scope
            comp_bound = set()
            if node.generators:
                visit(node.generators[0].iter)
            scopes.append((False, comp_bound))
            try:
                for idx, gen in enumerate(node.generators):
                    if idx > 0:
                        visit(gen.iter)
                    _collect_target_names(gen.target, comp_bound)
                    for cond in gen.ifs:
                        visit(cond)
                if isinstance(node, ast.DictComp):
                    visit(node.key)
                    visit(node.value)
                else:
                    visit(node.elt)
            finally:
                scopes.pop()
            return

        if (isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and isinstance(node.value.ctx, ast.Load)):
            name = node.value.id
            if name in STDLIB and not is_bound(name):
                missing.add(name)
            return

        for child in ast.iter_child_nodes(node):
            visit(child)

    for stmt in tree.body:
        visit(stmt)
    return sorted(missing)


def _write_fake_pe(path, machine):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    buf = bytearray(0x80)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, 0x40)
    buf[0x40:0x44] = b"PE\x00\x00"
    struct.pack_into("<H", buf, 0x44, machine)
    with open(path, "wb") as f:
        f.write(buf)


def main():
    fails = []

    def check(label, got, want):
        if got != want:
            fails.append(f"{label}: got {got!r}, wanted {want!r}")

    def ok(label, cond):
        if not cond:
            fails.append(label)

    def probe(candidates, **kw):
        """A probe_vlc() result, without needing VLC or a Mac."""
        info = {"candidates": candidates, "loadable": None, "import_error": None,
                "libvlc_version": None, "libvlc_version_error": None,
                "plugins": None, "depcheck_found": None,
                "instance": None, "plugin_path": None}
        info.update(kw)
        return info

    # --- each cause gets its own answer -------------------------------------
    absent = probe([{"path": "/Applications/VLC.app/x", "exists": False}])
    ok("absent VLC is reported as not installed",
       "does not appear to be installed" in diagnostics.vlc_summary(absent))

    # The case that reads identically to "not installed" in the old message,
    # and has the opposite fix: VLC is there, it is simply the wrong build.
    wrong_arch = probe([{
        "path": "/Applications/VLC.app/x", "exists": True, "loads": False,
        "load_error": ("dlopen(...): tried: '/Applications/VLC.app/x' (mach-o "
                       "file, but is an incompatible architecture (have "
                       "'x86_64', need 'arm64e'))")}])
    summary = diagnostics.vlc_summary(wrong_arch)
    ok("an architecture mismatch is named as one",
       "different processor" in summary)
    ok("and it does not tell them to install what they already have",
       "does not appear to be installed" not in summary)

    signature = probe([{
        "path": "/Applications/VLC.app/x", "exists": True, "loads": False,
        "load_error": "code signature not valid for use in process"}])
    ok("a code-signing refusal is named as one",
       "code-signing" in diagnostics.vlc_summary(signature))

    # Present, loadable, but no plugins: libvlc gives back a null instance
    # rather than an error, so nothing else in the app can explain this.
    noplugins = probe(
        [{"path": "/Applications/VLC.app/x", "exists": True, "loads": True}],
        loadable="/Applications/VLC.app/x",
        plugins="missing: /Applications/VLC.app/Contents/MacOS/plugins")
    ok("missing plugins are named",
       "plugins folder is missing" in diagnostics.vlc_summary(noplugins))

    working = probe(
        [{"path": "/Applications/VLC.app/x", "exists": True, "loads": True}],
        loadable="/Applications/VLC.app/x", plugins="/x (400 plugins)")
    check("a loadable VLC is reported as loading",
          diagnostics.vlc_summary(working), "VLC loads correctly here.")

    # The case the first field report got wrong: python-vlc imported and read
    # a version out of the real library, and the verdict still said VLC would
    # not load - because a shallower probe (a bare dlopen) had failed. Deeper
    # evidence must always win over shallower.
    field_report = probe(
        [{"path": "/Applications/VLC.app/x", "exists": True, "loads": False,
          "load_error": "Failed to load dynlib/dll ... frozen."}],
        libvlc_version="3.0.23 Vetinari", instance="ok",
        plugins="/x (400 plugins)")
    fr = diagnostics.vlc_summary(field_report)
    ok("a working instance outranks a failed load probe", "VLC works here" in fr)
    ok("and points the search past VLC itself", "after startup" in fr)

    # Library loads, instance does not: the plugins diagnosis, reached from
    # real evidence this time rather than from the load probe.
    no_instance = probe(
        [{"path": "/Applications/VLC.app/x", "exists": True, "loads": True}],
        libvlc_version="3.0.23 Vetinari",
        instance="libvlc returned no instance",
        plugins="missing: /Applications/VLC.app/Contents/MacOS/plugins")
    ni = diagnostics.vlc_summary(no_instance)
    ok("a version without an instance names the instance failure",
       "no player could be started" in ni)
    ok("and names the plugins folder", "plugins" in ni)

    # VLC itself fine, bindings broken - a different fix from all of the above.
    bindings = probe(
        [{"path": "/Applications/VLC.app/x", "exists": True, "loads": True}],
        loadable="/Applications/VLC.app/x", plugins="/x (400 plugins)",
        import_error="ModuleNotFoundError: No module named 'vlc'")
    ok("a bindings-only failure is not blamed on VLC",
       "python-vlc bindings" in diagnostics.vlc_summary(bindings))

    # An unrecognised dlopen failure must still carry what dlopen said,
    # rather than falling through to a cheerful default.
    odd = probe([{"path": "/x", "exists": True, "loads": False,
                  "load_error": "something nobody has seen before"}])
    odd_summary = diagnostics.vlc_summary(odd)
    ok("an unknown load failure repeats the system's own words",
       "something nobody has seen before" in odd_summary)
    ok("and is not reported as success", "loads correctly" not in odd_summary)

    # --- libvlc_version unavailable must NOT be misdiagnosed as plugins ---
    unavail = probe(
        [{"path": "/Applications/VLC.app/Contents/MacOS/lib/libvlc.dylib",
          "exists": False}],
        libvlc_version=None,
        libvlc_version_error="NameError: libvlc not loaded",
        instance="failed: NameError('libvlc not loaded')",
        platform="darwin")
    us = diagnostics.vlc_summary(unavail)
    ok("missing libvlc with libvlc_version=None is NOT blamed on plugins",
       "does not appear to be installed" in us and "plugins folder" not in us)

    # Even if an old-format "(unavailable: ...)" string is passed, don't blame plugins
    legacy_unavail = probe(
        [{"path": "/Applications/VLC.app/Contents/MacOS/lib/libvlc.dylib",
          "exists": False}],
        libvlc_version="(unavailable: NameError)",
        instance="failed: NameError()",
        platform="darwin")
    ok("legacy '(unavailable: ...)' version string is not treated as loaded",
       "does not appear to be installed" in diagnostics.vlc_summary(legacy_unavail))

    # Live probe_vlc() with vlc.libvlc_get_version raising keeps libvlc_version None
    saved_vlc = sys.modules.get("vlc")
    had_vlc = "vlc" in sys.modules
    saved_is_mac, saved_is_win = diagnostics.IS_MAC, diagnostics.IS_WIN
    saved_win_cands = diagnostics._windows_vlc_candidates
    saved_try_load = diagnostics._try_load
    tmp_win = tempfile.mkdtemp(prefix="diag-win-")
    try:
        fake_vlc = types.ModuleType("vlc")
        fake_vlc.libvlc_get_version = lambda: (_ for _ in ()).throw(
            RuntimeError("no libvlc"))
        fake_vlc.Instance = lambda *a: None
        sys.modules["vlc"] = fake_vlc

        # Windows probe_vlc() + recursive plugins\*.dll walk + PE arch check
        win_dir = os.path.join(tmp_win, "VLC")
        win_dll = os.path.join(win_dir, "libvlc.dll")
        _write_fake_pe(win_dll, 0x8664)
        os.makedirs(os.path.join(win_dir, "plugins", "access"))
        os.makedirs(os.path.join(win_dir, "plugins", "codec"))
        open(os.path.join(win_dir, "plugins", "access", "libhttp_plugin.dll"), "wb").close()
        open(os.path.join(win_dir, "plugins", "codec", "libflac_plugin.dll"), "wb").close()

        diagnostics.IS_MAC = False
        diagnostics.IS_WIN = True
        diagnostics._windows_vlc_candidates = lambda: [win_dll]
        diagnostics._try_load = lambda p: (True, None)
        win_info = diagnostics.probe_vlc()
        check("probe_vlc keeps libvlc_version None on error",
              win_info["libvlc_version"], None)
        ok("probe_vlc records libvlc_version_error",
           "no libvlc" in (win_info["libvlc_version_error"] or ""))
        ok("probe_vlc walks Windows plugins subdirectories for *.dll",
           "(2 plugins)" in (win_info["plugins"] or ""))
        check("probe_vlc reads Windows PE arch without /usr/bin/file",
              win_info["candidates"][0]["arch"], "x86_64 (64-bit)")
        check("probe_vlc skips macOS codesign on Windows",
              win_info["candidates"][0]["signed_by"], None)

        # Windows vlc_summary() messages: absent & 32-bit mismatch
        win_absent = probe(
            [{"path": r"C:\Program Files\VideoLAN\VLC\libvlc.dll", "exists": False}],
            platform="win32")
        wa = diagnostics.vlc_summary(win_absent)
        ok("Windows absent summary names libvlc.dll / Program Files",
           "does not appear to be installed" in wa and "libvlc.dll" in wa)
        ok("Windows absent summary never mentions macOS /Applications or Spotlight",
           "/Applications" not in wa and "Spotlight" not in wa)

        win_32 = probe(
            [{"path": r"C:\Program Files (x86)\VideoLAN\VLC\libvlc.dll",
              "exists": True, "arch": "x86 (32-bit)", "loads": False,
              "load_error": "[WinError 193] %1 is not a valid Win32 application"}],
            platform="win32")
        w32 = diagnostics.vlc_summary(win_32)
        ok("Windows 32-bit mismatch advises 64-bit VLC",
           "64-bit VLC" in w32 and "32-bit" in w32)
    finally:
        if had_vlc:
            sys.modules["vlc"] = saved_vlc
        else:
            sys.modules.pop("vlc", None)
        diagnostics.IS_MAC, diagnostics.IS_WIN = saved_is_mac, saved_is_win
        diagnostics._windows_vlc_candidates = saved_win_cands
        diagnostics._try_load = saved_try_load
        shutil.rmtree(tmp_win, ignore_errors=True)

    # --- redact() ------------------------------------------------------------
    home = os.path.expanduser("~").rstrip("/\\")
    sample = (f"log: {home}/Library/Logs/StreamSync/streamsync.log\n"
              f"sibling: {home}extra/file.txt\n"
              "relay: wss://random-sub-123.trycloudflare.com\n"
              "http: https://other-tunnel.trycloudflare.com/room\n")
    redacted = diagnostics.redact(sample)
    if len(home) > 1:
        ok("redact replaces home dir with ~",
           "~/Library/Logs/StreamSync/streamsync.log" in redacted)
        ok("redact leaves sibling prefixes untouched",
           f"{home}extra/file.txt" in redacted)
    ok("redact masks wss trycloudflare subdomain",
       "wss://<redacted>.trycloudflare.com" in redacted
       and "random-sub-123" not in redacted)
    ok("redact masks https trycloudflare subdomain",
       "https://<redacted>.trycloudflare.com/room" in redacted
       and "other-tunnel" not in redacted)

    # --- _run stderr separation & _spotlight_vlc non-zero returncode ---------
    saved_sub_run = subprocess.run
    saved_is_mac2 = diagnostics.IS_MAC
    try:
        diagnostics.IS_MAC = True
        subprocess.run = lambda *a, **k: types.SimpleNamespace(
            returncode=0, stdout="/Applications/VLC.app\n",
            stderr="mdfind warning: noisy stderr\n")
        spot = diagnostics._spotlight_vlc()
        check("_spotlight_vlc excludes stderr warnings",
              spot, ["/Applications/VLC.app/Contents/MacOS/lib/libvlc.dylib"])

        subprocess.run = lambda *a, **k: types.SimpleNamespace(
            returncode=1, stdout="/fake/path\n", stderr="error\n")
        check("_run returns None on non-zero exit when include_stderr=False",
              diagnostics._run(["/usr/bin/mdfind", "x"]), None)
        check("_spotlight_vlc returns [] on non-zero returncode",
              diagnostics._spotlight_vlc(), [])

        subprocess.run = lambda *a, **k: types.SimpleNamespace(
            returncode=0, stdout="", stderr="Authority=Developer ID\n")
        check("_signer_of reads stderr via include_stderr=True",
              diagnostics._signer_of("/fake/libvlc.dylib"), "Developer ID")
    finally:
        subprocess.run = saved_sub_run
        diagnostics.IS_MAC = saved_is_mac2

    # --- the report itself ---------------------------------------------------
    text = diagnostics.report()
    for section in ("StreamSync diagnostics", "VLC", "Video output", "Network",
                    "First-run gate", "verdict:"):
        ok(f"report contains {section!r}", section in text)
    ok("report names the redacted log file",
       diagnostics.redact(diagnostics.LOG_FILE) in text)
    if len(home) > 1 and home != "~":
        ok("report redacts home directory paths",
           (home + os.sep) not in text and (home + "/") not in text)

    info = diagnostics.describe()
    for key in ("streamsync", "frozen", "process_arch", "translocated",
                "os", "windows", "macos", "log"):
        ok(f"describe() reports {key}", key in info)

    # --- the log -------------------------------------------------------------
    saved_dir, saved_file = diagnostics.LOG_DIR, diagnostics.LOG_FILE
    saved_default = diagnostics._DEFAULT_LOG_FILE
    root_logger = logging.getLogger("streamsync")
    saved_handlers = list(root_logger.handlers)
    saved_level = root_logger.level
    tmp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    tmp = tmp_dir.name
    try:
        diagnostics.LOG_DIR = tmp
        diagnostics.LOG_FILE = os.path.join(tmp, "streamsync.log")

        # --selftest skips writing to the user's default streamsync.log
        selftest_log = os.path.join(tmp, "user-default.log")
        diagnostics.LOG_FILE = selftest_log
        diagnostics._DEFAULT_LOG_FILE = selftest_log
        saved_argv = list(sys.argv)
        saved_err, sys.stderr = sys.stderr, io.StringIO()
        try:
            sys.argv = saved_argv + ["--selftest"]
            diagnostics.log("selftest line")
            st_echo = sys.stderr.getvalue()
        finally:
            sys.argv = saved_argv
            sys.stderr = saved_err
            diagnostics._DEFAULT_LOG_FILE = saved_default
            diagnostics.LOG_FILE = os.path.join(tmp, "streamsync.log")
        ok("--selftest skips writing to the default streamsync.log",
           not os.path.exists(selftest_log))
        ok("--selftest still echoes to stderr", "selftest line" in st_echo)

        diagnostics.log("hello")
        with open(diagnostics.LOG_FILE) as f:
            ok("log writes the message", "hello" in f.read())

        diagnostics.log_block("block:", "one\ntwo")
        with open(diagnostics.LOG_FILE) as f:
            body = f.read()
        ok("log_block indents every line",
           "    one" in body and "    two" in body)

        # Orphaned .rotating.<dead_pid> recovery: restored when target missing,
        # deleted when target already exists.
        dead_orphan_restore = diagnostics.LOG_FILE + ".2.rotating.999999"
        dead_orphan_remove = diagnostics.LOG_FILE + ".rotating.999999"
        with open(dead_orphan_restore, "w") as f:
            f.write("recovered\n")
        with open(dead_orphan_remove, "w") as f:
            f.write("stale\n")
        diagnostics._recover_orphaned_rotations()
        ok("orphaned .rotating.<dead_pid> restored when target absent",
           os.path.exists(diagnostics.LOG_FILE + ".2")
           and not os.path.exists(dead_orphan_restore))
        ok("orphaned .rotating.<dead_pid> removed when target exists",
           not os.path.exists(dead_orphan_remove))
        os.remove(diagnostics.LOG_FILE + ".2")

        # A log that grows without bound is a bug report nobody can send.
        with open(diagnostics.LOG_FILE, "w") as f:
            f.write("x" * (diagnostics.MAX_LOG_BYTES + 1))
        diagnostics.log("after rotation")
        ok("an oversized log is rotated aside",
           os.path.exists(diagnostics.LOG_FILE + ".1"))
        ok("and the live log restarts small",
           os.path.getsize(diagnostics.LOG_FILE) < 1000)

        # The whole point is evidence surviving a crash nobody watched.
        saved_hook, saved_thread_hook = sys.excepthook, threading.excepthook
        try:
            chained, thread_chained = [], []
            sys.excepthook = lambda *a: chained.append(a)
            threading.excepthook = thread_chained.append
            diagnostics.install_excepthook()
            diagnostics.install_excepthook()
            inner = sys.excepthook
            try:
                raise ValueError("boom")
            except ValueError:
                inner(*sys.exc_info())
            with open(diagnostics.LOG_FILE) as f:
                body = f.read()
            ok("an uncaught exception reaches the log",
               "UNCAUGHT EXCEPTION" in body and "boom" in body)
            ok("and is still passed on to the previous hook", len(chained) == 1)
            check("installing the hooks twice logs a crash once",
                  body.count("ValueError: boom"), 1)

            def listen():
                raise RuntimeError("worker boom")

            worker = threading.Thread(target=listen, name="audio-worker")
            worker.start()
            worker.join()
            with open(diagnostics.LOG_FILE) as f:
                body = f.read()
            ok("a worker thread's exception reaches the log",
               "RuntimeError: worker boom" in body)
            ok("with its full traceback",
               "Traceback (most recent call last)" in body
               and "in listen" in body)
            ok("naming the thread it killed", "'audio-worker'" in body)
            check("and is still passed on to the previous thread hook",
                  [a.exc_type for a in thread_chained], [RuntimeError])
            check("a worker crash is logged once",
                  body.count("RuntimeError: worker boom"), 1)

            quitter = threading.Thread(target=sys.exit, name="quitter")
            quitter.start()
            quitter.join()
            with open(diagnostics.LOG_FILE) as f:
                ok("a thread's SystemExit is not logged as a crash",
                   "'quitter'" not in f.read())
        finally:
            sys.excepthook, threading.excepthook = saved_hook, saved_thread_hook

        def on_click():
            raise KeyError("tk boom")

        try:
            import tkinter
        except ImportError:
            tk_root = types.SimpleNamespace()
            diagnostics.install_tk_hook(tk_root)
            try:
                on_click()
            except KeyError:
                tk_root.report_callback_exception(*sys.exc_info())
        else:
            tk_root = tkinter.Tk.__new__(tkinter.Tk)
            tk_root.master = None
            diagnostics.install_tk_hook(tk_root)
            tkinter.CallWrapper(on_click, None, tk_root)()
        with open(diagnostics.LOG_FILE) as f:
            body = f.read()
        ok("a Tk callback's exception reaches the log",
           "UNCAUGHT EXCEPTION in a Tk callback" in body
           and "KeyError: 'tk boom'" in body)
        ok("with its full traceback", "in on_click" in body)

        logger = logging.getLogger("streamsync.test")
        saved_err, sys.stderr = sys.stderr, io.StringIO()
        try:
            logger.info("film loaded")
            logger.debug("frame detail")
            try:
                raise OSError("disk gone")
            except OSError:
                logger.warning("save FAILED", exc_info=True)
            echoed = sys.stderr.getvalue()
        finally:
            sys.stderr = saved_err
        with open(diagnostics.LOG_FILE) as f:
            body = f.read()
        ok("a module logger's line reaches the log",
           "INFO streamsync.test: film loaded" in body)
        check("once, though the handler was installed twice",
              body.count("film loaded"), 1)
        ok("with exc_info's traceback, indented as one entry",
           "WARNING streamsync.test: save FAILED\n    Traceback" in body
           and "\n    OSError: disk gone" in body)
        ok("DEBUG detail reaches the file",
           "DEBUG streamsync.test: frame detail" in body)
        ok("but not the Terminal", "frame detail" not in echoed)
        ok("where INFO still echoes, as log() does", "film loaded" in echoed)

        for gen in range(1, 6):
            with open(diagnostics.LOG_FILE, "w") as f:
                f.write(f"generation {gen}\n" + "x" * diagnostics.MAX_LOG_BYTES)
            logger.info("rotate")
        check("rotation keeps three old logs",
              sorted(n for n in os.listdir(tmp) if n != "streamsync.log"),
              ["streamsync.log.1", "streamsync.log.2", "streamsync.log.3"])

        def generation(path):
            try:
                with open(path) as f:
                    return f.readline(40).strip()
            except OSError:
                return None

        check("the newest is .1", generation(diagnostics.LOG_FILE + ".1"),
              "generation 5")
        check("the oldest kept is .3", generation(diagnostics.LOG_FILE + ".3"),
              "generation 3")
        ok("the live log restarts with the line that rotated it",
           os.path.getsize(diagnostics.LOG_FILE) < 1000)
        ok("each log may reach 2 MB", diagnostics.MAX_LOG_BYTES >= 2_000_000)

        held, tried, real_replace = set(), [], os.replace

        def replace(src, dst):
            tried.extend((src, dst))
            if src in held or dst in held:
                raise PermissionError(13, "in use by another process", src)
            real_replace(src, dst)

        def backups():
            return [generation(diagnostics.LOG_FILE + f".{n}") for n in (1, 2, 3)]

        with open(diagnostics.LOG_FILE, "w") as f:
            f.write("generation 6\n" + "x" * diagnostics.MAX_LOG_BYTES)
        os.replace = replace
        try:
            held.add(diagnostics.LOG_FILE)
            for _ in range(5):
                diagnostics.log("while the log is held open")
            check("a live log that will not move leaves every old log in place",
                  backups(), ["generation 5", "generation 4", "generation 3"])
            with open(diagnostics.LOG_FILE) as f:
                live = f.read()
            ok("and keeps writing on the end of itself",
               live.startswith("generation 6")
               and live.count("while the log is held open") == 5)
            check("and is not tried again on every line",
                  tried.count(diagnostics.LOG_FILE), 1)

            held.clear()
            with open(diagnostics.LOG_FILE, "a") as f:
                f.write("x" * getattr(diagnostics, "ROTATE_RETRY_BYTES", 0))
            diagnostics.log("let go")
            check("then rotates, one generation down",
                  backups(), ["generation 6", "generation 5", "generation 4"])

            with open(diagnostics.LOG_FILE, "w") as f:
                f.write("generation 7\n" + "x" * diagnostics.MAX_LOG_BYTES)
            for n in (1, 2, 3):
                for k in (1, 2, 3):
                    with open(diagnostics.LOG_FILE + f".{k}", "w") as f:
                        f.write(f"generation {7 - k}\n")
                old = diagnostics.LOG_FILE + f".{n}"
                held.clear()
                held.add(old)
                tried.clear()
                diagnostics.log(f"while .{n} is held open")
                ok(f"with .{n} held, a full log still tries to rotate",
                   old in tried)
                check(f"with .{n} held, no old log is lost or moved",
                      backups(), ["generation 6", "generation 5", "generation 4"])
                check(f"with .{n} held, the live log stays where it was",
                      generation(diagnostics.LOG_FILE), "generation 7")
                check(f"with .{n} held, nothing is left half-moved",
                      sorted(os.listdir(tmp)),
                      ["streamsync.log", "streamsync.log.1", "streamsync.log.2",
                       "streamsync.log.3"])
                with open(diagnostics.LOG_FILE, "a") as f:
                    f.write("x" * getattr(diagnostics, "ROTATE_RETRY_BYTES", 0))
            held.clear()
            diagnostics.log("all let go")
            check("once let go, it rotates one generation down",
                  backups(), ["generation 7", "generation 6", "generation 5"])

            os.remove(diagnostics.LOG_FILE + ".1")
            with open(diagnostics.LOG_FILE, "w") as f:
                f.write("generation 8\n" + "x" * diagnostics.MAX_LOG_BYTES)
            diagnostics.log("after .1 was deleted")
            check("a gap in the old logs is filled, and none beyond it dropped",
                  backups(), ["generation 8", "generation 6", "generation 5"])
        finally:
            os.replace = real_replace

        diagnostics.log_session_start()
        with open(diagnostics.LOG_FILE) as f:
            start = [ln for ln in f if " starting (" in ln]
        ok("the startup line is logged", len(start) == 1)
        ok("and names the OS and its build",
           bool(start) and platform.platform() in start[0])
        ok("and how the app was launched",
           bool(start) and f"args {sys.argv[1:]}" in start[0])

        blocker = os.path.join(tmp, "not-a-folder")
        open(blocker, "w").close()
        diagnostics.LOG_DIR = os.path.join(blocker, "nowhere")
        diagnostics.LOG_FILE = os.path.join(diagnostics.LOG_DIR, "streamsync.log")
        try:
            diagnostics.log("this cannot be written")
        except Exception as e:
            fails.append(f"log raised when it could not write: {e!r}")
        ok("where it really could not", not os.path.exists(diagnostics.LOG_FILE))

        # --- config saves leave a trace --------------------------------------
        import controller

        def read_log():
            try:
                with open(diagnostics.LOG_FILE) as f:
                    return f.read()
            except OSError:
                return ""

        saved_cfg = controller.CONFIG_PATH
        try:
            diagnostics.LOG_DIR = tmp
            diagnostics.LOG_FILE = os.path.join(tmp, "config-saves.log")
            ctl = controller.SyncController(queue.Queue(), None)
            ctl.auto_enabled, ctl.watch_enabled = True, False

            controller.CONFIG_PATH = Path(tmp) / "streamsync.json"
            ctl.save_config({"hint": ""})
            ok("the settings were written",
               controller.CONFIG_PATH.read_text().startswith("{"))
            ok("a config save is logged, with the auto arming flags",
               "config saved (auto=True pause_with_stream=False rule=balanced)"
               in read_log())

            controller.CONFIG_PATH = Path(tmp) / "no-such-folder" / "streamsync.json"
            try:
                ctl.save_config({"hint": ""})
            except Exception as e:
                fails.append(f"a failed config save raised: {e!r}")
            failed = read_log().partition("config save FAILED:")[2]
            ok("a failed save is logged as one", bool(failed))
            ok("with its traceback and the path it could not write",
               "Traceback (most recent call last)" in failed
               and "no-such-folder" in failed)
            check("and not also as a save that worked",
                  read_log().count("config saved ("), 1)
        finally:
            controller.CONFIG_PATH = saved_cfg
    finally:
        diagnostics.LOG_DIR, diagnostics.LOG_FILE = saved_dir, saved_file
        diagnostics._DEFAULT_LOG_FILE = saved_default
        root_logger.handlers[:] = saved_handlers
        root_logger.setLevel(saved_level)
        tmp_dir.cleanup()

    # --- the shell installs the hooks ----------------------------------------
    for shell in ("ui/shell.py",):
        shell_path = os.path.join(HERE, shell)
        with open(shell_path, encoding="utf-8") as f:
            tree = ast.parse(f.read(), shell)
        main_fn = next(n for n in tree.body
                       if isinstance(n, ast.FunctionDef) and n.name == "main")
        called = {f"{n.func.value.id}.{n.func.attr}" for n in ast.walk(main_fn)
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                  and isinstance(n.func.value, ast.Name)}
        for hook in ("diagnostics.install_excepthook",
                     "diagnostics.install_tk_hook"):
            ok(f"{shell} main() calls {hook}", hook in called)

    # --- probing must never be what breaks the app ---------------------------
    saved_run = diagnostics._run
    try:
        diagnostics._run = lambda *a, **k: None
        live = diagnostics.probe_vlc()
        ok("probe_vlc survives every subprocess failing", isinstance(live, dict))
        ok("and still answers", bool(diagnostics.vlc_summary(live)))
    finally:
        diagnostics._run = saved_run

    # --- video embedding: the fix for sound-with-no-picture ------------------
    import players

    if sys.platform != "darwin":
        ok("the NSView bridge answers None where the symbol cannot exist",
           players._tk_nsview(0) is None)

    _calls = []
    _inputs = []
    _fake = types.SimpleNamespace(
        embedded=False,
        mp=types.SimpleNamespace(
            set_nsobject=_calls.append,
            video_set_mouse_input=lambda on: _inputs.append(("mouse", on)),
            video_set_key_input=lambda on: _inputs.append(("key", on))))

    _saved_nsview = players._tk_nsview
    try:
        players._tk_nsview = lambda wid: None
        ok("no NSView means no embedding, reported honestly",
           players.EmbeddedPlayer.attach_tk(_fake, 42) is False)
        ok("and the player is not marked embedded", _fake.embedded is False)
        check("and libvlc was never handed a bogus view", _calls, [])

        players._tk_nsview = lambda wid: 0xD0A
        ok("a real NSView is handed to libvlc",
           players.EmbeddedPlayer.attach_tk(_fake, 42) is True)
        check("as the view the bridge resolved", _calls, [0xD0A])
        ok("and the player is marked embedded", _fake.embedded is True)
        check("with libvlc's mouse input on and its key input off", _inputs,
              [("mouse", True), ("key", False)])

        _calls.clear()
        ok("attaching twice is a cheap no-op",
           players.EmbeddedPlayer.attach_tk(_fake, 42) is True)
        check("that does not touch libvlc again", _calls, [])
    finally:
        players._tk_nsview = _saved_nsview

    # --- a module used but never imported (per-scope, top-level + ui/**) -----
    # Verify our per-scope checker catches a local variable in one function
    # masking a missing stdlib import in a sibling function.
    demo_src = (
        "def a(time):\n    return time\n"
        "def b():\n    return time.sleep(0)\n"
    )
    check("per-scope AST check isolates sibling function locals",
          find_missing_stdlib_imports(ast.parse(demo_src)), ["time"])

    py_files = []
    for name in sorted(os.listdir(HERE)):
        if name.endswith(".py"):
            py_files.append(os.path.join(HERE, name))
    ui_root = os.path.join(HERE, "ui")
    if os.path.isdir(ui_root):
        for root, _dirs, files in os.walk(ui_root):
            for name in sorted(files):
                if name.endswith(".py"):
                    py_files.append(os.path.join(root, name))

    ok("AST check scans ui/ package files too",
       any(os.path.relpath(p, HERE).replace("\\", "/").startswith("ui/")
           for p in py_files))

    for path in py_files:
        rel = os.path.relpath(path, HERE).replace("\\", "/")
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read(), rel)
        missing = find_missing_stdlib_imports(tree)
        if missing:
            fails.append(f"{rel} uses {', '.join(missing)} without importing it")

    if fails:
        print("DIAGNOSTICS TEST FAILED")
        for f in fails:
            print("  -", f)
        raise SystemExit(1)
    print("DIAGNOSTICS TEST PASSED")


if __name__ == "__main__":
    main()
