import os
import sqlite3
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from datetime import datetime

import matplotlib
matplotlib.use('TkAgg')
import matplotlib.pyplot as plt
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg

# Path to the local GUI SQLite database (same directory as this file)
_GUI_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(_GUI_DIR, 'gui_log.db')

# OBD parameter definitions (code, label, unit)
OBD_PARAMETERS = [
    ('0104', 'Carico Motore',          '%'),
    ('0105', 'Temp. Liquido Raffred.', '°C'),
    ('010B', 'Pressione Turbo/MAP',    'kPa'),
    ('010C', 'Giri Motore (RPM)',       'rpm'),
    ('010D', 'Velocità Veicolo',        'km/h'),
    ('010F', 'Temp. Aria Aspirata',    '°C'),
    ('0110', 'MAF (Flusso Aria)',       'g/s'),
    ('0111', 'Posizione Farfalla',      '%'),
    ('0142', 'Voltaggio Centralina',    'V'),
    ('012F', 'Livello Carburante',      '%'),
    ('015C', 'Temp. Olio Motore',       '°C'),
    ('0133', 'Pressione Barometrica',   'kPa'),
]


def load_data_from_db():
    """Load all log records from gui_log.db ordered by creation time."""
    if not os.path.exists(DB_FILE):
        return []
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("SELECT data, timestamp FROM obd_logs ORDER BY timestamp ASC, id ASC")
    rows = cursor.fetchall()
    conn.close()
    return rows


def parse_payload(payload, db_timestamp):
    """
    Parse a payload string in the format:
        HH:MM:SS.mmm : CODE | Name | value unit | raw § CODE | ...

    Returns a dict mapping OBD code -> (timestamp_str, float_value or None).
    db_timestamp is used as fallback when no timestamp is embedded in payload.
    """
    result = {}
    try:
        parts = payload.split(' : ', 1)
        timestamp = parts[0].strip() if len(parts) > 1 else str(db_timestamp)
        data_part = parts[1] if len(parts) > 1 else parts[0]

        for record in data_part.split('§'):
            record = record.strip()
            if not record:
                continue
            fields = [f.strip() for f in record.split('|')]
            if len(fields) < 3:
                continue
            code = fields[0]
            value_str = fields[2]  # e.g. "21.57 %" or "N/A"
            raw = fields[3] if len(fields) >= 4 else ''

            if value_str == 'N/A' or raw == 'NO DATA':
                result[code] = (timestamp, None)
            else:
                # Strip unit suffix and convert to float
                parts_val = value_str.split()
                numeric_part = parts_val[0] if parts_val else None
                try:
                    result[code] = (timestamp, float(numeric_part)) if numeric_part is not None else (timestamp, None)
                except ValueError:
                    result[code] = (timestamp, None)
    except Exception:
        pass
    return result


def build_time_series(rows):
    """
    Given raw DB rows [(payload, created_at), ...], build per-code time series
    applying forward-fill for missing/N/A values.

    Returns a dict: code -> {'timestamps': [...], 'values': [...]}
    """
    series = {code: {'timestamps': [], 'values': []} for code, _, _ in OBD_PARAMETERS}
    last_value = {code: None for code, _, _ in OBD_PARAMETERS}

    for payload, db_ts in rows:
        parsed = parse_payload(payload, db_ts)
        for code, _, _ in OBD_PARAMETERS:
            if code in parsed:
                ts, val = parsed[code]
                if val is None:
                    val = last_value[code]  # forward-fill
                else:
                    last_value[code] = val
                if val is not None:
                    series[code]['timestamps'].append(ts)
                    series[code]['values'].append(val)

    return series


def _save_figure(fig, default_filename):
    """Open a Save As dialog and save the figure as PNG."""
    filepath = filedialog.asksaveasfilename(
        defaultextension='.png',
        filetypes=[('PNG image', '*.png'), ('All files', '*.*')],
        initialfile=default_filename,
    )
    if filepath:
        fig.savefig(filepath, dpi=150, bbox_inches='tight')
        messagebox.showinfo('Download', f'Grafico salvato in:\n{filepath}')


