import argparse
import logging
import os
import secrets
import signal
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import yaml

from . import wsd_common
from . import wsd_discovery__operations
from . import wsd_globals
from . import wsd_scan__events
from . import wsd_transfer__operations
from . import wsd_discovery__parsers
from . import wsd_discovery__structures
from . import wsd_eventing__operations
from . import printer_state
from . import xml_helpers

logger = logging.getLogger("wsd_scan")

DEFAULT_PORT = 6666

# Keeping the panel entries alive: devices grant subscriptions for a limited time (PT1H). Instead of
# re-subscribing from scratch (creates new panel entries and, according to docs/SAMSUNG-M288X-QUIRKS.md,
# can crash the device), every subscription is renewed with WS-Eventing Renew. If the subscriptions are
# gone (device restarted or unreachable), the process unsubscribes and exits with a non-zero code so the
# service manager (systemd Restart=on-failure, Docker restart policy) starts it again and it subscribes
# afresh. If the device does not support Renew at all, it exits the same way shortly before expiry.
# Exit codes: 2 = subscribe failed, 3 = subscriptions lost, 4 = planned re-subscribe (no Renew support).
# With --passive, the receiver never contacts a device that is not in use: see README, "Passive mode".
RENEW_INTERVAL_S = int(os.environ.get("WSD_SCAN_RENEW_S", "300"))
RENEW_EXPIRES = os.environ.get("WSD_SCAN_RENEW_EXPIRES", "PT1H")
RESUBSCRIBE_S = int(os.environ.get("WSD_SCAN_RESUBSCRIBE_S", "3300"))
SCAN_WAIT_S = int(os.environ.get("WSD_SCAN_WAIT_FOR_SCANS_S", "300"))
SNMP_COMMUNITY = os.environ.get("WSD_SCAN_SNMP_COMMUNITY", "public")
SLEEP_TEXT = os.environ.get("WSD_SCAN_SLEEP_TEXT", "Sleeping")
POWER_ON_DELAY_S = int(os.environ.get("WSD_SCAN_POWER_ON_DELAY_S", "30"))
SUBSCRIBE_ATTEMPTS = 5


def _renew_all(hosted_service, subscription_ids):
    """Renew every subscription. Returns "ok", "fault" or "unreachable"."""
    for sub_id in subscription_ids:
        try:
            if not wsd_eventing__operations.wsd_renew(hosted_service, sub_id, RENEW_EXPIRES):
                return "fault"
        except Exception as e:
            logger.warning("Renew of %s failed: %s", sub_id, e)
            return "unreachable"
    return "ok"


def _subscription_alive(hosted_service, sub_id):
    """True if the device still knows the subscription, False if not, None if the device is unreachable."""
    try:
        return wsd_eventing__operations.wsd_get_status(hosted_service, sub_id) is not False
    except Exception as e:
        logger.warning("GetStatus failed: %s", e)
        return None


def _wait_for_running_scans(timeout_s):
    """Do not cut off a scan that is being transferred."""
    end = time.monotonic() + timeout_s
    while wsd_scan__events.active_scans() > 0 and time.monotonic() < end:
        time.sleep(2)


def noop(args):
    logger.info("Nothing to do")


def config_dir():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "wsd-scan"


def configured_target():
    target = config_dir() / "target"
    return target.read_text().strip() if target.is_file() else None


def profiles_dir():
    directory = os.environ.get("WSD_SCAN_PROFILES_DIR")
    if directory:
        return os.path.expanduser(directory)
    profiles = config_dir() / "profiles"
    return str(profiles) if profiles.is_dir() else wsd_common.abs_path("profiles")


def read_profiles_from_yaml():
    from os import walk

    excluded_files = ["mail_service.yaml"]
    directory = profiles_dir()

    files = []
    for (dirpath, dirnames, filenames) in walk(directory):
        files.extend(filenames)
        break

    profiles = []
    for file in files:
        if file not in excluded_files:
            with open(directory + "/" + file) as yaml_file:
                yaml_object = yaml.load(yaml_file, Loader=yaml.FullLoader)
                # Expand ~ and $HOME in target_folder/work_folder so users can write
                # either absolute paths, ~/Pictures/scans, or $HOME/Pictures/scans
                for key in ("target_folder", "work_folder"):
                    if yaml_object.get(key):
                        yaml_object[key] = os.path.expandvars(os.path.expanduser(yaml_object[key]))
                profiles.append(yaml_object)
                yaml_file.close()

    return profiles


