"""Takes the USB sound card out of the virtual machine or puts it back: qmp.py <socket> unplug|plug"""
import json
import socket
import sys

COMMANDS = {
    "unplug": {"execute": "device_del", "arguments": {"id": "card"}},
    "plug": {"execute": "device_add", "arguments": {"driver": "usb-audio", "id": "card", "bus": "usb.0", "audiodev": "sound"}},
}

with socket.socket(socket.AF_UNIX) as connection:
    connection.settimeout(10)
    connection.connect(sys.argv[1])
    lines = connection.makefile("r")
    lines.readline()  # greeting
    for command in ({"execute": "qmp_capabilities"}, COMMANDS[sys.argv[2]]):
        connection.sendall(json.dumps(command).encode() + b"\n")
        while "return" not in (answer := json.loads(lines.readline())):  # events come in between
            if "error" in answer:
                sys.exit(f"qmp: {answer['error']}")
