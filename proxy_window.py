"""双击启动本机 HTTP 代理，显示运行状态。"""
from threading import Thread
import tkinter as tk
from tkinter import messagebox, ttk

from proxy import DEFAULT_HOST, DEFAULT_PORT, ProxyServer


def main() -> None:
    window = tk.Tk()
    window.title("HTTP 代理服务器")
    window.resizable(False, False)
    window.minsize(320, 158)
    window.columnconfigure(0, weight=1)
    window.withdraw()

    try:
        server = ProxyServer((DEFAULT_HOST, DEFAULT_PORT))
    except OSError as error:
        messagebox.showerror(
            "代理启动失败",
            f"无法监听 {DEFAULT_HOST}:{DEFAULT_PORT}。\n\n{error}",
            parent=window,
        )
        window.destroy()
        return

    with server:
        worker = Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="http-proxy",
            daemon=True,
        )
        worker.start()
        try:
            content = ttk.Frame(window, padding=(24, 20))
            content.grid(sticky="nsew")
            content.columnconfigure(0, weight=1)
            ttk.Label(
                content, text="代理正在运行", font=("Microsoft YaHei UI", 14, "bold")
            ).grid(row=0, column=0, sticky="w")
            ttk.Label(
                content, text=f"{DEFAULT_HOST}:{DEFAULT_PORT}", font=("Consolas", 12)
            ).grid(row=1, column=0, sticky="w", pady=(8, 16))
            ttk.Button(content, text="停止代理", command=window.destroy).grid(
                row=2, column=0, sticky="e"
            )

            window.deiconify()
            window.mainloop()
        finally:
            server.shutdown()
            worker.join()


if __name__ == "__main__":
    main()