class _ProfileWatcher:
    def __init__(self):
        self.directory = profiles_dir()
        self.mtime = os.path.getmtime(self.directory)

    def reload_if_changed(self):
        try:
            current_mtime = os.path.getmtime(self.directory)
            if current_mtime == self.mtime:
                return
            self.mtime = current_mtime
            logger.info("Profiles changed, reloading...")
            new_profiles = read_profiles_from_yaml()
            wsd_globals.scan_profiles = new_profiles
            for p in new_profiles:
                ctx = p["id"]
                if ctx in wsd_scan__events.profile_map:
                    wsd_scan__events.profile_map[ctx] = p
                    logger.info("Updated profile: %s", ctx)
            logger.info("Profile reload complete (%d profiles).", len(new_profiles))
        except Exception as e:
            logger.debug("Profile reload check failed: %s", e)


def _find_target(args):
    if args.auto:
        scanners = wsd_discovery__operations.auto_discover_scanners(timeout=5)
        if not scanners:
            logger.error("No WSD scanners found on the network. Use -t to specify target manually.")
            return None
        if len(scanners) == 1:
            logger.info("Auto-discovered scanner: %s", scanners[0].ep_ref_addr)
        else:
            logger.info("Found %d scanners:", len(scanners))
            for i, s in enumerate(scanners):
                logger.info("  [%d] %s", i, s.ep_ref_addr)
            logger.info("Using first scanner: %s", scanners[0].ep_ref_addr)
        return scanners[0]

    logger.info("Target: %s", args.target)
    logger.info("Discovering device...")
    target_service = None
    try:
        target_service = wsd_discovery__operations.get_device(args.target)
    except Exception as e:
        logger.info("Direct WS-Discovery probe of %s failed (%s).", args.target, e)
    if target_service is None:
        # Some scanners do not answer a WS-Discovery Probe sent as an HTTP POST
        # to their scan endpoint (they respond to Probe only over UDP), so
        # get_device() returns nothing or errors out. Fall back to addressing
        # the supplied URL directly. A few devices reject a bare URL as the
        # wsa:To with wsa:DestinationUnreachable and require their real endpoint
        # reference (a urn:uuid); pass it via --endpoint-reference in that case
        # (it can be read from a UDP WS-Discovery ProbeMatch).
        logger.info("No probe response; addressing the target URL directly.")
        target_service = wsd_discovery__structures.TargetService()
        target_service.ep_ref_addr = args.endpoint_reference or args.target
    # Use the provided URL directly for transport — the device may
    # advertise XAddrs (e.g. secondary interfaces) that are unreachable,
    # causing timeouts. We know this URL works; don't let the probe
    # response override it.
    target_service.xaddrs = {args.target}
    return target_service


def _find_scanner_service(args):
    target_service = _find_target(args)
    if target_service is None:
        return None
    logger.info("Device found. Getting metadata...")
    try:
        result = wsd_transfer__operations.wsd_get(target_service)
    except StopIteration:
        result = False
    if not result:
        logger.error("Device did not respond to WS-Transfer Get. It may need a reboot.")
        return None
    (target_info, hosted_services) = result
    scanner = next((hs for hs in hosted_services if "wscn:ScannerServiceType" in hs.types), None)
    if scanner is None:
        logger.error("Device has no scanner service.")
    return scanner


def _unsubscribe_all(hosted_service, subscription_ids):
    logger.info("Unsubscribing from device...")
    for sub_id in subscription_ids:
        try:
            wsd_eventing__operations.wsd_unsubscribe(hosted_service, sub_id)
        except Exception:
            pass


