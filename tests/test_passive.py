"""
Unit tests for passive mode: reading the printer state over SNMP and the subscribe/renew/lapse cycle.

No physical scanner required: SNMP answers and WS-Eventing calls are faked.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import lxml.etree as etree
import pytest

from wsd_scan import cli, printer_state, wsd_eventing__operations, wsd_scan__events, wsd_scan__operations
from wsd_scan.printer_state import PANEL_TEXT, SYS_UPTIME, PrinterState, _encode_oid, _tlv

BOOTED_S = cli.POWER_ON_DELAY_S + 600


def get_response(varbinds, error_status=0):
    encoded = b"".join(_tlv(0x30, _encode_oid(oid) + _tlv(tag, value)) for oid, tag, value in varbinds)
    pdu = _tlv(0xA2, _tlv(0x02, b"\x01") + _tlv(0x02, bytes([error_status])) + _tlv(0x02, b"\x00")
               + _tlv(0x30, encoded))
    return _tlv(0x30, _tlv(0x02, b"\x00") + _tlv(0x04, b"public") + pdu)


class TestSnmpPrinter:
    def test_decodes_uptime_and_panel_text(self):
        response = get_response([(SYS_UPTIME, 0x43, (164379876).to_bytes(4, "big")),
                                 (PANEL_TEXT, 0x04, b"Sleeping....")])
        assert printer_state.decode_response(response) == {SYS_UPTIME: 164379876, PANEL_TEXT: "Sleeping...."}

    def test_error_status_is_rejected(self):
        with pytest.raises(ValueError):
            printer_state.decode_response(get_response([], error_status=2))

    @pytest.mark.parametrize("panel_text, awake", [("Sleeping....", False), ("Ready to Copy", True)])
    def test_panel_text_tells_whether_the_printer_sleeps(self, monkeypatch, panel_text, awake):
        monkeypatch.setattr(printer_state, "snmp_get",
                            lambda *args: {SYS_UPTIME: 12345, PANEL_TEXT: panel_text + "  "})
        state = printer_state.SnmpPrinter("printer", "public", "sleeping").read()
        assert state == PrinterState(123.45, panel_text, awake)

    def test_silence_returns_no_reading(self, monkeypatch):
        def timeout(*args):
            raise TimeoutError
        monkeypatch.setattr(printer_state, "snmp_get", timeout)
        assert printer_state.SnmpPrinter("printer", "public", "Sleeping").read() is None


class FakePrinter:
    def __init__(self):
        self.state = None

    def read(self):
        return self.state

    def wake(self, uptime_s=BOOTED_S):
        self.state = PrinterState(uptime_s, "Ready to Copy", True)

    def sleep(self, uptime_s=BOOTED_S):
        self.state = PrinterState(uptime_s, "Sleeping....", False)


@pytest.fixture
def device(monkeypatch):
    calls = SimpleNamespace(connects=0, renews=0, unsubscribes=0, connect_result=True, renew_result="ok")

    def connect(args, listen_addr):
        calls.connects += 1
        return ("scanner", ["sub-all", "sub-doc"]) if calls.connect_result else None

    def renew_all(hosted_service, subscription_ids):
        calls.renews += 1
        return calls.renew_result

    def unsubscribe_all(hosted_service, subscription_ids):
        calls.unsubscribes += 1

    monkeypatch.setattr(cli, "_connect", connect)
    monkeypatch.setattr(cli, "_renew_all", renew_all)
    monkeypatch.setattr(cli, "_unsubscribe_all", unsubscribe_all)
    return calls


@pytest.fixture
def printer():
    return FakePrinter()


@pytest.fixture
def receiver(printer):
    return cli.PassiveReceiver(SimpleNamespace(), "http://pc/wsd", printer)


class TestPassiveReceiver:
    def test_nothing_is_sent_while_the_device_sleeps(self, device, printer, receiver):
        printer.sleep()
        for now in range(0, 7200, 2):
            receiver.tick(now)
        assert (device.connects, device.renews) == (0, 0)

    def test_subscribes_as_soon_as_the_device_wakes(self, device, printer, receiver):
        printer.sleep()
        receiver.tick(0)
        printer.wake()
        receiver.tick(2)
        assert device.connects == 1
        assert receiver.subscribed(2)

    def test_waits_for_a_freshly_booted_device(self, device, printer, receiver):
        printer.wake(uptime_s=5)
        receiver.tick(0)
        assert device.connects == 0
        printer.wake(uptime_s=cli.POWER_ON_DELAY_S)
        receiver.tick(cli.POWER_ON_DELAY_S - 5)
        assert device.connects == 1

    def test_keeps_renewing_while_the_device_stays_awake(self, device, printer, receiver):
        printer.wake()
        for now in range(0, 4 * 3600, 2):
            receiver.tick(now)
        assert device.connects == 1
        assert device.renews == (4 * 3600 - 2) // cli.RENEW_INTERVAL_S
        assert receiver.subscribed(4 * 3600)

    def test_waking_within_the_lifetime_renews_the_existing_subscriptions(self, device, printer, receiver):
        printer.wake()
        receiver.tick(0)
        printer.sleep()
        receiver.tick(60)
        printer.wake()
        receiver.tick(1800)
        assert (device.connects, device.renews) == (1, 1)

    def test_subscriptions_lapse_during_a_long_sleep_and_come_back_on_waking(self, device, printer, receiver):
        printer.wake()
        receiver.tick(0)
        printer.sleep()
        for now in range(2, 3 * 3600, 2):
            receiver.tick(now)
        assert not receiver.subscription_ids
        assert device.renews == 0
        printer.wake()
        receiver.tick(3 * 3600)
        assert device.connects == 2

    def test_a_restart_subscribes_afresh(self, device, printer, receiver):
        printer.wake()
        receiver.tick(0)
        printer.wake(uptime_s=cli.POWER_ON_DELAY_S + 1)
        receiver.tick(60)
        assert device.connects == 2

    def test_a_rejected_renew_subscribes_afresh(self, device, printer, receiver):
        printer.wake()
        receiver.tick(0)
        device.renew_result = "fault"
        receiver.tick(cli.RENEW_INTERVAL_S)
        receiver.tick(cli.RENEW_INTERVAL_S + 2)
        assert device.connects == 2

    def test_retries_then_gives_up_until_the_next_wake(self, device, printer, receiver):
        device.connect_result = False
        printer.wake()
        for now in range(0, 3600, 2):
            receiver.tick(now)
        assert device.connects == cli.SUBSCRIBE_ATTEMPTS
        printer.sleep()
        receiver.tick(3600)
        printer.wake()
        receiver.tick(3602)
        assert device.connects == cli.SUBSCRIBE_ATTEMPTS + 1

    def test_missed_poll_during_sleep_keeps_the_same_destinations(self, device, printer, receiver):
        printer.wake()
        receiver.tick(0)
        printer.sleep()
        receiver.tick(60)
        printer.state = None
        receiver.tick(900)
        printer.sleep(BOOTED_S + 904)
        receiver.tick(904)
        assert (device.connects, device.renews) == (1, 0)
        printer.wake(BOOTED_S + 1800)
        receiver.tick(1800)
        assert (device.connects, device.renews) == (1, 1)

    def test_reboot_during_silence_waits_for_wsd_then_registers(self, device, printer, receiver):
        printer.wake()
        receiver.tick(0)
        printer.state = None
        receiver.tick(2)
        printer.wake(5)
        receiver.tick(20)
        assert (device.connects, device.renews) == (1, 0)
        printer.wake(cli.POWER_ON_DELAY_S)
        receiver.tick(15 + cli.POWER_ON_DELAY_S)
        assert (device.connects, device.renews) == (2, 0)

    @pytest.mark.parametrize("fault,refresh", [("ClientErrorInvalidDetinationToken", True),
                                               ("ClientErrorInvalidDestinationToken", True),
                                               ("ServerErrorNotAcceptingJobs", False)])
    def test_only_rejected_tokens_replace_panel_entries(self, device, printer, receiver, monkeypatch,
                                                       tmp_path, fault, refresh):
        printer.wake()
        receiver.tick(0)
        response = etree.fromstring(
            '<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope" '
            'xmlns:wsa="http://schemas.xmlsoap.org/ws/2004/08/addressing"><soap:Header>'
            '<wsa:Action>http://schemas.xmlsoap.org/ws/2004/08/addressing/fault</wsa:Action></soap:Header>'
            '<soap:Body><soap:Fault><soap:Code><soap:Subcode><soap:Value>wscn:%s</soap:Value>'
            '</soap:Subcode></soap:Code></soap:Fault></soap:Body></soap:Envelope>' % fault)
        ticket = SimpleNamespace(override_params=lambda p: None, doc_params=SimpleNamespace(), as_map=dict)
        monkeypatch.setattr(wsd_scan__operations, "wsd_get_scanner_elements", lambda h: (None, None, None, ticket))
        monkeypatch.setattr(wsd_scan__operations.wsd_common, "submit_request", lambda *a: response)
        monkeypatch.setitem(wsd_scan__events.host_map, "doc", SimpleNamespace(ep_ref_addr="urn:x"))
        monkeypatch.setitem(wsd_scan__events.token_map, "doc", "token")
        monkeypatch.setitem(wsd_scan__events.profile_map, "doc", {"image_format": "jpeg",
                                                                 "target_folder": str(tmp_path),
                                                                 "send_email": False})
        wsd_scan__events.device_initiated_scan_worker("doc", "scan-1", "scan", "Platen")
        printer.sleep()
        receiver.tick(2)
        assert (device.unsubscribes, device.connects) == (0, 1)
        printer.wake()
        receiver.tick(4)
        receiver.tick(6)
        assert (device.unsubscribes, device.connects) == ((1, 2) if refresh else (0, 1))

    def test_stop_unsubscribes_only_from_an_awake_device(self, device, printer, receiver):
        printer.wake()
        receiver.tick(0)
        printer.sleep()
        receiver.tick(2)
        receiver.stop(2)
        assert device.unsubscribes == 0
        printer.wake()
        receiver.tick(4)
        receiver.stop(4)
        assert device.unsubscribes == 1


class TestGetStatus:
    def test_expiry_given_as_a_duration(self, monkeypatch):
        response = etree.fromstring(
            '<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope" '
            'xmlns:wse="http://schemas.xmlsoap.org/ws/2004/08/eventing"><soap:Body>'
            '<wse:GetStatusResponse><wse:Expires>PT1H</wse:Expires></wse:GetStatusResponse>'
            '</soap:Body></soap:Envelope>')
        monkeypatch.setattr(wsd_eventing__operations.wsd_common, "submit_request", lambda *a: response)
        expires = wsd_eventing__operations.wsd_get_status(SimpleNamespace(ep_ref_addr="urn:x"), "sub-a")
        assert abs(expires - (datetime.now(timezone.utc) + timedelta(hours=1))) < timedelta(seconds=5)