class ChartWindow:
    """Toplevel window that displays one chart per OBD parameter."""

    COLS = 3  # charts per row

    def __init__(self, parent):
        self.win = tk.Toplevel(parent)
        self.win.title('Grafici Misurazioni OBD')
        self.win.geometry('1200x800')

        # ── toolbar ──────────────────────────────────────────────────────────
        toolbar = tk.Frame(self.win, pady=4)
        toolbar.pack(side=tk.TOP, fill=tk.X)

        tk.Button(
            toolbar,
            text='⬇ Scarica Tutti i Grafici',
            command=self._download_all,
            bg='#2196F3',
            fg='white',
            font=('Arial', 10, 'bold'),
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=8)

        tk.Button(
            toolbar,
            text='🔄 Aggiorna',
            command=self._refresh,
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=4)

        # ── scrollable canvas ─────────────────────────────────────────────────
        container = tk.Frame(self.win)
        container.pack(fill=tk.BOTH, expand=True)

        self._canvas_scroll = tk.Canvas(container, highlightthickness=0)
        vsb = ttk.Scrollbar(container, orient=tk.VERTICAL, command=self._canvas_scroll.yview)
        self._canvas_scroll.configure(yscrollcommand=vsb.set)

        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self._canvas_scroll.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self._inner_frame = tk.Frame(self._canvas_scroll)
        self._canvas_window = self._canvas_scroll.create_window(
            (0, 0), window=self._inner_frame, anchor='nw'
        )

        self._inner_frame.bind('<Configure>', self._on_inner_configure)
        self._canvas_scroll.bind('<Configure>', self._on_canvas_configure)

        # Mouse-wheel scrolling
        self._canvas_scroll.bind('<Enter>', self._bind_mousewheel)
        self._canvas_scroll.bind('<Leave>', self._unbind_mousewheel)

        # Storage for figures so we can save them later
        self._figures = {}

        self._build_charts()

    # ── layout helpers ────────────────────────────────────────────────────────

    def _on_inner_configure(self, _event):
        self._canvas_scroll.configure(
            scrollregion=self._canvas_scroll.bbox('all')
        )

    def _on_canvas_configure(self, event):
        self._canvas_scroll.itemconfig(self._canvas_window, width=event.width)

    def _bind_mousewheel(self, _event):
        self._canvas_scroll.bind_all('<MouseWheel>', self._on_mousewheel)
        self._canvas_scroll.bind_all('<Button-4>', self._on_mousewheel)
        self._canvas_scroll.bind_all('<Button-5>', self._on_mousewheel)

    def _unbind_mousewheel(self, _event):
        self._canvas_scroll.unbind_all('<MouseWheel>')
        self._canvas_scroll.unbind_all('<Button-4>')
        self._canvas_scroll.unbind_all('<Button-5>')

    def _on_mousewheel(self, event):
        if event.num == 4:
            self._canvas_scroll.yview_scroll(-1, 'units')
        elif event.num == 5:
            self._canvas_scroll.yview_scroll(1, 'units')
        else:
            self._canvas_scroll.yview_scroll(int(-1 * (event.delta / 120)), 'units')

    # ── chart building ────────────────────────────────────────────────────────

    def _build_charts(self):
        """Load data and populate the inner frame with charts."""
        # Clear previous content
        for widget in self._inner_frame.winfo_children():
            widget.destroy()
        self._figures.clear()

        rows = load_data_from_db()
        series = build_time_series(rows)

        for idx, (code, label, unit) in enumerate(OBD_PARAMETERS):
            row_idx = idx // self.COLS
            col_idx = idx % self.COLS

            cell = tk.Frame(self._inner_frame, bd=1, relief=tk.RIDGE, padx=4, pady=4)
            cell.grid(row=row_idx * 2, column=col_idx, padx=6, pady=6, sticky='nsew')

            self._inner_frame.grid_columnconfigure(col_idx, weight=1)

            fig = self._create_figure(code, label, unit, series[code])
            self._figures[code] = (fig, label)

            embed = FigureCanvasTkAgg(fig, master=cell)
            embed.draw()
            embed.get_tk_widget().pack(fill=tk.BOTH, expand=True)

            btn = tk.Button(
                self._inner_frame,
                text=f'⬇ Scarica {label}',
                command=lambda c=code: self._download_single(c),
                bg='#4CAF50',
                fg='white',
                pady=2,
            )
            btn.grid(row=row_idx * 2 + 1, column=col_idx, padx=6, pady=(0, 6), sticky='ew')

    def _create_figure(self, code, label, unit, data):
        """Create and return a matplotlib Figure for one OBD parameter."""
        fig, ax = plt.subplots(figsize=(4, 2.8))
        fig.patch.set_facecolor('#F5F5F5')
        ax.set_facecolor('#FAFAFA')

        timestamps = data['timestamps']
        values = data['values']

        if values:
            # Use integer indices on x-axis for clean spacing; label with timestamps
            x = list(range(len(values)))
            ax.plot(x, values, color='#1565C0', linewidth=1.2, marker='', solid_capstyle='round')
            ax.fill_between(x, values, alpha=0.15, color='#1565C0')

            # Show a subset of timestamp labels to avoid clutter
            max_ticks = 6
            step = max(1, len(x) // max_ticks)
            tick_positions = x[::step]
            tick_labels = [timestamps[i] for i in tick_positions if i < len(timestamps)]
            ax.set_xticks(tick_positions[:len(tick_labels)])
            ax.set_xticklabels(tick_labels, rotation=30, ha='right', fontsize=6)
        else:
            ax.text(
                0.5, 0.5, 'Nessun dato disponibile',
                ha='center', va='center', transform=ax.transAxes,
                fontsize=9, color='gray',
            )
            ax.set_xticks([])

        ax.set_title(f'{label}', fontsize=9, fontweight='bold', pad=4)
        ax.set_ylabel(unit, fontsize=8)
        ax.tick_params(axis='y', labelsize=7)
        ax.grid(True, linestyle='--', alpha=0.5)
        fig.tight_layout(pad=1.2)
        return fig

    # ── actions ───────────────────────────────────────────────────────────────

    def _download_single(self, code):
        fig, label = self._figures[code]
        safe_name = label.replace(' ', '_').replace('/', '-').replace('.', '')
        _save_figure(fig, f'grafico_{safe_name}.png')

    def _download_all(self):
        folder = filedialog.askdirectory(title='Seleziona cartella di destinazione')
        if not folder:
            return
        saved = []
        for code, (fig, label) in self._figures.items():
            safe_name = label.replace(' ', '_').replace('/', '-').replace('.', '')
            filepath = os.path.join(folder, f'grafico_{safe_name}.png')
            fig.savefig(filepath, dpi=150, bbox_inches='tight')
            saved.append(filepath)
        messagebox.showinfo(
            'Download Completato',
            f'{len(saved)} grafici salvati in:\n{folder}',
        )

    def _refresh(self):
        self._build_charts()
