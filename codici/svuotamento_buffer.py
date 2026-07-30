#!/usr/bin/env python3
"""
Suite di test per lo svuotamento del buffer MQTT.

Misura tempo, throughput e latenza di conferma svuotando un buffer SQLite
via MQTT con carichi al 50%/100% (2500/5000 record) e QoS 0/1/2.

Novita' di questa versione ottimizzata rispetto alla precedente:
- Invio sequenziale per QoS 1/2 come comportamento di default: un messaggio
    alla volta, aspettando la conferma prima di passare al successivo.
- Pipelining opzionale per QoS 1/2: attivabile via parametro CLI quando
    serve misurare il throughput con finestra inflight ampia.
- Nessun errore fatale sul singolo messaggio: i risultati parziali vengono
  comunque registrati (status PARTIAL invece di azzerare tutto a 0).
- Probe QoS 1 all'avvio: verifica subito se il broker conferma i messaggi
  (PUBACK) e lo stampa a video, cosi' la diagnosi e' immediata.
- Riconnessione pulita per ogni scenario: evita che lo stato di una prova
  (es. la raffica QoS 0) "sporchi" la successiva sulla stessa connessione;
  utile anche per segmentare la cattura Wireshark.
- Rimosse le funzioni non usate dalla suite (sync_worker,
  kpi_publisher_worker, init_db, save_log, preload_logs, ...).
- Corretti alcuni bug minori (controllo esistenza DB prima dell'uso,
  rimozione delle build ridondanti del DB di test).
"""

import time
import datetime
import json
import os
import sqlite3
import csv
import sys
import argparse
from pathlib import Path

import paho.mqtt.client as mqtt


# ==========================================
# CONFIGURAZIONE MQTT E DATABASE
# ==========================================
BROKER_IP = "100.118.228.72"   # IP Tailscale del Mac
PORT = 1883
TOPIC_PUB = "raspberry/obd"
TOPIC_SUB = "mac/comandi"
MAX_RECORDS = 5000
TEST_RESULTS_FILE = "test_svuotamento_buffer_results.csv"
DB_FETCH_BATCH = 500
DEFAULT_SOURCE_DB = "gui/gui_log.db"
TEST_DB_2500 = "test_buffer_2500.db"
TEST_DB_5000 = "test_buffer_5000.db"

is_connected = False


# ==========================================
# FUNZIONI DATABASE
# ==========================================
def init_db_file(db_file):
    conn = sqlite3.connect(db_file)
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


def clear_logs_table_file(db_file):
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM logs")
    conn.commit()
    conn.close()


def count_logs_file(db_file):
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM logs")
    count = cursor.fetchone()[0]
    conn.close()
    return count


def discover_source_table_and_columns(src_conn):
    """Trova nel DB sorgente una tabella con colonne topic/payload oppure data."""
    cur = src_conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    tables = [row[0] for row in cur.fetchall()]
    for table_name in tables:
        try:
            cur.execute(f"PRAGMA table_info({table_name})")
            cols = [r[1].lower() for r in cur.fetchall()]
            if "topic" in cols and "payload" in cols:
                order_column = "id" if "id" in cols else ("timestamp" if "timestamp" in cols else None)
                return table_name, "topic", "payload", order_column
            if "data" in cols:
                order_column = "id" if "id" in cols else ("timestamp" if "timestamp" in cols else None)
                return table_name, None, "data", order_column
        except sqlite3.Error:
            continue
    return None


