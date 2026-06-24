#!/usr/bin/env python3
import argparse
import asyncio
import configparser
import os
import time
import sys
import ssl
import socket

from meshcore import MeshCore, EventType

# --- SYSTEM CONFIGURATION MATRIX ---
# Populated by load_config() from the config file before main() runs.
DEFAULT_CONFIG_FILE = "/etc/meshcore-cot-gateway/meshcore-cot-gateway.conf"

DEBUG_MODE = False
USE_FTS = True
SERIAL_PORT = None

TAK_SERVER_IP = None
TAK_SERVER_PORT = None
CA_FILE = None
CERT_FILE = None
KEY_FILE = None

FLEET_POLL_INTERVAL = None
GROUP_NAME = None
ROLE = None


def load_config(path):
    if not os.path.exists(path):
        print(f"[-] [FATAL] Configuration file not found: {path}")
        sys.exit(1)

    parser = configparser.ConfigParser()
    parser.read(path)

    global DEBUG_MODE, USE_FTS, SERIAL_PORT
    global TAK_SERVER_IP, TAK_SERVER_PORT, CA_FILE, CERT_FILE, KEY_FILE
    global FLEET_POLL_INTERVAL, GROUP_NAME, ROLE

    try:
        gateway = parser["gateway"]
        tak_server = parser["tak_server"]

        DEBUG_MODE = gateway.getboolean("debug_mode")
        USE_FTS = gateway.getboolean("use_fts")
        SERIAL_PORT = gateway.get("serial_port")
        FLEET_POLL_INTERVAL = gateway.getint("fleet_poll_interval")
        GROUP_NAME = gateway.get("group_name")
        ROLE = gateway.get("role")

        TAK_SERVER_IP = tak_server.get("server_ip")
        TAK_SERVER_PORT = tak_server.getint("server_port")
        CA_FILE = tak_server.get("ca_file")
        CERT_FILE = tak_server.get("cert_file")
        KEY_FILE = tak_server.get("key_file")
    except (configparser.NoSectionError, KeyError) as e:
        print(f"[-] [FATAL] Malformed configuration file {path}: missing section {e}")
        sys.exit(1)

class FleetManager:
    def __init__(self):
        # Master tracking registry for active polling targets, keyed by 12-char key prefix
        self.registry = {}

    def sync_from_contacts(self, contacts):
        if not contacts:
            print("[-] Warning: Received empty contacts list from device.")
            return

        for public_key, contact in contacts.items():
            prefix = public_key[:12]
            callsign = contact.get("adv_name", "")

            if prefix not in self.registry:
                assigned_index = len(self.registry) + 1
                fleet_id = f"TRKR-{str(assigned_index).zfill(2)}"
                self.registry[prefix] = {
                    "fleet_id": fleet_id,
                    "callsign": callsign,
                    "public_key": public_key,
                    "first_seen": time.strftime('%H:%M:%S'),
                    "last_seen": time.strftime('%H:%M:%S'),
                    "packet_count": 0
                }
                print(f"\n[NEW ASSET ONBOARDED] Callsign: {callsign} (Prefix: {prefix}) -> Assigned: {fleet_id}")
            else:
                self.registry[prefix]["callsign"] = callsign
                self.registry[prefix]["public_key"] = public_key

        print(f"\n==================================================")
        print(f" [DEBUG] PERSISTENT CONTACTS TRANSLATION TABLE RESTORED")
        print(f"==================================================")
        if self.registry:
            print(f"{'Key Prefix':<18} ----> {'Callsign ID'}")
            print(f"--------------------------------------------------")
            for prefix, meta in sorted(self.registry.items()):
                print(f"{prefix:<18} ----> {meta['callsign']}")
        else:
            print(" Matrix is currently EMPTY (No valid contacts parsed).")
        print(f"==================================================\n")

    def record_packet(self, prefix):
        if prefix in self.registry:
            self.registry[prefix]["last_seen"] = time.strftime('%H:%M:%S')
            self.registry[prefix]["packet_count"] += 1

    def print_fleet_status(self):
        print(f"--- FLEET ROLLOUT STATUS LAYER ({time.strftime('%H:%M:%S')}) ---")
        print(f"{'Fleet ID':<10} | {'Callsign ID':<20} | {'Key Prefix':<18} | {'Last Seen':<10} | {'Packets':<8}")
        print("-" * 75)
        for prefix, meta in sorted(self.registry.items(), key=lambda x: x[1]['fleet_id']):
            print(f"{meta['fleet_id']:<10} | {meta['callsign']:<20} | {prefix:<18} | {meta['last_seen']:<10} | {meta['packet_count']:<8}")
        print(f"Total Active Grid Nodes: {len(self.registry)}\n")


