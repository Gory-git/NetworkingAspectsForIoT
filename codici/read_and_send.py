import serial
import time
import datetime
import json
import re
import sqlite3
import subprocess
import os
import paho.mqtt.client as mqtt
import threading

# ==========================================
# CONFIGURAZIONE OBD E SERIALE
# ==========================================
BT_MAC = "00:10:CC:4F:36:03"
PORTA = "/dev/rfcomm0"
BAUDRATE = 9600
READ_BUFFER_TIMEOUT = 1.5
MAX_RETRY = 3
# LOG_FILE = "data_log.txt" # Non serve più se usiamo SQLite!

# ==========================================
# CONFIGURAZIONE MQTT E DATABASE
# ==========================================
BROKER_IP = "100.118.228.72"  # L'IP Tailscale del Mac
PORT = 1883
TOPIC_PUB = "raspberry/obd"   # Ho cambiato leggermente il topic per coerenza
TOPIC_SUB = "mac/comandi"
TOPIC_KPI = "raspberry/kpi"
DB_FILE = "log_buffer.db"
MAX_RECORDS = 5000

# KPI file names
KPI_FILE_LATENZA      = "kpi_latenza.txt"
KPI_FILE_OVERHEAD     = "kpi_overhead_qos1.txt"
KPI_FILE_CONVERGENZA  = "kpi_convergenza.txt"
KPI_FILE_GENERATI     = "kpi_generati.txt"
KPI_FILE_RICEVUTI     = "kpi_ricevuti.txt"

is_connected = False  # Flag globale di rete

# ==========================================
# DIZIONARI OBD
# ==========================================
PIDS_DA_LEGGERE = {
    "0104": ("Carico Motore", "%"),
    "0105": ("Temp. Liquido Raffred.", "°C"),
    "010B": ("Pressione Turbo/MAP", "kPa"),
    "010C": ("Giri Motore (RPM)", "rpm"),
    "010D": ("Velocità Veicolo", "km/h"),
    "010F": ("Temp. Aria Aspirata", "°C"),
    "0110": ("MAF (Flusso Aria)", "g/s"),
    "0111": ("Posizione Farfalla", "%"),
    "0142": ("Voltaggio Centralina", "V"),
    "012F": ("Livello Carburante", "%"),
    "015C": ("Temp. Olio Motore", "°C"),
    "0133": ("Pressione Barometrica", "kPa"),
}

PID_FORMULAS = {
    "0104": lambda A, B: (A * 100) / 255,
    "0105": lambda A, B: A - 40,
    "010B": lambda A, B: A,
    "010C": lambda A, B: ((A * 256) + B) / 4,
    "010D": lambda A, B: A,
    "010F": lambda A, B: A - 40,
    "0110": lambda A, B: ((A * 256) + B) / 100,
    "0111": lambda A, B: (A * 100) / 255,
    "012F": lambda A, B: (A * 100) / 255,
    "0133": lambda A, B: A,
    "0142": lambda A, B: ((A * 256) + B) / 1000,
    "015C": lambda A, B: A - 40,
}

# ==========================================
# FUNZIONI BLUETOOTH
# ==========================================
def connect_bluetooth(mac, rfcomm_dev=PORTA, channel=1, timeout=30):
    """Esegue rfcomm bind e attende che il device virtuale sia disponibile."""
    print(f"[BT] Connessione Bluetooth a {mac} ...")
    result = subprocess.run(["rfcomm", "bind", "0", mac, str(channel)], check=False)
    if result.returncode != 0:
        print(f"[BT] Avviso: rfcomm bind ha restituito codice {result.returncode} (il device potrebbe essere già collegato)")
    print(f"[BT] Attesa disponibilità di {rfcomm_dev} (timeout: {timeout}s) ...")
    elapsed = 0
    while not os.path.exists(rfcomm_dev):
        if elapsed >= timeout:
            raise TimeoutError(f"[BT] {rfcomm_dev} non disponibile dopo {timeout} secondi. Verificare che il dispositivo {mac} sia acceso e raggiungibile.")
        time.sleep(1)
        elapsed += 1
    print(f"[BT] {rfcomm_dev} pronto.")

# ==========================================
# FUNZIONI DATABASE E SINCRONIZZAZIONE MQTT
# ==========================================
def init_db():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            topic TEXT,
            payload TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    conn.commit()
    conn.close()

def save_log(topic, payload):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute(f"""
        DELETE FROM logs 
        WHERE id NOT IN (
            SELECT id FROM logs ORDER BY id DESC LIMIT {MAX_RECORDS - 1}
        )
    """)
    cursor.execute("INSERT INTO logs (topic, payload) VALUES (?, ?)", (topic, payload))
    conn.commit()
    conn.close()