def load_real_rows_from_source(source_db):
    """Carica (in sola lettura) le righe reali da clonare per i DB di test."""
    if not os.path.exists(source_db):
        raise FileNotFoundError(f"DB sorgente non trovato: {source_db}")

    source_uri = Path(source_db).resolve().as_uri()
    src_conn = sqlite3.connect(f"{source_uri}?mode=ro", uri=True)
    src_cur = src_conn.cursor()

    source_info = discover_source_table_and_columns(src_conn)
    if not source_info:
        src_conn.close()
        raise RuntimeError(
            "Nessuna tabella compatibile trovata nel DB sorgente: "
            "atteso almeno topic/payload oppure data"
        )

    table_name, topic_column, payload_column, order_column = source_info
    order_clause = f"ORDER BY {order_column} ASC" if order_column else "ORDER BY rowid ASC"

    if topic_column is None:
        src_cur.execute(f"SELECT {payload_column} FROM {table_name} {order_clause}")
        rows = [(TOPIC_PUB, row[0]) for row in src_cur.fetchall()]
    else:
        src_cur.execute(f"SELECT {topic_column}, {payload_column} FROM {table_name} {order_clause}")
        rows = src_cur.fetchall()
    src_conn.close()

    if not rows:
        raise RuntimeError("Il DB sorgente non contiene righe utili da clonare")

    return rows, table_name


def build_test_db_from_rows(rows, source_db, source_table, target_db, target_count):
    """Crea un DB di test con target_count righe replicando i dati reali."""
    init_db_file(target_db)
    clear_logs_table_file(target_db)

    src_len = len(rows)
    out_rows = [rows[i % src_len] for i in range(target_count)]

    conn = sqlite3.connect(target_db)
    cur = conn.cursor()
    cur.executemany("INSERT INTO logs (topic, payload) VALUES (?, ?)", out_rows)
    conn.commit()
    conn.close()

    print(
        f"[TEST-DB] Creato {target_db} con {target_count} righe usando dati reali da "
        f"{source_db} (tabella: {source_table}, righe sorgente: {src_len})"
    )


# ==========================================
# MQTT
# ==========================================
def wait_for_connection(timeout_sec=15):
    start = time.time()
    while not is_connected and (time.time() - start) < timeout_sec:
        time.sleep(0.1)
    return is_connected


def create_mqtt_client(broker, port, pipelining=False, max_inflight=DB_FETCH_BATCH):
    global is_connected
    is_connected = False

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    # In modalita' sequenziale lasciamo una sola richiesta in volo; in modalita'
    # pipelined allarghiamo la finestra per massimizzare il throughput.
    client.max_inflight_messages_set(max(20, max_inflight) if pipelining else 1)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message

    print(f"[TEST] Connessione broker {broker}:{port}...")
    client.connect(broker, port, 60)
    client.loop_start()
    return client


def probe_qos1(client, topic, timeout=5.0):
    """Pubblica un singolo messaggio QoS 1 e verifica che il broker lo confermi.

    Serve a distinguere subito un problema di broker (nessun PUBACK) da un
    problema della suite di test. Usa un topic dedicato per non inquinare i dati.
    """
    probe_topic = f"{topic}/_probe"
    info = client.publish(probe_topic, json.dumps({"probe": "qos1", "ts": time.time()}), qos=1)
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        return False, f"publish rifiutata (rc={info.rc})"
    try:
        info.wait_for_publish(timeout=timeout)
    except (ValueError, RuntimeError) as exc:
        return False, str(exc)
    if info.is_published():
        return True, None
    return False, f"nessuna conferma (PUBACK) entro {timeout}s"