fleet = FleetManager()

# --- NETWORK LAYER: FTS LINK MANAGEMENT ---
def format_cot(fleet_id, lat, lon, callsign, voltage):
    now = time.time()
    time_str = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now))
    stale_str = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now + 120))

# Quick conversion example if mapping 3.4V-4.2V to a rough 0-100 percentage layout:
    if voltage:
        # Clamping calculation between 0 and 100
        battery_pct = int(max(0, min(100, ((voltage - 3.4) / (4.2 - 3.4)) * 100)))
    else:
        battery_pct = 0

    return (
        f'<event version="2.0" uid="{fleet_id}" type="a-f-G-E-S" how="h-g-i-g-o" '
        f'time="{time_str}" start="{time_str}" stale="{stale_str}">'
        f'<point lat="{lat}" lon="{lon}" hae="0.0" ce="10.0" le="10.0"/>'
        f'<detail><contact callsign="{callsign} ({battery_pct}%)"/><status role="{ROLE}"/>'
        f'<group name="{GROUP_NAME}" role="{ROLE}"/></detail></event>\n'
    )

def send_cot_to_fts(xml_payload):
    print(f"[*] Connecting to OpenTAKServer (SSL) at {TAK_SERVER_IP}:{TAK_SERVER_PORT}...")
    try:
        # 1. Initialize an SSL Context designed for a client connection
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.verify_mode = ssl.CERT_REQUIRED

        # 2. Load the Trust Store/CA cert so your script trusts the server
        context.load_verify_locations(cafile=CA_FILE)

        # 3. Load your client identity.
        # This passes the cert and unencrypted private key directly to the TLS handshake
        context.load_cert_chain(
            certfile=CERT_FILE,
            keyfile=KEY_FILE
        )

        # 4. Connect to the server
        with socket.create_connection((TAK_SERVER_IP, TAK_SERVER_PORT)) as sock:
            with context.wrap_socket(sock, server_hostname=TAK_SERVER_IP) as ssock:
                print(f"Successfully authenticated via mTLS using Certificate. TLS Version: {ssock.version()}")

                if DEBUG_MODE:
                    print(f"[DEBUG] Sending Payload String:\n{xml_payload}")

                # Send the data with the mandatory newline frame delimiter
                ssock.sendall(xml_payload.encode('utf-8') + b'\n')
                time.sleep(1)
                ssock.close()
                print("[+] Secure packet delivered successfully.")

    except Exception as e:
       print(f"[-] Secure network connection error: {e}")

def route_telemetry(prefix, lpp):
    meta = fleet.registry.get(prefix)
    if not meta:
        if DEBUG_MODE:
            print(f"[DEBUG] Packet ignored. Prefix key [{prefix}] is not mapped in your active fleet registry.")
        return

    voltage = None
    lat, lon = None, None

    for element in lpp:
        if element.get("type") == "voltage":
            voltage = element.get('value')
        elif element.get('type') == 'gps':
            lat = element.get('value', {}).get('latitude')
            lon = element.get('value', {}).get('longitude')
            break

    if lat is not None and lon is not None:
        fleet.record_packet(prefix)
        print(f"[{time.strftime('%H:%M:%S')}] TRACKING SUCCESS: {meta['fleet_id']} ({meta['callsign']}) -> Lat: {lat}, Lon: {lon}, Bat:{voltage}")

        if USE_FTS:
            xml_string = format_cot(meta['fleet_id'], lat, lon, meta['callsign'], voltage)
            send_cot_to_fts(xml_string)

# --- THREAD 1: OUTBOUND TELEMETRY POLLING ENGINE ---
async def outbound_polling_engine(mc):
    poll_targets = list(fleet.registry.items())

    if poll_targets:
        print(f"[{time.strftime('%H:%M:%S')}] Active Polling Cycle Started: Querying {len(poll_targets)} mesh targets...")
        for prefix, meta in poll_targets:
            callsign = meta["callsign"]
            try:
                contact = mc.contacts.get(meta["public_key"])
                if contact is None:
                    if DEBUG_MODE:
                        print(f"[DEBUG] Skipping {callsign}: contact no longer present on device.")
                    continue

                if DEBUG_MODE:
                    print(f"[DEBUG] Polling target callsign [{callsign}] via meshcore library...")

                # Step 1: Tell the radio to reset the path and fall back to flood routing
                reset_result = await mc.commands.reset_path(contact)
                if reset_result.type == EventType.ERROR:
                    print(f"[-] [ERROR] Reset path command failed for {callsign}: {reset_result.payload}")
                    continue

                # Step 2: Request the telemetry payload immediately after path reset
                lpp = await mc.commands.req_telemetry_sync(contact)

                if lpp:
                    route_telemetry(prefix, lpp)
                elif DEBUG_MODE:
                    print(f"[DEBUG] No telemetry response received for {callsign}.")

            except Exception as e:
                if DEBUG_MODE:
                    print(f"[DEBUG] Polling timeout/error for entry {callsign}: {e}")

    fleet.print_fleet_status()