def sync_worker(client):
    global is_connected
    while True:
        if is_connected:
            conn = sqlite3.connect(DB_FILE)
            cursor = conn.cursor()
            cursor.execute("SELECT id, topic, payload FROM logs ORDER BY id ASC")
            rows = cursor.fetchall()

            # --- KPI: INIZIO TEMPO DI CONVERGENZA ---
            if len(rows) > 0:
                print(f"[KPI] Rete attiva. Il buffer contiene {len(rows)} record. Svuotamento ...")
                start_convergenza = time.time()

            messaggi_svuotati = 0

            for row in rows:
                if not is_connected: break

                log_id, topic, payload = row
                try:
                    # --- KPI: MISURAZIONE OVERHEAD QoS 1 ---
                    t_pub_start = time.time()
                    msg_info = client.publish(topic, payload, qos=1)
                    msg_info.wait_for_publish(timeout=2.0)
                    
                    if msg_info.is_published():
                        t_pub_end = time.time()
                        overhead_ms = (t_pub_end - t_pub_start) * 1000
                        
                        # Salva l'overhead su file per analisi successiva
                        with open(KPI_FILE_OVERHEAD, "a") as f:
                            f.write(f"{overhead_ms:.2f}\n")

                        cursor.execute("DELETE FROM logs WHERE id = ?", (log_id,))
                        conn.commit()
                        messaggi_svuotati += 1
                except Exception as e:
                    print(f"[SYNC] Errore di invio: {e}")
                    break
            
            # --- KPI: FINE TEMPO DI CONVERGENZA ---
            if messaggi_svuotati > 0 and is_connected and len(rows) > 0:
                tempo_impiegato = time.time() - start_convergenza
                print(f"[KPI] Svuotamento di {messaggi_svuotati} record completato in {tempo_impiegato:.2f} secondi.")
                with open(KPI_FILE_CONVERGENZA, "a") as f:
                    f.write(f"Buffer: {len(rows)} | Tempo: {tempo_impiegato:.2f}s\n")

            conn.close()
        time.sleep(2)


def kpi_publisher_worker(client):
    """Thread daemon: ogni 10 s legge i file KPI locali e pubblica le statistiche aggregate via MQTT."""

    def read_floats(filename):
        values = []
        if not os.path.exists(filename):
            return values
        try:
            with open(filename, 'r') as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            values.append(float(line))
                        except ValueError:
                            pass
        except OSError:
            pass
        return values

    def read_convergenza_floats(filename):
        values = []
        if not os.path.exists(filename):
            return values
        try:
            with open(filename, 'r') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        for part in line.split('|'):
                            part = part.strip()
                            if part.lower().startswith('tempo:'):
                                val_str = part.split(':', 1)[1].strip().rstrip('s')
                                values.append(float(val_str))
                                break
                        else:
                            values.append(float(line))
                    except ValueError:
                        pass
        except OSError:
            pass
        return values

    def count_lines(filename):
        if not os.path.exists(filename):
            return 0
        count = 0
        try:
            with open(filename, 'r') as f:
                for line in f:
                    if line.strip():
                        count += 1
        except OSError:
            pass
        return count

    def stats(values):
        if not values:
            return None, None, None, 0
        return sum(values) / len(values), min(values), max(values), len(values)

    while True:
        try:
            payload = {
                "timestamp": datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3],
            }

            # Latenza E2E (ms) — scritta dalla GUI sul Mac, non dal Raspberry
            lat_values = read_floats(KPI_FILE_LATENZA)
            mean, vmin, vmax, count = stats(lat_values)
            if count > 0:
                payload["latenza_e2e"] = {
                    "media_ms": round(mean, 2),
                    "min_ms": round(vmin, 2),
                    "max_ms": round(vmax, 2),
                    "count": count,
                }
            else:
                payload["latenza_e2e"] = {"media_ms": 0, "min_ms": 0, "max_ms": 0, "count": 0}

            # Overhead QoS 1 (ms)
            ovh_values = read_floats(KPI_FILE_OVERHEAD)
            mean, vmin, vmax, count = stats(ovh_values)
            if count > 0:
                payload["overhead_qos1"] = {
                    "media_ms": round(mean, 2),
                    "min_ms": round(vmin, 2),
                    "max_ms": round(vmax, 2),
                    "count": count,
                }
            else:
                payload["overhead_qos1"] = {"media_ms": 0, "min_ms": 0, "max_ms": 0, "count": 0}

            # Tempo di convergenza (s)
            conv_values = read_convergenza_floats(KPI_FILE_CONVERGENZA)
            mean, vmin, vmax, count = stats(conv_values)
            if count > 0:
                payload["tempo_convergenza"] = {
                    "media_s": round(mean, 2),
                    "min_s": round(vmin, 2),
                    "max_s": round(vmax, 2),
                    "count": count,
                }
            else:
                payload["tempo_convergenza"] = {"media_s": 0, "min_s": 0, "max_s": 0, "count": 0}

            # Messaggi generati
            payload["messaggi_generati"] = count_lines(KPI_FILE_GENERATI)

            # Messaggi ricevuti — scritti dalla GUI sul Mac, non dal Raspberry
            payload["messaggi_ricevuti"] = count_lines(KPI_FILE_RICEVUTI)

            json_payload = json.dumps(payload)
            client.publish(TOPIC_KPI, json_payload, qos=1)
            print(f"[KPI] Pubblicato aggiornamento KPI su {TOPIC_KPI}")
        except Exception as e:
            print(f"[KPI] Errore nella pubblicazione KPI: {e}")
        time.sleep(10)