def drain_buffer_once(client, qos_level, db_file, max_to_send=None, confirm_timeout=10.0, pipelining=False):
    """Svuota il buffer pubblicando i record via MQTT.

    QoS 0: fire-and-forget (nessuna conferma prevista).
    QoS 1/2: invio sequenziale di default; con pipelining=True invio del batch
    completo prima della conferma in ordine.

    Non solleva eccezioni sui singoli messaggi: in caso di problema si ferma
    e restituisce quanto inviato finora, con il campo "error" valorizzato.
    """
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()

    total_sent = 0
    per_message_ms = []
    error = None
    start = time.perf_counter()

    try:
        while True:
            if not is_connected:
                error = "Client MQTT disconnesso durante lo svuotamento"
                break

            cursor.execute(
                "SELECT id, topic, payload FROM logs ORDER BY id ASC LIMIT ?",
                (DB_FETCH_BATCH,),
            )
            rows = cursor.fetchall()
            if not rows:
                break

            if max_to_send is not None:
                remaining_quota = max_to_send - total_sent
                if remaining_quota <= 0:
                    break
                rows = rows[:remaining_quota]

            if qos_level == 0 or not pipelining:
                # Fire-and-forget: MQTT non prevede conferma per QoS 0.
                # In modalita' sequenziale aspettando l'ACK dopo ogni publish
                # anche per QoS 1/2 il flusso resta deterministico.
                for log_id, topic, payload in rows:
                    t0 = time.perf_counter()
                    info = client.publish(topic, payload, qos=qos_level)
                    if info.rc != mqtt.MQTT_ERR_SUCCESS:
                        error = f"publish rifiutata per id={log_id} (rc={info.rc})"
                        break
                    if qos_level > 0:
                        try:
                            info.wait_for_publish(timeout=confirm_timeout)
                        except (ValueError, RuntimeError) as exc:
                            error = f"conferma fallita per id={log_id}: {exc}"
                            break
                        if not info.is_published():
                            error = (
                                f"timeout conferma per id={log_id} (qos={qos_level}) dopo "
                                f"{confirm_timeout}s: il broker non ha inviato PUBACK/PUBCOMP"
                            )
                            break
                    per_message_ms.append((time.perf_counter() - t0) * 1000)
                    cursor.execute("DELETE FROM logs WHERE id = ?", (log_id,))
                    total_sent += 1
            else:
                # QoS 1/2: prima si pubblica tutto il batch (pipelining),
                # poi si attende la conferma di ciascun messaggio in ordine.
                pending = []
                for log_id, topic, payload in rows:
                    t0 = time.perf_counter()
                    info = client.publish(topic, payload, qos=qos_level)
                    if info.rc != mqtt.MQTT_ERR_SUCCESS:
                        error = f"publish rifiutata per id={log_id} (rc={info.rc})"
                        break
                    pending.append((log_id, info, t0))

                for log_id, info, t0 in pending:
                    try:
                        info.wait_for_publish(timeout=confirm_timeout)
                    except (ValueError, RuntimeError) as exc:
                        error = f"conferma fallita per id={log_id}: {exc}"
                        break
                    if not info.is_published():
                        error = (
                            f"timeout conferma per id={log_id} (qos={qos_level}) dopo "
                            f"{confirm_timeout}s: il broker non ha inviato PUBACK/PUBCOMP"
                        )
                        break
                    per_message_ms.append((time.perf_counter() - t0) * 1000)
                    cursor.execute("DELETE FROM logs WHERE id = ?", (log_id,))
                    total_sent += 1

            conn.commit()
            if error:
                break
    finally:
        conn.close()

    elapsed_s = time.perf_counter() - start
    msg_rate = (total_sent / elapsed_s) if elapsed_s > 0 else 0

    if per_message_ms:
        avg_ms = sum(per_message_ms) / len(per_message_ms)
        min_ms = min(per_message_ms)
        max_ms = max(per_message_ms)
    else:
        avg_ms = min_ms = max_ms = 0

    return {
        "sent": total_sent,
        "elapsed_s": elapsed_s,
        "msg_rate": msg_rate,
        "avg_pub_ms": avg_ms,
        "min_pub_ms": min_ms,
        "max_pub_ms": max_ms,
        "error": error,
    }


def append_result_csv(row, csv_path=TEST_RESULTS_FILE):
    file_exists = os.path.exists(csv_path)
    with open(csv_path, "a", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "timestamp", "fill_count", "fill_percent", "qos", "sent",
                "elapsed_s", "msg_rate", "avg_pub_ms", "min_pub_ms", "max_pub_ms",
                "remaining_in_db", "status", "note",
            ],
        )
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


