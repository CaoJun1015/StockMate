"""StockMate application bootstrap, including pre-window diagnostics."""
import atexit
import sys
import threading

from src import diagnostics


def launch():
    diagnostics.start()
    if diagnostics.session:
        atexit.register(diagnostics.session.close)
    if len(sys.argv) == 3 and sys.argv[1] == "--export-diagnostics":
        if diagnostics.session is None:
            return 1
        try:
            diagnostics.session.export(sys.argv[2])
        except Exception as exc:
            number = diagnostics.handled(exc, "EXPORT_FAILED")
            if sys.stderr is not None:
                print(f"导出失败，请选择可写文件夹并关闭占用 ZIP 的程序。错误编号 {(number or 'unknown')[:8]}",
                      file=sys.stderr)
            return 2
        return 0
    previous = threading.excepthook
    def thread_error(args):
        diagnostics.handled(args.exc_value, "BACKGROUND_TASK_FAILED")
        previous(args)
    threading.excepthook = thread_error
    try:
        from src.main import main
    except Exception as exc:
        identity = diagnostics.handled(exc)
        try:
            from PyQt6.QtWidgets import QApplication
            from src.ui.diagnostic_dialog import error_dialog
            app = QApplication.instance() or QApplication(sys.argv)
            error_dialog(None, "启动失败", "程序组件加载失败，请导出诊断包。", identity)
        except Exception:
            # Standard-library fallback when Qt itself cannot import.
            from tkinter import Tk, filedialog
            root = Tk()
            root.withdraw()
            try:
                path = filedialog.asksaveasfilename(title="程序启动失败，保存诊断包", defaultextension=".zip")
                if path and diagnostics.session:
                    try:
                        diagnostics.session.export(path)
                    except Exception as export_error:
                        from tkinter import messagebox
                        number = diagnostics.handled(export_error, "EXPORT_FAILED")
                        messagebox.showerror("导出失败", f"请检查保存位置。错误编号 {(number or 'unknown')[:8]}")
            finally:
                root.destroy()
        return 1
    return main()


if __name__ == "__main__":
    sys.exit(launch())
