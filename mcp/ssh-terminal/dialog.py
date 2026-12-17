import json, sys, tkinter as tk
from tkinter import simpledialog, messagebox

mode, title, text = json.load(sys.stdin)
root = tk.Tk()
root.withdraw()
root.attributes('-topmost', True)
if mode == 'confirm':
    value = 'yes' if messagebox.askokcancel(title, text, parent=root) else None
else:
    value = simpledialog.askstring(title, text, show='*', parent=root)
if not value:
    sys.exit(1)
sys.stdout.buffer.write(value.encode('utf-8'))