def run_test_case(client, fill_count, qos_level, db_file, max_to_send=None, confirm_timeout=10.0):
    initial = count_logs_file(db_file)
    print(f"\n[TEST] Caso: fill={initial} record, qos={qos_level}, db={db_file}")

    metrics = drain_buffer_once(
        client, qos_level, db_file, max_to_send=max_to_send, confirm_timeout=confirm_timeout
    )
    remaining = count_logs_file(db_file)

    expected_sent = max_to_send if max_to_send is not None else initial

    if metrics["error"]:
        status = "PARTIAL" if metrics["sent"] > 0 else "ERROR"
        note = metrics["error"]
        print(f"[TEST] Problema nel caso fill={fill_count}, qos={qos_level}: {metrics['error']}")
    elif metrics["sent"] == expected_sent:
        status = "OK"
        note = ""
    else:
        status = "PARTIAL"
        note = f"inviati {metrics['sent']} su {expected_sent} attesi"

    fill_percent = int((fill_count / MAX_RECORDS) * 100)
    result_row = {
        "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
        "fill_count": fill_count,
        "fill_percent": fill_percent,
        "qos": qos_level,
        "sent": metrics["sent"],
        "elapsed_s": f"{metrics['elapsed_s']:.3f}",
        "msg_rate": f"{metrics['msg_rate']:.2f}",
        "avg_pub_ms": f"{metrics['avg_pub_ms']:.3f}",
        "min_pub_ms": f"{metrics['min_pub_ms']:.3f}",
        "max_pub_ms": f"{metrics['max_pub_ms']:.3f}",
        "remaining_in_db": remaining,
        "status": status,
        "note": note,
    }

    append_result_csv(result_row)
    print(
        "[TEST] Risultato: "
        f"status={status}, sent={result_row['sent']}, elapsed={result_row['elapsed_s']}s, "
        f"rate={result_row['msg_rate']} msg/s, remaining={remaining}"
    )
    return status