def on_connect(client, userdata, flags, reason_code, properties):
    global is_connected
    if reason_code == 0:
        print("[MQTT] Connesso al server sul Mac!")
        is_connected = True
        client.subscribe(TOPIC_SUB)
    else:
        print(f"[MQTT] Connessione fallita (codice: {reason_code})")

def on_disconnect(client, userdata, disconnect_flags, reason_code, properties):
    global is_connected
    print(f"\n[MQTT] Disconnesso (codice: {reason_code})")
    is_connected = False

def on_message(client, userdata, msg):
    print(f"\n[COMANDO RICEVUTO] {msg.payload.decode('utf-8')}")

# ==========================================
# FUNZIONI LETTURA SERIALE (OBD)
# ==========================================
def init_adattatore(ser):
    for cmd in ["ATZ","ATE0","ATL0","ATSP6","0100"]:
        ser.write((cmd+"\r").encode())
        time.sleep(0.5)
        ser.read_all()
    time.sleep(0.5)

def read_all_until_timeout(ser, timeout=READ_BUFFER_TIMEOUT):
    deadline = time.time() + timeout
    buf = ""
    while time.time() < deadline:
        part = ser.read_all().decode('utf-8', errors='ignore')
        if part:
            buf += part
            deadline = time.time() + 0.08
        else:
            time.sleep(0.02)
    return re.sub(r'[\r\n]+', ' ', buf).strip()

PID_VALID_RANGES = {
    "0104": (0, 100),       # Carico Motore %
    "0105": (-40, 215),     # Temp. Liquido Raffred. °C
    "010B": (0, 255),       # Pressione Turbo/MAP kPa
    "010C": (0, 8000),      # Giri Motore RPM
    "010D": (0, 300),       # Velocità Veicolo km/h
    "010F": (-40, 215),     # Temp. Aria Aspirata °C
    "0110": (0, 655.35),    # MAF g/s
    "0111": (0, 100),       # Posizione Farfalla %
    "0142": (0, 65.535),    # Voltaggio Centralina V
    "012F": (0, 100),       # Livello Carburante %
    "015C": (-40, 215),     # Temp. Olio Motore °C
    "0133": (0, 255),       # Pressione Barometrica kPa
}

def try_parse(pid, raw):
    if not raw: return None
    s = raw.upper()
    if "NO DATA" in s or "ERROR" in s or "UNABLE TO CONNECT" in s: return None
    pid_byte = pid[2:].upper()

    # Pattern 1: risposta standard con separatori "41 XX AA BB"
    m = re.search(r'41[\s:]+' + re.escape(pid_byte) + r'[\s:]+([0-9A-F]{2})(?:[\s:]+([0-9A-F]{2}))?', s)
    if m:
        try:
            A = int(m.group(1), 16)
            B = int(m.group(2), 16) if m.group(2) else 0
            fn = PID_FORMULAS.get(pid)
            if fn:
                value = fn(A, B)
                valid_range = PID_VALID_RANGES.get(pid)
                if valid_range and not (valid_range[0] <= value <= valid_range[1]):
                    print(f"[WARN] {pid} valore fuori range: {value} (atteso {valid_range})")
                    return None
                return value
        except Exception:
            return None

    # Pattern 2: formato compatto o separatori opzionali "410DAACC"
    m2 = re.search(r'41[\s:]*' + re.escape(pid_byte) + r'[\s:]*([0-9A-F]{2})[\s:]*([0-9A-F]{2})?', s)
    if m2:
        try:
            A = int(m2.group(1), 16)
            B = int(m2.group(2), 16) if m2.group(2) else 0
            fn = PID_FORMULAS.get(pid)
            if fn:
                value = fn(A, B)
                valid_range = PID_VALID_RANGES.get(pid)
                if valid_range and not (valid_range[0] <= value <= valid_range[1]):
                    print(f"[WARN] {pid} valore fuori range: {value} (atteso {valid_range})")
                    return None
                return value
        except Exception:
            return None

    # Pattern 3: fallback generico - richiede che il PID corrisponda al primo byte dopo 41
    m3 = re.search(r'41\W+([0-9A-F]{2})\W+([0-9A-F]{2})(?:\W+([0-9A-F]{2}))?', s)
    if m3 and m3.group(1) == pid_byte:
        try:
            A = int(m3.group(2), 16)
            B = int(m3.group(3), 16) if m3.group(3) else 0
            fn = PID_FORMULAS.get(pid)
            if fn:
                value = fn(A, B)
                valid_range = PID_VALID_RANGES.get(pid)
                if valid_range and not (valid_range[0] <= value <= valid_range[1]):
                    print(f"[WARN] {pid} valore fuori range: {value} (atteso {valid_range})")
                    return None
                return value
        except Exception:
            return None

    return None

