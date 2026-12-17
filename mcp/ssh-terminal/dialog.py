import json, sys, tkinter as tk
from tkinter import simpledialog, ttk

mode, title, text = json.load(sys.stdin)
if mode == 'password' and sys.platform == 'win32':
    # Disable IME only in this dialog thread, before Tk creates its first window.
    import ctypes
    if not ctypes.windll.imm32.ImmDisableIME(ctypes.windll.kernel32.GetCurrentThreadId()):
        text += '\n未能禁用输入法，请手动切换至英文。'

root = tk.Tk()
root.withdraw()
root.attributes('-topmost', True)
if mode == 'confirm':
    class Confirm(simpledialog.Dialog):
        def body(self, frame):
            self.attributes('-topmost', True)
            ttk.Label(frame, text=text, wraplength=720, justify='left').pack(anchor='w', padx=12, pady=12)
            self.skip = tk.BooleanVar(self, False)
            ttk.Checkbutton(frame, text='本次连接 15 分钟内不再确认 sudo 命令（仍按需输入密码）',
                            variable=self.skip).pack(anchor='w', padx=12, pady=8)

        def buttonbox(self):
            buttons = ttk.Frame(self)
            buttons.pack(pady=10)
            ttk.Button(buttons, text='取消', command=self.cancel).pack(side='left', padx=6)
            ttk.Button(buttons, text='确认执行', command=self.ok).pack(side='left', padx=6)
            self.bind('<Escape>', self.cancel)

        def apply(self):
            self.result = 'skip15' if self.skip.get() else 'yes'

    value = Confirm(root, title).result
else:
    value = simpledialog.askstring(title, text, show='*', parent=root)
if not value:
    sys.exit(1)
sys.stdout.buffer.write(value.encode('utf-8'))