# ==========================================
# CALLBACK MQTT
# ==========================================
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
# ARGOMENTI
# ==========================================
def parse_args():
    if len(sys.argv) > 1 and sys.argv[1].lower() == "help":
        sys.argv[1] = "--help"

    parser = argparse.ArgumentParser(
        description="Suite test svuotamento buffer MQTT con carichi 50%/100% e QoS 0/1/2",
        epilog=(
            "Esempi:\n"
            "  python svuotamento_buffer.py --source-db gui/gui_log.db\n"
            "  python svuotamento_buffer.py --source-db gui/gui_log.db --single-db-5000-mode\n"
            "  python svuotamento_buffer.py help"
        ),
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument("--broker", default=BROKER_IP, help="IP/hostname broker MQTT")
    parser.add_argument("--port", type=int, default=PORT, help="Porta broker MQTT")
    parser.add_argument("--topic", default=TOPIC_PUB, help="Topic su cui pubblicare i payload di test")
    parser.add_argument(
        "--pause-between-cases", type=float, default=3.0,
        help="Pausa in secondi tra un caso e il successivo (utile per segmentare la cattura Wireshark)",
    )
    parser.add_argument("--results-file", default=TEST_RESULTS_FILE, help="File CSV risultati")
    parser.add_argument(
        "--source-db", default=DEFAULT_SOURCE_DB,
        help="DB reale sorgente (sola lettura) da cui clonare topic/payload per i test",
    )
    parser.add_argument("--test-db-2500", default=TEST_DB_2500, help="DB dedicato al test 2500 record")
    parser.add_argument("--test-db-5000", default=TEST_DB_5000, help="DB dedicato al test 5000 record")
    parser.add_argument(
        "--single-db-5000-mode", action="store_true",
        help="Usa solo il DB da 5000: i test da 2500 inviano solo meta' record",
    )
    parser.add_argument(
        "--pipelining", action="store_true",
        help="Abilita il pipelining per QoS 1/2 invece dell'invio sequenziale di default",
    )
    parser.add_argument(
        "--confirm-timeout", type=float, default=10.0,
        help="Timeout (s) per la conferma di un singolo messaggio QoS 1/2",
    )
    parser.add_argument(
        "--max-inflight", type=int, default=DB_FETCH_BATCH,
        help="Numero massimo di messaggi QoS 1/2 'in volo' contemporaneamente",
    )
    return parser.parse_args()


# ==========================================
# ESECUZIONE PRINCIPALE
# ==========================================
def main():
    global TOPIC_PUB, TEST_RESULTS_FILE

    args = parse_args()
    TOPIC_PUB = args.topic
    TEST_RESULTS_FILE = args.results_file

    # Carica i dati reali una sola volta (controlla anche l'esistenza del DB).
    source_rows, source_table = load_real_rows_from_source(args.source_db)

    test_plan = [
        (2500, 0), (2500, 1), (2500, 2),
        (5000, 0), (5000, 1), (5000, 2),
    ]

    print("[TEST] Inizio suite svuotamento buffer")
    print(f"[TEST] Risultati CSV: {TEST_RESULTS_FILE}")
    print(f"[TEST] DB sorgente reale (RO): {args.source_db}")

    summary = {"OK": 0, "PARTIAL": 0, "ERROR": 0}
    probe_done = False

    try:
        for idx, (fill_count, qos_level) in enumerate(test_plan, start=1):
            print(f"\n[TEST] Scenario {idx}/{len(test_plan)}")

            # DB "fresco" per ogni scenario.
            if args.single_db_5000_mode:
                target_db = args.test_db_5000
                build_test_db_from_rows(source_rows, args.source_db, source_table, target_db, 5000)
                max_to_send = 2500 if fill_count == 2500 else None
            else:
                target_db = args.test_db_2500 if fill_count == 2500 else args.test_db_5000
                build_test_db_from_rows(source_rows, args.source_db, source_table, target_db, fill_count)
                max_to_send = None

            client = create_mqtt_client(
                args.broker,
                args.port,
                pipelining=args.pipelining,
                max_inflight=args.max_inflight,
            )
            try:
                if not wait_for_connection(timeout_sec=20):
                    raise RuntimeError("Timeout connessione MQTT: impossibile avviare lo scenario")

                # Probe QoS 1 una sola volta, per diagnosi immediata.
                if not probe_done:
                    ok, reason = probe_qos1(client, args.topic, timeout=args.confirm_timeout)
                    if ok:
                        print("[DIAG] Probe QoS 1 OK: il broker conferma i messaggi (PUBACK ricevuto).")
                    else:
                        print(f"[DIAG] ATTENZIONE: probe QoS 1 fallito ({reason}).")
                        print("[DIAG] Il broker non sta confermando i messaggi QoS 1/2: "
                              "gli scenari QoS 1 e 2 falliranno. Controlla la configurazione di mosquitto.")
                    probe_done = True

                status = run_test_case(
                    client, fill_count, qos_level, target_db,
                    max_to_send=max_to_send,
                    confirm_timeout=args.confirm_timeout,
                )
                summary[status] = summary.get(status, 0) + 1
            finally:
                client.loop_stop()
                client.disconnect()

            if idx < len(test_plan) and args.pause_between_cases > 0:
                time.sleep(args.pause_between_cases)

        print("\n[TEST] Suite completata")
        print(
            f"[TEST] Riepilogo: OK={summary['OK']}, "
            f"PARTIAL={summary['PARTIAL']}, ERROR={summary['ERROR']}"
        )
    except KeyboardInterrupt:
        print("\n[TEST] Interrotto da tastiera")
    except Exception as exc:
        print(f"[TEST] Errore critico: {exc}")


if __name__ == "__main__":
    main()