def _subscribe_profiles(hosted_service, listen_addr):
    """Subscribe to all scanner events and to one ScanAvailable event per profile, which adds one panel entry
    each. Returns the subscription ids, or None after cancelling them if the device refused a subscription."""
    logger.info("Pushing profiles to device...")
    subscription_ids = []
    all_events_sub = wsd_scan__events.wsd_scanner_all_events_subscribe(hosted_service, listen_addr)
    if all_events_sub:
        subscription_ids.append(all_events_sub)

    for profile in wsd_globals.scan_profiles:
        client_context = profile["id"]
        result = wsd_scan__events.wsd_scan_available_event_subscribe(hosted_service,
                                                                     profile["name"],
                                                                     client_context,
                                                                     listen_addr)
        if not result:
            logger.error("Subscribe for profile %s failed.", client_context)
            _unsubscribe_all(hosted_service, subscription_ids)
            return None
        sub_id, dest_token = result
        if sub_id:
            subscription_ids.append(sub_id)
        if dest_token is not None:
            wsd_scan__events.profile_map[client_context] = profile
            wsd_scan__events.token_map[client_context] = dest_token
            wsd_scan__events.host_map[client_context] = hosted_service
    return subscription_ids


def _connect(args, listen_addr):
    """Look the device up and subscribe. Returns (hosted_service, subscription_ids) or None."""
    try:
        hosted_service = _find_scanner_service(args)
        if hosted_service is None:
            return None
        registration = secrets.token_hex(4)
        destinations = {f'{registration}:{p["id"]}': p["name"] for p in wsd_globals.scan_profiles}
        result = wsd_scan__events.subscribe_destinations(hosted_service, destinations, listen_addr)
        if not result:
            logger.error("Printer refused the scan destinations.")
            return None
        subscription_id, tokens = result
        wsd_scan__events.profile_map = {p["id"]: p for p in wsd_globals.scan_profiles}
        wsd_scan__events.host_map = dict.fromkeys(wsd_scan__events.profile_map, hosted_service)
        wsd_scan__events.token_map = tokens
        logger.info("Registered %d destinations together (context %s).", len(tokens), registration)
    except Exception as e:
        logger.warning("Subscribing failed: %s", e)
        return None
    return hosted_service, [subscription_id]


def start(args):
    if args.debug:
        wsd_common.enable_debug()
        logging.getLogger("wsd_scan").setLevel(logging.DEBUG)

    if not args.auto and not args.target:
        args.target = configured_target()
    if args.passive and not args.target:
        logger.error("--passive needs --target: it reads the device state over SNMP from the host in that URL.")
        return
    if not args.auto and not args.target:
        logger.error("Either --auto or --target is required.")
        return

    port = args.port
    listen_addr = "http://%s:%d/wsd" % (args.self, port)

    hosted_service = None
    if not args.passive:
        hosted_service = _find_scanner_service(args)
        if hosted_service is None:
            return

    logger.info("Loading profiles...")
    wsd_globals.scan_profiles = read_profiles_from_yaml()
    logger.info("Loaded %d profile(s).", len(wsd_globals.scan_profiles))

    logger.info("Starting HTTP listener on port %d...", port)
    start_server_thread(port, urlparse(args.target).hostname if args.passive else None)

    if args.passive:
        _run_passive(args, listen_addr, port)
    else:
        _run_renewing(hosted_service, listen_addr, port)


