import os
import tkinter as tk
from tkinter import ttk

# KPI files are written with relative paths from the working directory where
# gui.py is launched (typically the project root, one level above this file).
_GUI_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(_GUI_DIR)

# Resolve a KPI filename: prefer project-root location, fall back to gui dir.
def _kpi_path(filename):
    path_root = os.path.join(_PROJECT_ROOT, filename)
    if os.path.exists(path_root):
        return path_root
    return os.path.join(_GUI_DIR, filename)


def _read_floats(filename):
    """Read a KPI file and return a list of floats, skipping bad lines."""
    path = _kpi_path(filename)
    values = []
    if not os.path.exists(path):
        return values
    try:
        with open(path, 'r') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    values.append(float(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return values


def _read_convergenza_floats(filename):
    """Parse kpi_convergenza.txt lines: 'Buffer: X | Tempo: X.XXs' -> list of floats (seconds)."""
    path = _kpi_path(filename)
    values = []
    if not os.path.exists(path):
        return values
    try:
        with open(path, 'r') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                # Try structured format first: "Buffer: X | Tempo: X.XXs"
                try:
                    for part in line.split('|'):
                        part = part.strip()
                        if part.lower().startswith('tempo:'):
                            val_str = part.split(':', 1)[1].strip().rstrip('s')
                            values.append(float(val_str))
                            break
                    else:
                        # Fallback: try parsing the whole line as float
                        values.append(float(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return values


def _count_lines(filename):
    """Return the number of non-empty lines in a KPI file."""
    path = _kpi_path(filename)
    if not os.path.exists(path):
        return 0
    count = 0
    try:
        with open(path, 'r') as f:
            for line in f:
                if line.strip():
                    count += 1
    except OSError:
        pass
    return count


def _stats(values):
    """Return (mean, min, max, count) for a list of floats."""
    if not values:
        return None, None, None, 0
    return sum(values) / len(values), min(values), max(values), len(values)


class KPIDashboardWindow:
    """Toplevel window that displays a dashboard of all collected KPI values."""

    def __init__(self, parent, kpi_mqtt_data=None):
        self._kpi_mqtt_data = kpi_mqtt_data
        self.win = tk.Toplevel(parent)
        self.win.title('KPI Dashboard')
        self.win.geometry('640x520')

        # ── toolbar ──────────────────────────────────────────────────────────
        toolbar = tk.Frame(self.win, pady=4)
        toolbar.pack(side=tk.TOP, fill=tk.X)

        tk.Button(
            toolbar,
            text='🔄 Aggiorna',
            command=self._refresh,
            bg='#1565C0',
            fg='white',
            font=('Arial', 10, 'bold'),
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=8)

        # ── scrollable canvas ─────────────────────────────────────────────────
        container = tk.Frame(self.win)
        container.pack(fill=tk.BOTH, expand=True)

        self._canvas = tk.Canvas(container, highlightthickness=0)
        vsb = ttk.Scrollbar(container, orient=tk.VERTICAL, command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=vsb.set)

        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self._canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self._inner_frame = tk.Frame(self._canvas, padx=16, pady=12)
        self._canvas_window = self._canvas.create_window(
            (0, 0), window=self._inner_frame, anchor='nw'
        )

        self._inner_frame.bind('<Configure>', self._on_inner_configure)
        self._canvas.bind('<Configure>', self._on_canvas_configure)

        self._canvas.bind('<Enter>', self._bind_mousewheel)
        self._canvas.bind('<Leave>', self._unbind_mousewheel)

        self._build_dashboard()

    # ── layout helpers ────────────────────────────────────────────────────────

    def _on_inner_configure(self, _event):
        self._canvas.configure(scrollregion=self._canvas.bbox('all'))

    def _on_canvas_configure(self, event):
        self._canvas.itemconfig(self._canvas_window, width=event.width)

    def _bind_mousewheel(self, _event):
        self._canvas.bind_all('<MouseWheel>', self._on_mousewheel)
        self._canvas.bind_all('<Button-4>', self._on_mousewheel)
        self._canvas.bind_all('<Button-5>', self._on_mousewheel)

    def _unbind_mousewheel(self, _event):
        self._canvas.unbind_all('<MouseWheel>')
        self._canvas.unbind_all('<Button-4>')
        self._canvas.unbind_all('<Button-5>')

    def _on_mousewheel(self, event):
        if event.num == 4:
            self._canvas.yview_scroll(-1, 'units')
        elif event.num == 5:
            self._canvas.yview_scroll(1, 'units')
        else:
            self._canvas.yview_scroll(int(-1 * (event.delta / 120)), 'units')

    # ── dashboard building ────────────────────────────────────────────────────

    def _build_dashboard(self):
        """Populate the inner frame with KPI sections."""
        for widget in self._inner_frame.winfo_children():
            widget.destroy()

        # ── Title ──
        title_text = '📊 KPI Dashboard'
        if self._kpi_mqtt_data:
            ts_raw = self._kpi_mqtt_data.get('timestamp', '')
            # Format: "2026-04-10T14:30:45.123" -> "10/04/2026 14:30:45"
            try:
                from datetime import datetime as _dt
                ts_text = _dt.fromisoformat(ts_raw).strftime('%d/%m/%Y %H:%M:%S')
            except Exception:
                ts_text = ts_raw
            title_text += f'  —  aggiornato: {ts_text}'
        ttk.Label(
            self._inner_frame,
            text=title_text,
            font=('Arial', 14, 'bold'),
        ).grid(row=0, column=0, columnspan=4, pady=(0, 12), sticky='w')

        row = 1

        # ── KPIs with stats (mean, min, max, count) ──
        # For each stat KPI: prefer MQTT data if count > 0, else fall back to local file.
        stats_kpis = [
            # (display name, local filename, unit, local reader, mqtt_key, mqtt_unit_key)
            ('Latenza E2E',       'kpi_latenza.txt',       'ms', _read_floats,             'latenza_e2e',      'media_ms', 'min_ms', 'max_ms'),
            ('Overhead QoS 1',    'kpi_overhead_qos1.txt', 'ms', _read_floats,             'overhead_qos1',    'media_ms', 'min_ms', 'max_ms'),
            ('Tempo Convergenza', 'kpi_convergenza.txt',   's',  _read_convergenza_floats, 'tempo_convergenza','media_s',  'min_s',  'max_s'),
        ]

        for name, filename, unit, reader, mqtt_key, mean_key, min_key, max_key in stats_kpis:
            row = self._add_stats_section(
                row, name, filename, unit, reader,
                mqtt_key, mean_key, min_key, max_key,
            )

        # ── KPIs with count only ──
        count_kpis = [
            ('Messaggi Generati', 'kpi_generati.txt',  'messaggi_generati'),
            ('Messaggi Ricevuti', 'kpi_ricevuti.txt',  'messaggi_ricevuti'),
        ]

        for name, filename, mqtt_key in count_kpis:
            row = self._add_count_section(row, name, filename, mqtt_key)

        self._inner_frame.grid_columnconfigure(1, weight=1)

    def _add_stats_section(self, start_row, name, filename, unit, reader=None,
                           mqtt_key=None, mean_key='media_ms', min_key='min_ms', max_key='max_ms'):
        """Add a KPI section with mean/min/max/count. Returns next free row."""
        if reader is None:
            reader = _read_floats
        # Section title
        ttk.Label(
            self._inner_frame,
            text=name,
            font=('Arial', 11, 'bold'),
        ).grid(row=start_row, column=0, columnspan=4, sticky='w', pady=(10, 2))

        separator = ttk.Separator(self._inner_frame, orient='horizontal')
        separator.grid(row=start_row + 1, column=0, columnspan=4, sticky='ew', pady=(0, 6))

        # Try MQTT data first
        mean, vmin, vmax, count = None, None, None, 0
        source = 'file'
        if self._kpi_mqtt_data and mqtt_key and mqtt_key in self._kpi_mqtt_data:
            mqtt_section = self._kpi_mqtt_data[mqtt_key]
            mqtt_count = mqtt_section.get('count', 0)
            if mqtt_count > 0:
                mean = mqtt_section.get(mean_key, 0)
                vmin = mqtt_section.get(min_key, 0)
                vmax = mqtt_section.get(max_key, 0)
                count = mqtt_count
                source = 'mqtt'

        if count == 0:
            # Fall back to local file
            values = reader(filename)
            mean, vmin, vmax, count = _stats(values)

        if count == 0:
            ttk.Label(
                self._inner_frame,
                text='Nessun dato disponibile',
                foreground='gray',
            ).grid(row=start_row + 2, column=0, columnspan=4, sticky='w', padx=16)
            return start_row + 3

        label_source = ' 🌐' if source == 'mqtt' else ' 📁'
        stats = [
            ('Media' + label_source, f'{mean:.2f} {unit}'),
            ('Min',                  f'{vmin:.2f} {unit}'),
            ('Max',                  f'{vmax:.2f} {unit}'),
            ('Campioni',             str(count)),
        ]

        for col, (label, value) in enumerate(stats):
            cell = tk.Frame(
                self._inner_frame,
                bd=1,
                relief=tk.RIDGE,
                padx=12,
                pady=8,
                bg='#F5F5F5',
            )
            cell.grid(row=start_row + 2, column=col, padx=4, pady=2, sticky='nsew')
            self._inner_frame.grid_columnconfigure(col, weight=1)

            tk.Label(cell, text=label, font=('Arial', 8, 'bold'), bg='#F5F5F5').pack()
            tk.Label(cell, text=value, font=('Arial', 10), bg='#F5F5F5').pack()

        return start_row + 3

    def _add_count_section(self, start_row, name, filename, mqtt_key=None):
        """Add a KPI section that only shows a total count. Returns next free row."""
        ttk.Label(
            self._inner_frame,
            text=name,
            font=('Arial', 11, 'bold'),
        ).grid(row=start_row, column=0, columnspan=4, sticky='w', pady=(10, 2))

        separator = ttk.Separator(self._inner_frame, orient='horizontal')
        separator.grid(row=start_row + 1, column=0, columnspan=4, sticky='ew', pady=(0, 6))

        # Try MQTT data first
        count = 0
        source = 'file'
        if self._kpi_mqtt_data and mqtt_key and mqtt_key in self._kpi_mqtt_data:
            mqtt_count = self._kpi_mqtt_data[mqtt_key]
            if isinstance(mqtt_count, int) and mqtt_count > 0:
                count = mqtt_count
                source = 'mqtt'

        if count == 0:
            count = _count_lines(filename)

        if count == 0:
            ttk.Label(
                self._inner_frame,
                text='Nessun dato disponibile',
                foreground='gray',
            ).grid(row=start_row + 2, column=0, columnspan=4, sticky='w', padx=16)
            return start_row + 3

        label_source = ' 🌐' if source == 'mqtt' else ' 📁'
        cell = tk.Frame(
            self._inner_frame,
            bd=1,
            relief=tk.RIDGE,
            padx=12,
            pady=8,
            bg='#F5F5F5',
        )
        cell.grid(row=start_row + 2, column=0, padx=4, pady=2, sticky='nsew')

        tk.Label(cell, text='Totale' + label_source, font=('Arial', 8, 'bold'), bg='#F5F5F5').pack()
        tk.Label(cell, text=str(count), font=('Arial', 10), bg='#F5F5F5').pack()

        return start_row + 3

    # ── actions ───────────────────────────────────────────────────────────────

    def update_mqtt_data(self, data):
        """Update the dashboard with fresh KPI data received via MQTT."""
        self._kpi_mqtt_data = data
        try:
            if self.win.winfo_exists():
                self._build_dashboard()
        except Exception:
            pass

    def _refresh(self):
        self._build_dashboard()