# ==========================================
# ESECUZIONE PRINCIPALE
# ==========================================
if __name__ == "__main__":
    # 0. Connessione Bluetooth all'adattatore ELM327
    connect_bluetooth(BT_MAC)

    # 1. Inizializza Database e MQTT
    init_db()
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message

    # 2. Avvia Thread di Sincronizzazione in background
    sync_thread = threading.Thread(target=sync_worker, args=(client,), daemon=True)
    sync_thread.start()

    # 2b. Avvia Thread KPI Publisher in background
    kpi_thread = threading.Thread(target=kpi_publisher_worker, args=(client,), daemon=True)
    kpi_thread.start()

    # 3. Connetti MQTT
    print(f"Tentativo di connessione a {BROKER_IP}...")
    client.connect(BROKER_IP, PORT, 60)
    client.loop_start()

    # 4. Avvia Connessione Seriale OBD
    try:
        ser = serial.Serial(PORTA, BAUDRATE, timeout=2)
        init_adattatore(ser)

        # Inner content width: 1 (leading space) + 26 (desc) + 1 (│) + 1 (space) + 47 (valstr) = 76
        TABLE_WIDTH = 76
        VALSTR_WIDTH = TABLE_WIDTH - 29 

        while True:
            stringa_m = ""

            # --- KPI: INSERIMENTO EPOCH TIME NEL PAYLOAD ---
            epoch_now = time.time()
            timestamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]

            # Epoch ad inizio della stringa separato da " | "
            stringa_m += f"{epoch_now} | {timestamp} : "

            readings = []
            for pid, (desc, unit) in PIDS_DA_LEGGERE.items():
                parsed = None
                raw_norm = ""
                for attempt in range(1, MAX_RETRY + 1):
                    ser.write((pid + '\r').encode())
                    time.sleep(0.1)
                    raw = read_all_until_timeout(ser, timeout=READ_BUFFER_TIMEOUT)
                    raw_norm = raw.replace('>', ' ').strip()
                    parsed = try_parse(pid, raw_norm)
                    if isinstance(parsed, (int, float)):
                        break

                if not isinstance(parsed, (int, float)):
                    print(f"[WARN] {pid} ({desc}): tutti i {MAX_RETRY} tentativi falliti. Ultimo raw: '{raw_norm}'")

                if isinstance(parsed, (int,float)):
                    valstr = f"{parsed:.2f} {unit}"
                else:
                    valstr = "N/A"

                stringa_m += (f"{pid:<6} | {desc:<22} | {valstr:<18} | {raw_norm} § ")
                readings.append((desc, valstr))
                time.sleep(0.03)

            # Sostituiamo la scrittura su TXT con il salvataggio nel database locale!
            save_log(TOPIC_PUB, stringa_m)

            # --- KPI: CONTATORE MESSAGGI GENERATI PER PDR ---
            with open(KPI_FILE_GENERATI, "a") as f:
                f.write(f"1\n") # Tick per ogni messaggio generato

            # Stampa a video in formato tabella
            header = f" [{timestamp}] OBD Data"
            print(f"╔{'═' * TABLE_WIDTH}╗")
            print(f"║{header:<{TABLE_WIDTH}}║")
            print(f"╠{'═' * TABLE_WIDTH}╣")
            for desc, valstr in readings:
                row = f" {desc[:26]:<26}│ {valstr[:VALSTR_WIDTH]}"
                print(f"║{row:<{TABLE_WIDTH}}║")
            print(f"╚{'═' * TABLE_WIDTH}╝")

    except KeyboardInterrupt:
        print("\nChiusura script...")
        if 'ser' in locals() and ser.is_open: ser.close()
        client.loop_stop()
        client.disconnect()
    except Exception as e:
        print(f"Errore critico: {e}")
        if 'ser' in locals() and ser.is_open: ser.close()
        client.loop_stop()
        client.disconnect()
