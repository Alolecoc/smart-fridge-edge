import json
import queue
from pathlib import Path

import pytest

from smart_fridge.config import ThermalConfig
from smart_fridge.hardware.thermal_serial import PROTOCOL_PREFIX, SerialThermalNode


class FakeSerial:
    def __init__(self, *_args: object, **kwargs: object) -> None:
        self.lines: queue.Queue[bytes] = queue.Queue()
        self.closed = False
        self.is_open = False
        self.port = kwargs.get("port")
        self.dtr = True
        self.rts = True
        self.opened_with: tuple[bool, bool] | None = None

    def open(self) -> None:
        self.opened_with = (self.dtr, self.rts)
        self.is_open = True

    def write(self, encoded: bytes) -> int:
        request = json.loads(encoded.decode().removeprefix(PROTOCOL_PREFIX))
        response = {
            "v": 1,
            "type": {
                "start": "started",
                "stop": "finished",
                "status": "status",
            }[request["command"]],
            "request_id": request["request_id"],
        }
        if "event_id" in request:
            response["event_id"] = request["event_id"]
        if request["command"] == "start":
            self.lines.put((PROTOCOL_PREFIX + json.dumps(response) + "\n").encode())
            for camera in ("thermal-1", "thermal-2"):
                frame = {
                    "v": 1,
                    "type": "frame",
                    "event_id": request["event_id"],
                    "camera": camera,
                    "seq": 0,
                }
                self.lines.put((PROTOCOL_PREFIX + json.dumps(frame) + "\n").encode())
            return len(encoded)
        if request["command"] == "stop":
            response.update({"frames": 2, "dropped": 0})
        if request["command"] == "status":
            response["state"] = "idle"
            response["cameras"] = [
                {"id": "thermal-1", "available": True},
                {"id": "thermal-2", "available": True},
            ]
        self.lines.put((PROTOCOL_PREFIX + json.dumps(response) + "\n").encode())
        return len(encoded)

    def flush(self) -> None:
        return

    def readline(self) -> bytes:
        try:
            return self.lines.get(timeout=0.05)
        except queue.Empty:
            return b""

    def close(self) -> None:
        self.closed = True


def test_serial_node_saves_frames_and_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeSerial()
    monkeypatch.setattr(
        "smart_fridge.hardware.thermal_serial.serial.Serial", lambda *_a, **_k: fake
    )
    node = SerialThermalNode(ThermalConfig(enabled=True, port="COM-test"))
    try:
        node.start("event-1", tmp_path)
        summary = node.stop("event-1")
        document = json.loads(summary.read_text())
        assert document["frames_received"] == 2
        assert document["frames_received_by_camera"] == {"thermal-1": 1, "thermal-2": 1}
        frames = [json.loads(line) for line in (tmp_path / "frames.jsonl").read_text().splitlines()]
        assert {frame["camera"] for frame in frames} == {"thermal-1", "thermal-2"}
        assert node.latest_frame("thermal-1") == frames[0]
        assert node.latest_frame("thermal-2") == frames[1]
        assert node.status()["state"] == "idle"
        assert node.available_camera_ids() == ("thermal-1", "thermal-2")
    finally:
        node.close()
    assert fake.closed
    assert fake.opened_with == (False, False)
    assert fake.port == "COM-test"