# --- THREAD 2: CONTACT ROSTER SYNC ---
async def contact_roster_sync_worker(mc):
    print(f"[{time.strftime('%H:%M:%S')}] [BOOT] Active Contact Roster Sync Worker Engaged.")

    try:
        if DEBUG_MODE:
            print(f"[{time.strftime('%H:%M:%S')}] Polling hardware contact database...")

        result = await mc.commands.get_contacts()
        if result.type == EventType.ERROR:
            print(f"[-] Warning: contacts request returned an error: {result.payload}")
            return

        fleet.sync_from_contacts(mc.contacts)

    except Exception as e:
        print(f"[-] Roster sync worker encountered an unexpected exception: {e}")

# --- MAIN EXECUTION MATRIX ---
async def main():
    print("==================================================================")
    print(" Meshcore Cascading Persistent Telemetry Gateway Active")
    print(f" Bus Link: {SERIAL_PORT} | FTS Pipeline Forwarding: {USE_FTS}")
    print("==================================================================")

    print(f"[{time.strftime('%H:%M:%S')}] [BOOT] Connecting to companion radio on {SERIAL_PORT}...")
    mc = await MeshCore.create_serial(SERIAL_PORT, auto_reconnect=True)
    if mc is None:
        print(f"[-] [FATAL] Could not establish a session with the companion radio on {SERIAL_PORT}.")
        sys.exit(1)

    try:
        print(f"[{time.strftime('%H:%M:%S')}] [BOOT] Initializing local contact roster sync...")
        await contact_roster_sync_worker(mc)
        fleet.print_fleet_status()

        # Persistent, sequential execution loop with a 60-second repetition interval
        while True:
            print(f"\n[{time.strftime('%H:%M:%S')}] [CYCLE START] Beginning scheduled gateway routine...")

            # Step 1: Trigger a flood routed advertisement
            print(f"[{time.strftime('%H:%M:%S')}] [ACTION 1] Ordering companion device to send flood advertisement...")
            try:
                advert_result = await mc.commands.send_advert(flood=True)
                if advert_result.type == EventType.ERROR:
                    print(f"[-] [ERROR] Companion device failed to broadcast advertisement: {advert_result.payload}")
                else:
                    print(f"[{time.strftime('%H:%M:%S')}] [SUCCESS] Flood advertisement transmitted successfully.")
            except Exception as e:
                print(f"[-] [ERROR] Failed to execute advertisement command: {e}")

            # Step 2: Synchronize the contact roster
            print(f"[{time.strftime('%H:%M:%S')}] [ACTION 2] Executing contact roster synchronization...")
            try:
                await contact_roster_sync_worker(mc)
            except Exception as e:
                print(f"[-] [ERROR] Exception caught in contact roster worker: {e}")

            # Step 3: Run the outbound polling pipeline
            print(f"[{time.strftime('%H:%M:%S')}] [ACTION 3] Launching outbound telemetry routing loop...")
            try:
                await outbound_polling_engine(mc)
            except Exception as e:
                print(f"[-] [ERROR] Exception caught in outbound polling engine: {e}")

            # Step 4: Cooldown period before repeating the sequence
            print(f"[{time.strftime('%H:%M:%S')}] [CYCLE COMPLETE] Sleeping for {FLEET_POLL_INTERVAL} seconds...")
            await asyncio.sleep(FLEET_POLL_INTERVAL)

    except KeyboardInterrupt:
        print(f"\n[{time.strftime('%H:%M:%S')}] [SHUTDOWN] Gateway loop terminated cleanly by user.")
    finally:
        await mc.disconnect()


if __name__ == "__main__":
    arg_parser = argparse.ArgumentParser(description="MeshCore to TAK CoT gateway")
    arg_parser.add_argument(
        "-c", "--config", default=DEFAULT_CONFIG_FILE,
        help="Path to configuration file (default: %(default)s)"
    )
    args = arg_parser.parse_args()
    load_config(args.config)

    asyncio.run(main())
