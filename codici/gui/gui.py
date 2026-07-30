import json
import paho.mqtt.client as mqtt
import os
import sqlite3
import sys
import tkinter as tk
from tkinter import ttk
from datetime import datetime
import time

# Ensure the gui directory is on the path so charts.py can be imported
# whether the script is run directly or as part of a package.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from charts import ChartWindow
from kpi_dashboard import KPIDashboardWindow

# Path to the local GUI database
_GUI_DIR = os.path.dirname(os.path.abspath(__file__))
GUI_DB_FILE = os.path.join(_GUI_DIR, 'gui_log.db')


def init_gui_database():
    """Create gui_log.db and the obd_logs table if they don't already exist."""
    with sqlite3.connect(GUI_DB_FILE) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS obd_logs (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME NOT NULL,
                data      TEXT NOT NULL
            )
        """)
        conn.commit()


class OBDDataGUI:
    # Default OBD parameters to initialize table
    DEFAULT_PARAMETERS = [
        ('0104', 'Carico Motore', '0.0', '%'),
        ('0105', 'Temp. Liquido Raffred.', 'N/A', '°C'),
        ('010B', 'Pressione Turbo/MAP', '0.0', 'kPa'),
        ('010C', 'Giri Motore (RPM)', '0.0', 'rpm'),
        ('010D', 'Velocità Veicolo', '0.0', 'km/h'),
        ('010F', 'Temp. Aria Aspirata', 'N/A', '°C'),
        ('0110', 'MAF (Flusso Aria)', '0.0', 'g/s'),
        ('0111', 'Posizione Farfalla', 'N/A', '%'),
        ('0142', 'Voltaggio Centralina', '0.0', 'V'),
        ('012F', 'Livello Carburante', 'N/A', '%'),
        ('015C', 'Temp. Olio Motore', 'N/A', '°C'),
        ('0133', 'Pressione Barometrica', 'N/A', 'kPa'),
    ]

    def __init__(self, master):
        self.master = master
        self.master.title('OBD Data Monitor')
        self.master.geometry('1000x540')

        # Dictionary to store rows by Code (ensures no duplicates)
        self.code_to_item = {}

        # Latest KPI data received from Raspberry via MQTT
        self.latest_kpi_data = None
        self._kpi_win = None

        # ── Toolbar with chart button ─────────────────────────────────────────
        toolbar = tk.Frame(master, pady=4)
        toolbar.grid(row=0, column=0, columnspan=2, sticky='ew')

        tk.Button(
            toolbar,
            text='📊 Visualizza Grafici',
            command=self.open_charts,
            bg='#1565C0',
            fg='white',
            font=('Arial', 10, 'bold'),
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=8)

        tk.Button(
            toolbar,
            text='📊 KPI Dashboard',
            command=self.open_kpi_dashboard,
            bg='#4CAF50',
            fg='white',
            font=('Arial', 10, 'bold'),
            padx=10,
            pady=4,
        ).pack(side=tk.LEFT, padx=4)

        # Create table with columns
        self.tree = ttk.Treeview(
            master,
            columns=('Code', 'Parameter', 'Value', 'Timestamp', 'Raw'),
            show='headings',
            height=25
        )

        # Define column headings and widths
        self.tree.heading('Code', text='Code')
        self.tree.heading('Parameter', text='Parameter')
        self.tree.heading('Value', text='Value')
        self.tree.heading('Timestamp', text='Timestamp')
        self.tree.heading('Raw', text='Raw Data')

        self.tree.column('Code', width=80)
        self.tree.column('Parameter', width=280)
        self.tree.column('Value', width=150)
        self.tree.column('Timestamp', width=140)
        self.tree.column('Raw', width=150)

        # Add scrollbars
        scrollbar_y = ttk.Scrollbar(master, orient=tk.VERTICAL, command=self.tree.yview)
        scrollbar_x = ttk.Scrollbar(master, orient=tk.HORIZONTAL, command=self.tree.xview)
        self.tree.configure(yscroll=scrollbar_y.set, xscroll=scrollbar_x.set)

        # Pack the table
        self.tree.grid(row=1, column=0, sticky='nsew')
        scrollbar_y.grid(row=1, column=1, sticky='ns')
        scrollbar_x.grid(row=2, column=0, sticky='ew')

        master.grid_rowconfigure(1, weight=1)
        master.grid_columnconfigure(0, weight=1)

        # Initialize table with default parameters
        self.initialize_table()

        # Initialize GUI database
        init_gui_database()

        # MQTT setup
        self.client = mqtt.Client(client_id="OBDMonitor")
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message
        self.client.on_disconnect = self.on_disconnect

        # Connect to broker
        try:
            self.client.connect("100.118.228.72", 1883, 60)
            self.client.loop_start()
        except Exception as e:
            print(f"Connection error: {e}")

    def open_charts(self):
        """Open the chart window."""
        ChartWindow(self.master)

    def open_kpi_dashboard(self):
        """Open the KPI dashboard window."""
        self._kpi_win = KPIDashboardWindow(self.master, kpi_mqtt_data=self.latest_kpi_data)

    def initialize_table(self):
        """Initialize table with default OBD parameters"""
        timestamp = datetime.now().strftime('%H:%M:%S.%f')[:-3]
        for code, parameter, value, unit in self.DEFAULT_PARAMETERS:
            new_item = self.tree.insert('', 'end', values=(code, parameter, value, timestamp, ''))
            self.code_to_item[code] = new_item

    def on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            print("Connected to MQTT broker")
            self.client.subscribe("raspberry/obd")
            self.client.subscribe("raspberry/kpi")
        else:
            print(f"Failed to connect, return code {rc}")

    def on_disconnect(self, client, userdata, rc):
        if rc != 0:
            print(f"Unexpected disconnection, return code {rc}")

    def parse_obd_data(self, payload, t_receive=None):
        """
        Parse OBD data string in format:
        [Epoch] | [Timestamp] : 0104 | Carico Motore | 21.57 % | 41 04 37 § ...
        """
        try:
            # Separare l'intestazione (i tempi) dai dati veri e propri
            parts = payload.split(' : ', 1)
            header = parts[0]
            data_part = parts[1] if len(parts) > 1 else ""

            timestamp = datetime.now().strftime('%H:%M:%S.%f')[:-3]

            # --- KPI: ESTRAZIONE EPOCH TIME E CALCOLO LATENZA ---
            if " | " in header:
                epoch_str, timestamp_str = header.split(" | ", 1)
                timestamp = timestamp_str.strip()
                
                if t_receive:
                    try:
                        t_send = float(epoch_str.strip())
                        latenza_ms = (t_receive - t_send) * 1000
                        
                        # Salva la latenza in un file
                        with open("kpi_latenza.txt", "a") as f:
                            f.write(f"{latenza_ms:.2f}\n")
                        
                        # (Opzionale) Stampa nel terminale del Mac per vederla in diretta
                        # print(f"[KPI] Latenza E2E: {latenza_ms:.2f} ms")
                    except ValueError:
                        pass
            else:
                timestamp = header.strip()

            # Split each record by §
            records = data_part.split('§')

            for record in records:
                record = record.strip()
                if not record:
                    continue

                # Split by |
                fields = [f.strip() for f in record.split('|')]

                if len(fields) >= 4:
                    code = fields[0]
                    parameter = fields[1]
                    value = fields[2]
                    raw = fields[3]

                    # Update the table row
                    self.update_table_row(timestamp, code, parameter, value, raw)

        except Exception as e:
            print(f"Error parsing OBD data: {e}")
            
            
    def update_table_row(self, timestamp, code, parameter, value, raw):
        """Update or insert a row in the table by Code (no duplicates)"""

        # If NO DATA or N/A, keep previous value
        if value == "N/A" or raw == "NO DATA":
            # Check if code already exists
            if code in self.code_to_item:
                # Get current value from table
                existing_item = self.code_to_item[code]
                current_values = self.tree.item(existing_item)['values']
                value = current_values[2]  # Keep the previous value at index 2 (Value column)
            else:
                # No previous value, so keep N/A
                value = "N/A"

        # Check if code already exists in table
        if code in self.code_to_item:
            # Update existing row
            existing_item = self.code_to_item[code]
            self.tree.item(existing_item, values=(code, parameter, value, timestamp, raw))
        else:
            # Insert new row (shouldn't happen with initialized table, but just in case)
            new_item = self.tree.insert('', 'end', values=(code, parameter, value, timestamp, raw))
            self.code_to_item[code] = new_item

    def save_obd_data(self, payload):
        """Persist a raw MQTT payload to gui_log.db."""
        try:
            with sqlite3.connect(GUI_DB_FILE) as conn:
                conn.execute(
                    "INSERT INTO obd_logs (timestamp, data) VALUES (?, ?)",
                    (datetime.now().strftime('%Y-%m-%d %H:%M:%S'), payload),
                )
                conn.commit()
        except Exception as e:
            print(f"Error saving OBD data to database: {e}")

    def on_message(self, client, userdata, msg):
        """Handle incoming MQTT messages"""
        try:
            # --- KPI: TIMESTAMP RICEZIONE ---
            t_receive = time.time()

            payload = msg.payload.decode('utf-8')

            if msg.topic == "raspberry/kpi":
                self._handle_kpi_message(payload)
                return

            # --- KPI: CONTATORE MESSAGGI RICEVUTI PER PDR ---
            with open("kpi_ricevuti.txt", "a") as f:
                f.write(f"1\n")

            self.save_obd_data(payload)
            self.parse_obd_data(payload, t_receive)
        except Exception as e:
            print(f"Error handling message: {e}")

    def _handle_kpi_message(self, payload):
        """Handle a JSON KPI message received from the Raspberry on raspberry/kpi."""
        try:
            data = json.loads(payload)
            self.latest_kpi_data = data
            print(f"[KPI] Ricevuto aggiornamento KPI: {data.get('timestamp', '')}")
            # If the KPI dashboard window is open, update it in the main thread
            if self._kpi_win is not None:
                try:
                    self.master.after(0, lambda: self._kpi_win.update_mqtt_data(data))
                except Exception:
                    pass
        except Exception as e:
            print(f"[KPI] Errore nel parsing del messaggio KPI: {e}")


def main():
    root = tk.Tk()
    gui = OBDDataGUI(root)
    root.mainloop()


if __name__ == '__main__':
    main()