def _run_renewing(hosted_service, listen_addr, port):
    subscription_ids = []

    def leave(code):
        _wait_for_running_scans(SCAN_WAIT_S)
        _unsubscribe_all(hosted_service, subscription_ids)
        logger.info("Done. Exiting (code %d).", code)
        os._exit(code)

    def cleanup_on_exit(sig, frame):
        _unsubscribe_all(hosted_service, subscription_ids)
        logger.info("Done. Exiting.")
        os._exit(0)

    signal.signal(signal.SIGINT, cleanup_on_exit)
    signal.signal(signal.SIGTERM, cleanup_on_exit)

    subscribed = _subscribe_profiles(hosted_service, listen_addr)
    if subscribed is None:
        logger.error("Exiting so the service can retry.")
        os._exit(2)
    subscription_ids.extend(subscribed)

    # Subscribe once, then keep the process alive and renew the subscriptions
    # (they last 1 hour, PT1H) instead of re-subscribing from scratch.
    logger.info("Profiles pushed. Waiting for scan events on port %d...", port)
    renew_works = None          # unknown until the first Renew
    next_renew = time.monotonic() + RENEW_INTERVAL_S
    resubscribe_at = time.monotonic() + RESUBSCRIBE_S
    profile_watcher = _ProfileWatcher()

    while True:
        time.sleep(2)
        now = time.monotonic()
        if renew_works is not False and now >= next_renew:
            next_renew = now + RENEW_INTERVAL_S
            result = _renew_all(hosted_service, subscription_ids)
            if result == "ok":
                if renew_works is None:
                    logger.info("Renew accepted by the device; renewing every %d s.", RENEW_INTERVAL_S)
                else:
                    logger.info("Renew ok (%d subscription(s)).", len(subscription_ids))
                renew_works = True
            elif result == "unreachable":
                logger.error("Device unreachable during Renew; exiting so the service can re-subscribe.")
                leave(3)
            else:
                alive = _subscription_alive(hosted_service, subscription_ids[0]) if subscription_ids else False
                if alive is None:
                    logger.error("Device unreachable after a Renew fault; exiting to re-subscribe.")
                    leave(3)
                elif renew_works or alive is False:
                    logger.warning("Subscriptions are no longer valid (device restarted?); "
                                   "exiting to re-subscribe.")
                    leave(3)
                else:
                    logger.warning("Device rejects Renew; re-subscribing cleanly every %d s instead.",
                                   RESUBSCRIBE_S)
                    renew_works = False
        if renew_works is False and now >= resubscribe_at:
            logger.info("Re-subscribing before the subscriptions expire (Renew not supported).")
            leave(4)
        profile_watcher.reload_if_changed()


class PassiveReceiver:
    """Keeps the panel entries while the device is awake and sends it no WS-Eventing request while it sleeps,
    because each request wakes it. Subscriptions lapse while the device sleeps and are renewed or replaced as
    soon as its control panel wakes up."""

    def __init__(self, args, listen_addr, printer):
        self.args = args
        self.listen_addr = listen_addr
        self.printer = printer
        self.lifetime_s = xml_helpers.parse_xml_duration(RENEW_EXPIRES).total_seconds()
        self.hosted_service = None
        self.subscription_ids = []
        self.expires_at = 0
        self.renew_at = 0
        self.retry_at = 0
        self.attempts = 0
        self.state = None
        self.last_uptime_s = 0

    def subscribed(self, now):
        return bool(self.subscription_ids) and now < self.expires_at

    def tick(self, now):
        previous, state = self.state, self.printer.read()
        self.state = state
        if state is None:
            if previous is not None:
                logger.info("No SNMP reply; waiting for the next uptime reading.")
            return
        restarted = state.uptime_s < self.last_uptime_s
        self.last_uptime_s = state.uptime_s
        if restarted:
            logger.info("Device restarted; its subscriptions are gone.")
            self.subscription_ids = []
        if self.subscription_ids and now >= self.expires_at:
            logger.info("Subscriptions lapsed while the device slept.")
            self.subscription_ids = []

        if not state.awake:
            if previous is not None and previous.awake:
                logger.info("Device fell asleep (panel: %s).", state.panel_text)
            return
        if restarted or previous is None or not previous.awake:
            logger.info("Device is awake (panel: %s).", state.panel_text)
            self.attempts = 0
            self.retry_at = 0

        if self.subscription_ids:
            if now >= self.renew_at:
                self._renew(now)
        elif state.uptime_s >= POWER_ON_DELAY_S and now >= self.retry_at and self.attempts < SUBSCRIBE_ATTEMPTS:
            self._subscribe(now)

    def _subscribe(self, now):
        self.attempts += 1
        connection = _connect(self.args, self.listen_addr)
        if connection:
            self.hosted_service, self.subscription_ids = connection
            self.expires_at = now + self.lifetime_s
            self.renew_at = now + RENEW_INTERVAL_S
            logger.info("Profiles pushed (%d subscription(s)).", len(self.subscription_ids))
        elif self.attempts < SUBSCRIBE_ATTEMPTS:
            self.retry_at = now + POWER_ON_DELAY_S
        else:
            logger.error("Giving up until the device wakes up again.")

    def _replace_subscriptions(self, now):
        _unsubscribe_all(self.hosted_service, self.subscription_ids)
        self.subscription_ids = []
        self.attempts = 0
        self.retry_at = now

    def _renew(self, now):
        result = _renew_all(self.hosted_service, self.subscription_ids)
        if result == "ok":
            self.expires_at = now + self.lifetime_s
            self.renew_at = now + RENEW_INTERVAL_S
        elif result == "fault":
            logger.info("Device rejected renewal; replacing panel entries.")
            self._replace_subscriptions(now)
        else:
            self.renew_at = now + POWER_ON_DELAY_S

    def stop(self, now):
        if self.subscribed(now) and self.state is not None and self.state.awake:
            _unsubscribe_all(self.hosted_service, self.subscription_ids)


def _run_passive(args, listen_addr, port):
    device_ip = urlparse(args.target).hostname
    printer = printer_state.SnmpPrinter(device_ip, SNMP_COMMUNITY, SLEEP_TEXT)
    receiver = PassiveReceiver(args, listen_addr, printer)

    def cleanup_on_exit(sig, frame):
        receiver.stop(time.monotonic())
        logger.info("Done. Exiting.")
        os._exit(0)

    signal.signal(signal.SIGINT, cleanup_on_exit)
    signal.signal(signal.SIGTERM, cleanup_on_exit)

    logger.info("Passive mode: watching the control panel of %s over SNMP; scan events on port %d.",
                device_ip, port)
    profile_watcher = _ProfileWatcher()
    while True:
        time.sleep(2)
        receiver.tick(time.monotonic())
        profile_watcher.reload_if_changed()


def start_server_thread(port=DEFAULT_PORT, printer_ip=None):
    # daemon: if start() fails after this point the process must end (and be restarted), not hang on the listener
    t = threading.Thread(target=start_server, args=(port, printer_ip), daemon=True)
    t.start()


def start_server(port=DEFAULT_PORT, printer_ip=None):
    context = {"queues": wsd_scan__events.QueuesSet(), "printer_ip": printer_ip}
    server = wsd_scan__events.HTTPServerWithContext(('', port), wsd_scan__events.RequestHandler, context)
    server.serve_forever()


def list_devices(args):
    logger.info("Scanning for WSD devices on the network (timeout %ds)...", args.timeout)
    scanners = wsd_discovery__operations.auto_discover_scanners(timeout=args.timeout)
    if not scanners:
        print("No WSD scanners found.")
        return
    print("Found %d scanner(s):" % len(scanners))
    for i, s in enumerate(scanners):
        print("  [%d] %s" % (i, s.ep_ref_addr))
        if s.xaddrs:
            print("      XAddrs: %s" % ', '.join(s.xaddrs))


def scan(args):
    profile = next((p for p in read_profiles_from_yaml() if p["id"] == args.profile), None)
    if profile is None:
        raise SystemExit(f"Unknown profile: {args.profile}. Run 'wsd-scan list-profiles' for available IDs.")
    if args.out:
        profile["target_folder"] = os.path.expandvars(os.path.expanduser(args.out))

    args.target = args.target or configured_target()
    args.auto = not args.target
    try:
        scanner = _find_scanner_service(args)
        if scanner is None:
            raise SystemExit(1)
        print(wsd_scan__events.scan_page(scanner, profile))
    except Exception as e:
        raise SystemExit(f"Scan failed: {e}") from e


def list_profiles(args):
    profiles = read_profiles_from_yaml()
    if not profiles:
        print("No profiles found.")
        return
    print("Loaded %d profile(s):" % len(profiles))
    for p in profiles:
        print()
        print("  ID:          %s" % p.get("id", "?"))
        print("  Name:        %s" % p.get("name", "?"))
        print("  Format:      %s" % p.get("format", "?"))
        print("  Resolution:  %s dpi" % p.get("resolution", "?"))
        print("  Color:       %s" % p.get("color", "?"))
        print("  Input src:   %s" % p.get("input_src", "?"))
        print("  Paper size:  %s" % p.get("paper_size", "?"))
        print("  Target dir:  %s" % p.get("target_folder", "?"))
        print("  PDF:         %s" % p.get("use_pdf", "?"))
        print("  Email:       %s" % p.get("send_email", "?"))


def test_connection(args):
    if not args.target:
        logger.error("--target is required for test-connection.")
        return
    logger.info("Probing %s ...", args.target)
    target_service = wsd_discovery__operations.get_device(args.target)
    if target_service is None:
        print("FAILED: Device not found at %s" % args.target)
        return
    print("Device found: %s" % target_service.ep_ref_addr)
    if target_service.xaddrs:
        print("XAddrs: %s" % ', '.join(target_service.xaddrs))
    try:
        result = wsd_transfer__operations.wsd_get(target_service)
    except StopIteration:
        print("FAILED: Device did not respond to WS-Transfer Get. It may need a reboot.")
        return
    if result is False:
        print("FAILED: Device did not respond to WS-Transfer Get.")
        return
    (target_info, hosted_services) = result
    print()
    print(target_info)
    print("Hosted services:")
    for hs in hosted_services:
        if "wscn:ScannerServiceType" in hs.types:
            print("  [SCANNER] %s" % hs.ep_ref_addr)
        else:
            print("  [other]   %s (%s)" % (hs.ep_ref_addr, ', '.join(hs.types)))
    has_scanner = any("wscn:ScannerServiceType" in hs.types for hs in hosted_services)
    print()
    if has_scanner:
        print("OK: Device has a scanner service. Ready for 'wsd-scan start'.")
    else:
        print("WARNING: Device has no scanner service.")


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    parser = argparse.ArgumentParser(description='WSD Scan — scan a page or receive scans from the printer panel')
    parser.set_defaults(func=noop)
    subparsers = parser.add_subparsers()

    start_parser = subparsers.add_parser("start", help="Start the scan receiver")
    scan_parser = subparsers.add_parser("scan", help="Scan one page directly to a PDF")
    for command in (start_parser, scan_parser):
        command.add_argument('-t', '--target',
                             help="WSD endpoint URL of the scanner (default: read ~/.config/wsd-scan/target)")
        command.add_argument('-e', '--endpoint-reference',
                             help="Device endpoint reference (a urn:uuid) to use as wsa:To when the "
                                  "scanner does not answer an HTTP probe and rejects a bare URL. Read it "
                                  "from a UDP WS-Discovery ProbeMatch. Only needed with --target.")
    scan_parser.add_argument('--profile', required=True, help="Profile ID from wsd-scan list-profiles")
    scan_parser.add_argument('--out', metavar="DIR", help="PDF directory (default: profile's target_folder)")
    scan_parser.set_defaults(func=scan)

    start_parser.add_argument('-s', '--self', action="store", required=True, type=str,
                              help="Local IP the scanner can reach (e.g. 192.168.0.110)")
    start_parser.add_argument('-p', '--port', action="store", type=int, default=DEFAULT_PORT,
                              help="HTTP listener port (default: %d)" % DEFAULT_PORT)
    start_parser.add_argument('--auto', action="store_true", default=False,
                              help="Auto-discover WSD scanners via UDP multicast (no -t needed)")
    start_parser.add_argument('--passive', action="store_true", default=False,
                              help="Never wake the device: watch its control panel over SNMP, keep the panel "
                                   "entries while it is awake, and let them lapse while it sleeps. Needs --target.")
    start_parser.add_argument('-d', '--debug', action="store_true", default=False,
                              help="Enable debug output (SOAP exchanges)")
    start_parser.set_defaults(func=start)

    # list-devices: discover WSD scanners on the network
    ld_parser = subparsers.add_parser("list-devices", help="Discover WSD scanners on the local network")
    ld_parser.add_argument('--timeout', action="store", type=int, default=5,
                           help="Discovery timeout in seconds (default: 5)")
    ld_parser.set_defaults(func=list_devices)

    # list-profiles: show loaded scan profiles
    subparsers.add_parser("list-profiles", help="List available scan profiles").set_defaults(func=list_profiles)

    # test-connection: probe a device and verify it has a scanner service
    tc_parser = subparsers.add_parser("test-connection", help="Test connection to a WSD scanner")
    tc_parser.add_argument('-t', '--target', action="store", required=True, type=str,
                           help="WSD endpoint URL of the scanner (e.g. http://192.168.0.149:8018/wsd)")
    tc_parser.set_defaults(func=test_connection)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
